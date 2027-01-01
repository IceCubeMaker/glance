"""Deterministic mapping from a tool call to an action kind (= icon), and the one-way-door check.

classify_tool(name, args) -> (kind, icon, target)
classify_command(cmd)     -> kind for a shell command
one_way(cmd)              -> short reason if the command cannot be undone (needs a human), else None

Commands are split into simple commands (quote-aware), and wrappers are peeled off first:
sudo/env/timeout/xargs/nice..., `bash -c '...'`, `nix-shell --run '...'`, `nix develop -c ...`, `uv run`, `npx`,
`ssh host ...`, a path in argv[0] (/usr/bin/git) and git's global options (git -C dir push).
"""
import os
import re
import shlex

# Per segment, the first matching rule wins; across segments of a compound command the
# highest-priority kind wins (a `cd x && pytest` is a test, not exploring).
PRIORITY = ["commit", "test", "rebuild", "download", "run", "explore"]
END = r"(\s|$)"

RULES = [
    ("commit", [r"^git commit" + END]),
    ("test", [r"^(python3?|py) -m (pytest|unittest)" + END, r"^(pytest|tox|nox|jest|vitest|mocha|rspec|phpunit|ctest)" + END,
              r"^(cargo|go|zig) test" + END, r"^(npm|yarn|pnpm|bun) (run )?test" + END, r"^make (test|check)" + END,
              r"^nix flake check" + END, r"(^|/)\.checks/", r"(^|/)[^ /]*test[^ /]*\.(sh|py)" + END, r"^(bash|sh) \S*test\S*",
              r"^bend (\S*/)?(LAWS|PROOF)\.bend" + END, r"^bend \S+\.bend .*--(check-only|verdict)" + END]),
    ("rebuild", [r"^nixos-rebuild" + END, r"^nix build" + END, r"^nix-build" + END, r"(^|/)quiet-rebuild(\.sh)?" + END,
                 r"^home-manager (switch|build)" + END, r"^make" + END, r"^(cargo|go|zig) build" + END,
                 r"^(npm|yarn|pnpm|bun) run build" + END, r"^ninja" + END, r"^meson compile" + END, r"^cmake --build" + END,
                 r"^(gcc|g\+\+|clang|cc) "]),
    ("download", [r"^(curl|wget|aria2c|yt-dlp)" + END, r"^git (clone|pull|fetch)" + END, r"^nix-prefetch", r"^nix flake update" + END,
                  r"^(pip3?|uv pip|uv) (install|add|sync)" + END, r"^(npm|yarn|pnpm|bun) (install|add|i|ci)" + END,
                  r"^cargo (fetch|add)" + END, r"^(apt|apt-get|dnf|yum|brew|zypper) install" + END, r"^pacman -S",
                  r"^nix profile install" + END, r"^nix-env -i"]),
    ("explore", [r"^(ls|cat|head|tail|less|grep|rg|fd|find|tree|wc|file|stat|du|pwd|which|realpath)" + END, r"^sed -n" + END,
                 r"^git (status|log|diff|show|blame|branch|ls-files)" + END, r"^nix (eval|search|path-info)" + END,
                 r"^git" + END]),
    ("run", [r"^(python3?|py|pypy3?) \S", r"^node \S", r"^(bash|sh|zsh|dash) \S", r"^\./\S",
             r"^(ruby|perl|php|lua) \S", r"^(npm|yarn|pnpm|bun) run" + END,
             r"^(cargo|go) run" + END]),
]

ONE_WAY = [
    (r"^rm\s(.*\s)?(-[a-zA-Z]*[rR][a-zA-Z]*|--recursive)" + END, "deletes recursively"),
    (r"^find\s.*(\s-delete" + END + r"|\s-exec(dir)?\s+rm\s)", "deletes files"),
    (r"^rsync\s.*\s--delete", "deletes files on the target"),
    (r"^shred" + END, "destroys a file"),
    (r"^git push" + END, "publishes to a remote"),
    (r"^git reset\s(.*\s)?--hard" + END, "discards work"),
    (r"^git clean" + END, "deletes untracked files"),
    (r"^git branch\s(.*\s)?(-D|--delete --force)" + END, "deletes a branch"),
    (r"^git add\s+(-A|--all|\.)(\s|$)", "stages everything (use named files)"),
    (r"^git commit\b.*\s-[a-zA-Z]*a", "commits all tracked changes (use named files)"),
    (r"^git checkout\s(.*\s)?(--|\.)" + END, "discards changes"),
    (r"^git restore(?!.*--staged)" + END, "discards changes"),
    (r"^git stash (drop|clear)" + END, "deletes stashed work"),
    (r"^nix-collect-garbage" + END + r"|^nix store gc" + END + r"|^nix-store --gc" + END, "deletes generations"),
    (r"^(shutdown|poweroff|reboot|halt)" + END + r"|^systemctl (poweroff|reboot|suspend|hibernate|halt|hybrid-sleep|kexec)" + END + r"|^loginctl (poweroff|reboot|halt|suspend|hibernate|hybrid-sleep)" + END + r"|^rtcwake" + END, "powers off"),
    (r"^(pkill|killall|xkill)" + END + r"|^kill(\s|$)|^systemctl\b.*\b(kill|stop)" + END, "stops/kills a process"),
    (r"^(dd|mkfs\S*|wipefs|parted|fdisk|sgdisk)" + END, "writes a disk"),
    (r"^(docker|podman) (rm|rmi|volume rm|system prune|image prune|container prune)" + END, "deletes containers/images"),
    (r"^(mail|sendmail|mutt|matrix-commander)" + END, "sends a message"),
    (r"^gh (pr|issue) (create|comment|merge|close|edit)" + END + r"|^gh release" + END + r"|^gh repo (create|delete)" + END,
     "publishes on GitHub"),
    (r"^gh api\s.*((-X|--method)\s*(POST|PUT|DELETE|PATCH)|\s(-f|-F|--field|--raw-field)\s)", "changes data on GitHub"),
    (r"^curl(\s.*)?(\s(-X|--request)\s*(POST|PUT|DELETE|PATCH)|\s(-d|--data\S*|-F|--form|-T|--upload-file|--json)(\s|=))",
     "sends data to a server"),
    (r"^wget\s.*\s--(post-data|post-file|method)", "sends data to a server"),
]

OPS = set(";&|()")
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
PREFIX = {"env", "command", "exec", "nice", "nohup", "time", "builtin", "stdbuf", "ionice", "chronic", "unbuffer"}
# options of wrappers that take a value: the value must be skipped too
TAKES_VALUE = {"sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U"}, "doas": {"-u", "-C"},
               "timeout": {"-s", "-k", "--signal", "--kill-after"}, "xargs": {"-I", "-n", "-P", "-L", "-d", "-E", "-s", "-a"},
               "ssh": {"-p", "-i", "-l", "-o", "-J", "-F", "-b", "-c", "-D", "-E", "-L", "-R", "-S", "-W", "-w", "-m", "-O", "-Q"},
               "git": {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}}


def _tokens(cmd):
    cmd = re.sub(r"\d*>&\d+", " ", cmd).replace("\n", " ; ")
    lx = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()")
    lx.whitespace_split = True
    lx.commenters = ""
    try:
        return list(lx)
    except ValueError:
        return cmd.split()


def _skip_opts(words, i, prog):
    """Index of the first non-option word at or after i (options of `prog` that take a value skip it too)."""
    vals = TAKES_VALUE.get(prog, set())
    while i < len(words) and words[i].startswith("-"):
        if words[i] == "--":
            return i + 1
        i += 2 if words[i] in vals else 1
    return i


def segments(cmd, depth=0):
    """Normalised simple commands inside a shell line (wrappers peeled off, argv[0] without its path)."""
    out, cur = [], []
    for t in _tokens(cmd) + [";"]:
        if t and set(t) <= OPS:
            if cur:
                out += _normalise(cur, depth)
            cur = []
        else:
            cur.append(t)
    return out


def _normalise(words, depth):
    words = list(words)
    while words:
        w0 = os.path.basename(words[0])
        if ENV_ASSIGN.match(words[0]) or w0 in PREFIX:
            words.pop(0)
        elif w0 in ("sudo", "doas", "xargs"):
            words = words[_skip_opts(words, 1, w0):]
        elif w0 == "timeout":
            words = words[_skip_opts(words, 1, w0) + 1:]
        else:
            break
    if not words:
        return []
    w0 = os.path.basename(words[0])
    if w0 == "cd":
        return []
    if depth < 4:
        if w0 in ("bash", "sh", "zsh", "dash", "fish") and "-c" in words[1:-1]:
            return segments(words[words.index("-c") + 1], depth + 1)
        if w0 == "nix-shell":
            for flag in ("--run", "--command"):
                if flag in words[1:-1]:
                    return segments(words[words.index(flag) + 1], depth + 1)
        if w0 == "nix" and len(words) > 1 and words[1] in ("develop", "shell"):
            for flag in ("-c", "--command"):
                if flag in words[2:-1]:
                    return _normalise(words[words.index(flag) + 1:], depth + 1)
        if w0 in ("uv", "poetry", "pipenv", "pdm") and len(words) > 2 and words[1] == "run":
            return _normalise(words[_skip_opts(words, 2, w0):], depth + 1)
        if w0 in ("npx", "pnpx", "bunx"):
            return _normalise(words[_skip_opts(words, 1, w0):], depth + 1)
        if w0 == "ssh":
            i = _skip_opts(words, 1, "ssh")
            if i + 1 < len(words):
                return segments(" ".join(words[i + 1:]), depth + 1)
    if w0 == "git":
        words = [words[0]] + words[_skip_opts(words, 1, "git"):]
    return [" ".join(words)]


def _variants(seg):
    """The segment as written and with argv[0]'s path dropped (/usr/bin/git push -> git push), so rules can
    match program names as well as paths (./.checks/x)."""
    head, _, rest = seg.partition(" ")
    base = os.path.basename(head)
    return (seg,) if base == head else (seg, (base + " " + rest).rstrip())


def classify_command(cmd):
    best = None
    for seg in segments(cmd):
        kind = "run"
        for k, pats in RULES:
            if any(re.search(p, v) for p in pats for v in _variants(seg)):
                kind = k
                break
        if best is None or PRIORITY.index(kind) < PRIORITY.index(best):
            best = kind
    return best or "run"


def code_run(cmd):
    """True when a segment explicitly matches a test, rebuild, or run-code rule."""
    for seg in segments(cmd):
        for k, pats in RULES:
            if k not in ("test", "rebuild", "run"):
                continue
            if any(re.search(p, v) for p in pats for v in _variants(seg)):
                return True
    return False


FILE_PROGS = {"mv": "move", "cp": "copy", "mkdir": "create", "touch": "create"}
# options of mv/cp/mkdir/touch that take a value (the value is not a path to move)
OP_VALUE = {"mv": {"-t", "--target-directory", "-S", "--suffix"}, "cp": {"-t", "--target-directory", "-S", "--suffix"},
            "mkdir": {"-m", "--mode"}, "touch": {"-d", "--date", "-r", "--reference", "-t"}}


def file_ops(cmd):
    """Files a shell line moves, copies or creates: [(op, src, dst, many)] with op "move" | "copy" | "create"
    (src None), paths as written; `many` = several sources, so dst is a folder they go into."""
    out = []
    for seg in segments(cmd):
        try:
            w = shlex.split(seg)
        except ValueError:
            w = seg.split()
        if len(w) > 1 and w[0] == "git" and w[1] == "mv":
            w = w[1:]
        prog = os.path.basename(w[0]) if w else None
        op = FILE_PROGS.get(prog)
        if not op:
            continue
        args, into, i, vals = [], None, 1, OP_VALUE[prog]
        while i < len(w):
            a = w[i]
            if a == "--":
                args += w[i + 1:]
                break
            if a.startswith("--target-directory="):
                into = a.split("=", 1)[1]
            elif a in vals and i + 1 < len(w):
                if a in ("-t", "--target-directory") and op != "create":
                    into = w[i + 1]
                i += 1
            elif not a.startswith("-") or a == "-":
                args.append(a)
            i += 1
        if op == "create":
            out += [("create", None, a, False) for a in args]
        elif into is not None:
            out += [(op, a, into, True) for a in args]
        elif len(args) >= 2:
            out += [(op, a, args[-1], len(args) > 2) for a in args[:-1]]
    return out


def reads_web(cmd):
    """A download command that only reads (prints a page: curl without -o/-O, wget -O -), nothing saved to disk."""
    if ">" in cmd:
        return False
    segs = [s for s in segments(cmd) if re.match(r"^(curl|wget)(\s|$)", s)]
    if not segs:
        return False
    for s in segs:
        w = s.split()
        if w[0] == "curl" and any(a in ("-o", "-O", "--output", "--remote-name", "--remote-name-all", "-J") or
                                  re.match(r"^-[a-zA-Z]*[oO]", a) or a.startswith("--output=") for a in w[1:]):
            return False
        if w[0] == "wget" and not re.search(r"(^|\s)(-O\s*-|-qO-|-qO\s+-|--output-document=-)(\s|$)", s):
            return False
    return True


def file_icon(cmd):
    """The icon for a command that only moves, copies or creates files ("move" / "write-new"), else None."""
    segs = segments(cmd)
    if not segs or not file_ops(cmd):
        return None
    progs = set()
    for seg in segs:
        w = seg.split()
        p = w[1] if len(w) > 1 and w[0] == "git" else os.path.basename(w[0])
        if p not in FILE_PROGS:
            return None
        progs.add(FILE_PROGS[p])
    return "write-new" if progs == {"create"} else "move"


# shell words that are not programs: keywords before a command, and builtins (nothing to allow or forbid)
SHELL_LEAD = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "time"}
SHELL_SKIP = {"for", "case", "esac", "done", "fi", "}", "in", "function", "select"}
BUILTINS = {"echo", "printf", "test", "[", "[[", "]]", "true", "false", "export", "set", "unset", "read", "exit", "return",
            "source", ".", "alias", "type", "shift", "wait", "trap", "local", "declare", "pwd", ":", "let", "eval", "hash",
            "umask", "ulimit", "pushd", "popd", "dirs", "break", "continue", "readonly", "getopts", "command", "builtin"}


def programs(cmd):
    """The programs a shell line runs, by name (wrappers peeled off; builtins and keywords left out), in order."""
    out = []
    for seg in segments(cmd):
        w = seg.split()
        while w and w[0] in SHELL_LEAD:
            w = w[1:]
        if not w or w[0] in SHELL_SKIP or ENV_ASSIGN.match(w[0]) or w[0].startswith("$"):
            continue
        name = os.path.basename(w[0])
        if name and name not in BUILTINS and name not in out:
            out.append(name)
    return out


def one_way(cmd):
    for seg in segments(cmd):
        for pat, why in ONE_WAY:
            if any(re.search(pat, v) for v in _variants(seg)):
                return why
    return None


def one_way_hits(cmd):
    """Every (segment, reason) one-way match in command order; one reason per segment, first rule wins."""
    hits = []
    for seg in segments(cmd):
        for pat, why in ONE_WAY:
            if any(re.search(pat, v) for v in _variants(seg)):
                hits.append((seg, why))
                break
    return hits


def classify_tool(name, args=None, exists=None):
    """`exists(path)` tells write apart from create (icon write-new)."""
    args = args or {}
    if name in ("read", "glob", "grep", "list"):
        return "explore", "explore", args.get("path") or args.get("pattern")
    if name == "look":
        return "explore", "explore", args.get("path") or ("screen: %s" % args.get("screen") if args.get("screen") else None)
    if name in ("write", "edit"):
        path = args.get("path")
        new = name == "write" and exists is not None and not exists(path)
        return "write", "write-new" if new else "write", path
    if name == "bash":
        cmd = args.get("command", "")
        kind = classify_command(cmd)
        icon = file_icon(cmd) if kind == "run" else "web" if kind == "download" and reads_web(cmd) else None
        return kind, icon or kind, cmd
    if name == "fetch":   # reading a page (a globe), not downloading to disk (the arrow)
        return "download", "web", args.get("url")
    if name == "plan":
        return "plan", "plan", None
    if name == "ask_user":
        return "ask", "wait-user", None
    if name == "spawn_subagent":
        role = args.get("role", "")
        kind = "review" if role == "review" else "delegate"
        return kind, kind, args.get("task")
    return "run", "run", name
