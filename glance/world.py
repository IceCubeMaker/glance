"""The virtual "world" around the PC map: tailnet servers, local devices and GitHub repos.

list_world(path) -> {path, parent, entries: [...], more, measuring}, the same shape as fsview.list_dir.
Each source is a pure parse_<source>(text...) helper plus a thin command runner; results are cached
for 30 s (10 min for GitHub) so zooming in never waits on a slow command.
"""

import concurrent.futures
import json
import re
import socket
import subprocess
import threading
import time
import urllib.parse

from glance import tools

W = 1 << 30  # root tile weights
UNIT = 1 << 28  # weight of one device or non-empty device group
REPO_MIN = 1 << 26
TTL = 30
GH_TTL = 600
TIMEOUT = 4
MOUNT_PREFIX = ("/run/media/", "/media/", "/mnt/")
USB_MOUNTS = ("/dev/sd", "/dev/mmcblk", "/dev/nvme")

COMMANDS = {
    "tailscale": ["tailscale", "status", "--json"],
    "route": ["ip", "-j", "route", "show", "default"],
    "neigh": ["ip", "-j", "neigh", "show"],
    "printers_v": ["lpstat", "-v"],
    "printers_p": ["lpstat", "-p"],
    "bluetooth_paired": ["bluetoothctl", "devices", "Paired"],
    "bluetooth_connected": ["bluetoothctl", "devices", "Connected"],
    "usb": ["lsusb"],
    "github": [
        "gh",
        "repo",
        "list",
        "--limit",
        "300",
        "--json",
        "name,diskUsage,primaryLanguage,pushedAt,isPrivate,url",
    ],
}


def _str(v):
    return "" if v is None else str(v)


def _leaf(name, kind, online, address, detail, used=UNIT):
    """One device or repo tile, with all detail facts as strings."""
    return {
        "name": (name or "?").replace("/", "\u2215"),   # a "/" would split the tile's map path
        "used": used,
        "device": {
            "kind": kind,
            "online": bool(online),
            "address": address or "",
            "detail": {k: _str(v) for k, v in detail.items()},
        },
    }


def _language(v):
    return _str(v.get("name")) if isinstance(v, dict) else _str(v)


def _json_list(text):
    try:
        data = json.loads(text or "")
    except ValueError as e:
        print(f"[world] json list parse failed: {e}", flush=True)
        return None
    return data if isinstance(data, list) else None


def unique_names(entries):
    """Append " (2)", " (3)" ... to duplicate display names inside a folder."""
    used, out = set(), []
    for e in entries:
        name, n = e["name"], 2
        while name in used:
            name = "%s (%d)" % (e["name"], n)
            n += 1
        used.add(name)
        item = dict(e)
        item["name"] = name
        out.append(item)
    return out


# ---------- parsers (pure, so the tests can pass canned command output) ----------


def parse_tailscale(text):
    """Tailnet peers except this machine: linux peers are servers, others are devices."""
    try:
        data = json.loads(text or "")
    except ValueError as e:
        print(f"[world] tailscale parse failed: {e}", flush=True)
        return []
    if not isinstance(data, dict) or not isinstance(data.get("Peer"), dict):
        return []
    me = data.get("Self") or {}
    ids = {_str(me.get(k)) for k in ("ID", "HostName", "DNSName") if me.get(k)}
    my_ips = set(me.get("TailscaleIPs") or [])
    entries = []
    for p in data["Peer"].values():
        if not isinstance(p, dict):
            continue
        if any(
            _str(p.get(k)) in ids for k in ("ID", "HostName", "DNSName") if p.get(k)
        ):
            continue
        ips = p.get("TailscaleIPs") or []
        if set(ips) & my_ips:
            continue
        os_ = _str(p.get("OS"))
        dns = _str(p.get("DNSName")).rstrip(".")
        online = bool(p.get("Online"))
        detail = {"os": os_, "dns": dns}
        if not online:
            detail["last_seen"] = _str(p.get("LastSeen"))
        entries.append(
            _leaf(
                _str(p.get("HostName")) or dns or "peer",
                "server" if os_.lower() == "linux" else "tailnet",
                online,
                ips[0] if ips else "",
                detail,
            )
        )
    return entries


def parse_network(route_text, neigh_text, skip=()):
    """Default-gateway router first, then reachable LAN neighbours on the same interface."""
    routes = _json_list(route_text)
    neighs = _json_list(neigh_text)
    if not routes or not isinstance(routes[0], dict) or neighs is None:
        return []
    gw, dev = _str(routes[0].get("gateway")), _str(routes[0].get("dev"))
    blocked = {str(ip) for ip in skip}
    router, lan = None, []
    for n in neighs:
        if not isinstance(n, dict) or _str(n.get("dev")) != dev:
            continue
        dst = _str(n.get("dst"))
        if not dst or dst.lower().startswith("fe80:") or dst in blocked:
            continue
        state = n.get("state") or []
        if isinstance(state, str):
            state = [state]
        bad = any(_str(s).upper() in ("FAILED", "INCOMPLETE") for s in state)
        detail = {"mac": _str(n.get("lladdr")), "dev": dev}
        if dst == gw:
            router = _leaf("router " + dst, "router", not bad, dst, detail)
        elif n.get("lladdr") and not bad:
            lan.append(_leaf(dst, "lan", True, dst, detail))
    return ([router] if router else []) + lan


def _uri_host(uri):
    """Host part of a printer URI; local usb/file queues have no network address."""
    if uri.lower().startswith(("usb:", "file:", "cups-pdf:", "dnssd:")):
        return ""
    try:
        return urllib.parse.urlsplit(uri).hostname or ""
    except ValueError as err:
        print(f"[world] bad printer uri {uri!r}: {err}", flush=True)
        return ""


def parse_printers(v_text, p_text):
    """CUPS queues from `lpstat -v` with the state from `lpstat -p`."""
    states = {}
    for line in (p_text or "").splitlines():
        m = re.match(r"^printer\s+(\S+)\s+(.*)$", line.strip())
        if m:
            rest = m.group(2)
            states[m.group(1)] = (
                "disabled"
                if "disabled" in rest
                else "printing"
                if "printing" in rest
                else "idle"
                if "idle" in rest
                else "unknown"
            )
    entries = []
    for line in (v_text or "").splitlines():
        m = re.match(r"^device for\s+(\S+):\s*(\S+)", line.strip())
        if not m:
            continue
        queue, uri = m.group(1), m.group(2)
        state = states.get(queue, "unknown")
        entries.append(
            _leaf(
                queue,
                "printer",
                queue in states and state != "disabled",
                _uri_host(uri),
                {"uri": uri, "state": state},
            )
        )
    return entries


def parse_bluetooth(paired_text, connected_text):
    """All paired and connected bluetooth devices, online when connected."""

    def macs(text):
        out = {}
        for line in (text or "").splitlines():
            m = re.match(r"^Device\s+(\S+)\s+(.+)$", line.strip())
            if m:
                out[m.group(1)] = m.group(2).strip()
        return out

    paired, connected = macs(paired_text), macs(connected_text)
    entries = []
    for mac in dict.fromkeys(list(paired) + list(connected)):
        entries.append(
            _leaf(
                connected.get(mac) or paired.get(mac),
                "bluetooth",
                mac in connected,
                mac,
                {
                    "paired": "yes" if mac in paired else "no",
                    "connected": "yes" if mac in connected else "no",
                },
            )
        )
    return entries


def parse_usb(lsusb_text, mounts_text):
    """USB devices from lsusb plus mounted removable drives from /proc/mounts."""
    entries = []
    for line in (lsusb_text or "").splitlines():
        m = re.match(r"^Bus\s+(\S+)\s+Device\s+\S+:\s+ID\s+(\S+)\s+(.*)$", line.strip())
        if not m:
            continue
        bus, usb_id, desc = m.group(1), m.group(2), m.group(3).strip()
        if not desc or "hub" in desc.lower() or "linux foundation" in desc.lower():
            continue
        entries.append(_leaf(desc, "usb", True, "", {"id": usb_id, "bus": bus}))
    for line in (mounts_text or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        dev, mp = parts[0], parts[1].replace("\\040", " ")
        if not dev.startswith(USB_MOUNTS) or not mp.startswith(MOUNT_PREFIX):
            continue
        name = mp.rstrip("/").rsplit("/", 1)[-1]
        entries.append(_leaf(name, "drive", True, "", {"mount": mp, "dev": dev}))
    return entries


def parse_github(text):
    """Repositories of the logged-in user from `gh repo list`."""
    repos = _json_list(text)
    if repos is None:
        return []
    entries = []
    for r in repos:
        if not isinstance(r, dict) or not _str(r.get("name")):
            continue
        try:
            kb = max(0, int(r.get("diskUsage") or 0))
        except (TypeError, ValueError):
            kb = 0
        entries.append(
            _leaf(
                _str(r.get("name")),
                "repo",
                True,
                "",
                {
                    "language": _language(r.get("primaryLanguage")),
                    "pushed": _str(r.get("pushedAt")),
                    "private": "yes" if r.get("isPrivate") else "no",
                    "url": _str(r.get("url")),
                },
                max(REPO_MIN, kb * 1024 * 64),
            )
        )
        entries[-1]["dir"] = True   # zooming in lists its files from GitHub (glance/ghrepos.py)
    return entries


# ---------- runners, cache and listings ----------


def _run(cmd):
    try:
        r = subprocess.run(cmd, timeout=TIMEOUT, capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, ValueError) as err:
        print(f"[world] command failed {cmd!r}: {err}", flush=True)
        return ""


def _runs(*cmds):
    """Run the commands of one composite source together, each capped at TIMEOUT."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(cmds))) as pool:
        return list(pool.map(_run, cmds))


def _mounts_text():
    try:
        with open("/proc/mounts") as f:
            return f.read()
    except OSError as err:
        print(f"[world] mounts read failed: {err}", flush=True)
        return ""


def _tailnet_ips():
    return {
        e["device"]["address"] for e in _cached("tailscale") if e["device"]["address"]
    }


def _network():
    route, neigh = _runs(COMMANDS["route"], COMMANDS["neigh"])
    return parse_network(route, neigh, _tailnet_ips())


def _answers(host, port):
    try:
        socket.create_connection((host, port), timeout=1).close()
        return True
    except OSError as err:
        print(f"[world] {host}:{port} not reachable: {err}", flush=True)
        return False


def _printers():
    """CUPS says whether a queue is enabled; a network printer is online only when it also answers."""
    v, p = _runs(COMMANDS["printers_v"], COMMANDS["printers_p"])
    entries = parse_printers(v, p)
    for e in entries:
        dv = e["device"]
        if dv["address"] and dv["online"]:
            u = urllib.parse.urlsplit(dv["detail"]["uri"])
            try:
                port = u.port or (9100 if u.scheme == "socket" else 515 if u.scheme == "lpd" else 631)
            except ValueError:
                port = 631
            dv["online"] = _answers(dv["address"], port)
            dv["detail"]["answers"] = "yes" if dv["online"] else "no (not on this network?)"
    return entries


def _bluetooth():
    paired, connected = _runs(
        COMMANDS["bluetooth_paired"], COMMANDS["bluetooth_connected"]
    )
    return parse_bluetooth(paired, connected)


SOURCES = {
    "tailscale": lambda: parse_tailscale(_run(COMMANDS["tailscale"])),
    "network": _network,
    "printers": _printers,
    "bluetooth": _bluetooth,
    "usb": lambda: parse_usb(_run(COMMANDS["usb"]), _mounts_text()),
    "github": lambda: parse_github(_run(COMMANDS["github"])),
}

_CACHE, _LOCK, _SOURCE_LOCKS = {}, threading.Lock(), {}


def _cached(name):
    """Cached entries for one source; a slow or missing command just yields []."""
    now = time.monotonic()
    with _LOCK:
        hit = _CACHE.get(name)
        if hit and now - hit[0] < (GH_TTL if name == "github" else TTL):
            return hit[1]
        lock = _SOURCE_LOCKS.setdefault(name, threading.Lock())
    with lock:
        now = time.monotonic()
        with _LOCK:
            hit = _CACHE.get(name)
            if hit and now - hit[0] < (GH_TTL if name == "github" else TTL):
                return hit[1]
        try:
            entries = unique_names(SOURCES[name]())
        except Exception:
            entries = []
        with _LOCK:
            _CACHE[name] = (now, entries)
        return entries


def _load(*names):
    """Fetch the sources needed by one listing in parallel threads."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(names))) as pool:
        return dict(zip(names, pool.map(_cached, names)))


def _result(path, parent, entries):
    return {
        "path": path,
        "parent": parent,
        "entries": entries,
        "more": 0,
        "measuring": False,
    }


def _devices(data):
    return [
        ("network", data["network"]),
        ("tailnet", [e for e in data["tailscale"] if e["device"]["kind"] == "tailnet"]),
        ("printers", data["printers"]),
        ("bluetooth", data["bluetooth"]),
        ("usb", data["usb"]),
    ]


def ssh_host(entry):
    """The name ssh reaches a tailnet server by: the first label of its MagicDNS name (e.g. myserver)."""
    d = entry["device"]["detail"]
    return (d.get("dns") or entry["name"]).split(".")[0].lower()


def _servers(entries):
    """Online servers that answer over ssh become folders: zooming in lists their files (glance/remote.py)."""
    from glance import remote
    online = [e for e in entries if e["device"]["online"]]
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(online))) as pool:
        ok = dict(zip([id(e) for e in online], pool.map(lambda e: remote.reachable(ssh_host(e)), online)))
    out = [dict(e, device=dict(e["device"], detail=dict(e["device"]["detail"]))) for e in entries]   # cached: copy
    for e, orig in zip(out, entries):
        if ok.get(id(orig)):
            e["dir"] = True
            e["device"]["detail"]["ssh"] = ssh_host(orig)
        elif orig["device"]["online"]:
            e["device"]["detail"]["ssh"] = "does not answer over ssh"
    return out


def server_host(name):
    """ssh host for the server tile called `name` (None when it is not a reachable server)."""
    for e in _servers([x for x in _cached("tailscale") if x["device"]["kind"] == "server"]):
        if e["name"] == name and e.get("dir"):
            return e["device"]["detail"]["ssh"]
    return None


def list_world(path):
    """Listings for the virtual areas of the map; raises ToolError for unknown paths."""
    if path == "@":
        return _result(
            path,
            None,
            [
                {
                    "name": "This PC",
                    "path": "/",
                    "dir": True,
                    "used": 50 * W,
                    "area": "pc",
                },
                {"name": "servers", "dir": True, "used": 20 * W, "area": "servers"},
                {"name": "devices", "dir": True, "used": 18 * W, "area": "devices"},
                {"name": "github", "dir": True, "used": 12 * W, "area": "github"},
            ],
        )
    if path == "@/servers":
        data = _load("tailscale")
        return _result(path, "@", _servers([e for e in data["tailscale"] if e["device"]["kind"] == "server"]))
    if path == "@/devices":
        data = _load("tailscale", "network", "printers", "bluetooth", "usb")
        return _result(
            path,
            "@",
            [
                {"name": name, "dir": True, "used": max(1, len(items)) * UNIT}
                for name, items in _devices(data)
                if items
            ],
        )
    if path == "@/devices/network":
        return _result(path, "@/devices", _load("tailscale", "network")["network"])
    if path == "@/devices/tailnet":
        data = _load("tailscale")
        return _result(
            path,
            "@/devices",
            [e for e in data["tailscale"] if e["device"]["kind"] == "tailnet"],
        )
    if path == "@/devices/printers":
        return _result(path, "@/devices", _load("printers")["printers"])
    if path == "@/devices/bluetooth":
        return _result(path, "@/devices", _load("bluetooth")["bluetooth"])
    if path == "@/devices/usb":
        return _result(path, "@/devices", _load("usb")["usb"])
    if path == "@/github":
        return _result(path, "@", _load("github")["github"])
    raise tools.ToolError("unknown world path: %s" % path)
