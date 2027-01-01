"""File preview helpers for glance's zoomed-in file view.

kind_of(path) -> "text" | "image" | "svg" | "model" | "pdf" | "video" | "audio" | "font" | "office" | "binary"
check(path) raises ToolError for protected, network-mounted, non-file, or too-large paths.
text_preview(path, max_bytes=65536, max_lines=400) -> {kind, lines, truncated, size}
marks(path, events) -> [{session, lines}] line numbers changed by agent writes.
thumbnail(path, max_px=800) -> cached PNG path for a visual preview.
raw_ok(path) -> True when the browser can show the bytes directly.
"""
import hashlib
import os
import pathlib
import re
import subprocess
import tempfile
import threading

from glance import events, tools

MAX_SIZE = 200 * 1024 * 1024
SNIFF = 8192
OFFICE_LOCK = threading.Lock()

KINDS = {
    "image": {"png", "jpg", "jpeg", "gif", "webp", "bmp", "ico", "avif"},
    "svg": {"svg"},
    "model": {"stl", "obj", "ply", "gltf", "glb"},
    "pdf": {"pdf"},
    "video": {"mp4", "mkv", "webm", "mov", "avi", "m4v"},
    "audio": {"mp3", "ogg", "opus", "flac", "wav", "m4a"},
    "font": {"ttf", "otf", "woff", "woff2"},
    "office": {"docx", "doc", "odt", "xlsx", "xls", "ods", "pptx", "ppt", "odp", "rtf"},
}
EXT_KIND = {ext: kind for kind, exts in KINDS.items() for ext in exts}


def _real(path):
    return os.path.realpath(path)


def _under_mount(path, mounts):
    p = os.path.abspath(path)
    for mount in mounts:
        abs_mount = os.path.abspath(mount)
        if p == abs_mount or p.startswith(abs_mount.rstrip("/") + "/"):
            return True
    return False


def _is_text_sample(data):
    if b"\x00" in data:
        return False
    if not data:
        return True
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        return e.start > 0 and e.end == len(data)


def kind_of(path):
    ext = pathlib.Path(path).suffix.lower().lstrip(".")
    if ext in EXT_KIND:
        return EXT_KIND[ext]
    try:
        with open(path, "rb") as f:
            data = f.read(SNIFF)
    except OSError:
        return "binary"
    if not data:
        return "text"
    return "text" if _is_text_sample(data) else "binary"


def check(path):
    p = pathlib.Path(os.path.abspath(path))
    mounts = tools.net_mounts()
    if _under_mount(str(p), mounts):
        raise tools.ToolError("refusing to preview a network path: %s" % path)
    real = _real(path)
    rp = pathlib.Path(real)
    for candidate in (p, rp):
        if tools.is_hidden(candidate):
            raise tools.ToolError("refusing to preview a protected path: %s" % path)
    for candidate in (str(p), real):
        if _under_mount(candidate, mounts):
            raise tools.ToolError("refusing to preview a network path: %s" % path)
    if not os.path.isfile(real):
        raise tools.ToolError("not a regular file: %s" % path)
    try:
        size = os.path.getsize(real)
    except OSError as e:
        raise tools.ToolError("cannot stat %s: %s" % (path, e))
    if size > MAX_SIZE:
        raise tools.ToolError("file too large to preview: %s" % path)
    return real


def text_preview(path, max_bytes=65536, max_lines=400):
    real = check(path)
    size = os.path.getsize(real)
    with open(real, "rb") as f:
        data = f.read(max_bytes)
    truncated = size > max_bytes
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    out = []
    for raw_line in lines:
        line = raw_line.expandtabs(4)
        if len(line) > 400:
            line = line[:400]
            truncated = True
        out.append(line)
    return {"kind": "text", "lines": out, "truncated": truncated, "size": size}


def _event_target(ev):
    target = ev.get("target")
    if not isinstance(target, str) or not target:
        return None
    if os.path.isabs(target):
        return os.path.abspath(target)
    root = (ev.get("data") or {}).get("root")
    if not isinstance(root, str) or not root:
        return None
    return os.path.abspath(os.path.join(root, target))


def _parse_hunk_new_lines(diff):
    line_no = None
    for line in diff.splitlines():
        m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            line_no = int(m.group(1))
            continue
        if line_no is None:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            yield line_no
            line_no += 1
        elif line.startswith("-") and not line.startswith("---"):
            continue
        elif line.startswith(" ") or line == "":
            line_no += 1
        elif line.startswith("\\"):
            continue


def marks(path, events_list):
    wanted = os.path.abspath(path)
    starts = {}
    for ev in events_list or []:
        if ev.get("kind") == "write" and ev.get("phase") == "start" and ev.get("session") and ev.get("id"):
            target = _event_target(ev)
            if target:
                starts[(ev["session"], ev["id"])] = target
    line_owner = {}
    for ev in events_list or []:
        if ev.get("kind") != "write" or ev.get("phase") != "end" or ev.get("exit") != 0:
            continue
        sid = ev.get("session")
        data = ev.get("data") or {}
        target = os.path.abspath(data["path"]) if isinstance(data.get("path"), str) else starts.get((sid, ev.get("id")))
        if target != wanted:
            continue
        diff = data.get("diff")
        if not isinstance(diff, str) or not diff:
            continue
        try:
            for n in _parse_hunk_new_lines(diff):
                if isinstance(n, int) and n > 0:
                    line_owner[n] = sid
        except Exception:
            continue
    by_session = {}
    for line, sid in line_owner.items():
        by_session.setdefault(sid, set()).add(line)
    ordered, seen = [], set()
    for ev in events_list or []:
        if ev.get("kind") != "write" or ev.get("phase") != "end":
            continue
        sid = ev.get("session")
        if sid in by_session and sid not in seen:
            ordered.append(sid)
            seen.add(sid)
    out = []
    for sid in ordered:
        lines = sorted(by_session.get(sid, ()))
        if lines:
            out.append({"session": sid, "lines": lines})
    for sid, lines in by_session.items():
        if sid not in seen and lines:
            out.append({"session": sid, "lines": sorted(lines)})
    return out


def _thumb_dir():
    d = events.state_dir() / "thumbs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cache_key(path):
    real = _real(path)
    st = os.stat(real)
    raw = "%s\n%s\n%s" % (real, st.st_mtime_ns, st.st_size)
    return hashlib.sha1(raw.encode()).hexdigest()


def _run(cmd, timeout=25):
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout)
    except FileNotFoundError:
        raise tools.ToolError("preview tool missing: %s" % cmd[0])
    except subprocess.TimeoutExpired:
        raise tools.ToolError("preview command timed out: %s" % cmd[0])


def _check_ok(proc, out):
    if proc.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
        err = (proc.stderr or b"").decode(errors="replace").strip()
        raise tools.ToolError("preview failed: %s" % (err or proc.returncode))


def _tmp_out(thumbs, suffix=".png"):
    fd, name = tempfile.mkstemp(prefix=".tmp-", suffix=suffix, dir=str(thumbs))
    os.close(fd)
    return name


def _magick():
    return "magick"


def _unlink(path):
    try:
        if path and os.path.exists(path):
            os.unlink(path)
    except Exception as err:
        print(f"[preview] cleanup failed for {path}: {err}", flush=True)


def _rmdir(path):
    try:
        for n in os.listdir(path):
            os.unlink(os.path.join(path, n))
        os.rmdir(path)
    except Exception as err:
        print(f"[preview] office temp cleanup failed: {err}", flush=True)


def _pdf_to_png(pdf, out, max_px):
    base = out[:-4]
    proc = _run(["pdftoppm", "-png", "-f", "1", "-l", "1", "-scale-to", str(max_px), "-singlefile", pdf, base])
    produced = base + ".png"
    if proc.returncode != 0 or not os.path.exists(produced) or os.path.getsize(produced) == 0:
        err = (proc.stderr or b"").decode(errors="replace").strip()
        raise tools.ToolError("preview failed: %s" % (err or proc.returncode))
    os.replace(produced, out)


def _office_to_pdf(path, thumbs):
    with OFFICE_LOCK:
        tmpdir = tempfile.mkdtemp(prefix="office-", dir=str(thumbs))
        try:
            env = os.environ.copy()
            env["HOME"] = tmpdir
            proc = _run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", tmpdir, path], timeout=60)
            pdfs = [os.path.join(tmpdir, n) for n in os.listdir(tmpdir) if n.lower().endswith(".pdf")]
            if proc.returncode != 0 or not pdfs:
                err = (proc.stderr or b"").decode(errors="replace").strip()
                raise tools.ToolError("office preview failed: %s" % (err or proc.returncode))
            pdfs.sort()
            return pdfs[0], tmpdir
        except Exception:
            _rmdir(tmpdir)
            raise


def thumbnail(path, max_px=800):
    real = check(path)
    kind = kind_of(real)
    thumbs = _thumb_dir()
    out = thumbs / (_cache_key(real) + ".png")
    if out.exists() and out.stat().st_size > 0:
        return str(out)

    tmp = _tmp_out(thumbs, ".png")
    try:
        if kind in ("image", "svg"):
            cmd = [_magick()]
            if kind == "svg":
                cmd += ["-background", "none"]
            cmd += [real + "[0]", "-thumbnail", "%dx%d>" % (max_px, max_px), "png:" + tmp]
            _check_ok(_run(cmd), tmp)
        elif kind == "pdf":
            _pdf_to_png(real, tmp, max_px)
        elif kind == "video":
            vf = "scale='min(%d,iw)':-2" % max_px
            cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", "3", "-i", real, "-frames:v", "1", "-vf", vf, "-y", tmp]
            proc = _run(cmd)
            if proc.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
                fallback = cmd.copy()
                fallback[5] = "0"
                proc = _run(fallback)
            _check_ok(proc, tmp)
        elif kind == "audio":
            _check_ok(_run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", real,
                            "-filter_complex", "showwavespic=s=%dx%d:colors=#d8c2bd" % (max_px, max(1, max_px // 4)),
                            "-frames:v", "1", "-y", tmp]), tmp)
        elif kind == "font":
            _check_ok(_run([_magick(), "-size", "%dx%d" % (max_px, max(1, max_px // 2)), "xc:none",
                            "-font", real, "-fill", "#f1dfda", "-pointsize", str(max(8, max_px // 12)),
                            "-gravity", "center", "-annotate", "0", "Aa Bb Cc 123", tmp]), tmp)
        elif kind == "office":
            pdf, tmpdir = _office_to_pdf(real, thumbs)
            try:
                _pdf_to_png(pdf, tmp, max_px)
            finally:
                _rmdir(tmpdir)
        else:
            raise tools.ToolError("cannot show this file")
        os.replace(tmp, str(out))
        return str(out)
    except Exception:
        _unlink(tmp)
        raise


def raw_ok(path):
    return kind_of(path) in ("image", "model")
