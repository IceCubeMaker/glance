"""Organisation model for agents: roles, seats, desks, projects, tasks, and messaging.

State is stored as a single JSON file at state_dir()/org.json.
All mutating functions are guarded by a module-level RLock.
"""

from __future__ import annotations

import json
import os
import pathlib
import secrets
import subprocess
import threading
import time
from copy import deepcopy
from typing import Any, Callable

from glance import events

PERMISSIONS = ("read", "write", "run", "web", "spawn", "ask_user", "assign")

PERMISSION_TEXT = {
    "read": "read project files",
    "write": "write project files",
    "run": "run shell commands",
    "web": "fetch from the web",
    "spawn": "spawn subagents",
    "ask_user": "ask the user questions",
    "assign": "create tasks for any role in the project",
}


class OrgError(ValueError):
    """Raised when an organisation action is refused."""


LOCK = threading.RLock()
_org: dict[str, Any] | None = None


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(3)}"


def _now() -> float:
    return time.time()


def _validate_name(name: str, max_len: int = 80) -> str:
    name = name.strip()
    if not name or len(name) > max_len:
        raise OrgError(f"name must be 1..{max_len} characters")
    return name


def _validate_description(desc: str, max_len: int = 4000) -> str:
    if len(desc) > max_len:
        raise OrgError(f"description must be at most {max_len} characters")
    return desc


def _validate_permissions(perms: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    perms = tuple(perms)
    for p in perms:
        if p not in PERMISSIONS:
            raise OrgError(f"unknown permission: {p}")
    return perms


def _validate_tests(tests: list[dict[str, str]]) -> list[dict[str, str]]:
    if len(tests) > 20:
        raise OrgError("at most 20 tests allowed")
    out = []
    for t in tests:
        name = _validate_name(t.get("name", ""), 80)
        cmd = t.get("command", "").strip()
        if not cmd or len(cmd) > 500:
            raise OrgError("test command must be 1..500 characters")
        out.append({"name": name, "command": cmd})
    return out


def _validate_kind(kind: str) -> str:
    kind = (kind or "other").strip() or "other"
    allowed = {"build", "check", "review", "plan", "remove", "other"}
    if kind not in allowed:
        raise OrgError(f"unknown task kind: {kind}")
    return kind


def _project_spec(project: dict[str, Any]) -> dict[str, Any]:
    spec = project.setdefault("spec", {"versions": []})
    spec.setdefault("versions", [])
    return spec


def _project_requirements(project: dict[str, Any]) -> dict[str, dict[str, Any]]:
    reqs = project.setdefault("requirements", {})
    if not isinstance(reqs, dict):
        raise OrgError("project requirements must be a dict")
    return reqs


def _next_req_id(project: dict[str, Any]) -> str:
    n = int(project.get("req_seq", 0)) + 1
    project["req_seq"] = n
    return f"R{n}"


def _deps_done(project_tasks: list[dict[str, Any]], deps: list[str]) -> bool:
    by_id = {t["id"]: t for t in project_tasks}
    for dep in deps:
        t = by_id.get(dep)
        if not t or t.get("state") != "done":
            return False
    return True


def _has_dep_cycle(
    tasks_by_id: dict[str, dict[str, Any]], task_id: str, deps: list[str]
) -> bool:
    # would adding edges task_id -> deps create a cycle? cycle if any dep can reach task_id.
    seen: set[str] = set()
    stack = list(deps)
    while stack:
        cur = stack.pop()
        if cur == task_id:
            return True
        if cur in seen:
            continue
        seen.add(cur)
        t = tasks_by_id.get(cur)
        if t:
            stack.extend(t.get("depends", []) or [])
    return False


def _guard_role_for_project(project_id: str) -> dict[str, Any] | None:
    # a guard role is one marked special=="guard" that has at least one seat in this project
    for role in _org["roles"].values():
        if role.get("special") != "guard":
            continue
        for seat in _org["seats"].values():
            if seat["role"] != role["id"]:
                continue
            desk = _org["desks"].get(seat["desk"])
            if desk and desk["project"] == project_id:
                return role
    return None


def _active_requirement_checks(project: dict[str, Any]) -> list[dict[str, str]]:
    checks = []
    for rid, req in sorted(_project_requirements(project).items()):
        if req.get("state") != "active":
            continue
        check = req.get("check")
        if check and check.get("command"):
            checks.append(
                {
                    "name": f"req:{rid}:{check.get('name', rid)}",
                    "command": check["command"],
                }
            )
    return checks


def _load_defaults() -> dict[str, Any]:
    return {
        "roles": {},
        "projects": {},
        "desks": {},
        "seats": {},
        "tasks": {},
        "agents": {},
        "messages": [],
        "_msg_seq": 0,
        "questions": [],
        "_q_seq": 0,
    }


def load() -> dict[str, Any]:
    global _org
    with LOCK:
        if _org is not None:
            return _org
        path = events.state_dir() / "org.json"
        if path.exists():
            try:
                data = json.loads(path.read_text())
            except json.JSONDecodeError:
                data = {}
        else:
            data = {}
        defaults = _load_defaults()
        for k, v in defaults.items():
            data.setdefault(k, v)
        _org = data
        return _org


def save() -> None:
    with LOCK:
        if _org is None:
            return
        path = events.state_dir() / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_org, indent=1))
        tmp.replace(path)


def reset() -> None:
    global _org
    with LOCK:
        _org = None


def snapshot() -> dict[str, Any]:
    with LOCK:
        load()
        state = deepcopy(_org)
        # Add computed fields
        for role in state["roles"].values():
            role["open"] = sum(
                1
                for t in state["tasks"].values()
                if t["role"] == role["id"] and t["state"] == "open"
            )
        for project in state["projects"].values():
            project["desks"] = [
                d["id"]
                for d in state["desks"].values()
                if d["project"] == project["id"]
            ]
        return state


# --- Roles ---


def create_role(
    name: str, description: str = "", permissions: tuple[str, ...] | list[str] = ()
) -> dict[str, Any]:
    name = _validate_name(name)
    description = _validate_description(description)
    perms = _validate_permissions(permissions)
    with LOCK:
        load()
        rid = _new_id("r")
        role = {
            "id": rid,
            "name": name,
            "description": description,
            "permissions": list(perms),
        }
        _org["roles"][rid] = role
        save()
        return role


def update_role(
    role_id: str,
    name: str | None = None,
    description: str | None = None,
    permissions: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    with LOCK:
        load()
        role = _org["roles"].get(role_id)
        if not role:
            raise OrgError(f"no such role: {role_id}")
        # Check if role is in use
        for seat in _org["seats"].values():
            if seat["role"] == role_id:
                raise OrgError("role is used by a seat")
        for task in _org["tasks"].values():
            if task["role"] == role_id and task["state"] != "done":
                raise OrgError("role has unfinished tasks")
        if name is not None:
            role["name"] = _validate_name(name)
        if description is not None:
            role["description"] = _validate_description(description)
        if permissions is not None:
            role["permissions"] = list(_validate_permissions(permissions))
        # Remove from agents
        for agent in _org["agents"].values():
            if role_id in agent["roles"]:
                agent["roles"].remove(role_id)
        save()
        return role


def delete_role(role_id: str) -> None:
    with LOCK:
        load()
        role = _org["roles"].get(role_id)
        if not role:
            raise OrgError(f"no such role: {role_id}")
        # Check if role is in use
        for seat in _org["seats"].values():
            if seat["role"] == role_id:
                raise OrgError("role is used by a seat")
        for task in _org["tasks"].values():
            if task["role"] == role_id and task["state"] != "done":
                raise OrgError("role has unfinished tasks")
        # Remove from agents
        for agent in _org["agents"].values():
            if role_id in agent["roles"]:
                agent["roles"].remove(role_id)
        del _org["roles"][role_id]
        save()


# --- Projects ---


def _new_spec(text: str) -> dict[str, Any]:
    if not text:
        return {"versions": []}
    return {"versions": [{"v": 1, "ts": _now(), "text": text}]}


def create_project(
    name: str,
    description: str = "",
    root: str = "",
    tests: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
    template: str | None = None,
) -> dict[str, Any]:
    name = _validate_name(name)
    description = _validate_description(description)
    root = root.strip()
    validated_tests = _validate_tests(list(tests))
    with LOCK:
        load()
        pid = _new_id("p")
        project = {
            "id": pid,
            "name": name,
            "description": description,
            "root": root,
            "tests": validated_tests,
            "last_test": None,
            "spec": _new_spec(description),
            "requirements": {},
            "req_seq": 0,
        }
        _org["projects"][pid] = project
        if template == "goals":
            _apply_goals_template(pid)
        elif template is not None:
            del _org["projects"][pid]
            raise OrgError(f"unknown project template: {template}")
        save()
        return project


def update_project(
    pid: str,
    name: str | None = None,
    description: str | None = None,
    root: str | None = None,
    tests: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    with LOCK:
        load()
        project = _org["projects"].get(pid)
        if not project:
            raise OrgError(f"no such project: {pid}")
        if name is not None:
            project["name"] = _validate_name(name)
        if description is not None:
            # route through versioning semantics: append version if changed
            text = _validate_description(description)
            spec = _project_spec(project)
            versions = spec["versions"]
            latest = (
                versions[-1]["text"] if versions else project.get("description", "")
            )
            if text != latest:
                v = (versions[-1]["v"] + 1) if versions else 1
                versions.append({"v": v, "ts": _now(), "text": text})
            project["description"] = text
        if root is not None:
            project["root"] = root.strip()
        if tests is not None:
            project["tests"] = _validate_tests(tests)
        save()
        return project


def delete_project(pid: str) -> None:
    with LOCK:
        load()
        project = _org["projects"].get(pid)
        if not project:
            raise OrgError(f"no such project: {pid}")
        # Check if any seat in this project is occupied
        for seat in _org["seats"].values():
            if seat["agent"] is not None:
                desk = _org["desks"].get(seat["desk"])
                if desk and desk["project"] == pid:
                    raise OrgError("project has occupied seats")
        # Delete desks, seats, tasks in this project
        desk_ids = [d["id"] for d in _org["desks"].values() if d["project"] == pid]
        for did in desk_ids:
            seat_ids = [s["id"] for s in _org["seats"].values() if s["desk"] == did]
            for sid in seat_ids:
                del _org["seats"][sid]
            del _org["desks"][did]
        task_ids = [t["id"] for t in _org["tasks"].values() if t["project"] == pid]
        for tid in task_ids:
            del _org["tasks"][tid]
        del _org["projects"][pid]
        save()


def set_description(project_id: str, text: str) -> dict[str, Any]:
    """Append a new spec version if text differs from latest. Returns project."""
    text = _validate_description(text)
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        spec = _project_spec(project)
        versions = spec["versions"]
        latest = versions[-1]["text"] if versions else project.get("description", "")
        if text == latest:
            project["description"] = latest
            save()
            return project
        v = (versions[-1]["v"] + 1) if versions else 1
        versions.append({"v": v, "ts": _now(), "text": text})
        project["description"] = text
        save()
        return project


def spec_diff(project_id: str, since_v: int) -> str:
    """Unified diff from version since_v to latest. Empty string if no change."""
    import difflib

    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        spec = _project_spec(project)
        versions = spec["versions"]
        old_text = ""
        new_text = project.get("description", "")
        for ver in versions:
            if ver["v"] == since_v:
                old_text = ver["text"]
            if ver["v"] == versions[-1]["v"]:
                new_text = ver["text"]
        if not versions:
            return ""
        old_lines = old_text.splitlines(keepends=True)
        new_lines = new_text.splitlines(keepends=True)
        diff = difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"description v{since_v}",
            tofile=f"description v{versions[-1]['v']}",
        )
        return "".join(diff)


def _validate_check(
    check: dict[str, str] | None, default_name: str
) -> dict[str, str] | None:
    if check is None:
        return None
    if not isinstance(check, dict):
        raise OrgError("check must be {name, command} or None")
    name = _validate_name(check.get("name", default_name), 80)
    cmd = str(check.get("command", "")).strip()
    if not cmd or len(cmd) > 500:
        raise OrgError("check command must be 1..500 characters")
    return {"name": name, "command": cmd}


def add_requirement(
    project_id: str,
    text: str,
    source: str = "",
    check: dict[str, str] | None = None,
) -> dict[str, Any]:
    text = text.strip()
    if not text or len(text) > 2000:
        raise OrgError("requirement text must be 1..2000 characters")
    source = source.strip()
    if len(source) > 2000:
        raise OrgError("requirement source must be at most 2000 characters")
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        reqs = _project_requirements(project)
        rid = _next_req_id(project)
        spec = _project_spec(project)
        since_v = spec["versions"][-1]["v"] if spec["versions"] else 0
        req = {
            "id": rid,
            "text": text,
            "source": source,
            "since_v": since_v,
            "state": "active",
            "check": _validate_check(check, f"check-{rid}"),
        }
        reqs[rid] = req
        save()
        return req


def update_requirement(
    project_id: str,
    rid: str,
    *,
    text: str | None = None,
    source: str | None = None,
    check: dict[str, str] | None | object = ...,
) -> dict[str, Any]:
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        reqs = _project_requirements(project)
        req = reqs.get(rid)
        if not req:
            raise OrgError(f"no such requirement: {rid}")
        if text is not None:
            text = text.strip()
            if not text or len(text) > 2000:
                raise OrgError("requirement text must be 1..2000 characters")
            req["text"] = text
        if source is not None:
            source = source.strip()
            if len(source) > 2000:
                raise OrgError("requirement source must be at most 2000 characters")
            req["source"] = source
        if check is not ...:
            req["check"] = _validate_check(check, f"check-{rid}")
        save()
        return req


def retire_requirement(project_id: str, rid: str) -> dict[str, Any]:
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        reqs = _project_requirements(project)
        req = reqs.get(rid)
        if not req:
            raise OrgError(f"no such requirement: {rid}")
        req["state"] = "retired"
        save()
        return req


def ask(project_id: str, agent_id: str, text: str) -> dict[str, Any]:
    text = text.strip()
    if not text or len(text) > 4000:
        raise OrgError("question text must be 1..4000 characters")
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        if agent_id not in _org["agents"]:
            raise OrgError(f"no such agent: {agent_id}")
        seq = int(_org.get("_q_seq", 0)) + 1
        _org["_q_seq"] = seq
        q = {
            "id": f"q-{seq}",
            "project": project_id,
            "by": agent_id,
            "text": text,
            "ts": _now(),
            "answer": None,
            "answered": None,
        }
        _org.setdefault("questions", []).append(q)
        save()
        return q


def answer(project_id: str, qid: str, text: str) -> dict[str, Any]:
    text = text.strip()
    if not text or len(text) > 4000:
        raise OrgError("answer text must be 1..4000 characters")
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        q = None
        for item in _org.get("questions", []):
            if item["id"] == qid and item["project"] == project_id:
                q = item
                break
        if not q:
            raise OrgError(f"no such question: {qid}")
        q["answer"] = text
        q["answered"] = _now()
        # append clarification as a new spec version so description stays the single source
        base = project.get("description", "")
        n = q["id"].split("-")[-1]
        clarification = f"Clarification (Q{n}): {text}"
        new_text = (
            (base.rstrip() + "\n\n" + clarification).strip()
            if base.strip()
            else clarification
        )
        # inline version append (we already hold lock/load state)
        spec = _project_spec(project)
        versions = spec["versions"]
        latest = versions[-1]["text"] if versions else project.get("description", "")
        if new_text != latest:
            v = (versions[-1]["v"] + 1) if versions else 1
            versions.append({"v": v, "ts": _now(), "text": new_text})
        project["description"] = new_text
        save()
        return q


def _apply_goals_template(project_id: str) -> None:
    """Create premade roles/desks for the goals workflow. Caller holds LOCK and has loaded."""
    defs = [
        (
            "planner",
            "Planner",
            "Turns the project description into numbered requirements and tasks. "
            "Edits no code; owns the spec-to-work translation.",
            ("read", "assign"),
        ),
        (
            "check_writer",
            "Check writer",
            "Writes one check per requirement (a test, or Bend laws for Bend projects). "
            "Works from the description only so checks are independent of the code.",
            ("read", "write", "run"),
        ),
        (
            "builder",
            "Builder",
            "Implements accepted tasks to satisfy requirements and their checks.",
            ("read", "write", "run", "web"),
        ),
        (
            "guard",
            "Guard",
            "Reviews finished work against the spec: no active requirement check may regress, "
            "and every deletion belongs to a retired requirement or is replaced. "
            "Reports findings; does not edit code.",
            ("read", "run"),
        ),
    ]
    role_ids: dict[str, str] = {}
    for special, name, desc, perms in defs:
        rid = _new_id("r")
        role_ids[special] = rid
        _org["roles"][rid] = {
            "id": rid,
            "name": name,
            "description": desc,
            "permissions": tuple(perms),
            "special": special,
        }
    spec_desk = {"id": _new_id("d"), "project": project_id, "name": "Spec"}
    build_desk = {"id": _new_id("d"), "project": project_id, "name": "Build"}
    _org["desks"][spec_desk["id"]] = spec_desk
    _org["desks"][build_desk["id"]] = build_desk
    # Spec desk: planner + check writer (see the spec, cannot talk to builders)
    for special in ("planner", "check_writer"):
        sid = _new_id("s")
        _org["seats"][sid] = {
            "id": sid,
            "desk": spec_desk["id"],
            "role": role_ids[special],
            "agent": None,
        }
    # Build desk: builder + guard (guard sees code/results, can message builder; cannot message check writer)
    for special in ("builder", "guard"):
        sid = _new_id("s")
        _org["seats"][sid] = {
            "id": sid,
            "desk": build_desk["id"],
            "role": role_ids[special],
            "agent": None,
        }


# --- Desks ---


def create_desk(project_id: str, name: str) -> dict[str, Any]:
    name = _validate_name(name)
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        did = _new_id("d")
        desk = {"id": did, "name": name, "project": project_id}
        _org["desks"][did] = desk
        save()
        return desk


def rename_desk(desk_id: str, name: str) -> dict[str, Any]:
    name = _validate_name(name)
    with LOCK:
        load()
        desk = _org["desks"].get(desk_id)
        if not desk:
            raise OrgError(f"no such desk: {desk_id}")
        desk["name"] = name
        save()
        return desk


def delete_desk(desk_id: str) -> None:
    with LOCK:
        load()
        desk = _org["desks"].get(desk_id)
        if not desk:
            raise OrgError(f"no such desk: {desk_id}")
        # Check if any seat is occupied
        for seat in _org["seats"].values():
            if seat["desk"] == desk_id and seat["agent"] is not None:
                raise OrgError("desk has occupied seats")
        # Delete seats
        seat_ids = [s["id"] for s in _org["seats"].values() if s["desk"] == desk_id]
        for sid in seat_ids:
            del _org["seats"][sid]
        del _org["desks"][desk_id]
        save()


# --- Seats ---


def create_seat(desk_id: str, role_id: str) -> dict[str, Any]:
    with LOCK:
        load()
        desk = _org["desks"].get(desk_id)
        if not desk:
            raise OrgError(f"no such desk: {desk_id}")
        role = _org["roles"].get(role_id)
        if not role:
            raise OrgError(f"no such role: {role_id}")
        sid = _new_id("s")
        seat = {"id": sid, "desk": desk_id, "role": role_id, "agent": None}
        _org["seats"][sid] = seat
        save()
        return seat


def delete_seat(seat_id: str) -> None:
    with LOCK:
        load()
        seat = _org["seats"].get(seat_id)
        if not seat:
            raise OrgError(f"no such seat: {seat_id}")
        if seat["agent"] is not None:
            raise OrgError("seat is occupied")
        del _org["seats"][seat_id]
        save()


# --- Agents ---


def add_agent(
    agent_id: str,
    roles: tuple[str, ...] | list[str] = (),
    parent: str | None = None,
    keep_memory: bool = False,
) -> dict[str, Any]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if agent:
            return agent
        # Validate roles exist
        for rid in roles:
            if rid not in _org["roles"]:
                raise OrgError(f"no such role: {rid}")
        if parent and parent not in _org["agents"]:
            raise OrgError(f"no such parent agent: {parent}")
        agent = {
            "id": agent_id,
            "roles": list(roles),
            "seat": None,
            "stint": 0,
            "keep_memory": keep_memory,
            "parent": parent,
            "read_upto": 0,
        }
        _org["agents"][agent_id] = agent
        save()
        return agent


def remove_agent(agent_id: str) -> None:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            return
        # Stand up first, releasing accepted tasks
        if agent["seat"]:
            stand(agent_id)
        del _org["agents"][agent_id]
        save()


def set_keep_memory(agent_id: str, keep: bool) -> dict[str, Any]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        agent["keep_memory"] = bool(keep)
        save()
        return agent


def grant_role(agent_id: str, role_id: str) -> dict[str, Any]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        if role_id not in _org["roles"]:
            raise OrgError(f"no such role: {role_id}")
        if role_id not in agent["roles"]:
            agent["roles"].append(role_id)
        # If seated in a seat of this role, stand up
        if agent["seat"]:
            seat = _org["seats"].get(agent["seat"])
            if seat and seat["role"] == role_id:
                stand(agent_id)
        save()
        return agent


def revoke_role(agent_id: str, role_id: str) -> dict[str, Any]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        if role_id in agent["roles"]:
            agent["roles"].remove(role_id)
        # If seated in a seat of this role, stand up
        if agent["seat"]:
            seat = _org["seats"].get(agent["seat"])
            if seat and seat["role"] == role_id:
                stand(agent_id)
        save()
        return agent


# --- Sitting / Standing ---


def _release_accepted_tasks(agent_id: str) -> None:
    """Release all tasks accepted by this agent back to open."""
    for task in _org["tasks"].values():
        if task["agent"] == agent_id and task["state"] == "accepted":
            task["state"] = "open"
            task["agent"] = None
            task["accepted"] = None


def sit(agent_id: str, seat_id: str) -> dict[str, Any]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        seat = _org["seats"].get(seat_id)
        if not seat:
            raise OrgError(f"no such seat: {seat_id}")
        if seat["role"] not in agent["roles"]:
            raise OrgError("agent does not hold the seat's role")
        if seat["agent"] is not None:
            if seat["agent"] == agent_id:
                return {"seat": seat_id, "moved": False, "memory_cleared": False}
            raise OrgError("seat is occupied")
        # Leave previous seat if any
        moved = False
        memory_cleared = False
        if agent["seat"] and agent["seat"] != seat_id:
            _release_accepted_tasks(agent_id)
            old_seat = _org["seats"][agent["seat"]]
            old_seat["agent"] = None
            moved = True
            if not agent["keep_memory"]:
                agent["stint"] += 1
                memory_cleared = True
        seat["agent"] = agent_id
        agent["seat"] = seat_id
        save()
        return {"seat": seat_id, "moved": moved, "memory_cleared": memory_cleared}


def stand(agent_id: str) -> None:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        if not agent["seat"]:
            return
        seat = _org["seats"].get(agent["seat"])
        if seat:
            seat["agent"] = None
        _release_accepted_tasks(agent_id)
        agent["seat"] = None
        save()


def seat_of(agent_id: str) -> dict[str, Any] | None:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent or not agent["seat"]:
            return None
        return _org["seats"].get(agent["seat"])


def role_of(agent_id: str) -> dict[str, Any] | None:
    seat = seat_of(agent_id)
    if not seat:
        return None
    with LOCK:
        load()
        return _org["roles"].get(seat["role"])


def project_of(agent_id: str) -> dict[str, Any] | None:
    seat = seat_of(agent_id)
    if not seat:
        return None
    with LOCK:
        load()
        desk = _org["desks"].get(seat["desk"])
        if not desk:
            return None
        return _org["projects"].get(desk["project"])


def permissions_of(agent_id: str) -> set[str]:
    role = role_of(agent_id)
    if not role:
        return set()
    return set(role.get("permissions", []))


# --- Tasks ---


def create_task(
    project_id: str,
    role_id: str,
    title: str,
    text: str = "",
    by: str | None = None,
    *,
    depends: list[str] | tuple[str, ...] = (),
    requirement: str | None = None,
    kind: str = "other",
    reviews: str | None = None,
) -> dict[str, Any]:
    title = title.strip()
    if not title or len(title) > 200:
        raise OrgError("title must be 1..200 characters")
    if len(text) > 8000:
        raise OrgError("text must be at most 8000 characters")
    kind = _validate_kind(kind)
    deps = list(depends)
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        role = _org["roles"].get(role_id)
        if not role:
            raise OrgError(f"no such role: {role_id}")
        if by is not None:
            agent = _org["agents"].get(by)
            if not agent:
                raise OrgError(f"no such agent: {by}")
            seat = _org["seats"].get(agent.get("seat", ""))
            if not seat:
                raise OrgError("assigning agent is not seated")
            desk = _org["desks"].get(seat["desk"])
            if not desk or desk["project"] != project_id:
                raise OrgError("assigning agent is not in this project")
            seat_role = _org["roles"].get(seat["role"])
            if not seat_role or "assign" not in seat_role.get("permissions", []):
                raise OrgError("agent's seat role lacks assign permission")
        if requirement is not None:
            if requirement not in _project_requirements(project):
                raise OrgError(f"no such requirement: {requirement}")
        seen_deps: list[str] = []
        for dep in deps:
            if dep not in _org["tasks"]:
                raise OrgError(f"no such task dependency: {dep}")
            dep_task = _org["tasks"][dep]
            if dep_task["project"] != project_id:
                raise OrgError("task dependency must be in the same project")
            if dep not in seen_deps:
                seen_deps.append(dep)
        if reviews is not None and reviews not in _org["tasks"]:
            raise OrgError(f"no such reviewed task: {reviews}")
        tid = _new_id("t")
        if _has_dep_cycle(_org["tasks"], tid, seen_deps):
            raise OrgError("task dependencies would create a cycle")
        task = {
            "id": tid,
            "project": project_id,
            "role": role_id,
            "title": title,
            "text": text,
            "state": "open",
            "agent": None,
            "by": by,
            "created": _now(),
            "accepted": None,
            "done": None,
            "result": "",
            "tests": None,
            "depends": seen_deps,
            "requirement": requirement,
            "kind": kind,
            "reviews": reviews,
            "reviewed_by": None,
            "findings": "",
        }
        _org["tasks"][tid] = task
        save()
        return task


def update_task(
    task_id: str,
    title: str | None = None,
    text: str | None = None,
    *,
    depends: list[str] | tuple[str, ...] | None = None,
    requirement: str | None = ...,
    kind: str | None = None,
) -> dict[str, Any]:
    with LOCK:
        load()
        task = _org["tasks"].get(task_id)
        if not task:
            raise OrgError(f"no such task: {task_id}")
        if title is not None:
            title = title.strip()
            if not title or len(title) > 200:
                raise OrgError("title must be 1..200 characters")
            task["title"] = title
        if text is not None:
            if len(text) > 8000:
                raise OrgError("text must be at most 8000 characters")
            task["text"] = text
        if depends is not None:
            seen_deps: list[str] = []
            for dep in depends:
                if dep not in _org["tasks"]:
                    raise OrgError(f"no such task dependency: {dep}")
                if _org["tasks"][dep]["project"] != task["project"]:
                    raise OrgError("task dependency must be in the same project")
                if dep not in seen_deps:
                    seen_deps.append(dep)
            if _has_dep_cycle(_org["tasks"], task_id, seen_deps):
                raise OrgError("task dependencies would create a cycle")
            task["depends"] = seen_deps
        if requirement is not ...:
            if requirement is not None:
                project = _org["projects"].get(task["project"])
                if not project or requirement not in _project_requirements(project):
                    raise OrgError(f"no such requirement: {requirement}")
            task["requirement"] = requirement
        if kind is not None:
            task["kind"] = _validate_kind(kind)
        save()
        return task


def delete_task(task_id: str) -> None:
    with LOCK:
        load()
        task = _org["tasks"].get(task_id)
        if not task:
            raise OrgError(f"no such task: {task_id}")
        if task["state"] == "accepted":
            raise OrgError("cannot delete an accepted task")
        del _org["tasks"][task_id]
        save()


def open_tasks(role_id: str, project_id: str | None = None) -> list[dict[str, Any]]:
    with LOCK:
        load()
        out = []
        for task in _org["tasks"].values():
            if task["role"] == role_id and task["state"] == "open":
                if project_id is None or task["project"] == project_id:
                    out.append(task)
        out.sort(key=lambda t: t["created"])
        return out


def tasks_of(agent_id: str) -> list[dict[str, Any]]:
    with LOCK:
        load()
        return [
            t
            for t in _org["tasks"].values()
            if t["agent"] == agent_id and t["state"] == "accepted"
        ]


def accept_task(agent_id: str, task_id: str) -> dict[str, Any]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        task = _org["tasks"].get(task_id)
        if not task:
            raise OrgError(f"no such task: {task_id}")
        if task["state"] != "open":
            if task["state"] == "accepted":
                raise OrgError(f"task already accepted by {task['agent']}")
            raise OrgError("task is not open")
        seat = _org["seats"].get(agent.get("seat", ""))
        if not seat:
            raise OrgError("agent is not seated")
        if seat["role"] != task["role"]:
            raise OrgError("seat role does not match task role")
        desk = _org["desks"].get(seat["desk"])
        if not desk or desk["project"] != task["project"]:
            raise OrgError("seat project does not match task project")
        # Dependencies must all be done before the task can be accepted
        deps = task.get("depends", []) or []
        project_tasks = [
            t for t in _org["tasks"].values() if t["project"] == task["project"]
        ]
        if not _deps_done(project_tasks, deps):
            raise OrgError("task dependencies are not all done")
        # Check agent has no other accepted task
        for t in _org["tasks"].values():
            if t["agent"] == agent_id and t["state"] == "accepted":
                raise OrgError("agent already has an accepted task")
        task["state"] = "accepted"
        task["agent"] = agent_id
        task["accepted"] = _now()
        save()
        return task


def release_task(agent_id: str, task_id: str) -> dict[str, Any]:
    with LOCK:
        load()
        task = _org["tasks"].get(task_id)
        if not task:
            raise OrgError(f"no such task: {task_id}")
        if task["state"] != "accepted" or task["agent"] != agent_id:
            raise OrgError("task not accepted by this agent")
        task["state"] = "open"
        task["agent"] = None
        task["accepted"] = None
        save()
        return task


def run_tests(project: dict[str, Any]) -> list[dict[str, Any]]:
    results = []
    root = project.get("root") or None
    for test in project.get("tests", []):
        cmd = test["command"]
        try:
            proc = subprocess.run(
                ["bash", "-lc", cmd],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=600,
            )
            output = (proc.stdout + proc.stderr)[-4000:]
            ok = proc.returncode == 0
        except subprocess.TimeoutExpired:
            output = "timed out after 600 s"
            ok = False
        results.append({"name": test["name"], "ok": ok, "output": output})
    return results


def run_project_tests(project_id: str) -> list[dict[str, Any]]:
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
    results = run_tests(project)
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if project:
            project["last_test"] = {
                "ts": _now(),
                "ok": all(r["ok"] for r in results),
                "results": results,
            }
            save()
    return results


def finish_task(
    agent_id: str,
    task_id: str,
    result: str = "",
    run: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    # First, get the project and task under lock
    with LOCK:
        load()
        task = _org["tasks"].get(task_id)
        if not task:
            raise OrgError(f"no such task: {task_id}")
        if task["state"] != "accepted" or task["agent"] != agent_id:
            raise OrgError("task not accepted by this agent")
        project = _org["projects"].get(task["project"])
        if not project:
            raise OrgError(f"no such project: {task['project']}")
        project_copy = deepcopy(project)
        task_copy = deepcopy(task)
        # Every active requirement's check runs alongside the project's own tests
        project_copy["tests"] = list(
            project_copy.get("tests", [])
        ) + _active_requirement_checks(project)

    # Run tests outside the lock
    if run is None:
        run = run_tests
    results = run(project_copy)

    # Re-acquire lock and re-check
    with LOCK:
        load()
        task = _org["tasks"].get(task_id)
        if not task or task["state"] != "accepted" or task["agent"] != agent_id:
            raise OrgError("task no longer accepted by this agent")
        project = _org["projects"].get(task["project"])
        all_ok = all(r["ok"] for r in results) if results else True
        review_task = None
        if all_ok:
            guard = (
                None
                if task.get("kind") == "review"
                else _guard_role_for_project(task["project"])
            )
            if guard:
                # Guard review step: the builder's task waits in "review"
                task["state"] = "review"
                task["builder"] = agent_id
                task["result"] = result
                task["tests"] = results
                review_task = create_task(
                    task["project"],
                    guard["id"],
                    f"Review {task['title']}",
                    f"Review finished task {task_id} against the description. "
                    f"All checks passed; check for regressions and unjustified deletions.",
                    kind="review",
                    reviews=task_id,
                )
                done = False
            else:
                task["state"] = "done"
                task["done"] = _now()
                task["result"] = result
                task["tests"] = results
                done = True
        else:
            task["tests"] = results
            done = False
        if project:
            project["last_test"] = {"ts": _now(), "ok": all_ok, "results": results}
        save()
        out = {"done": done, "tests": results, "state": task["state"]}
        if review_task:
            out["review"] = review_task
        return out


def review_verdict(
    agent_id: str, review_task_id: str, ok: bool, findings: str = ""
) -> dict[str, Any]:
    """Guard accepts or rejects a reviewed task.

    ok -> reviewed task becomes done; not ok -> it goes back to its builder
    in the accepted state with the guard's findings.
    """
    findings = findings.strip()
    if len(findings) > 8000:
        raise OrgError("findings must be at most 8000 characters")
    with LOCK:
        load()
        review = _org["tasks"].get(review_task_id)
        if not review:
            raise OrgError(f"no such task: {review_task_id}")
        if review.get("kind") != "review":
            raise OrgError("task is not a review task")
        if review["state"] != "accepted" or review["agent"] != agent_id:
            raise OrgError("review task not accepted by this agent")
        target_id = review.get("reviews")
        target = _org["tasks"].get(target_id) if target_id else None
        if not target or target["state"] != "review":
            raise OrgError("reviewed task is not in review state")
        review["state"] = "done"
        review["done"] = _now()
        review["result"] = findings
        target["reviewed_by"] = review_task_id
        target["findings"] = findings
        builder = target.get("builder") or target.get("agent")
        if ok:
            target["state"] = "done"
            target["done"] = _now()
            target["agent"] = builder
        else:
            target["state"] = "accepted"
            target["agent"] = builder
            target["accepted"] = _now()
            target["done"] = None
        save()
        return target


# --- Messaging ---


def desk_mates(agent_id: str) -> list[str]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent or not agent["seat"]:
            return []
        seat = _org["seats"].get(agent["seat"])
        if not seat:
            return []
        desk_id = seat["desk"]
        return [
            s["agent"]
            for s in _org["seats"].values()
            if s["desk"] == desk_id
            and s["agent"] is not None
            and s["agent"] != agent_id
        ]


def can_talk(a: str, b: str) -> bool:
    if a == b:
        return False
    with LOCK:
        load()
        agent_a = _org["agents"].get(a)
        agent_b = _org["agents"].get(b)
        if not agent_a or not agent_b:
            return False
        seat_a = _org["seats"].get(agent_a.get("seat", ""))
        seat_b = _org["seats"].get(agent_b.get("seat", ""))
        if not seat_a or not seat_b:
            return False
        return seat_a["desk"] == seat_b["desk"]


def send_message(from_id: str, text: str, to: str | None = None) -> dict[str, Any]:
    text = text.strip()
    if not text or len(text) > 4000:
        raise OrgError("message text must be 1..4000 characters")
    with LOCK:
        load()
        agent = _org["agents"].get(from_id)
        if not agent:
            raise OrgError(f"no such agent: {from_id}")
        seat = _org["seats"].get(agent.get("seat", ""))
        if not seat:
            raise OrgError("sender is not seated")
        desk_id = seat["desk"]
        if to is not None:
            to_agent = _org["agents"].get(to)
            if not to_agent:
                raise OrgError(f"no such agent: {to}")
            to_seat = _org["seats"].get(to_agent.get("seat", ""))
            if not to_seat or to_seat["desk"] != desk_id:
                raise OrgError("recipient is not at the same desk")
        _org["_msg_seq"] += 1
        msg = {
            "id": _org["_msg_seq"],
            "ts": _now(),
            "desk": desk_id,
            "from": from_id,
            "to": to,
            "text": text,
        }
        _org["messages"].append(msg)
        # Keep newest 500
        if len(_org["messages"]) > 500:
            _org["messages"] = _org["messages"][-500:]
        save()
        return msg


def inbox(agent_id: str, mark_read: bool = True) -> list[dict[str, Any]]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        seat = _org["seats"].get(agent.get("seat", ""))
        if not seat:
            return []
        desk_id = seat["desk"]
        read_upto = agent.get("read_upto", 0)
        unread = []
        for msg in _org["messages"]:
            if msg["id"] <= read_upto:
                continue
            if msg["from"] == agent_id:
                continue
            if msg["to"] is None:
                if msg["desk"] == desk_id:
                    unread.append(msg)
            elif msg["to"] == agent_id:
                unread.append(msg)
        if mark_read and unread:
            agent["read_upto"] = max(msg["id"] for msg in unread)
            save()
        return unread


# --- Auto-switch ---


def next_seat(agent_id: str) -> str | None:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        # If agent has an accepted task, no switch
        for task in _org["tasks"].values():
            if task["agent"] == agent_id and task["state"] == "accepted":
                return None
        # If seated and current seat's role has open tasks in the project, no switch
        if agent["seat"]:
            seat = _org["seats"].get(agent["seat"])
            if seat:
                role_id = seat["role"]
                desk = _org["desks"].get(seat["desk"])
                if desk:
                    project_id = desk["project"]
                    open_count = sum(
                        1
                        for t in _org["tasks"].values()
                        if t["role"] == role_id
                        and t["project"] == project_id
                        and t["state"] == "open"
                    )
                    if open_count > 0:
                        return None
        # Find candidate seats
        candidates = []
        current_seat_id = agent["seat"]
        current_project_id = None
        if current_seat_id:
            current_seat = _org["seats"].get(current_seat_id)
            if current_seat:
                current_desk = _org["desks"].get(current_seat["desk"])
                if current_desk:
                    current_project_id = current_desk["project"]
        for seat in _org["seats"].values():
            if seat["agent"] is not None:
                continue
            if seat["id"] == current_seat_id:
                continue
            role_id = seat["role"]
            if role_id not in agent["roles"]:
                continue
            desk = _org["desks"].get(seat["desk"])
            if not desk:
                continue
            project_id = desk["project"]
            open_count = sum(
                1
                for t in _org["tasks"].values()
                if t["role"] == role_id
                and t["project"] == project_id
                and t["state"] == "open"
            )
            if open_count == 0:
                continue
            same_project = project_id == current_project_id
            candidates.append((not same_project, -open_count, seat["id"], seat["id"]))
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][3]


def auto_switch(agent_id: str) -> dict[str, Any] | None:
    seat_id = next_seat(agent_id)
    if seat_id is None:
        return None
    return sit(agent_id, seat_id)
