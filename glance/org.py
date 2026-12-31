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

PERMISSIONS = ("read", "write", "run", "web", "spawn", "ask_user", "assign", "docs")

PERMISSION_TEXT = {
    "read": "read project files",
    "write": "write project files",
    "run": "run shell commands",
    "web": "fetch from the web",
    "spawn": "spawn subagents",
    "ask_user": "ask the user questions",
    "assign": "create tasks for any role in the project",
    "docs": "read and write the documentation (Markdown)",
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


def _validate_max_function_lines(n):
    if n is None:
        return 40
    if not isinstance(n, int) or isinstance(n, bool) or n < 5 or n > 500:
        raise OrgError("max_function_lines must be an integer between 5 and 500")
    return n



def _gate_scan_project(project):
    root = (project or {}).get("root") or ""
    if not root:
        return None
    try:
        from glance import deadcode
        res = deadcode.check(root)
    except Exception:
        return None
    counts = {"code": 0, "spec": 0, "docs": 0}
    for p in (res.get("problems") or []):
        layer = deadcode.problem_layer(p)
        counts[layer] = counts.get(layer, 0) + 1
    return {"ts": __import__("time").time(), "counts": counts, "total": sum(counts.values())}


def refresh_project_gate(pid):
    with LOCK:
        load()
        project = _org["projects"].get(pid)
        if not project:
            return None
        gate = _gate_scan_project(project)
        project["gate"] = gate
        save()
        return gate


def _start_gate_scan(pid):
    def run():
        try:
            gate = refresh_project_gate(pid)
            if gate and gate.get("total"):
                _wake_gate_owners(pid, gate)
        except Exception:
            pass
    __import__("threading").Thread(target=run, daemon=True).start()


def _wake_gate_owners(pid, gate):
    # best-effort: wake an on-duty agent of a group whose layer has problems
    try:
        from glance import agent as _agent
    except Exception:
        _agent = None
    counts = (gate or {}).get("counts") or {}
    try:
        with LOCK:
            load()
            project = _org["projects"].get(pid) or {}
            desks = [d for d in _org.get("desks", {}).values() if d.get("project") == pid]
            desk_ids = {d.get("id") for d in desks}
            seats = [s for s in _org.get("seats", {}).values() if s.get("desk") in desk_ids]
            roles = _org.get("roles", {})
    except Exception:
        return
    has_any_check = bool((project or {}).get("tests") or [])
    for seat in seats:
        aid = seat.get("agent")
        role_id = seat.get("role")
        if not aid or not role_id:
            continue
        try:
            role = roles.get(role_id)
            from glance import deadcode
            layer = deadcode.layer_for_role(role)
        except Exception:
            layer = "code"
        if counts.get(layer, 0) <= 0:
            continue
        try:
            if has_unanswered_question(aid):
                continue
        except Exception:
            pass
        if not has_any_check and layer != "spec":
            msg = "[glance] Wait until ./check exists and passes before cleaning up code."
        elif not has_any_check and layer == "spec":
            msg = "[glance] Your layer has gate problems: pin today's behaviour with tests before anything is cleaned up"
        else:
            msg = "[glance] Your layer has gate problems: fix them"
        try:
            if _agent is not None:
                r = _agent.runner_for(aid)
                if r is not None and not getattr(r, "busy", False):
                    r.say(msg)
        except Exception:
            pass


def has_unanswered_question(agent_id):
    try:
        with LOCK:
            load()
            for p in _org.get("projects", {}).values():
                for a in p.get("asks", []) or []:
                    if a.get("from") == agent_id and a.get("state") == "open":
                        return True
    except Exception:
        return False
    return False


def ask(project_id, from_agent, kind, text):
    with LOCK:
        load()
        project = _org["projects"].get(project_id)
        if not project:
            raise OrgError(f"no such project: {project_id}")
        asks = project.setdefault("asks", [])
        item = {"id": _new_id("ask"), "ts": _now(), "from": from_agent, "kind": kind, "text": str(text or "")[:4000], "state": "open"}
        asks.append(item)
        save()
        return item


def create_project(
    name: str,
    description: str = "",
    root: str = "",
    tests: tuple[dict[str, str], ...] | list[dict[str, str]] = (),
    dead_code_gate: bool = True,
    max_function_lines: int = 40,
) -> dict[str, Any]:
    name = _validate_name(name)
    description = _validate_description(description)
    root = root.strip()
    validated_tests = _validate_tests(list(tests))
    max_function_lines = _validate_max_function_lines(max_function_lines)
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
            "dead_code_gate": bool(dead_code_gate),
            "max_function_lines": max_function_lines,
        }
        _org["projects"][pid] = project
        save()
    _start_gate_scan(pid)
    return project


def update_project(
    pid: str,
    name: str | None = None,
    description: str | None = None,
    root: str | None = None,
    tests: list[dict[str, str]] | None = None,
    dead_code_gate: bool | None = None,
    max_function_lines: int | None = None,
) -> dict[str, Any]:
    with LOCK:
        load()
        project = _org["projects"].get(pid)
        if not project:
            raise OrgError(f"no such project: {pid}")
        if name is not None:
            project["name"] = _validate_name(name)
        if description is not None:
            project["description"] = _validate_description(description)
        if root is not None:
            project["root"] = root.strip()
        if tests is not None:
            project["tests"] = _validate_tests(tests)
        if dead_code_gate is not None:
            project["dead_code_gate"] = bool(dead_code_gate)
        if max_function_lines is not None:
            project["max_function_lines"] = _validate_max_function_lines(max_function_lines)
        save()
    if root is not None:
        _start_gate_scan(pid)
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
            "duty": False,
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


def _sit_locked(agent_id: str, seat_id: str) -> dict[str, Any]:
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
    project_id: str, role_id: str, title: str, text: str = "", by: str | None = None
) -> dict[str, Any]:
    title = title.strip()
    if not title or len(title) > 200:
        raise OrgError("title must be 1..200 characters")
    if len(text) > 8000:
        raise OrgError("text must be at most 8000 characters")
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
        tid = _new_id("t")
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
        }
        _org["tasks"][tid] = task
        save()
        return task


def update_task(
    task_id: str, title: str | None = None, text: str | None = None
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

    # Gate: refuse if own-layer problems exist
    try:
        from glance import deadcode as _deadcode
        root = (project_copy or {}).get("root")
        if root:
            res = _deadcode.check(root)
            probs = res.get("problems") or []
            role = _deadcode.org_role_of(agent_id)
            if role is not None:
                layer = _deadcode.layer_for_role(role)
                probs = [p for p in probs if _deadcode.problem_layer(p) == layer]
            if probs:
                raise OrgError("cannot finish task: fix your layer's gate problems first\n" + _deadcode.gate_message({"problems": probs}, limit=40))
    except OrgError:
        raise
    except Exception:
        pass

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
        if all_ok:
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
        return {"done": done, "tests": results}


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
