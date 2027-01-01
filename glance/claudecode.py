import ipaddress
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
from glance import agent, deadcode, org, providers, tools
from glance.classify import classify_command, classify_tool, one_way
TOOLS = ['Read', 'Write', 'Edit', 'Glob', 'Grep', 'Bash', 'WebFetch', 'WebSearch', 'Task', 'TodoWrite', 'NotebookEdit']
FILE_READ = {'Read': 'file_path', 'Glob': 'path', 'Grep': 'path'}
FILE_WRITE = {'Write': 'file_path', 'Edit': 'file_path', 'NotebookEdit': 'notebook_path'}
NAMES = {'Read': 'read', 'Glob': 'glob', 'Grep': 'grep', 'Write': 'write', 'Edit': 'edit', 'NotebookEdit': 'edit', 'Bash': 'bash', 'WebFetch': 'fetch', 'WebSearch': 'fetch', 'TodoWrite': 'plan'}
GLANCE_TOOLS = [t for t in tools.SPECS if t['name'] in ('tasks', 'give_task', 'dead_code', 'describe') + agent.NEEDS_USER + agent.ORG_TOOLS]
MCP_PREFIX = 'mcp__glance__'
SYSTEM_EXTRA = "You work inside glance, which shows the user what you do. Your access is limited to the files and\nfolders the user granted; a refused tool call means no access: ask for it with the glance request_access tool instead of\nworking around it. Mark the user's numbered tasks with the glance tasks tool (doing when you start one, done when it is\nfinished): you are sent on until every task is done. Ask the user with the glance ask_user tool when you need a decision.\nCommands that cannot be undone need the user's approval; run them in the foreground and never set dangerouslyDisableSandbox.\nApprovals, access and questions are queued: you get the answer later, so go on with everything that does not depend on\nit. Look at all your tasks first and ask for what you can foresee in one go, so the user can answer it together. Call\nthe glance wait_for_user tool only when nothing else is left to do."
SHARED_TMP = '/tmp'
LIMIT_TEXT = re.compile('(usage|session|weekly|5-hour|rate|opus|sonnet) limit|limit reached|hit your .*limit', re.I)

def claude_bin():
    return shutil.which('claude')

def narrowed(old, new):
    old_keys = {(g['path'], g['mode']) for g in old}
    if any((k not in {(g['path'], g['mode']) for g in new} for k in old_keys)):
        return True
    for g in new:
        if (g['path'], g['mode']) in old_keys:
            continue
        if g['mode'] == 'none' or any((tools._inside(pathlib.Path(g['path']), o['path']) for o in old)):
            return True
    return False

def _mcp_reply(mid, result=None, error=None):
    out = {'jsonrpc': '2.0', 'id': mid}
    if error:
        out['error'] = {'code': -32601, 'message': error}
    else:
        out['result'] = result if result is not None else {}
    return out

def subscription_env():
    return {k: v for k, v in os.environ.items() if k not in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL')}

def local_host(host):
    h = (host or '').strip('[]').lower()
    if h in ('localhost', '') or h.endswith(('.local', '.lan', '.internal', '.ts.net', '.localhost')):
        return True
    try:
        ips = [ipaddress.ip_address(h)]
    except ValueError:
        try:
            ips = [ipaddress.ip_address(a[4][0].split('%')[0]) for a in socket.getaddrinfo(h, None)]
        except (OSError, ValueError, UnicodeError):
            return False
    return any((ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified or (ip in ipaddress.ip_network('100.64.0.0/10')) for ip in ips))
GLOB_CHARS = set('*?[]{}')

def literal(path):
    return not set(path) & GLOB_CHARS

def _markdown_deny_paths(grants, cap=2000):
    out = []
    for g in grants:
        if g.get('mode') not in ('ro', 'rw'):
            continue
        root = g.get('path')
        if not root or not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in deadcode.SKIP_DIRS and d != '.git']
            for fn in filenames:
                if fn.lower().endswith(('.md', '.markdown')):
                    out.append(os.path.join(dirpath, fn))
                    if len(out) >= cap:
                        return out
    return out

def sandbox_settings(grants, deny_md=True):
    grants = tools.normalize_grants(grants)
    read = [g['path'] for g in grants if g['mode'] in ('ro', 'rw') and literal(g['path'])] + ['/tmp/claude-http-*.sock']
    write = [g['path'] for g in grants if g['mode'] == 'rw' and literal(g['path'])]
    deny_read = [os.path.expanduser('~')] + tools.SHARED_TOPS + [g['path'] for g in grants if g['mode'] == 'none']
    if deny_md:
        deny_read += _markdown_deny_paths(grants)
    deny_read += [str(p) for group in tools.hidden_paths() for p in group]
    deny_write = [os.path.join(w, '.git', x) for w in write for x in ('hooks', 'config')]
    deny_write += [g['path'] for g in grants if g['mode'] == 'none']
    shared = '%s/claude-%d' % (SHARED_TMP, os.getuid())
    if os.path.isdir(shared):
        deny_write += [e.path for e in os.scandir(shared) if e.is_dir(follow_symlinks=False) and literal(e.path) and (not any((tools._inside(pathlib.Path(w), e.path) for w in write)))]
    return {'sandbox': {'enabled': True, 'failIfUnavailable': True, 'autoAllowBashIfSandboxed': True, 'allowUnsandboxedCommands': True, 'filesystem': {'allowWrite': write, 'denyWrite': deny_write, 'denyRead': deny_read, 'allowRead': read}, 'network': {'allowedDomains': []}}, 'permissions': {'defaultMode': 'default'}}
HANDOVER = '[glance] Another model (%s) worked on this until now; you do not see its messages. Your tasks and the files show where it got to: check them before you go on.\n\n'

class ClaudeCodeRunner(agent.Runner):

    def __init__(self, session, provider, root=None, chain=None):
        super().__init__(session, provider, root, chain=chain)
        self.proc = None
        self.proc_model = None
        self.ran_on = None
        self.proc_grants = None
        self.wlock = threading.Lock()
        self.tools = {}
        self.before = {}
        self.subagents = {}
        self.waiting = None
        self.nreq = 0
        self.unboxed = {}
        self.approved = {}
        self.repo_ok = set()
        self.limit = None

    def grants(self):
        meta = self.session.meta
        return tools.normalize_grants(meta['grants']) if 'grants' in meta else [{'path': str(self.root), 'mode': 'rw'}]

    def _spawn(self):
        exe = claude_bin()
        if not exe:
            raise RuntimeError('the claude command is not installed')
        self.root = self.workdir()
        g = self.grants()
        cmd = [exe, '-p', '--output-format', 'stream-json', '--input-format', 'stream-json', '--verbose', '--permission-prompt-tool', 'stdio', '--model', self.provider.model, '--setting-sources', '', '--strict-mcp-config', '--tools', ','.join(TOOLS), '--mcp-config', json.dumps({'mcpServers': {'glance': {'type': 'sdk', 'name': 'glance'}}}), '--settings', json.dumps(sandbox_settings(g)), '--append-system-prompt', SYSTEM_EXTRA + self.brief_text()]
        for x in g:
            if x['mode'] != 'none' and os.path.isdir(x['path']) and (x['path'] != self.root):
                cmd += ['--add-dir', x['path']]
        if self.session.meta.get('cc_session'):
            cmd += ['--resume', self.session.meta['cc_session']]
        cc_env = subscription_env()
        cc_env[tools.KILL_MARKER] = str(self.session.id)
        self.proc = subprocess.Popen(cmd, cwd=self.root, env=cc_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        self.proc_grants, self.proc_model = (g, self.provider.model)
        self.brief_seen = self.brief_version
        threading.Thread(target=self._drain_stderr, args=(self.proc,), daemon=True).start()
        self._send({'type': 'control_request', 'request_id': 'init', 'request': {'subtype': 'initialize', 'hooks': {'PreToolUse': [{'matcher': None, 'hookCallbackIds': ['pre'], 'timeout': 600}]}}})

    def _drain_stderr(self, proc):
        tail = []
        for line in proc.stderr:
            tail = (tail + [line.rstrip()])[-20:]
        proc.stderr_tail = '\n'.join(tail)

    def _send(self, obj, proc=None):
        proc = proc or self.proc
        with self.wlock:
            proc.stdin.write(json.dumps(obj) + '\n')
            proc.stdin.flush()

    def _kill(self):
        p, self.proc = (self.proc, None)
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
        if p:
            for f in (p.stdin, p.stdout):
                try:
                    f.close()
                except (OSError, ValueError):
                    pass

    def stop(self):
        super().stop()
        self._kill()

    def rest(self):
        self._kill()

    def _groups(self):
        now = time.time()
        ready = [p for p in self.chain if self.cool.get(providers.label(p), 0) <= now]
        out = []
        for p in ready + [p for p in self.chain if p not in ready]:
            kind = 'cc' if getattr(p, 'engine', None) == 'claude-code' else 'loop'
            if kind == 'loop' and out and (out[-1][0] == 'loop'):
                out[-1][1].append(p)
            else:
                out.append((kind, [p]))
        return out

    def _round(self, text):
        groups = self._groups()
        last = ('', 'error')
        for i, (kind, ps) in enumerate(groups):
            if self.stopping:
                return ('stopped by the user', 'stopped')
            more = i + 1 < len(groups)
            said = text
            if self.ran_on and self.ran_on[0] != kind:
                said = HANDOVER % self.ran_on[1] + text
            self.ran_on = (kind, providers.label(ps[0]))
            if kind == 'cc':
                self.provider = ps[0]
                final, status = self._cc_round(said)
            else:
                self._kill()
                self.group, self.falls_on = (ps, more)
                try:
                    final, status = agent.Runner._round(self, said)
                finally:
                    self.group, self.falls_on = (None, False)
            failed = status == 'error' or isinstance(status, tuple)
            if not failed or not more:
                if not failed:
                    for p in ps:
                        self.cool.pop(providers.label(p), None)
                return (final, status)
            until = status[1] if isinstance(status, tuple) and status[1] else time.time() + agent.COOL_OFF
            for p in ps:
                self.cool[providers.label(p)] = until
            self.session.emit('error', detail='%s failed, using %s instead' % (', '.join((providers.label(p) for p in ps)), providers.label(groups[i + 1][1][0])))
            last = (final, status)
        return last

    def _cc_round(self, text):
        self.limit = None
        try:
            stint = agent.org_stint(self.session.id)
            if self.session.meta.get('cc_stint', stint) != stint:
                self._kill()
                self.session.meta.pop('cc_session', None)
            if self.session.meta.get('cc_stint') != stint:
                self.session.meta['cc_stint'] = stint
                self.session.save_meta()
            if self.proc and (self.proc.poll() is not None or self.proc_grants != self.grants() or self.proc_model != self.provider.model or (self.brief_seen != self.brief_version)):
                self._kill()
            if not self.proc:
                self._spawn()
            final, ok = self._run(text)
            if self.stopping:
                return (final, 'stopped')
            if ok:
                return (final, 'ok')
            if self.limit or LIMIT_TEXT.search(final or ''):
                return (final, ('wait', self.limit + 30 if isinstance(self.limit, (int, float)) and self.limit is not True else None))
            self.session.emit('error', detail=(final or 'claude ended with an error')[:600])
            return (final, 'error')
        except Exception as e:
            if self.stopping:
                return ('stopped by the user', 'stopped')
            self._kill()
            why = '%s: %s' % (type(e).__name__, e)
            if self.limit or LIMIT_TEXT.search(why):
                return (why, ('wait', None))
            self.session.emit('error', detail=why)
            return (why, 'error')
        finally:
            self._close_wait()
            for eid, kind, ag in self.tools.values():
                self.session.emit(kind, 'end', agent=ag, id=eid, exit=1, data={'output': 'stopped'})
            self.tools.clear()
            self.unboxed.clear()
            self.approved.clear()
            self.repo_ok.clear()

    def _run(self, text):
        self._send({'type': 'user', 'message': {'role': 'user', 'content': text}, 'parent_tool_use_id': None, 'session_id': self.session.meta.get('cc_session') or 'default'})
        self._open_wait('main')
        proc = self.proc
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            res = self._handle(msg)
            if res is not None:
                return res
        if self.stopping:
            return ('stopped by the user', False)
        proc.wait()
        raise RuntimeError('claude exited (%s): %s' % (proc.returncode, getattr(proc, 'stderr_tail', '')[-600:]))

    def _agent(self, msg):
        return self.subagents.get(msg.get('parent_tool_use_id'), 'main')

    def _open_wait(self, ag):
        self._close_wait()
        self.waiting = (self.session.new_id(), ag)
        self.session.emit('wait-model', 'start', agent=ag, id=self.waiting[0], icon='wait-model')

    def _close_wait(self, usage=None):
        if self.waiting:
            eid, ag = self.waiting
            self.waiting = None
            self.session.emit('wait-model', 'end', agent=ag, id=eid, exit=0, data={'usage': usage} if usage else None)

    def _handle(self, msg):
        t = msg.get('type')
        if t == 'system' and msg.get('subtype') == 'init':
            if msg.get('session_id') and self.session.meta.get('cc_session') != msg['session_id']:
                self.session.meta['cc_session'] = msg['session_id']
                self.session.save_meta()
        elif t == 'assistant':
            ag = self._agent(msg)
            m = msg.get('message') or {}
            self._close_wait(m.get('usage'))
            for block in m.get('content') or []:
                if block.get('type') == 'text' and block.get('text', '').strip():
                    self.session.emit('say', agent=ag, detail=block['text'])
                elif block.get('type') == 'thinking' and (block.get('thinking') or '').strip():
                    self.session.emit('think', agent=ag, detail=block['thinking'])
                elif block.get('type') == 'tool_use':
                    self._tool_start(ag, block)
        elif t == 'user':
            ag = self._agent(msg)
            content = (msg.get('message') or {}).get('content')
            for block in content if isinstance(content, list) else []:
                if block.get('type') == 'tool_result':
                    self._tool_end(block)
            self._open_wait(ag)
        elif t == 'control_request':
            threading.Thread(target=self._control, args=(msg, self.proc), daemon=True).start()
        elif t == 'rate_limit_event':
            info = msg.get('rate_limit_info') or {}
            if info.get('status') not in (None, 'allowed', 'allowed_warning'):
                at = info.get('resetsAt')
                self.limit = at if isinstance(at, (int, float)) and at > 0 else True
                self.session.emit('error', detail='Claude subscription limit reached (%s)' % info.get('rateLimitType'))
        elif t == 'result':
            self._close_wait()
            text = msg.get('result') or ''
            return (text, not msg.get('is_error') and msg.get('subtype') == 'success')
        return None

    def _tool_start(self, ag, block):
        name, args, tid = (block.get('name'), block.get('input') or {}, block.get('id'))
        if (name or '').startswith(MCP_PREFIX):
            return
        if name == 'TodoWrite':
            steps = [{'text': str(x.get('content') or '')[:200], 'state': {'completed': 'done', 'in_progress': 'doing'}.get(x.get('status'), 'todo')} for x in args.get('todos') or []]
            self.session.emit('plan', agent=ag, data={'steps': steps})
            self.attach_plan(steps)
            return
        if name == 'Task':
            sub = 'sub-' + str(tid)[-6:]
            self.subagents[tid] = sub
            kind = 'review' if 'review' in (args.get('subagent_type') or '').lower() else 'delegate'
            target = args.get('description') or args.get('prompt', '')[:120]
            eid = self.session.new_id()
            self.session.emit(kind, 'start', agent=ag, id=eid, icon=kind, target=target, data={'agent': sub, 'role': 'review' if kind == 'review' else 'worker'})
            self.tools[tid] = (eid, kind, ag)
            return
        gname = NAMES.get(name, name)
        gargs = dict(args, path=args.get('file_path') or args.get('notebook_path') or args.get('path') or args.get('pattern'), url=args.get('url') or args.get('query'))
        kind, icon, target = classify_tool(gname, gargs, exists=lambda p: not p or (pathlib.Path(self.root or '/') / p).exists())
        if target and (name in FILE_READ or name in FILE_WRITE):
            target = self._rel(target)
        where = args.get(FILE_WRITE.get(name) or FILE_READ.get(name) or '')
        if not where and name in ('Glob', 'Grep'):
            where = '.'
        try:
            where = str(self._abs(where).resolve()) if isinstance(where, str) else None
        except (OSError, RuntimeError, ValueError):
            where = None
        eid = self.session.new_id()
        self.session.emit(kind, 'start', agent=ag, id=eid, icon=icon, target=target, path=where)
        self.tools[tid] = (eid, kind, ag)
        if name in FILE_WRITE:
            path = args.get(FILE_WRITE[name]) or ''
            try:
                self.before[tid] = (path, pathlib.Path(path).read_text(errors='replace'), False)
            except FileNotFoundError:
                self.before[tid] = (path, '', True)
            except (OSError, ValueError):
                pass

    def _tool_end(self, block):
        got = self.tools.pop(block.get('tool_use_id'), None)
        if not got:
            return
        eid, kind, ag = got
        out = block.get('content')
        if isinstance(out, list):
            out = '\n'.join((x.get('text', '') for x in out if isinstance(x, dict)))
        data = {'output': tools.clip(str(out or ''), tools.MAX_EVENT_OUTPUT)}
        before = self.before.pop(block.get('tool_use_id'), None)
        if before and (not block.get('is_error')):
            path, old, new = before
            try:
                content = pathlib.Path(path).read_text(errors='replace')
                diff, adds, dels = tools._diff(old, content, self._rel(path))
                data.update(adds=adds, dels=dels, new=new, lines=content.count('\n') + 1, diff=diff, path=str(pathlib.Path(path).resolve()))
            except (OSError, ValueError):
                pass
        self.session.emit(kind, 'end', agent=ag, id=eid, exit=1 if block.get('is_error') else 0, data=data)

    def _abs(self, p):
        return pathlib.Path(self.root or '/') / os.path.expanduser(p)

    def _rel(self, p):
        try:
            return str(pathlib.Path(p).resolve().relative_to(pathlib.Path(self.root).resolve()))
        except (ValueError, OSError, TypeError):
            return p

    def _control(self, msg, proc=None):
        req, rid = (msg.get('request') or {}, msg.get('request_id'))
        try:
            if req.get('subtype') == 'hook_callback':
                resp = self._pre_tool(req.get('input') or {})
            elif req.get('subtype') == 'can_use_tool':
                resp = self._can_use(req)
            elif req.get('subtype') == 'mcp_message':
                resp = {'mcp_response': self._mcp(req.get('message') or {})}
            else:
                resp = {}
            out = {'subtype': 'success', 'request_id': rid, 'response': resp}
        except Exception as e:
            out = {'subtype': 'error', 'request_id': rid, 'error': '%s: %s' % (type(e).__name__, e)}
        try:
            self._send({'type': 'control_response', 'response': out}, proc)
        except (OSError, ValueError, AttributeError):
            pass

    def _ctx(self, ag):
        return tools.Ctx(self.session, ag, self.root, claims=agent.Claims(self, ag), grants=self.grants, waiter=lambda kind, fields: self.gate(ag, kind, fields), stopped=lambda: self.stopping)

    def _md_ok_agent(self, ag):
        try:
            return 'docs' in org.permissions_of(ag)
        except Exception:
            return False

    def decision(self, name, args, ag='main', tid=None):
        if self.stopping:
            return 'stopped by the user'
        if name in {MCP_PREFIX + t['name'] for t in GLANCE_TOOLS}:
            return None
        if name not in TOOLS:
            return 'tool %s is not available in glance' % name
        if name in ('Write', 'Edit', 'MultiEdit', 'NotebookEdit'):
            fp = args.get('file_path') or args.get('notebook_path') or ''
            if isinstance(fp, str) and os.path.basename(fp) == '.glance-keep':
                return deadcode.keep_write_refusal()
            if isinstance(fp, str) and fp.lower().endswith(('.md', '.markdown')) and (not self._md_ok_agent(ag)):
                return "Markdown files are the user's; agents do not write them"
        ctx = self._ctx(ag)
        try:
            if name in FILE_READ:
                p = args.get(FILE_READ[name]) or str(self.root)
                full = ctx.path(p)
                if str(full).lower().endswith(('.md', '.markdown')) and (not self._md_ok_agent(ag)):
                    return "Markdown files are the user's; agents do not read them"
                if name == 'Glob':
                    pat = str(args.get('pattern') or '')
                    folders = pat.rsplit('/', 1)[0] if '/' in pat else ''
                    if set(folders) & set('{}[]\\'):
                        return 'glob patterns may use {..} and [..] only in the last part (the file name)'
                    if '..' in pathlib.PurePath(pat).parts:
                        return 'glob patterns cannot go up with ..'
                    if pat.startswith(('/', '~')):
                        fixed = []
                        for part in pathlib.PurePath(os.path.expanduser(pat)).parts:
                            if set(part) & GLOB_CHARS:
                                break
                            fixed.append(part)
                        ctx.path(str(pathlib.PurePath(*fixed)))
                if name == 'Read':
                    ctx.claim_if_free(full)
            elif name in FILE_WRITE:
                full = ctx.path(args.get(FILE_WRITE[name]) or '', write=True)
                if full.name == '.glance-keep':
                    return deadcode.keep_write_refusal()
                if full.name == '.glance-allow':
                    return deadcode.allow_write_refusal()
                ctx.permit(full, self.last_say())
                ctx.claim(full)
            elif name == 'Bash':
                cmd = args.get('command') or ''
                if not self._md_ok_agent(ag) and tools._bash_writes_markdown(cmd):
                    return "Markdown files are the user's; agents do not write them"
                bare = cmd[len(tools.NO_HOOKS_PREFIX):] if cmd.startswith(tools.NO_HOOKS_PREFIX) else cmd
                if deadcode.touches_keep(cmd):
                    if '.glance-allow' in cmd and deadcode._touches_named_file(cmd, '.glance-allow'):
                        return deadcode.allow_write_refusal()
                    return deadcode.keep_write_refusal()
                if tid and bare in (self.unboxed.get(tid), self.approved.get(tid)) and (bare == cmd or tid in self.repo_ok):
                    return None
                if args.get('dangerouslyDisableSandbox'):
                    return 'commands run in the sandbox; leave dangerouslyDisableSandbox out'
                if narrowed(self.proc_grants or [], self.grants()):
                    return 'your access changed; end your message now, commands work again right after'
                rule, which = tools.command_rule(self.session.meta, cmd)
                if rule == 'deny':
                    return tools.command_refusal(which)
                kind = classify_tool('bash', {'command': cmd})[0]
                if kind in deadcode.GATE_KINDS:
                    agent_id = self.session.id if ag == 'main' else ag
                    try:
                        proj = org.project_of(agent_id)
                    except Exception:
                        proj = None
                    if deadcode.gate_enabled(self.session.meta, proj):
                        root = deadcode.project_root(proj, self.root)
                        if root:
                            meta = self.session.meta if isinstance(self.session.meta, dict) else {}
                            kwargs = {k: (proj or {}).get(k, meta.get(k)) for k in ('max_function_lines', 'max_complexity', 'max_nesting', 'max_tiny_classes', 'max_line_length')}
                            res = deadcode.check(root, baseline=meta.get('deadcode_baseline'), **kwargs)
                            if res.get('problems'):
                                return deadcode.gate_message(res, limit=60)
                why = one_way(cmd)
                if why == tools.KILL_WHY and rule != 'ask' and tools.host_kill_authorized(cmd, str(self.session.id)):
                    why = None
                if why and rule != 'ask' and tools.repo_covered(self.session.meta, cmd, self.root):
                    if tid:
                        self.unboxed[tid] = cmd
                        self.repo_ok.add(tid)
                    why = None
                elif why or rule == 'ask':
                    detail = why or 'the user wants to be asked before %s runs' % ', '.join(which)
                    ans = tools.ask(ctx, 'gate', {'icon': classify_command(cmd), 'target': cmd, 'detail': detail, 'data': {'request': 'command', 'cwd': str(self.root)}})
                    if ans.get('decision') != 'approve':
                        return 'the user denied this command (%s). Do not work around it' % detail
                    if tid:
                        (self.unboxed if why else self.approved)[tid] = cmd
            elif name == 'WebFetch':
                url = str(args.get('url') or '')
                if '\\' in url or '@' in url.split('?', 1)[0].split('#', 1)[0]:
                    return 'URLs with a backslash or user@ are not fetched (parsers disagree on their host)'
                if urllib.parse.urlsplit(url).scheme not in ('http', 'https'):
                    return 'only http and https URLs are fetched'
                host = urllib.parse.urlsplit(url).hostname or ''
                if not host or local_host(host):
                    return '%s is this PC or the local network, which agents cannot reach' % (host or 'that address')
        except (tools.ToolError, tools.Queued) as e:
            return str(e)
        if ag == 'main':
            seat = org.seat_of(self.session.id)
            if seat:
                role = org.role_of(self.session.id) or {}
                perms = set(role.get('permissions', []))
                group = role.get('group')
                if group == 'planning':
                    return 'tool %s is not available for the planning group' % name
                if group == 'alignment':
                    if name not in ('Read', 'Glob', 'Grep', 'Bash'):
                        return 'tool %s is not available for the alignment group' % name
                    if name == 'Bash':
                        cmd = str(args.get('command') or '')
                        proj = org.project_of(self.session.id) or {}
                        check = str(proj.get('check') or './check').strip()
                        if cmd.strip() != check:
                            return 'alignment agents may only run the project check command: %s' % check
                if group == 'docs':
                    if name not in ('Read', 'Glob', 'Grep', 'Write', 'Edit', 'MultiEdit', 'NotebookEdit'):
                        return 'tool %s is not available for the docs group' % name
                if group == 'spec' and name == 'Bash':
                    kind0 = tools.classify_tool('bash', {'command': args.get('command') or ''})[0]
                    if kind0 != 'test':
                        return 'spec agents may only run test commands'
                if name == 'Bash' and 'run' not in perms:
                    return 'you may not run commands: your seat role has no run permission'
                if name in ('WebFetch', 'WebSearch') and 'web' not in perms:
                    return 'you may not fetch the web: your seat role has no web permission'
                if name in ('Task', 'Agent') and 'spawn' not in perms:
                    return 'you may not start subagents: your seat role has no spawn permission'
                if name in ('Write', 'Edit', 'MultiEdit', 'NotebookEdit') and 'write' not in perms:
                    return 'you may not write files: your seat role has no write permission'
        return None

    def _mcp_tools(self):
        hidden = agent.org_hidden(self.session.id)
        alone = self.alone()
        can_task = self.session.meta.get('can_task')
        out = []
        for t in GLANCE_TOOLS:
            name = t['name']
            if alone and name in agent.NEEDS_USER:
                continue
            if name == 'give_task' and (not can_task):
                continue
            if name in hidden:
                continue
            out.append({'name': name, 'description': t['description'], 'inputSchema': t['parameters']})
        return out

    def _mcp(self, m):
        method, mid = (m.get('method'), m.get('id'))
        if method == 'initialize':
            return _mcp_reply(mid, {'protocolVersion': (m.get('params') or {}).get('protocolVersion', '2024-11-05'), 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'glance', 'version': '1'}})
        if method == 'tools/list':
            return _mcp_reply(mid, {'tools': self._mcp_tools()})
        if method == 'tools/call':
            p = m.get('params') or {}
            if p.get('name') not in {t['name'] for t in GLANCE_TOOLS}:
                return _mcp_reply(mid, error='unknown tool %s' % p.get('name'))
            ctx = self._ctx('main')
            ctx.brief = self
            text, err = tools.run(ctx, p['name'], p.get('arguments') or {})
            if p['name'] == 'request_access' and (not err) and ('You now have' in text):
                text += ' For shell commands there, end your message first: you are continued at once.'
            return _mcp_reply(mid, {'content': [{'type': 'text', 'text': text}], 'isError': bool(err)})
        if mid is None:
            return _mcp_reply(None)
        return _mcp_reply(mid, error='unsupported method %s' % method)

    def _pre_tool(self, inp):
        ag = self.subagents.get(inp.get('parent_tool_use_id') or '', 'main')
        args, tid = (inp.get('tool_input') or {}, inp.get('tool_use_id'))
        why = self.decision(inp.get('tool_name'), args, ag, tid)
        out = {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny' if why else 'allow'}
        if why:
            out['permissionDecisionReason'] = 'glance: ' + why
        elif tid and args.get('command') and (self.unboxed.get(tid) == args['command']):
            out['updatedInput'] = dict(args, dangerouslyDisableSandbox=True)
            if tid in self.repo_ok:
                out['updatedInput']['command'] = tools.NO_HOOKS_PREFIX + args['command']
        return {'hookSpecificOutput': out}

    def _can_use(self, req):
        name, args = (req.get('tool_name'), req.get('input') or {})
        if name == 'SandboxNetworkAccess':
            host = str(args.get('host') or '')
            if local_host(host):
                return {'behavior': 'deny', 'message': 'glance: %s is this PC or the local network, which agents cannot reach' % host}
            return {'behavior': 'allow', 'updatedInput': args}
        why = self.decision(name, args, tid=req.get('tool_use_id'))
        if why:
            return {'behavior': 'deny', 'message': 'glance: ' + why}
        return {'behavior': 'allow', 'updatedInput': args}

def one_shot(model, prompt, timeout=120):
    exe = claude_bin()
    if not exe:
        raise providers.ProviderError('the claude command is not installed')
    r = subprocess.run([exe, '-p', '--output-format', 'json', '--model', model, '--tools', '', '--setting-sources', '', '--strict-mcp-config', '--no-session-persistence'], input=prompt, capture_output=True, text=True, timeout=timeout, env=subscription_env(), cwd='/tmp')
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise providers.ProviderError('claude failed: %s' % (r.stderr or r.stdout)[-400:])
    if data.get('is_error'):
        raise providers.ProviderError('claude: %s' % data.get('result'))
    return providers.Reply(text=data.get('result') or '', usage=data.get('usage'))
