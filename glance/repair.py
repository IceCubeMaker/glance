"""Guardrails that let small (local) models drive the harness: their tool calls are rescued and repaired, checked
before they run, and what comes back is cut to fit their context. Every repair is told to the model (so it learns
the right form) and counted in the event log (so a repaired call is never mistaken for a clean one).

rescue_calls(text, names)  tool calls a model wrote as text instead of calling them (fenced JSON, <tool_call> tags,
                           {"name": .., "arguments": ..}); [] when there are none
repair_json(raw)           a dict from almost-JSON (fences, single quotes, trailing commas, True/None), else None
normalise(call, specs)     -> (call, notes): the tool name and argument names mapped to the real ones, simple types
                           coerced, broken JSON repaired
problems(name, args, spec) what is wrong with the arguments (missing required ones, wrong types), else None
signature(spec)            read(path*: str, offset: int, limit: int): compact, for prompts and error messages
fit(text, context)         a tool result cut to a share of the model's context, head and tail kept, the cut said
Loops                      the same call with the same result again and again in one round
"""
import difflib
import hashlib
import json
import re

# names models use for glance's tools (only used when the real name is offered)
TOOL_ALIASES = {
    "read_file": "read", "readfile": "read", "cat": "read", "open": "read", "view": "read", "open_file": "read", "view_file": "read",
    "write_file": "write", "create_file": "write", "create": "write", "save": "write", "save_file": "write",
    "edit_file": "edit", "str_replace": "edit", "replace": "edit", "replace_in_file": "edit", "str_replace_editor": "edit",
    "run": "bash", "shell": "bash", "run_command": "bash", "execute": "bash", "exec": "bash", "terminal": "bash", "sh": "bash",
    "execute_command": "bash", "run_shell": "bash", "cmd": "bash",
    "search": "grep", "search_files": "grep", "find_in_files": "grep", "ripgrep": "grep", "rg": "grep",
    "find": "glob", "find_files": "glob", "list_files": "glob", "ls": "glob", "list_dir": "glob", "list_directory": "glob",
    "web_fetch": "fetch", "http_get": "fetch", "get_url": "fetch", "download": "fetch", "browse": "fetch",
    "todo": "plan", "update_plan": "plan", "todo_write": "plan", "set_plan": "plan",
    "ask": "ask_user", "question": "ask_user", "subagent": "spawn_subagent", "delegate": "spawn_subagent", "task": "spawn_subagent",
}
# argument names models use, per real argument (only renamed when the real one is missing)
ARG_ALIASES = {
    "path": ("file_path", "filepath", "filename", "file", "file_name", "dir", "directory", "folder", "target", "image"),
    "command": ("cmd", "script", "shell_command", "commands", "code"),
    "content": ("text", "contents", "data", "body", "file_content", "file_text"),
    "old": ("old_str", "old_string", "old_text", "search", "find", "before", "original"),
    "new": ("new_str", "new_string", "new_text", "replace", "replacement", "after", "updated"),
    "pattern": ("query", "regex", "glob", "search", "expression", "pattern_str"),
    "url": ("link", "uri", "address", "href"),
    "question": ("prompt", "message", "text", "query"),
    "task": ("prompt", "description", "instructions"),
    "steps": ("plan", "items", "todos"),
}
PY_LITERALS = re.compile(r"(?<![\w\"'])(True|False|None)(?![\w\"'])")
FENCE = re.compile(r"```(?:json|tool_call|tool|javascript|js)?\s*(.*?)```", re.S)
TAGGED = re.compile(r"<(tool_call|function_call|tool)>\s*(.*?)\s*</\1>", re.S)


def repair_json(raw):
    """A dict from almost-JSON, or None. Tries the text as is, then without code fences, then with the usual small
    model slips fixed (Python literals, single quotes, trailing commas)."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {} if raw in ("", None) else None
    text = raw.strip()
    m = FENCE.search(text)
    if m:
        text = m.group(1).strip()
    from glance.providers import first_json_object   # (providers uses this module too)
    for cand in (text, _fixed(text)):
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
            if isinstance(obj, str):   # arguments double-encoded as a JSON string
                inner = repair_json(obj)
                if inner is not None:
                    return inner
        except ValueError:
            pass
        obj = first_json_object(cand)
        if obj is not None:
            return obj
    return None


def _fixed(text):
    t = re.sub(r",\s*([}\]])", r"\1", text)
    t = PY_LITERALS.sub(lambda m: {"True": "true", "False": "false", "None": "null"}[m.group(1)], t)
    if '"' not in t and "'" in t:
        t = t.replace("'", '"')
    return t


def tool_name(name, names):
    """The real tool for a name a model used, or None."""
    if not isinstance(name, str):
        return None
    if name in names:
        return name
    n = name.strip().lower().replace("-", "_").replace(" ", "_")
    for pre in ("functions.", "tools.", "tool.", "glance_", "glance."):
        if n.startswith(pre):
            n = n[len(pre):]
    if n in names:
        return n
    alias = TOOL_ALIASES.get(n)
    return alias if alias in names else None


def rescue_calls(text, names, raw_names=False):
    """Tool calls a model wrote into its message instead of calling them: [{"name", "args"}] (ids are added by the
    caller), [] when the text holds none. Only objects naming a real tool count."""
    if not text or "{" not in text:
        return []
    chunks = [m.group(2) for m in TAGGED.finditer(text)] + [m.group(1) for m in FENCE.finditer(text)]
    if not chunks:
        chunks = [text]
    out = []
    for chunk in chunks:
        obj = repair_json(chunk)
        for item in (obj.get("tool_calls") if isinstance(obj, dict) and isinstance(obj.get("tool_calls"), list) else [obj]):
            call = _as_call(item, names, raw_name=raw_names)
            if call:
                out.append(call)
    return out


def _as_call(obj, names, raw_name=False):
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("function"), dict):   # {"type": "function", "function": {"name", "arguments"}}
        obj = obj["function"]
    given = obj.get("name") or obj.get("tool") or obj.get("tool_name") or obj.get("action")
    name = tool_name(given, names)
    if not name:
        return None
    args = next((obj[k] for k in ("arguments", "args", "parameters", "input", "params", "action_input") if k in obj), {})
    args = repair_json(args) if not isinstance(args, dict) else args
    return {"name": given if raw_name else name, "args": args if isinstance(args, dict) else {"_invalid_json": str(args)}}


def normalise(call, specs):
    """(call, notes): the call with the real tool name and argument names, repaired JSON and coerced types; notes say
    what was changed (told to the model with the result). An unknown tool stays as it is (the tool reports it)."""
    by_name = {s["name"]: s for s in specs}
    notes = []
    name = tool_name(call.get("name"), set(by_name))
    if name and name != call.get("name"):
        notes.append("%s was taken as %s" % (call.get("name"), name))
    name = name or call.get("name")
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    if "_invalid_json" in args:
        fixed = repair_json(args["_invalid_json"])
        if fixed is not None:
            args = fixed
            notes.append("your arguments were not valid JSON; they were repaired. Send plain JSON")
    spec = by_name.get(name)
    if spec:
        props = spec["parameters"].get("properties", {})
        args = dict(args)
        for real, aliases in ARG_ALIASES.items():
            if real in props and real not in args:
                got = next((a for a in aliases if a in args and a not in props), None)
                if got:
                    args[real] = args.pop(got)
                    notes.append("argument %s was taken as %s" % (got, real))
        for k, v in list(args.items()):
            prop = props.get(k) or {}
            t = prop.get("type")
            is_str = isinstance(v, str)
            is_float = isinstance(v, float)
            s = v.strip() if is_str else ""
            low = s.lower() if is_str else ""
            if t == "integer" and is_str and re.fullmatch(r"-?\d+", s):
                args[k] = int(s)
            elif t == "integer" and is_float and v.is_integer():
                args[k] = int(v)
            elif t == "boolean" and is_str and low in ("true", "false"):
                args[k] = low == "true"
            elif t == "array" and is_str:
                arr = repair_json('{"a": %s}' % v)
                if arr and isinstance(arr.get("a"), list):
                    args[k] = arr["a"]
            elif t == "string" and isinstance(v, (int, float)) and not isinstance(v, bool):
                args[k] = str(v)
    return dict(call, name=name, args=args), notes


def signature(spec):
    """read(path*: str, offset: int, limit: int): * = required."""
    params = spec["parameters"]
    req = set(params.get("required", []))
    short = {"string": "str", "integer": "int", "boolean": "bool", "array": "list", "object": "obj"}

    def one(k, p):
        t = p.get("type", "")
        if "enum" in p:
            t = "|".join(map(str, p["enum"]))
        elif t == "array" and (p.get("items") or {}).get("type"):
            t = "list of " + short.get(p["items"]["type"], p["items"]["type"])
        return "%s%s: %s" % (k, "*" if k in req else "", short.get(t, t))
    return "%s(%s)" % (spec["name"], ", ".join(one(k, p) for k, p in params.get("properties", {}).items()))


def example(spec):
    """A minimal call with the required arguments filled in."""
    params = spec["parameters"]
    sample = {"path": "src/main.py", "command": "ls", "content": "...", "old": "exact text", "new": "replacement",
              "pattern": "TODO", "url": "https://example.org", "question": "Which one?", "task": "...", "number": 1,
              "state": "done", "mode": "ro", "reason": "why", "steps": [{"text": "first step", "state": "doing"}]}
    return json.dumps({k: sample.get(k, "...") for k in params.get("required", [])})


def problems(name, args, spec):
    """What is wrong with the arguments (for the model, with the signature and an example), else None."""
    props, req = spec["parameters"].get("properties", {}), spec["parameters"].get("required", [])
    issues = []
    missing = [k for k in req if args.get(k) is None]   # ("" can be meant: an empty file, an edit that deletes)
    if missing:
        issues.append("missing %s" % ", ".join(missing))
    kinds = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}
    for k, v in args.items():
        t = (props.get(k) or {}).get("type")
        if t in kinds and v is not None and not (isinstance(v, kinds[t]) and not (t == "integer" and isinstance(v, bool))):
            issues.append("%s must be %s" % (k, {"string": "text", "integer": "a whole number", "boolean": "true or false",
                                                   "array": "a list", "object": "an object"}[t]))
        if "enum" in (props.get(k) or {}) and v not in props[k]["enum"]:
            issues.append("%s must be one of %s" % (k, ", ".join(map(str, props[k]["enum"]))))
    unknown = [k for k in args if k not in props]
    if unknown and (issues or not props):
        issues.append("unknown argument%s %s" % ("s" if len(unknown) > 1 else "", ", ".join(unknown)))
    if not issues:
        return None
    return "%s: %s. Use %s, for example %s" % (name, "; ".join(issues), signature(spec), example(spec))


def unknown_tool(name, names):
    close = difflib.get_close_matches(str(name).lower(), sorted(names), n=1, cutoff=0.6)
    return "unknown tool %r.%s Tools: %s" % (name, " Did you mean %s?" % close[0] if close else "", ", ".join(sorted(names)))


def fit(text, context, share=0.15, hard=30_000):
    """A tool result cut to `share` of the model's context (4 characters a token), at most `hard` characters: the
    start and the end are kept, and the model is told how much was left out and how to see it."""
    limit = max(2000, min(hard, int(context * 4 * share)))
    if not isinstance(text, str) or len(text) <= limit:
        return text
    head, tail = int(limit * 0.7), int(limit * 0.25)
    return (text[:head] + "\n\n[glance] … %d characters left out here (the output was too long for your context). "
            "Narrow it down: read with offset/limit, grep for what you need, or pipe through head/tail …\n\n"
            % (len(text) - head - tail) + text[-tail:])


class Loops:
    """The same call with the same result again and again in one round: from the 3rd time the model is told to
    change course (small models repeat a failing step forever)."""
    AT = 3
    STOP = 5

    def __init__(self):
        self.last, self.count = None, 0
        self.err_last, self.err_count = None, 0

    def see(self, name, args, result):
        key = hashlib.sha1(json.dumps([name, args, result], sort_keys=True, default=str).encode()).hexdigest()
        self.count = self.count + 1 if key == self.last else 1
        self.last = key
        return self.count >= self.AT

    def see_error(self, name, err_text):
        sig = hashlib.sha1(json.dumps([name, extract_error_signature(err_text)], sort_keys=True, default=str).encode()).hexdigest()
        self.err_count = self.err_count + 1 if sig == self.err_last else 1
        self.err_last = sig
        return self.err_count >= self.STOP

    @staticmethod
    def note(n):
        return ("\n\n[glance] You made this exact call %d times in a row and got the same result each time. Repeating it "
                "will not change anything: read the result above, then do something different (another tool, other "
                "arguments, or another part of the task)." % n)


def extract_error_signature(text):
    """Stable signature for the primary error (for early-stop)."""
    e = extract_error(text)
    if not e:
        return str(text)[:200]
    return "|".join(str(e.get(k, "")) for k in ("kind", "file", "line", "message"))[:300]


def extract_error(text, max_lines=12):
    """Extract a structured primary error from compiler/test/lint output.

    Returns dict(kind,message,file,line,hint) or None.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    lines = [l.rstrip() for l in text.splitlines() if l.strip()]
    if not lines:
        return None
    # Python traceback / pytest
    m = re.search(r'File "([^"]+)", line (\d+).*?\n([A-Za-z_][\w\.]*(?:Error|Exception):[^\n]*)', text, re.S)
    if m:
        return {"kind": m.group(3).split(":",1)[0], "file": m.group(1), "line": int(m.group(2)), "message": m.group(3).strip(), "hint": ""}
    # generic file:line: message
    m = re.search(r'(?m)^([^\s:][^:]*?):(\d+)(?::\d+)?:\s*(.+)$', text)
    if m:
        msg = m.group(3).strip()
        kind = msg.split(":",1)[0] if ":" in msg else "error"
        hint = ""
        for l in lines:
            if l.lower().startswith("hint:") or "help:" in l.lower():
                hint = l.strip(); break
        return {"kind": kind.strip()[:80], "file": m.group(1), "line": int(m.group(2)), "message": msg[:300], "hint": hint[:200]}
    # rust-style error[E...]
    m = re.search(r'(?m)^error(?:\[(E\d+)\])?:\s*(.+)$', text)
    if m:
        line = None
        file = ""
        lm = re.search(r'(?m)^\s*--> ([^:]+):(\d+):\d+', text)
        if lm:
            file, line = lm.group(1), int(lm.group(2))
        return {"kind": m.group(1) or "error", "file": file, "line": line, "message": m.group(2).strip()[:300], "hint": ""}
    # fallback: first error-like line
    for l in lines[:max_lines]:
        if re.search(r'\b(error|failed|exception|traceback)\b', l, re.I):
            return {"kind": "error", "file": "", "line": None, "message": l[:300], "hint": ""}
    return None


def format_error(err):
    if not err:
        return ""
    parts = ["[glance] structured error:"]
    for k in ("kind","file","line","message","hint"):
        v = err.get(k)
        if v not in (None, "", []):
            parts.append(f"{k}: {v}")
    return "\n".join(parts)
