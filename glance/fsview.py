"""Folder listings for the whole-PC map (loaded one folder at a time as the user zooms in).

list_dir(path) -> {path, parent, entries: [{name, dir, size, n, link, net, virtual, protected, denied}], more}
  dir      a real directory (symlinks are shown as links, never followed)
  size     bytes, for files
  n        entries inside, for directories (counted up to COUNT_CAP; None when not counted)
  net / virtual   network or kernel filesystems: listed, never probed (a stale sshfs mount hangs any stat)
  protected       keys and secrets (tools.HIDDEN): shown, never opened
"""
import json
import os
import pathlib
import queue
import threading
import time

from glance import tools

LIMIT = 3000
COUNT_CAP = 1000
COUNT_DIRS = 400
VIRTUAL_FS = {"proc", "sysfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "securityfs", "debugfs", "tracefs", "bpf",
              "pstore", "efivarfs", "configfs", "fusectl", "mqueue", "hugetlbfs", "binfmt_misc", "rpc_pipefs", "nsfs"}
CACHE = pathlib.Path(os.path.expanduser("~/.cache/glance/sizes.json"))
_SIZES, _SIZES_LOCK, _JOBS, _QUEUED = {}, threading.Lock(), queue.LifoQueue(), set()
_STARTED = False
SKIP = ("/proc", "/sys", "/dev", "/run")
KEEP_DEPTH = 2
CACHE_MAX = 200_000


def _mounts():
    net, virtual = tools.net_mounts(), set()
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 2 and parts[2] in VIRTUAL_FS:
                    virtual.add(parts[1].replace("\\040", " "))
    except OSError as e:
        print(f"[fsview] mounts read failed: {e}", flush=True)
    return net, virtual


def _load_cache():
    try:
        if CACHE.stat().st_size > 50_000_000:
            return
        data = json.loads(CACHE.read_text())
        with _SIZES_LOCK:
            _SIZES.update(data)
    except (OSError, ValueError) as e:
        print(f"[fsview] cache load failed: {e}", flush=True)


def _save_cache():
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE.with_suffix(".tmp")
        with _SIZES_LOCK:
            snap = dict(_SIZES)
        if len(snap) > CACHE_MAX:
            snap = dict(sorted(snap.items(), key=lambda kv: kv[0].count("/"))[:CACHE_MAX])
        tmp.write_text(json.dumps(snap))
        tmp.replace(CACHE)
    except OSError as e:
        print(f"[fsview] cache save failed: {e}", flush=True)


def _measure(top, net, virtual):
    seen, totals = set(), {}
    base_depth = top.rstrip("/").count("/")

    def walk(d):
        if not os.path.isdir(d):
            return 0
        try:
            total = os.lstat(d).st_blocks * 512
        except OSError:
            total = 0
        try:
            with os.scandir(d) as it:
                for e in it:
                    full = os.path.join(d, e.name)
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if full in net or full in virtual or full.startswith(SKIP):
                            continue
                        total += walk(full)
                    else:
                        if st.st_nlink > 1:
                            key = (st.st_dev, st.st_ino)
                            if key in seen:
                                continue
                            if len(seen) < 500_000:
                                seen.add(key)
                        total += st.st_blocks * 512
        except OSError as e:
            print(f"[fsview] measure walk failed for {d}: {e}", flush=True)
        if d.count("/") - base_depth <= KEEP_DEPTH:
            totals[d] = total
        return total

    walk(top)
    with _SIZES_LOCK:
        _SIZES.update(totals)
    return totals.get(top, 0)


def _worker():
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
    except (OSError, AttributeError) as e:
        print(f"[fsview] setpriority failed: {e}", flush=True)
    last_save = time.time()
    _load_cache()
    while True:
        path = _JOBS.get()
        net, virtual = _mounts()
        if path not in _SIZES:
            _measure(path, net, virtual)
        with _SIZES_LOCK:
            _QUEUED.discard(path)
        if time.time() - last_save > 10 or _JOBS.empty():
            _save_cache()
            last_save = time.time()


def size_of(path):
    global _STARTED
    if not _STARTED:
        _STARTED = True
        threading.Thread(target=_worker, daemon=True, name="glance-du").start()
    with _SIZES_LOCK:
        known = _SIZES.get(path)
        if known is not None:
            return known
        if path not in _QUEUED:
            _QUEUED.add(path)
            _JOBS.put(path)
    return None


def forget(path):
    with _SIZES_LOCK:
        pre = path.rstrip("/") + "/"
        for k in [k for k in _SIZES if k == path or k.startswith(pre) or pre.startswith(k.rstrip("/") + "/")]:
            del _SIZES[k]


def _count(path):
    n = 0
    try:
        with os.scandir(path) as it:
            for _ in it:
                n += 1
                if n >= COUNT_CAP:
                    return n
    except OSError as err:
        print(f"[fsview] count failed for {path}: {err}", flush=True)
        return None
    return n


def list_dir(path, want=()):
    d = pathlib.Path(os.path.abspath(os.path.expanduser(path or "/")))
    net, virtual = _mounts()
    dstr = str(d)
    if dstr in net:
        raise tools.ToolError("%s is a network mount; not opened (it may be offline)" % d)
    d = d.resolve()
    dstr = str(d)
    if tools.is_hidden(d):
        raise tools.ToolError("%s is protected" % d)
    entries, counted, total = [], 0, 0
    want = set(want)
    in_virtual = dstr in virtual
    with os.scandir(dstr) as it:
        for e in it:
            total += 1
            if len(entries) >= LIMIT and e.name not in want:
                continue
            item = {"name": e.name}
            full = e.path
            try:
                if e.is_symlink():
                    item["link"] = True
                    if os.path.isfile(full) and os.access(full, os.X_OK):
                        item["exec"] = True
                elif full in net:
                    item.update(dir=True, net=True)
                elif e.is_dir(follow_symlinks=False):
                    item["dir"] = True
                    if in_virtual or full in virtual:
                        item["virtual"] = True
                    elif tools.is_hidden(pathlib.Path(full)):
                        item["protected"] = True
                    else:
                        if counted < COUNT_DIRS:
                            counted += 1
                            item["n"] = _count(full)
                            if item["n"] is None:
                                item["denied"] = True
                        denied = item.get("denied")
                        used = None if denied or full.startswith(SKIP) else size_of(full)
                        if used is None and not denied:
                            item["measuring"] = True
                        item["used"] = used if used is not None else 65536 * max(1, item.get("n") or 4)
                else:
                    st = e.stat(follow_symlinks=False)
                    item["size"] = st.st_size
                    item["used"] = st.st_blocks * 512
                    if tools.is_hidden(pathlib.Path(full)):
                        item["protected"] = True
                    elif st.st_mode & 0o111 and e.is_file(follow_symlinks=False):
                        item["exec"] = True
            except OSError:
                item["denied"] = True
            entries.append(item)
    entries.sort(key=lambda x: x["name"])
    return {"path": dstr, "parent": str(d.parent) if d != d.parent else None, "entries": entries,
            "more": max(0, total - len(entries)), "measuring": any(e.get("measuring") for e in entries)}
