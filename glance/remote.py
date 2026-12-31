"""Run remote_list.py on a server over ssh (no sshfs)."""
import json
import os
import re
import subprocess
import threading
import time

from glance import events, tools

HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _reach_state():
    try:
        return _reach_state.lock, _reach_state.cache
    except AttributeError:
        _reach_state.lock = threading.Lock()
        _reach_state.cache = {}
        return _reach_state.lock, _reach_state.cache


class RemoteError(Exception):
    """Error from a remote listing."""
    def __init__(self, code, msg):
        self.code = code
        super().__init__(msg)


def _ssh_dir():
    d = events.state_dir() / "ssh"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError as e:
        msg = f"[remote] chmod failed: {e}"
        print(msg, flush=True)
    return d


def ssh_base(host):
    """Build ssh command base for a validated host name."""
    if not isinstance(host, str) or not HOST_RE.match(host):
        raise tools.ToolError("bad host name")
    ctl = str(_ssh_dir() / "%C")
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
            "-o", "ControlMaster=auto", "-o", "ControlPath=" + ctl,
            "-o", "ControlPersist=300", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2", host]


def run_python(host, program, timeout=8):
    """Pipe a python program to python3 -I - on host; return stdout."""
    cmd = ssh_base(host) + ["python3", "-I", "-"]
    try:
        r = subprocess.run(cmd, input=program, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise tools.ToolError("%s did not answer" % host)
    except FileNotFoundError:
        raise tools.ToolError("ssh not found")
    except OSError as e:
        raise tools.ToolError("ssh failed: %s" % e)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "ssh failed").strip().splitlines()
        detail = msg[0] if msg else "ssh failed"
        raise tools.ToolError(detail)
    return r.stdout


def reachable(host, timeout=6):
    """Check if host is reachable over ssh, cached 60s per host."""
    now = time.monotonic()
    lock, cache = _reach_state()
    with lock:
        cached = cache.get(host)
        if cached and (now - cached[0]) < 60:
            return cached[1]
    ok = False
    try:
        cmd = ssh_base(host) + ["true"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        ok = r.returncode == 0
    except Exception:
        ok = False
    with lock:
        cache[host] = (now, ok)
    return ok


def _program_source():
    path = os.path.join(os.path.dirname(__file__), "remote_list.py")
    with open(path) as f:
        return f.read()


_PROGRAM = None
_PROGRAM_LOCK = threading.Lock()


def _get_program():
    global _PROGRAM
    with _PROGRAM_LOCK:
        if _PROGRAM is None:
            _PROGRAM = _program_source()
        return _PROGRAM


def list_dir(host, path, want=(), timeout=8):
    """List a directory on a remote host via ssh+python."""
    args = {"path": path, "want": list(want)}
    program = _get_program() + "\nARGS = " + json.dumps(args) + "\nmain(ARGS)\n"
    out = run_python(host, program, timeout=timeout)
    try:
        data = json.loads(out)
    except Exception:
        raise RemoteError(502, "bad answer from %s" % host)
    if isinstance(data, dict) and "err" in data:
        err = data["err"]
        code = err[0] if isinstance(err, list) and err else 502
        msg = err[1] if isinstance(err, list) and len(err) > 1 else "remote error"
        raise RemoteError(int(code), str(msg))
    if not isinstance(data, dict) or "ok" not in data:
        raise RemoteError(502, "bad answer from %s" % host)
    return data["ok"]


def split_path(p):
    """Parse '@/servers/<name>/<abs path...>' into (host, path)."""
    if not isinstance(p, str):
        return None
    prefix = "@/servers/"
    if not p.startswith(prefix):
        return None
    rest = p[len(prefix):]
    if not rest:
        return None
    if "/" in rest:
        name, tail = rest.split("/", 1)
        path = "/" + tail
    else:
        name, path = rest, "/"
    if not name:
        return None
    return (name, path)
