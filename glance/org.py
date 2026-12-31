"""Organisation model for agents: roles, seats, desks, projects, tasks, and messaging.

State is stored as a single JSON file at state_dir()/org.json.
All mutating functions are guarded by a module-level RLock.
"""

from __future__ import annotations

import fnmatch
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

GROUPS = ("planning", "alignment", "spec", "code", "docs")
TASK_KINDS = ("law", "test", "build", "docs", "remove", "request", "approve", "other")
TASK_STATES = ("proposed", "open", "accepted", "review", "done", "rejected", "blocked")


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
    # keep legacy kinds accepted for existing state; spec kinds are primary
    allowed = set(TASK_KINDS) | {"check", "review", "plan"}
    if kind not in allowed:
        raise OrgError(f"unknown task kind: {kind}")
    return kind


def _validate_group(group: str, *, what: str = "group") -> str:
    group = (group or "").strip()
    if group not in GROUPS:
        raise OrgError(f"{what} must be one of: {', '.join(GROUPS)}")
    return group


def _default_layers() -> dict[str, list[str]]:
    return {
        "laws": ["laws/", "LAWS.bend"],
        "tests": ["tests/", "check"],
        "docs": ["docs/", "*.md", "*.markdown"],
    }


def _normalize_project(project: dict[str, Any]) -> dict[str, Any]:
    # migration: tests -> check (spec section 4)
    if "check" not in project:
        tests = project.get("tests") or []
        if tests:
            cmds = [str(t.get("command", "")).strip() for t in tests if str(t.get("command", "")).strip()]
            project["check"] = " && ".join(cmds) if cmds else "./check"
        else:
            project["check"] = "./check"
    project.setdefault("check", "./check")
    # keep tests field for backward compat but it's no longer primary; normalize
    project.setdefault("tests", [])
    project.setdefault("layers", _default_layers())
    layers = project.get("layers")
    if not isinstance(layers, dict):
        project["layers"] = _default_layers()
        layers = project["layers"]
    for k, v in _default_layers().items():
        layers.setdefault(k, list(v))
    project.setdefault("paths", [])
    project.setdefault("drafts", {})
    project.setdefault("new_checks", [])
    project.setdefault("builders", [])
    project.setdefault("dead_code_gate", True)
    mfl = project.get("max_function_lines", 40)
    if not isinstance(mfl, int) or isinstance(mfl, bool) or mfl < 5 or mfl > 500:
        mfl = 40
    project["max_function_lines"] = mfl
    # ensure spec/requirements fields exist
    _project_spec(project)
    _project_requirements(project)
    return project


def _normalize_state(data: dict[str, Any]) -> None:
    for project in data.get("projects", {}).values():
        _normalize_project(project)
    # agents: ensure group field exists (None means not set yet)
    for agent in data.get("agents", {}).values():
        agent.setdefault("group", None)
    # roles/desks: group may be missing (legacy) - leave as None; sit/create_seat will refuse
    for role in data.get("roles", {}).values():
        role.setdefault("group", None)
    for desk in data.get("desks", {}).values():
        desk.setdefault("group", None)
    # tasks: ensure state/kind defaults
    for task in data.get("tasks", {}).values():
        task.setdefault("kind", "other")
        task.setdefault("state", "open")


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
    # alignment group replaces the old guard special role
    return _role_for_group_in_project(project_id, "alignment")


def _active_requirement_checks(
    project: dict[str, Any], exclude_rid: str | None = None
) -> list[dict[str, str]]:
    checks = []
    for rid, req in sorted(_project_requirements(project).items()):
        if rid == exclude_rid:
            # a check task is never blocked by the check it is authoring/rewriting
            continue
        if req.get("state") != "active":
            continue
        # test-first: a requirement's check joins the regression suite only after
        # its build task is done (check_active flips on at build completion)
        if not req.get("check_active"):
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


def _activate_requirement_check(project: dict[str, Any], task: dict[str, Any]) -> None:
    """The build task for Rk being done activates Rk's check as a regression gate."""
    if task.get("kind") != "build":
        return
    rid = task.get("requirement")
    if not rid:
        return
    req = _project_requirements(project).get(rid)
    if req is not None and req.get("state") == "active":
        req["check_active"] = True


def _record_check_writer(project: dict[str, Any], task: dict[str, Any], agent_id: str) -> None:
    """Remember every agent that accepted a check/law/test task for a requirement (rule 6d)."""
    if task.get("kind") not in ("check", "law", "test") or not task.get("requirement"):
        return
    req = _project_requirements(project).get(task["requirement"])
    if req is None:
        return
    writers = req.setdefault("check_writers", [])
    if agent_id not in writers:
        writers.append(agent_id)


def _previous_check_writers(project: dict[str, Any], rid: str) -> list[str]:
    writers: list[str] = []
    req = _project_requirements(project).get(rid)
    if req:
        for agent_id in req.get("check_writers", []) or []:
            if agent_id not in writers:
                writers.append(agent_id)
    # derive from task history too, so older records still count
    for task in _org["tasks"].values():
        if (
            task.get("project") == project["id"]
            and task.get("kind") == "check"
            and task.get("requirement") == rid
        ):
            agent_id = task.get("agent")
            if agent_id and agent_id not in writers:
                writers.append(agent_id)
    return writers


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
        "_sug_seq": 0,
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
        _normalize_state(_org)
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
            # questions are stored globally; expose this project's list on the project too
            project["questions"] = [
                q for q in state.get("questions", []) if q.get("project") == project["id"]
            ]
        return state


# --- Roles ---


def create_role(
    name: str, description: str = "", permissions: tuple[str, ...] | list[str] = (), *, group: str | None = None
) -> dict[str, Any]:
    name = _validate_name(name)
    description = _validate_description(description)
    perms = _validate_permissions(permissions)
    if group is None:
        raise OrgError("role group is required")
    group = _validate_group(group, what="role group")
    with LOCK:
        load()
        rid = _new_id("r")
        role = {
            "id": rid,
            "name": name,
            "description": description,
            "permissions": list(perms),
            "group": group,
        }
        _org["roles"][rid] = role
        save()
        return role


def update_role(
    role_id: str,
    name: str | None = None,
    description: str | None = None,
    permissions: tuple[str, ...] | list[str] | None = None,
    *,
    group: str | None = None,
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
        for agent in _org["agents"].values():
            if role_id in agent.get("roles", []):
                raise OrgError("role is held by an agent")
        for task in _org["tasks"].values():
            if task["role"] == role_id and task["state"] != "done":
                raise OrgError("role has unfinished tasks")
        if name is not None:
            role["name"] = _validate_name(name)
        if description is not None:
            role["description"] = _validate_description(description)
        if permissions is not None:
            role["permissions"] = list(_validate_permissions(permissions))
        if group is not None:
            role["group"] = _validate_group(group, what="role group")
        # Remove from agents (legacy behavior) - but we now block when held; keep safe no-op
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


def _validate_max_function_lines(n):
    if n is None:
        return 40
    if not isinstance(n, int) or isinstance(n, bool) or n < 5 or n > 500:
        raise OrgError("max_function_lines must be an integer between 5 and 500")
    return n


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
    *,
    check: str = "./check",
    paths: list[str] | tuple[str, ...] = (),
    layers: dict[str, list[str]] | None = None,
    dead_code_gate: bool = True,
    max_function_lines: int = 40,
) -> dict[str, Any]:
    name = _validate_name(name)
    description = _validate_description(description)
    root = root.strip() or "/tmp/proj"
    validated_tests = _validate_tests(list(tests))
    max_function_lines = _validate_max_function_lines(max_function_lines)
    check = (check or "./check").strip() or "./check"
    if len(check) > 500:
        raise OrgError("check command must be at most 500 characters")
    # migration semantics: if tests given and check left default, join tests
    if validated_tests and check == "./check":
        cmds = [t["command"] for t in validated_tests if t.get("command")]
        if cmds:
            check = " && ".join(cmds)
    with LOCK:
        load()
        pid = _new_id("p")
        project = {
            "id": pid,
            "name": name,
            "description": description,
            "root": root,
            "check": check,
            "tests": validated_tests,  # legacy/mirror
            "last_test": None,
            "dead_code_gate": bool(dead_code_gate),
            "max_function_lines": max_function_lines,
            "spec": _new_spec(description),
            "requirements": {},
            "req_seq": 0,
            "suggestions": [],
            "builders": [],
            "new_checks": [],
            "layers": layers if layers is not None else _default_layers(),
            "paths": list(paths),
            "drafts": {},
        }
        _normalize_project(project)
        _org["projects"][pid] = project
        if template == "pipeline":
            _apply_pipeline_template(pid)
        elif template == "goals":
            # legacy name removed per spec; keep helpful error
            del _org["projects"][pid]
            raise OrgError("unknown project template: goals (use 'pipeline')")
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
    *,
    check: str | None = None,
    paths: list[str] | tuple[str, ...] | None = None,
    layers: dict[str, list[str]] | None = None,
    dead_code_gate: bool | None = None,
    max_function_lines: int | None = None,
) -> dict[str, Any]:
    with LOCK:
        load()
        project = _org["projects"].get(pid)
        if not project:
            raise OrgError(f"no such project: {pid}")
        _normalize_project(project)
        if name is not None:
            project["name"] = _validate_name(name)
        if description is not None:
            # route through versioning semantics: append version if changed,
            # and reconcile requirements whose source text disappeared
            text = _validate_description(description)
            _apply_description_text(project, text)
        if root is not None:
            project["root"] = root.strip()
        if check is not None:
            check = (check or "").strip()
            if not check or len(check) > 500:
                raise OrgError("check command must be 1..500 characters")
            project["check"] = check
        if tests is not None:
            project["tests"] = _validate_tests(tests)
        if paths is not None:
            project["paths"] = [str(p) for p in paths]
        if layers is not None:
            if not isinstance(layers, dict):
                raise OrgError("layers must be a dict")
            clean: dict[str, list[str]] = {}
            for k in ("laws", "tests", "docs"):
                vals = layers.get(k, _default_layers()[k])
                if not isinstance(vals, list) or not all(isinstance(x, str) and x.strip() for x in vals):
                    raise OrgError(f"layers.{k} must be a list of non-empty strings")
                clean[k] = [x.strip() for x in vals]
            project["layers"] = clean
        if dead_code_gate is not None:
            project["dead_code_gate"] = bool(dead_code_gate)
        if max_function_lines is not None:
            project["max_function_lines"] = _validate_max_function_lines(max_function_lines)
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


def _role_for_group_in_project(project_id: str, group: str) -> dict[str, Any] | None:
    for role in _org["roles"].values():
        if role.get("group") != group:
            continue
        for seat in _org["seats"].values():
            if seat["role"] != role["id"]:
                continue
            desk = _org["desks"].get(seat["desk"])
            if desk and desk["project"] == project_id:
                return role
    return None


def _role_seated_in_project(project_id: str, group: str | None = None) -> str | None:
    role_ids = set()
    for seat in _org["seats"].values():
        desk = _org["desks"].get(seat["desk"])
        if not desk or desk["project"] != project_id:
            continue
        if group is not None:
            role = _org["roles"].get(seat["role"])
            if not role or role.get("group") != group:
                continue
        role_ids.add(seat["role"])
    return min(role_ids) if role_ids else None


def _task_role_for_group(project_id: str, group: str) -> str | None:
    role = _role_for_group_in_project(project_id, group)
    if role:
        return role["id"]
    return _role_seated_in_project(project_id, group)


# backward-compat alias used by old code paths; maps old special names to groups
def _task_role_for_project(project_id: str, special: str) -> str | None:
    mapping = {"builder": "code", "check_writer": "spec", "guard": "alignment", "planner": "planning"}
    group = mapping.get(special)
    if group:
        return _task_role_for_group(project_id, group)
    return _role_seated_in_project(project_id)


def _new_task_record(
    project_id: str,
    role_id: str | None,
    title: str,
    text: str = "",
    *,
    kind: str = "other",
    requirement: str | None = None,
    depends: list[str] | tuple[str, ...] = (),
    reviews: str | None = None,
    not_by: list[str] | tuple[str, ...] = (),
    state: str = "open",
    by: str | None = None,
) -> dict[str, Any]:
    return {
        "id": _new_id("t"),
        "project": project_id,
        "role": role_id,
        "title": title,
        "text": text,
        "state": state,
        "agent": None,
        "by": by,
        "created": _now(),
        "accepted": None,
        "done": None,
        "result": "",
        "tests": None,
        "depends": list(depends),
        "requirement": requirement,
        "kind": kind,
        "reviews": reviews,
        "reviewed_by": None,
        "findings": "",
        "not_by": list(not_by),
        "rejections": 0,
        "reject_reason": "",
        "reasons": [],
    }


def _create_remove_task(project: dict[str, Any], req: dict[str, Any]) -> dict[str, Any]:
    """System-generated 'Remove Rk' task for an auto-retired requirement (proposed)."""
    rid = req["id"]
    title = f"Remove {rid}: {req.get('text', '')}"
    role = _task_role_for_group(project["id"], "code") or _task_role_for_project(project["id"], "builder")
    task = _new_task_record(
        project["id"],
        role,
        title,
        f"The source text of {rid} was removed from the description, so the requirement is retired. "
        f"Remove code that belonged only to it. Removed source: {req.get('source', '')}",
        kind="remove",
        requirement=rid,
        state="proposed",
        by="system",
    )
    _org["tasks"][task["id"]] = task
    _ensure_approval_task(task)
    return task


def _reconcile_removed_sources(project: dict[str, Any], new_text: str) -> list[dict[str, Any]]:
    """Retire active requirements whose source excerpt vanished from the description.

    Each retirement gets a kind="remove" task. Returns the created remove tasks.
    Caller holds LOCK and has loaded state.
    """
    created = []
    reqs = _project_requirements(project)
    for rid in sorted(reqs):
        req = reqs[rid]
        if req.get("state") != "active":
            continue
        source = (req.get("source") or "").strip()
        if not source or source in new_text:
            continue
        req["state"] = "retired"
        created.append(_create_remove_task(project, req))
    return created


def _apply_description_text(project: dict[str, Any], text: str) -> bool:
    """Append a spec version when text changed, mirror description, reconcile.

    Returns True when a new version was appended. Caller holds LOCK and has loaded.
    """
    spec = _project_spec(project)
    versions = spec["versions"]
    latest = versions[-1]["text"] if versions else project.get("description", "")
    changed = text != latest
    if changed:
        v = (versions[-1]["v"] + 1) if versions else 1
        versions.append({"v": v, "ts": _now(), "text": text})
    project["description"] = text
    if changed:
        _reconcile_removed_sources(project, text)
    return changed


def set_description(project_id: str, text: str) -> dict[str, Any]:
    """Append a new spec version if text differs from latest. Returns project.

    Removing a requirement's source text auto-retires it and queues a remove task.
    """
    text = _validate_description(text)
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        _apply_description_text(project, text)
        save()
        return project


def suggest_description(
    project_id: str, agent_id: str, text: str, why: str
) -> dict[str, Any]:
    """An agent suggests (never applies) a description change; the user decides."""
    text = _validate_description(text)
    why = (why or "").strip()
    if not why or len(why) > 4000:
        raise OrgError("why must be 1..4000 characters")
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        if agent_id not in _org["agents"]:
            raise OrgError(f"no such agent: {agent_id}")
        seq = int(_org.get("_sug_seq", 0)) + 1
        _org["_sug_seq"] = seq
        sug = {
            "id": f"sug-{seq}",
            "agent": agent_id,
            "text": text,
            "why": why,
            "ts": _now(),
            "state": "pending",
        }
        project.setdefault("suggestions", []).append(sug)
        save()
        return sug


def decide_suggestion(project_id: str, sid: str, accept: bool) -> dict[str, Any]:
    """The user accepts or rejects a suggestion. Only the user calls this (no agent).

    Accepting applies the suggested text through set_description (a new spec version);
    rejecting only records the decision.
    """
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        sug = None
        for item in project.setdefault("suggestions", []):
            if item["id"] == sid:
                sug = item
                break
        if not sug:
            raise OrgError(f"no such suggestion: {sid}")
        if sug["state"] != "pending":
            raise OrgError(f"suggestion already {sug['state']}")
        if accept:
            sug["state"] = "accepted"
            _apply_description_text(project, sug["text"])
        else:
            sug["state"] = "rejected"
        save()
        return sug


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
            # test-first: the check is not a regression gate until the build is done
            "check_active": False,
            "check_writers": [],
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
            if text != req.get("text"):
                req["text"] = text
                # changed requirement re-enters the test-first round: its old check
                # is no longer an active regression gate until the new build is done
                req["check_active"] = False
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


def ask(
    project_id: str,
    agent_id: str,
    text: str,
    about: str | None = None,
    unblock_task: str | None = None,
) -> dict[str, Any]:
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
        if about is not None and about not in _project_requirements(project):
            raise OrgError(f"no such requirement: {about}")
        if unblock_task is not None:
            linked = _org["tasks"].get(unblock_task)
            if not linked or linked["project"] != project_id:
                raise OrgError(f"no such task in project: {unblock_task}")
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
            # rule 6e: a builder's dispute about a requirement/check
            "about": about,
            # rule 2: answering unblocks the task that hit the rejection cap
            "unblock_task": unblock_task,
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
        # append as a new spec version (shared rule: version + source reconciliation)
        _apply_description_text(project, new_text)
        # rule 2: a clarification to a capped rejection unblocks the task
        unblock_id = q.get("unblock_task")
        if unblock_id:
            blocked = _org["tasks"].get(unblock_id)
            if (
                blocked
                and blocked["project"] == project_id
                and blocked.get("state") == "blocked"
            ):
                blocked["state"] = "open"
                blocked["agent"] = None
                blocked["accepted"] = None
                blocked["done"] = None
                blocked["rejections"] = 0
                blocked["unblocked_by"] = q["id"]
        save()
        return q



def _apply_pipeline_template(project_id: str) -> None:
    """Create/reuse pipeline roles and desks. Caller holds LOCK and has loaded."""
    defs = [
        ("Planner", "planning", "Turns the project description into tasks for roles. No files, no code.", ("read", "assign")),
        ("Alignment", "alignment", "Approves tasks/results and cross-project requests; keeps work in line with the description.", ("read", "run")),
        ("Laws & tests writer", "spec", "Writes laws, then tests, from the description only (test-first).", ("read", "write", "run")),
        ("Code writer", "code", "Implements code to satisfy the approved tasks and checks.", ("read", "write", "run", "web")),
        ("Docs writer", "docs", "Writes human-readable Markdown documentation for finished work.", ("read", "write")),
    ]
    role_ids: dict[str, str] = {}
    for name, group, desc, perms in defs:
        found = None
        for r in _org["roles"].values():
            if r.get("name") == name and r.get("group") == group:
                found = r["id"]
                break
        if found:
            role_ids[group] = found
        else:
            rid = _new_id("r")
            _org["roles"][rid] = {
                "id": rid, "name": name, "description": desc,
                "permissions": list(perms), "group": group,
            }
            role_ids[group] = rid
    # one desk per group, named after the group
    desk_ids: dict[str, str] = {}
    for _name, group, _desc, _perms in defs:
        did = _new_id("d")
        _org["desks"][did] = {"id": did, "name": group.capitalize(), "project": project_id, "group": group}
        desk_ids[group] = did
    for _name, group, _desc, _perms in defs:
        sid = _new_id("s")
        _org["seats"][sid] = {"id": sid, "desk": desk_ids[group], "role": role_ids[group], "agent": None}

def create_desk(project_id: str, name: str, *, group: str | None = None) -> dict[str, Any]:
    name = _validate_name(name)
    if group is None:
        raise OrgError("desk group is required")
    group = _validate_group(group, what="desk group")
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        did = _new_id("d")
        desk = {"id": did, "name": name, "project": project_id, "group": group}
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


def update_desk(desk_id: str, *, name: str | None = None, group: str | None = None) -> dict[str, Any]:
    with LOCK:
        load()
        desk = _org["desks"].get(desk_id)
        if not desk:
            raise OrgError(f"no such desk: {desk_id}")
        # only while no seat/agent uses them
        for seat in _org["seats"].values():
            if seat["desk"] == desk_id:
                if seat.get("agent") is not None:
                    raise OrgError("desk is used by an agent")
                # seat exists => desk is in use
                raise OrgError("desk is used by a seat")
        if name is not None:
            desk["name"] = _validate_name(name)
        if group is not None:
            desk["group"] = _validate_group(group, what="desk group")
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
        desk_group = desk.get("group")
        role_group = role.get("group")
        if not desk_group:
            raise OrgError("desk has no group; set it with update_desk")
        if not role_group:
            raise OrgError("role has no group; set it with update_role")
        if desk_group != role_group:
            raise OrgError("seat role group does not match desk group")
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
        group = None
        # Validate roles exist and share one group
        for rid in roles:
            role = _org["roles"].get(rid)
            if not role:
                raise OrgError(f"no such role: {rid}")
            rg = role.get("group")
            if not rg:
                raise OrgError("role has no group; set it with update_role")
            if group is None:
                group = rg
            elif group != rg:
                raise OrgError("agent roles must all be in the same group")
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
            "duty": False,
            "group": group,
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


def set_duty(agent_id: str, value: bool) -> dict[str, Any]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        agent["duty"] = bool(value)
        save()
        return agent


def agents_on_duty() -> list[str]:
    with LOCK:
        load()
        return [a["id"] for a in _org["agents"].values() if a.get("duty")]


def grant_role(agent_id: str, role_id: str) -> dict[str, Any]:
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        role = _org["roles"].get(role_id)
        if not role:
            raise OrgError(f"no such role: {role_id}")
        role_group = role.get("group")
        if not role_group:
            raise OrgError("role has no group; set it with update_role")
        agent_group = agent.get("group")
        if agent_group and agent_group != role_group:
            raise OrgError("agent group does not match role group")
        if not agent_group:
            agent["group"] = role_group  # permanent
        if role_id not in agent["roles"]:
            agent["roles"].append(role_id)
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


def _sit_locked(agent_id: str, seat_id: str) -> dict[str, Any]:
    agent = _org["agents"].get(agent_id)
    if not agent:
        raise OrgError(f"no such agent: {agent_id}")
    seat = _org["seats"].get(seat_id)
    if not seat:
        raise OrgError(f"no such seat: {seat_id}")
    role = _org["roles"].get(seat["role"])
    desk = _org["desks"].get(seat["desk"])
    if not role or not role.get("group"):
        raise OrgError("role has no group; set it with update_role")
    if not desk or not desk.get("group"):
        raise OrgError("desk has no group; set it with update_desk")
    if role.get("group") != desk.get("group"):
        raise OrgError("seat role group does not match desk group")
    if seat["role"] not in agent["roles"]:
        raise OrgError("agent does not hold the seat's role")
    if agent.get("group") and agent["group"] != role.get("group"):
        raise OrgError("agent group does not match seat group")
    if seat["agent"] is not None:
        if seat["agent"] == agent_id:
            return {"seat": seat_id, "moved": False, "memory_cleared": False}
        raise OrgError("seat is occupied")
    # Leave previous seat if any
    moved = False
    memory_cleared = False
    if agent["seat"] and agent["seat"] != seat_id:
        _release_accepted_tasks(agent_id)
        old_seat = _org["seats"].get(agent["seat"])
        if old_seat:
            old_seat["agent"] = None
        moved = True
        if not agent["keep_memory"]:
            agent["stint"] += 1
            memory_cleared = True
    seat["agent"] = agent_id
    agent["seat"] = seat_id
    if not agent.get("group"):
        agent["group"] = role.get("group")
    save()
    return {"seat": seat_id, "moved": moved, "memory_cleared": memory_cleared}


def sit(agent_id: str, seat_id: str) -> dict[str, Any]:
    with LOCK:
        load()
        return _sit_locked(agent_id, seat_id)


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
    not_by: list[str] | tuple[str, ...] = (),
    state: str = "open",
    proposed: bool = False,
) -> dict[str, Any]:
    title = title.strip()
    if not title or len(title) > 200:
        raise OrgError("title must be 1..200 characters")
    if len(text) > 8000:
        raise OrgError("text must be at most 8000 characters")
    kind = _validate_kind(kind)
    if proposed:
        state = "proposed"
    if state not in ("open", "proposed"):
        raise OrgError("task state must be open or proposed")
    deps = list(depends)
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        _normalize_project(project)
        if not (project.get("root") or "").strip():
            raise OrgError("project root not set")
        role = _org["roles"].get(role_id)
        if not role:
            raise OrgError(f"no such role: {role_id}")
        if by is not None:
            agent = _org["agents"].get(by)
            if agent:
                seat = _org["seats"].get(agent.get("seat", ""))
                if seat:
                    by_role = _org["roles"].get(seat["role"])
                    if by_role and "assign" not in (by_role.get("permissions") or []):
                        raise OrgError("agent does not have assign permission")
        if requirement is not None and requirement not in _project_requirements(project):
            raise OrgError(f"no such requirement: {requirement}")
        seen_deps: list[str] = []
        for dep in deps:
            if dep not in _org["tasks"]:
                raise OrgError(f"no such task dependency: {dep}")
            if _org["tasks"][dep]["project"] != project_id:
                raise OrgError("task dependency must be in the same project")
            if dep not in seen_deps:
                seen_deps.append(dep)
        tid = _new_id("t")
        task = {
            "id": tid,
            "project": project_id,
            "role": role_id,
            "title": title,
            "text": text,
            "state": state,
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
            "not_by": list(not_by),
            "rejections": 0,
            "reject_reason": "",
            "reasons": [],
        }
        _org["tasks"][tid] = task
        if state == "proposed":
            ap = _ensure_approval_task(task)
            if ap is None:
                # no alignment role: no approval gate, keep open for legacy/manual projects
                task["state"] = "open"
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
        project = _org["projects"].get(task["project"])
        # Rule 6d: a fresh check task for a changed requirement excludes prior writers
        if agent_id in (task.get("not_by") or []):
            raise OrgError("agent is a previous check writer excluded from this check task")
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
        if project is not None and task.get("kind") in ("check", "law", "test"):
            _record_check_writer(project, task, agent_id)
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
    *,
    parse_ok: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Finish an accepted task.

    - law/test: parse_ok(project, task) must be True (default True); result is
      recorded and task id is listed in project.new_checks for user review.
    - build/remove: run(project) is called with project["tests"] synthesized as
      [{"name":"check","command":project["check"]}] (legacy run contract). On
      success the task moves to review and an alignment approve task is created.
    - other/review/docs: completes when checks pass (or no check).
    """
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
        _normalize_project(project)
        project_copy = deepcopy(project)
        task_copy = deepcopy(task)
        # synthesize check as tests for legacy run callable (spec section 4)
        project_copy["tests"] = [{"name": "check", "command": project_copy.get("check", "./check")}]
        # compat: also run active requirement checks (legacy model); exclude own check task's req
        exclude_rid = task.get("requirement") if task.get("kind") in ("check", "law", "test") else None
        project_copy["tests"] += _active_requirement_checks(project, exclude_rid=exclude_rid)

    kind = task_copy.get("kind", "other")

    # law/test: parse check only, no project check command
    if kind in ("law", "test", "check"):
        ok = True if parse_ok is None else bool(parse_ok(project_copy, task_copy))
        results = [{"name": "parse", "ok": ok, "output": "" if ok else "parse failed"}]
        with LOCK:
            load()
            task = _org["tasks"].get(task_id)
            if not task or task["state"] != "accepted" or task["agent"] != agent_id:
                raise OrgError("task no longer accepted by this agent")
            project = _org["projects"].get(task["project"])
            if not ok:
                task["tests"] = results
                task["result"] = result
                if project:
                    project["last_test"] = {"ts": _now(), "ok": False, "results": results}
                save()
                return {"done": False, "results": results, "tests": results, "state": task["state"], "task": task}
            task["state"] = "done"
            task["done"] = _now()
            task["result"] = result
            task["tests"] = results
            if project is not None:
                _normalize_project(project)
                new_checks = project.setdefault("new_checks", [])
                if task_id not in new_checks:
                    new_checks.append(task_id)
                # legacy: activate requirement check when a check task is done
                _activate_requirement_check(project, task)
                project["last_test"] = {"ts": _now(), "ok": True, "results": results}
            save()
            return {"done": True, "results": results, "tests": results, "state": task["state"], "task": task}

    # build/remove/docs/review/other: run the project check command
    if run is None:
        run = run_tests
    results = run(project_copy)

    with LOCK:
        load()
        task = _org["tasks"].get(task_id)
        if not task or task["state"] != "accepted" or task["agent"] != agent_id:
            raise OrgError("task no longer accepted by this agent")
        project = _org["projects"].get(task["project"])
        all_ok = all(r["ok"] for r in results) if results else True
        approve_task = None
        if not all_ok:
            task["tests"] = results
            task["result"] = result
            if project:
                project["last_test"] = {"ts": _now(), "ok": False, "results": results}
            save()
            return {"done": False, "results": results, "tests": results, "state": task["state"], "task": task}

        # passed
        if kind in ("build", "remove"):
            align_role = _task_role_for_group(task["project"], "alignment")
            if align_role:
                # move to review and create alignment approval task
                task["state"] = "review"
                task["builder"] = agent_id
                task["result"] = result
                task["tests"] = results
                approve_task = _new_task_record(
                    task["project"], align_role,
                    f"Approve {task['title']}",
                    f"Review and approve task {task['id']} ({kind}).",
                    kind="approve", reviews=task["id"], state="open", by="system",
                )
                _org["tasks"][approve_task["id"]] = approve_task
                done = False
            else:
                # no alignment role: complete directly (legacy)
                task["state"] = "done"
                task["done"] = _now()
                task["result"] = result
                task["tests"] = results
                done = True
                if project is not None:
                    _activate_requirement_check(project, task)
        else:
            task["state"] = "done"
            task["done"] = _now()
            task["result"] = result
            task["tests"] = results
            done = True
            if project is not None and kind not in ("review", "approve"):
                _activate_requirement_check(project, task)
        if project:
            project["last_test"] = {"ts": _now(), "ok": all_ok, "results": results}
        save()
        out = {"done": done, "results": results, "tests": results, "state": task["state"], "task": task}
        if approve_task is not None:
            out["review_task"] = approve_task
            out["review"] = approve_task
        return out


def _validate_reasons(reasons: list[dict[str, str]] | tuple[dict[str, str], ...]) -> list[dict[str, str]]:
    out = []
    for r in reasons or []:
        if not isinstance(r, dict):
            raise OrgError("reason must be {quote, why}")
        quote = str(r.get("quote", ""))
        why = str(r.get("why", "")).strip()
        if not why:
            raise OrgError("reason why must not be empty")
        out.append({"quote": quote, "why": why})
    if not out:
        raise OrgError("reasons must not be empty")
    return out


def _enforce_spec_quote_reasons(project: dict[str, Any], target_task: dict[str, Any], reasons: list[dict[str, str]]) -> None:
    # alignment reject reasons for spec-group tasks: every quote must be exact substring of current description
    role = _org["roles"].get(target_task.get("role")) if target_task else None
    if not role or role.get("group") != "spec":
        return
    desc = project.get("description", "")
    for r in reasons:
        quote = r.get("quote", "")
        if not quote or quote not in desc:
            raise OrgError("spec rejection quote must be an exact substring of the current description")


def approve_task(task_id: str, *, by: str | None = None) -> dict[str, Any]:
    """Approve a proposed task or a review-pending build/remove task.

    For an approve-kind task: marks it done and applies approval to its target.
    For a proposed target task: opens it directly (creates no extra record).
    """
    with LOCK:
        load()
        task = _org["tasks"].get(task_id)
        if not task:
            raise OrgError(f"no such task: {task_id}")
        project = _org["projects"].get(task["project"])
        if not project:
            raise OrgError(f"no such project: {task['project']}")
        _normalize_project(project)
        # approving an approve-task
        if task.get("kind") == "approve":
            target = _org["tasks"].get(task.get("reviews"))
            if not target:
                raise OrgError("approve task has no target")
            # target may be proposed (needs opening) or review (needs done)
            if target.get("state") == "proposed":
                target["state"] = "open"
                # approved request -> planning task
                if target.get("kind") == "request":
                    plan_role = _task_role_for_group(target["project"], "planning")
                    if plan_role:
                        pt = _new_task_record(
                            target["project"], plan_role,
                            f"plan this request: {target.get('text','')[:120]}",
                            target.get("text",""),
                            kind="other", state="proposed", by="system",
                        )
                        _org["tasks"][pt["id"]] = pt
                        _ensure_approval_task(pt)
                        target["planned_task"] = pt["id"]
            elif target.get("state") == "review":
                target["state"] = "done"
                target["done"] = _now()
                # done build -> docs task
                if target.get("kind") == "build":
                    _create_docs_followup(project, target)
                # activate requirement check on done build/remove if needed
                _activate_requirement_check(project, target)
            else:
                raise OrgError("target task is not awaiting approval")
            task["state"] = "done"
            task["done"] = _now()
            task["result"] = "approved"
            save()
            return {"approved": True, "task": target, "approve_task": task}
        # approving a proposed task directly
        if task.get("state") != "proposed":
            raise OrgError("task is not proposed")
        task["state"] = "open"
        save()
        return {"approved": True, "task": task}


def reject_task(task_id: str, reasons: list[dict[str, str]] | tuple[dict[str, str], ...], *, by: str | None = None) -> dict[str, Any]:
    """Reject a proposed task or a review-pending build/remove task."""
    reasons = _validate_reasons(reasons)
    with LOCK:
        load()
        task = _org["tasks"].get(task_id)
        if not task:
            raise OrgError(f"no such task: {task_id}")
        project = _org["projects"].get(task["project"])
        if not project:
            raise OrgError(f"no such project: {task['project']}")
        _normalize_project(project)
        target = task
        approve_rec = None
        if task.get("kind") == "approve":
            target = _org["tasks"].get(task.get("reviews"))
            if not target:
                raise OrgError("approve task has no target")
            approve_rec = task
        _enforce_spec_quote_reasons(project, target, reasons)
        if target.get("state") == "proposed":
            target["state"] = "rejected"
            target["reasons"] = reasons
            target["reject_reason"] = "; ".join(r.get("why","") for r in reasons)
            if approve_rec:
                approve_rec["state"] = "done"
                approve_rec["done"] = _now()
                approve_rec["result"] = "rejected"
            save()
            return {"approved": False, "task": target}
        if target.get("state") == "review":
            # back to code writer with reasons; after 3 rejections -> blocked + question
            rejections = int(target.get("rejections", 0)) + 1
            target["rejections"] = rejections
            target["reasons"] = reasons
            target["findings"] = "\n".join(f"- {r.get('quote','')}: {r.get('why','')}" for r in reasons)
            target["reject_reason"] = target["findings"]
            if approve_rec:
                approve_rec["state"] = "done"
                approve_rec["done"] = _now()
                approve_rec["result"] = "rejected"
            if rejections >= 3:
                target["state"] = "blocked"
                target["agent"] = target.get("builder") or target.get("agent")
                q = add_question(
                    target["project"], by or target.get("builder") or "system",
                    f"Task {target['id']} rejected {rejections} times. Last reasons:\n{target['findings']}",
                    unblock_task=target["id"],
                )
                target["question"] = q["id"]
                save()
                return {"approved": False, "task": target, "question": q}
            # return to code writer (open) - keep it unassigned
            target["state"] = "open"
            target["agent"] = None
            target["accepted"] = None
            save()
            return {"approved": False, "task": target}
        raise OrgError("task is not awaiting approval")


def _create_docs_followup(project: dict[str, Any], build_task: dict[str, Any]) -> dict[str, Any] | None:
    docs_role = _task_role_for_group(project["id"], "docs")
    if not docs_role:
        return None
    # avoid duplicate
    for t in _org["tasks"].values():
        if t.get("project") == project["id"] and t.get("kind") == "docs" and t.get("follows") == build_task["id"]:
            return t
    task = _new_task_record(
        project["id"], docs_role,
        f"document {build_task.get('title','task')}",
        f"Document completed build task {build_task['id']}: {build_task.get('title','')}",
        kind="docs", state="proposed", by="system",
    )
    task["follows"] = build_task["id"]
    _org["tasks"][task["id"]] = task
    # create approval task for alignment
    _ensure_approval_task(task)
    return task


def _ensure_approval_task(task: dict[str, Any]) -> dict[str, Any] | None:
    """Create an alignment approve task for a proposed task if missing."""
    if task.get("state") != "proposed":
        return None
    for t in _org["tasks"].values():
        if t.get("kind") == "approve" and t.get("reviews") == task["id"] and t.get("state") != "done":
            return t
    align_role = _task_role_for_group(task["project"], "alignment")
    if not align_role:
        # no alignment role in project: leave proposed task without approval gate
        return None
    ap = _new_task_record(
        task["project"], align_role,
        f"Approve: {task.get('title','task')}",
        f"Approve or reject proposed task {task['id']} ({task.get('kind','other')}).",
        kind="approve", reviews=task["id"], state="open", by="system",
    )
    _org["tasks"][ap["id"]] = ap
    return ap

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
        # compat: new approve tasks use kind=approve
        if review.get("kind") == "approve":
            if review["state"] != "accepted" or review["agent"] != agent_id:
                # allow accepted approve tasks (old flow) or open ones
                if not (review["state"] == "open"):
                    raise OrgError("review task not accepted by this agent")
            if ok:
                review["state"] = "accepted"
                review["agent"] = agent_id
                review["accepted"] = review.get("accepted") or _now()
                save()
                # use approve_task under same lock? easier: release lock and call
                # but we hold lock; inline minimal approve
                # reload state not needed
                # fall through by calling helper logic
            # handle below via approve/reject path
            review["state"] = "accepted"
            review["agent"] = agent_id
            review["accepted"] = review.get("accepted") or _now()
            target_id = review.get("reviews")
            target = _org["tasks"].get(target_id) if target_id else None
            if not target or target["state"] != "review":
                # maybe proposed target
                if target and target.get("state") == "proposed":
                    pass
                else:
                    raise OrgError("reviewed task is not in review state")
            if ok:
                target["state"] = "done"
                target["done"] = _now()
                target["agent"] = target.get("builder") or target.get("agent")
                review["state"] = "done"; review["done"]=_now(); review["result"]=findings
                project = _org["projects"].get(target["project"])
                if project:
                    _activate_requirement_check(project, target)
                    if target.get("kind") == "build":
                        _create_docs_followup(project, target)
                save(); return target
            else:
                rejections = int(target.get("rejections", 0)) + 1
                target["rejections"] = rejections
                target["findings"] = findings
                target["reject_reason"] = findings
                review["state"] = "done"; review["done"]=_now(); review["result"]=findings
                if rejections >= 3:
                    target["state"] = "blocked"
                    target["agent"] = target.get("builder") or target.get("agent")
                    ask(target["project"], agent_id, f"Task {target['id']} rejected {rejections} times. Last findings:\n{findings}", about=target.get("requirement"), unblock_task=target["id"])
                else:
                    target["state"] = "accepted"
                    target["agent"] = target.get("builder") or target.get("agent")
                    target["accepted"] = _now()
                    target["done"] = None
                save(); return target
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
        project = _org["projects"].get(target["project"])
        if ok:
            target["state"] = "done"
            target["done"] = _now()
            target["agent"] = builder
            if project is not None:
                _activate_requirement_check(project, target)
        else:
            rejections = int(target.get("rejections", 0)) + 1
            target["rejections"] = rejections
            if rejections >= 3:
                # Rule 2: cap the rejection loop, escalate to the user with the
                # guard's latest findings; the answer unblocks the task.
                target["state"] = "blocked"
                target["agent"] = builder
                target["accepted"] = None
                target["done"] = None
                ask(
                    target["project"],
                    agent_id,
                    f"Task \"{target['title']}\" ({target_id}) was rejected by the "
                    f"Guard {rejections} times and is now blocked.\n\n"
                    f"Guard's latest findings:\n{findings or '(no findings given)'}\n\n"
                    f"Please clarify what should be done. Your answer is appended to "
                    f"the description and returns the task to the builder's open queue.",
                    about=target.get("requirement"),
                    unblock_task=target_id,
                )
            else:
                target["state"] = "accepted"
                target["agent"] = builder
                target["accepted"] = _now()
                target["done"] = None
        save()
        return target


# --- Round 2: planning helper, isolated context, user check review ---



def plan_requirement(project_id: str, rid: str) -> dict[str, Any]:
    """Create the ordered tasks for Rk: law -> test -> build (spec section 5).

    All tasks start proposed and get alignment approval tasks.
    """
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        _normalize_project(project)
        req = _project_requirements(project).get(rid)
        if not req:
            raise OrgError(f"no such requirement: {rid}")
        spec_role = _task_role_for_group(project_id, "spec") or _role_seated_in_project(project_id)
        code_role = _task_role_for_group(project_id, "code") or _role_seated_in_project(project_id)
        if not spec_role or not code_role:
            raise OrgError(
                "plan_requirement needs spec and code roles in the project "
                "(create it with template='pipeline', or seat a role in a project desk)"
            )
        prior_writers = _previous_check_writers(project, rid)
        law_task = create_task(
            project_id,
            spec_role,
            f"Law {rid}: {req['text']}",
            f"Write/adjust the law for requirement {rid}: {req['text']}\n"
            f"Source excerpt: {req.get('source', '')}",
            by="system",
            kind="law",
            requirement=rid,
            not_by=prior_writers,
            proposed=True,
        )
        test_task = create_task(
            project_id,
            spec_role,
            f"Test {rid}: {req['text']}",
            f"Write the test for requirement {rid}: {req['text']}\n"
            f"Source excerpt: {req.get('source', '')}",
            by="system",
            kind="test",
            requirement=rid,
            depends=[law_task["id"]],
            not_by=prior_writers,
            proposed=True,
        )
        build_task = create_task(
            project_id,
            code_role,
            f"Build {rid}: {req['text']}",
            f"Implement requirement {rid} so its checks pass: {req['text']}",
            by="system",
            kind="build",
            requirement=rid,
            depends=[test_task["id"]],
            proposed=True,
        )
        return {"law": law_task, "test": test_task, "build": build_task, "check": test_task}

def _norm_path(path: str) -> str:
    return os.path.normpath(str(path))


def _is_under(root: str, path: str) -> bool:
    root = _norm_path(root)
    path = _norm_path(path)
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


def _rel_to_root(root: str, path: str) -> str:
    return os.path.relpath(_norm_path(path), _norm_path(root))


def _layer_patterns(project: dict[str, Any]) -> list[tuple[str, str]]:
    # (layer, pattern) in order; deepest path wins by specificity at match time
    _normalize_project(project)
    layers = project.get("layers") or _default_layers()
    out = []
    for layer in ("laws", "tests", "docs"):
        for pat in layers.get(layer, []) or []:
            out.append((layer, pat))
    return out


def _matches_pattern(rel: str, pat: str) -> bool:
    rel = rel.lstrip("./")
    pat = pat.strip()
    if not pat:
        return False
    # directory pattern like "laws/" or "docs"
    if pat.endswith("/"):
        prefix = pat[:-1].rstrip("/")
        return rel == prefix or rel.startswith(prefix + "/")
    # exact filename/path (no glob chars) can match nested path by basename or exact rel
    if not any(ch in pat for ch in "*?["):
        return rel == pat or os.path.basename(rel) == pat or rel.endswith("/" + pat)
    # glob: match against rel and basename
    return fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat)


def file_owner(path: str) -> str | None:
    """Return project id owning path, or None. Deepest root wins; same-root uses paths globs."""
    with LOCK:
        load()
        path_n = _norm_path(path)
        best: list[dict[str, Any]] = []
        best_depth = -1
        for project in _org["projects"].values():
            _normalize_project(project)
            root = (project.get("root") or "").strip()
            if not root:
                continue
            if not _is_under(root, path_n):
                continue
            depth = len(_norm_path(root).split(os.sep))
            if depth > best_depth:
                best = [project]
                best_depth = depth
            elif depth == best_depth:
                best.append(project)
        if not best:
            return None
        if len(best) == 1:
            return best[0]["id"]
        # same root: disambiguate by project.paths globs
        matches = []
        for project in best:
            pats = project.get("paths") or []
            if not pats:
                # project with no paths at same root claims nothing specific; but ambiguous
                continue
            root = project.get("root") or ""
            rel = _rel_to_root(root, path_n)
            if any(_matches_pattern(rel, p) for p in pats):
                matches.append(project)
        if len(matches) == 1:
            return matches[0]["id"]
        if len(matches) > 1:
            raise OrgError("claimed by two projects")
        # no paths matched; if roots identical and no disambiguation possible, ambiguous
        raise OrgError("claimed by two projects")


def layer_of(project_id: str, path: str) -> str:
    """Return 'laws'|'tests'|'docs'|'code' for path in project. Deepest path wins."""
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        _normalize_project(project)
        root = (project.get("root") or "").strip()
        if not root:
            raise OrgError("project root not set")
        path_n = _norm_path(path)
        if not _is_under(root, path_n):
            # outside project; treat as code? but spec says file belongs to one project
            return "code"
        rel = _rel_to_root(root, path_n)
        best_layer = "code"
        best_score = -1
        for layer, pat in _layer_patterns(project):
            if not _matches_pattern(rel, pat):
                continue
            # specificity: longer pattern / deeper wins
            score = len(pat.rstrip("/").split("/"))
            if pat.endswith("/"):
                score += 1
            # exact file name beats generic globs slightly
            if not any(ch in pat for ch in "*?["):
                score += 2
            if score >= best_score:
                best_score = score
                best_layer = layer
        return best_layer


def _scan_project_files(root: str, limit: int = 2000) -> list[str]:
    out = []
    root = _norm_path(root)
    if not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", "__pycache__"} and not d.startswith('.')]
        for name in filenames:
            full = os.path.join(dirpath, name)
            out.append(_norm_path(full))
            if len(out) >= limit:
                return out
    return out


def access_for(agent_id: str) -> list[dict[str, str]]:
    """Return [{path, mode}] for agent's project/group per spec. Pure data."""
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent or not agent.get("seat"):
            return []
        seat = _org["seats"].get(agent["seat"])
        if not seat:
            return []
        role = _org["roles"].get(seat["role"])
        desk = _org["desks"].get(seat["desk"])
        if not role or not desk:
            return []
        group = role.get("group")
        project = _org["projects"].get(desk["project"])
        if not project or not group:
            return []
        _normalize_project(project)
        root = (project.get("root") or "").strip()
        if not root or not os.path.isdir(root):
            return []
        root_n = _norm_path(root)

        layer_mode = {
            "planning": {"laws": "none", "tests": "none", "code": "none", "docs": "none"},
            "alignment": {"laws": "ro", "tests": "ro", "code": "ro", "docs": "none"},
            "spec": {"laws": "rw", "tests": "rw", "code": "none", "docs": "none"},
            "code": {"laws": "ro", "tests": "ro", "code": "rw", "docs": "none"},
            "docs": {"laws": "ro", "tests": "ro", "code": "ro", "docs": "rw"},
        }.get(group)
        if layer_mode is None:
            return []
        if group == "planning":
            return []

        base = layer_mode["code"]  # default for unclassified files
        grants = [{"path": root_n, "mode": base}]

        # explicit layer dir/file overrides
        layers = project.get("layers") or _default_layers()
        for layer, mode in layer_mode.items():
            if mode == base:
                continue
            for pat in (layers.get(layer) or []):
                if any(ch in pat for ch in "*?["):
                    continue
                p = pat
                if not os.path.isabs(p):
                    p = os.path.join(root_n, p)
                p = _norm_path(p)
                grants.append({"path": p, "mode": mode})

        # per-file grants for existing files (makes lookup precise)
        for dirpath, dirnames, filenames in os.walk(root_n):
            if ".git" in dirnames:
                dirnames.remove(".git")
            for name in filenames:
                full = os.path.join(dirpath, name)
                # skip files owned by another (nested) project
                skip = False
                for other in _org["projects"].values():
                    if other["id"] == project["id"]:
                        continue
                    _normalize_project(other)
                    oroot = (other.get("root") or "").strip()
                    if not oroot:
                        continue
                    oroot_n = _norm_path(oroot)
                    if _is_under(root_n, oroot_n) and oroot_n != root_n and _is_under(full, oroot_n):
                        skip = True
                        break
                if skip:
                    continue
                layer = layer_of(project["id"], full)
                mode = layer_mode[layer]
                if mode != base:
                    grants.append({"path": full, "mode": mode})
                else:
                    # include explicit path for clarity/compat
                    grants.append({"path": full, "mode": mode})

        # mask other projects inside this root
        for other in _org["projects"].values():
            if other["id"] == project["id"]:
                continue
            _normalize_project(other)
            oroot = (other.get("root") or "").strip()
            if not oroot:
                continue
            oroot_n = _norm_path(oroot)
            if _is_under(root_n, oroot_n) and oroot_n != root_n:
                grants.append({"path": oroot_n, "mode": "none"})

        # dedupe (skip non-existent paths; check_grant requires existence)
        out = []
        seen = set()
        for g in grants:
            k = (g["path"], g["mode"])
            if k in seen:
                continue
            if not os.path.exists(g["path"]):
                continue
            seen.add(k)
            out.append(g)
        return out


def request_change(from_agent_id: str | None, target_project_id: str, text: str) -> dict[str, Any]:
    """Cross-project request (spec section 6). Planning agents may not request."""
    text = (text or "").strip()
    if not text or len(text) > 4000:
        raise OrgError("request text must be 1..4000 characters")
    with LOCK:
        load()
        by = from_agent_id or "user"
        if from_agent_id and from_agent_id != "user":
            agent = _org["agents"].get(from_agent_id)
            if not agent:
                raise OrgError(f"no such agent: {from_agent_id}")
            if agent.get("group") == "planning":
                raise OrgError("planning agents cannot request changes")
        project = _org["projects"].get(target_project_id)
        if not project:
            raise OrgError(f"no such project: {target_project_id}")
        _normalize_project(project)
        align_role = _task_role_for_group(target_project_id, "alignment") or _role_seated_in_project(target_project_id)
        if not align_role:
            raise OrgError("target project has no alignment role")
        # create as proposed request task assigned to alignment? spec says "task of kind request in the target project in state proposed with an approve task for the target's alignment"
        # role on task: alignment owns approval; keep role as alignment for visibility
        task = _new_task_record(
            target_project_id, align_role,
            f"Request: {text[:80]}",
            text,
            kind="request", state="proposed", by=by,
        )
        task["from_agent"] = by
        _org["tasks"][task["id"]] = task
        _ensure_approval_task(task)
        save()
        return task


def add_draft(project_id: str, text: str) -> dict[str, Any]:
    text = _validate_description(text)
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        _normalize_project(project)
        did = _new_id("draft")
        draft = {"id": did, "text": text, "ts": _now(), "status": "draft"}
        project.setdefault("drafts", {})[did] = draft
        save()
        return draft


def save_draft_as_description(project_id: str, draft_id: str) -> dict[str, Any]:
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        _normalize_project(project)
        draft = (project.get("drafts") or {}).get(draft_id)
        if not draft:
            raise OrgError(f"no such draft: {draft_id}")
        _apply_description_text(project, draft["text"])
        draft["status"] = "saved"
        save()
        return project

def _check_writer_context(
    project: dict[str, Any], seat: dict[str, Any], agent_id: str
) -> dict[str, Any]:
    """The spec-side view: description, versions, requirements, own task only.

    No project questions (builder disputes), no guard findings, no Build-desk
    messages and no build/review/remove tasks (rule 6a/6e).
    """
    pid = project["id"]
    project_tasks = [t for t in _org["tasks"].values() if t["project"] == pid]
    own = None
    for t in project_tasks:
        if t.get("agent") == agent_id and t.get("state") == "accepted":
            own = t
            break
    if own is None:
        open_for_role = sorted(
            (
                t
                for t in project_tasks
                if t.get("role") == seat["role"] and t.get("state") == "open"
            ),
            key=lambda t: t.get("created", 0),
        )
        if open_for_role:
            own = open_for_role[0]
    if own is None:
        mine = sorted(
            (t for t in project_tasks if t.get("agent") == agent_id),
            key=lambda t: t.get("created", 0),
        )
        if mine:
            own = mine[-1]
    return {
        "description": project.get("description", ""),
        "versions": deepcopy(_project_spec(project).get("versions", [])),
        "requirements": deepcopy(_project_requirements(project)),
        "task": deepcopy(own) if own is not None else None,
    }


def context_for(agent_id: str) -> dict[str, Any]:
    """Return exactly what this agent may see in its current project.

    Check writers get the isolated spec-side context (see _check_writer_context);
    other roles get the project data, their desk's messages and project questions.
    """
    with LOCK:
        load()
        agent = _org["agents"].get(agent_id)
        if not agent:
            raise OrgError(f"no such agent: {agent_id}")
        seat = _org["seats"].get(agent.get("seat", ""))
        if not seat:
            return {
                "agent": agent_id,
                "seated": False,
                "description": "",
                "versions": [],
                "requirements": {},
                "task": None,
            }
        role = _org["roles"].get(seat["role"])
        desk = _org["desks"].get(seat["desk"])
        project = _org["projects"].get(desk["project"]) if desk else None
        if project is None:
            return {
                "agent": agent_id,
                "seated": False,
                "description": "",
                "versions": [],
                "requirements": {},
                "task": None,
            }
        if role and (role.get("special") == "check_writer" or role.get("group") == "spec"):
            return _check_writer_context(project, seat, agent_id)
        pid = project["id"]
        return {
            "agent": agent_id,
            "project_id": pid,
            "description": project.get("description", ""),
            "versions": deepcopy(_project_spec(project).get("versions", [])),
            "requirements": deepcopy(_project_requirements(project)),
            "tasks": [
                deepcopy(t)
                for t in _org["tasks"].values()
                if t["project"] == pid
            ],
            "questions": [
                deepcopy(q)
                for q in _org.get("questions", [])
                if q.get("project") == pid
            ],
            "messages": [
                deepcopy(m)
                for m in _org.get("messages", [])
                if m.get("desk") == seat["desk"]
            ],
        }


def user_reject_check(project_id: str, task_id: str, why: str) -> dict[str, Any]:
    """The user sends a finished check/law task back to the check writer.

    The task reopens with the reason and the requirement's check is cleared so the
    rejected check no longer runs as a regression gate (rule 5).
    """
    why = (why or "").strip()
    if not why or len(why) > 4000:
        raise OrgError("why must be 1..4000 characters")
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        task = _org["tasks"].get(task_id)
        if not task or task["project"] != project_id:
            raise OrgError(f"no such task in project: {task_id}")
        if task.get("kind") != "check":
            raise OrgError("user_reject_check only applies to kind='check' tasks")
        task["state"] = "open"
        task["agent"] = None
        task["accepted"] = None
        task["done"] = None
        task["reject_reason"] = why
        # findings is the existing feedback field on a task; keep both names useful
        task["findings"] = why
        rid = task.get("requirement")
        if rid:
            req = _project_requirements(project).get(rid)
            if req is not None:
                req["check"] = None
                req["check_active"] = False
        new_checks = project.setdefault("new_checks", [])
        if task_id in new_checks:
            new_checks.remove(task_id)
        save()
        return task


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


def _next_seat_locked(agent_id: str) -> str | None:
    agent = _org["agents"].get(agent_id)
    if not agent:
        raise OrgError(f"no such agent: {agent_id}")
    # If agent has an accepted task, no switch
    for task in _org["tasks"].values():
        if task["agent"] == agent_id and task["state"] == "accepted":
            return None
    agent_group = agent.get("group")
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
        role = _org["roles"].get(role_id)
        desk = _org["desks"].get(seat["desk"])
        if not role or not desk:
            continue
        # only within the agent's group
        if agent_group and (role.get("group") != agent_group or desk.get("group") != agent_group):
            continue
        if not agent_group:
            # legacy agent with no group: do not cross into grouped seats
            if role.get("group") or desk.get("group"):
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


def next_seat(agent_id: str) -> str | None:
    with LOCK:
        load()
        return _next_seat_locked(agent_id)


def auto_switch(agent_id: str) -> dict[str, Any] | None:
    # next_seat + sit under one lock: the chosen seat cannot be taken in between
    with LOCK:
        load()
        seat_id = _next_seat_locked(agent_id)
        if seat_id is None:
            return None
        return _sit_locked(agent_id, seat_id)
