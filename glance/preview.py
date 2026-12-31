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
        # allow a cut multibyte char only at the very end
        return e.start > 0 and e.end == len(data)


def kind_of(path):
    """Return the preview kind for path, by extension then by sniffing bytes."""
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
    """Raise ToolError if path must not be previewed."""
    p = pathlib.Path(os.path.abspath(path))
    mounts = tools.net_mounts()
    if _under_mount(str(p), mounts):   # before realpath: resolving inside a stale sshfs mount hangs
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
    """Return a bounded text preview of path."""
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
    # yields new-file line numbers for added lines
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
        if line.startswith(" ") or line == "":
            line_no += 1
        elif line.startswith("\\"):
            continue
        # unknown line in hunk; keep going cautiously
        continue


def marks(path, events_list):
    """Return per-session changed line numbers for path from write events."""
    wanted = os.path.abspath(path)
    starts = {}
    for ev in events_list or []:
        if ev.get("kind") != "write":
            continue
        phase = ev.get("phase")
        sid = ev.get("session")
        eid = ev.get("id")
        if phase == "start" and sid and eid:
            target = _event_target(ev)
            if target:
                starts[(sid, eid)] = target
    line_owner = {}
    for ev in events_list or []:
        if ev.get("kind") != "write" or ev.get("phase") != "end":
            continue
        sid = ev.get("session")
        eid = ev.get("id")
        if ev.get("exit") != 0:
            continue
        data = ev.get("data") or {}
        # writes record their absolute path; older events only a target relative to the project root
        target = os.path.abspath(data["path"]) if isinstance(data.get("path"), str) else starts.get((sid, eid))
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
    out = []
    seen = set()
    # preserve order of sessions as they last appeared in line ownership scan
    ordered = []
    for ev in events_list or []:
        sid = ev.get("session")
        if sid in by_session and sid not in seen:
            # only include if it still owns any lines
            pass
    # build in deterministic order: sessions by first time they own a line in end-event order
    for ev in events_list or []:
        if ev.get("kind") != "write" or ev.get("phase") != "end":
            continue
        sid = ev.get("session")
        if sid in by_session and sid not in seen:
            ordered.append(sid)
            seen.add(sid)
    for sid in ordered:
        lines = sorted(by_session.get(sid, ()))
        if lines:
            out.append({"session": sid, "lines": lines})
    # include any sessions not seen in end-order but present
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
    except FileNotFoundError as e:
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
    # prefer magick, fall back to convert for image; caller uses magick name
    return "magick"


def _office_to_pdf(path, thumbs):
    with OFFICE_LOCK:
        tmpdir = tempfile.mkdtemp(prefix="office-", dir=str(thumbs))
        try:
            env = os.environ.copy()
            env["HOME"] = tmpdir
            cmd = ["soffice", "--headless", "--convert-to", "pdf", "--outdir", tmpdir, path]
            proc = _run(cmd, timeout=60)
            pdfs = [os.path.join(tmpdir, n) for n in os.listdir(tmpdir) if n.lower().endswith(".pdf")]
            if proc.returncode != 0 or not pdfs:
                err = (proc.stderr or b"").decode(errors="replace").strip()
                raise tools.ToolError("office preview failed: %s" % (err or proc.returncode))
            pdfs.sort()
            return pdfs[0], tmpdir
        except Exception:
            # cleanup tempdir on failure
            try:
                for n in os.listdir(tmpdir):
                    os.unlink(os.path.join(tmpdir, n))
                os.rmdir(tmpdir)
            except Exception as err:
                print(f"[preview] office temp cleanup failed: {err}", flush=True)
            raise


def thumbnail(path, max_px=800):
    """Return path to a cached PNG thumbnail for path, or raise ToolError."""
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
            proc = _run(cmd)
            _check_ok(proc, tmp)
        elif kind == "pdf":
            base = tmp[:-4]  # pdftoppm adds .png
            # pdftoppm writes <base>.png when -singlefile
            cmd = ["pdftoppm", "-png", "-f", "1", "-l", "1", "-scale-to", str(max_px),
                   "-singlefile", real, base]
            proc = _run(cmd)
            # pdftoppm creates base + ".png"
            produced = base + ".png"
            if proc.returncode != 0 or not os.path.exists(produced) or os.path.getsize(produced) == 0:
                err = (proc.stderr or b"").decode(errors="replace").strip()
                raise tools.ToolError("preview failed: %s" % (err or proc.returncode))
            os.replace(produced, tmp)
        elif kind == "video":
            cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", "3", "-i", real,
                   "-frames:v", "1", "-vf", "scale='min(%d,iw)':-2" % max_px, "-y", tmp]
            proc = _run(cmd)
            if proc.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
                cmd2 = ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", "0", "-i", real,
                        "-frames:v", "1", "-vf", "scale='min(%d,iw)':-2" % max_px, "-y", tmp]
                proc = _run(cmd2)
            _check_ok(proc, tmp)
        elif kind == "audio":
            cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", real,
                   "-filter_complex", "showwavespic=s=%dx%d:colors=#d8c2bd" % (max_px, max(1, max_px // 4)),
                   "-frames:v", "1", "-y", tmp]
            proc = _run(cmd)
            _check_ok(proc, tmp)
        elif kind == "font":
            cmd = [_magick(), "-size", "%dx%d" % (max_px, max(1, max_px // 2)), "xc:none",
                   "-font", real, "-fill", "#f1dfda", "-pointsize", str(max(8, max_px // 12)),
                   "-gravity", "center", "-annotate", "0", "Aa Bb Cc 123", tmp]
            proc = _run(cmd)
            _check_ok(proc, tmp)
        elif kind == "office":
            pdf, tmpdir = _office_to_pdf(real, thumbs)
            try:
                # reuse pdf route logic directly
                base = tmp[:-4]
                cmd = ["pdftoppm", "-png", "-f", "1", "-l", "1", "-scale-to", str(max_px),
                       "-singlefile", pdf, base]
                proc = _run(cmd)
                produced = base + ".png"
                if proc.returncode != 0 or not os.path.exists(produced) or os.path.getsize(produced) == 0:
                    err = (proc.stderr or b"").decode(errors="replace").strip()
                    raise tools.ToolError("preview failed: %s" % (err or proc.returncode))
                os.replace(produced, tmp)
            finally:
                try:
                    for n in os.listdir(tmpdir):
                        os.unlink(os.path.join(tmpdir, n))
                    os.rmdir(tmpdir)
                except Exception as err:
                    print(f"[preview] office temp cleanup failed: {err}", flush=True)
        else:
            raise tools.ToolError("cannot show this file")
        os.replace(tmp, str(out))
        return str(out)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception as err:
            print(f"[preview] thumb temp cleanup failed: {err}", flush=True)
        raise


def raw_ok(path):
    """True when the browser can render the file bytes directly."""
    return kind_of(path) in ("image", "model")
