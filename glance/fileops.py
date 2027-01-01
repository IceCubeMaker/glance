"""File operations the user does from the map: new file, new folder, move to trash.

Deleting always goes to the freedesktop trash (~/.local/share/Trash, what file managers use), so it can be
restored; this also works for folders on other filesystems such as /tmp, which are moved across.
Protected files, the system runtime, system internals, your home folder itself and / are refused.
"""
import datetime
import os
import pathlib
import shutil
import urllib.parse

from glance import tools

TRASH = pathlib.Path(os.path.expanduser("~/.local/share/Trash"))
MAX_EDIT_BYTES = 5 * 1024 * 1024


class OpError(Exception):
    pass


def _refuse(p, what):
    home = pathlib.Path(os.path.expanduser("~")).resolve()
    if tools.is_hidden(p):
        raise OpError("%s is protected (keys and secrets)" % p)
    for d in tools.NO_GRANT + tools.ALWAYS_RO:
        if tools._inside(p, d):
            raise OpError("%s is a system folder; glance does not %s there" % (p, what))
    if p == home or p == pathlib.Path("/") or tools._inside(home, p):
        raise OpError("glance does not %s %s" % (what, p))
    if tools.on_net_mount(p):
        raise OpError("%s is on a network mount" % p)


def _name(name):
    if not isinstance(name, str) or not name.strip() or "/" in name or name in (".", "..") or "\0" in name:
        raise OpError("give a plain name (no slashes)")
    return name.strip()


def create(parent, name, folder):
    """New empty file or folder `name` inside `parent`; returns its path."""
    raw = pathlib.Path(os.path.abspath(os.path.expanduser(str(parent))))
    if tools.on_net_mount(raw):
        raise OpError("%s is on a network mount" % raw)
    par = raw.resolve()
    if not par.is_dir():
        raise OpError("%s is not a folder" % par)
    target = par / _name(name)
    _refuse(target, "create files")
    if target.exists() or target.is_symlink():
        raise OpError("%s already exists" % target)
    try:
        if folder:
            target.mkdir()
        else:
            with open(target, "x"):
                pass
    except OSError as e:
        raise OpError("could not create %s: %s" % (target, e.strerror or e))
    return str(target)


def read_text(path):
    """Whole-file UTF-8 text for the editor (the canvas preview is capped at 64 KiB; this is not)."""
    raw = pathlib.Path(os.path.abspath(os.path.expanduser(str(path))))
    p = raw.resolve()
    if not p.is_file():
        raise OpError("not a file: %s" % raw)
    if tools.is_hidden(p):
        raise OpError("%s is protected (keys and secrets)" % p)
    try:
        size = p.stat().st_size
    except OSError as e:
        raise OpError("cannot stat %s: %s" % (p, e.strerror or e))
    if size > MAX_EDIT_BYTES:
        raise OpError("file too large to edit (%d bytes; limit %d)" % (size, MAX_EDIT_BYTES))
    data = p.read_bytes()
    if b"\x00" in data[:8192]:
        raise OpError("%s looks like a binary file" % p)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise OpError("%s is not UTF-8 text" % p)


def write(path, content, root=None):
    """Atomically save editor text. `root` (the project folder) confines the target when given."""
    if not isinstance(content, str):
        raise OpError("content must be text")
    raw = pathlib.Path(os.path.abspath(os.path.expanduser(str(path))))
    p = raw.parent.resolve() / raw.name
    _refuse(p, "edit")
    if root:
        rroot = pathlib.Path(os.path.abspath(os.path.expanduser(str(root)))).resolve()
        if not tools._inside(p, rroot):
            raise OpError("%s is outside the project folder %s" % (p, rroot))
    data = content.encode("utf-8")
    if len(data) > MAX_EDIT_BYTES:
        raise OpError("content too large (%d bytes; limit %d)" % (len(data), MAX_EDIT_BYTES))
    if not p.parent.is_dir():
        raise OpError("parent folder does not exist: %s" % p.parent)
    mode = None
    if p.exists():
        try:
            mode = p.stat().st_mode
        except OSError:
            mode = None
    tmp = p.with_name(p.name + ".glance-tmp")
    try:
        tmp.write_bytes(data)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, p)
    except OSError as e:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise OpError("could not save %s: %s" % (p, e.strerror or e))
    return str(p)


def trash(path):
    """Move a file or folder to the trash; returns where it went."""
    raw = pathlib.Path(os.path.abspath(os.path.expanduser(str(path))))
    if not (raw.exists() or raw.is_symlink()):
        raise OpError("%s does not exist" % raw)
    if tools.on_net_mount(raw):
        raise OpError("%s is on a network mount" % raw)
    p = raw.parent.resolve() / raw.name
    _refuse(p, "delete")
    if os.path.ismount(p):
        raise OpError("%s is a mount point" % p)
    files, info = TRASH / "files", TRASH / "info"
    files.mkdir(parents=True, exist_ok=True)
    info.mkdir(parents=True, exist_ok=True)
    base, n = p.name, 1
    dest = files / base
    while dest.exists() or dest.is_symlink() or (info / (dest.name + ".trashinfo")).exists():
        n += 1
        dest = files / ("%s.%d" % (base, n))
    (info / (dest.name + ".trashinfo")).write_text(
        "[Trash Info]\nPath=%s\nDeletionDate=%s\n" % (urllib.parse.quote(str(p)),
                                                     datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")))
    try:
        shutil.move(str(p), str(dest))
    except OSError as e:
        (info / (dest.name + ".trashinfo")).unlink(missing_ok=True)
        raise OpError("could not move %s to the trash: %s" % (p, e.strerror or e))
    return str(dest)
