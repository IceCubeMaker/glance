"""Registry-based UI assembly: model selects components/props, code validates.

This is the deterministic side of "registry-based generation" (selection + prop
binding), not free-form UI code generation.
"""
from __future__ import annotations

from typing import Any

# Minimal starter registry for Glance web UI. Extend as components stabilize.
REGISTRY: dict[str, dict[str, Any]] = {
    "button": {
        "props": {"label": "str", "kind": ["primary", "secondary", "danger"], "disabled": "bool"},
        "required": ["label"],
    },
    "panel": {
        "props": {"title": "str", "tone": ["default", "warn", "error"]},
        "required": [],
        "slots": ["body"],
    },
    "task_item": {
        "props": {"text": "str", "status": ["todo", "doing", "done", "blocked"], "id": "str"},
        "required": ["text", "status"],
    },
    "badge": {
        "props": {"label": "str", "tone": ["neutral", "ok", "warn", "error"]},
        "required": ["label"],
    },
    "text": {
        "props": {"value": "str"},
        "required": ["value"],
    },
}


def _type_ok(value: Any, spec: Any) -> bool:
    if isinstance(spec, list):
        return value in spec
    if spec == "str":
        return isinstance(value, str)
    if spec == "bool":
        return isinstance(value, bool)
    if spec == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    return True


def validate_selection(selection: dict[str, Any], registry: dict[str, dict[str, Any]] | None = None) -> list[dict[str, str]]:
    """Validate a component selection like {"component":"button","props":{...}}."""
    reg = registry or REGISTRY
    problems: list[dict[str, str]] = []
    name = selection.get("component")
    if not isinstance(name, str) or name not in reg:
        problems.append({"kind": "unknown-component", "name": str(name), "what": "component is not in registry"})
        return problems
    spec = reg[name]
    props = selection.get("props", {})
    if not isinstance(props, dict):
        problems.append({"kind": "invalid-props", "name": name, "what": "props must be an object"})
        return problems
    for req in spec.get("required", []):
        if req not in props:
            problems.append({"kind": "missing-prop", "name": f"{name}.{req}", "what": f"required prop {req} is missing"})
    allowed = spec.get("props", {})
    for k, v in props.items():
        if k not in allowed:
            problems.append({"kind": "unknown-prop", "name": f"{name}.{k}", "what": f"prop {k} is not allowed"})
            continue
        if not _type_ok(v, allowed[k]):
            problems.append({"kind": "invalid-prop", "name": f"{name}.{k}", "what": f"prop {k} has invalid value/type"})
    children = selection.get("children", [])
    if children:
        if not isinstance(children, list):
            problems.append({"kind": "invalid-children", "name": name, "what": "children must be a list"})
        else:
            for child in children:
                if isinstance(child, dict):
                    problems.extend(validate_selection(child, reg))
    return problems
