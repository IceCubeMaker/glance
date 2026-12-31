"""Standalone remote folder lister, piped to `python3 -I -` over ssh.

No glance imports. main(args) prints one JSON object to stdout:
{"ok": <listing>} or {"err": [code, "message"]}.
"""
import json
import os
import pathlib
import stat
import sys

LIMIT = 3000
COUNT_CAP = 10000
COUNT_DIRS = 400
NET_FS = {"autofs", "nfs", "nfs4", "cifs", "smb3", "smbfs", "sshfs", "9p", "davfs"}
VIRTUAL_ROOTS = ("/proc", "/sys", "/dev", "/run")
HIDDEN_DIRS = ["~/.ssh", "~/.gnupg", "~/.password-store", "~/.aws", "~/.config/gh",
               "~/.local/share/opencode", "~/.config/glance", "~/.config/age",
               "~/.local/share/keyrings", "/etc/nixos/secrets"]
HIDDEN_FILES = ["~/.netrc", "~/.git-credentials", "~/.claude.json"]


def _hidden_paths():
    return ([pathlib.Path(os.path.expanduser(d)) for d in HIDDEN_DIRS],
            [pathlib.Path(os.path.expanduser(f)) for f in HIDDEN_FILES])


_HIDDEN_DIRS, _HIDDEN_FILES = _hidden_paths()


def _inside(path, parent):
    return path == parent or parent in path.parents


def _is_hidden(path):
    p = pathlib.Path(path)
    return (any(_inside(p, d) for d in _HIDDEN_DIRS) or
            any(p == f for f in _HIDDEN_FILES))


def _mounts():
    net = set()
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mnt = parts[1].replace("\\040", " ")
                fstype = parts[2]
                if fstype in NET_FS or fstype.startswith("fuse"):
                    net.add(mnt)
    except OSError as e:
        msg = f"[remote_list] mounts read failed: {e}"
        print(msg, flush=True)
    return net


def _on_net(path, net):
    return any(path == m or path.startswith(m + "/") for m in net)


def _is_virtual(path):
    for root in VIRTUAL_ROOTS:
        if path == root or path.startswith(root + os.sep):
            return True
    return False


def _count(path):
    n = 0
    try:
        with os.scandir(path) as it:
            for _ in it:
                n += 1
                if n >= COUNT_CAP:
                    return n
    except OSError as e:
        print(f"[remote_list] scandir failed: {e}", flush=True)
        return None
    return n


def list_dir(path, want=()):
    path = os.path.abspath(os.path.expanduser(path or "/"))
    net = _mounts()
    if _on_net(path, net):
        return {"err": [403, "no permission"]}
    path = os.path.realpath(path)
    if _is_hidden(path):
        return {"err": [403, "no permission"]}
    try:
        st = os.lstat(path)
    except PermissionError:
        return {"err": [403, "no permission"]}
    except OSError as e:
        return {"err": [404, e.strerror or "not found"]}
    if not stat.S_ISDIR(st.st_mode):
        return {"err": [404, "not a directory"]}
    want = set(want or ())
    entries = []
    total = 0
    counted = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                total += 1
                name = e.name
                if len(entries) >= LIMIT and name not in want:
                    continue
                full = os.path.join(path, name)
                item = {"name": name}
                try:
                    if e.is_symlink():
                        item["link"] = True
                        if _is_hidden(full):
                            item["protected"] = True
                    elif e.is_dir(follow_symlinks=False):
                        item["dir"] = True
                        if _on_net(full, net):
                            item["net"] = True
                        elif _is_virtual(full):
                            item["virtual"] = True
                        elif _is_hidden(full):
                            item["protected"] = True
                        else:
                            if counted < COUNT_DIRS:
                                counted += 1
                                n = _count(full)
                                if n is None:
                                    item["denied"] = True
                                    item["used"] = 65536 * 4
                                else:
                                    item["n"] = n
                                    item["used"] = 65536 * max(1, n)
                            else:
                                # not counted but still give estimate (unknown n)
                                item["used"] = 65536 * 4
                    else:
                        st = e.stat(follow_symlinks=False)
                        item["size"] = st.st_size
                        item["used"] = st.st_blocks * 512
                        if _is_hidden(full):
                            item["protected"] = True
                except OSError:
                    item["denied"] = True
                entries.append(item)
    except PermissionError:
        return {"err": [403, "no permission"]}
    except OSError as e:
        return {"err": [404, e.strerror or "not found"]}
    entries.sort(key=lambda x: x["name"])
    parent = os.path.dirname(path)
    if parent == path:
        parent = None
    return {"ok": {"path": path, "parent": parent, "entries": entries,
                   "more": max(0, total - len(entries)), "measuring": False}}


def main(args):
    path = args.get("path", "/")
    want = args.get("want", [])
    try:
        result = list_dir(path, want)
    except PermissionError:
        result = {"err": [403, "no permission"]}
    except (FileNotFoundError, NotADirectoryError) as e:
        result = {"err": [404, e.strerror or "not found"]}
    except OSError as e:
        result = {"err": [404, e.strerror or "not found"]}
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__" and "ARGS" in globals():
    # When run as a script with ARGS injected by remote.py.
    main(ARGS)
