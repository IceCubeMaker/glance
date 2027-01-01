import json
import os
import pathlib
import re
import secrets
import shutil
import threading
import urllib.error
import urllib.request
HERE = pathlib.Path(__file__).resolve().parent.parent
AUTH = pathlib.Path(os.path.expanduser('~/.local/share/opencode/auth.json'))
KEYS_FILE = pathlib.Path(os.path.expanduser(os.environ.get('GLANCE_KEYS_FILE') or '~/.config/glance/keys.json'))
PROVIDERS_DIR = pathlib.Path(os.path.expanduser(os.environ.get('GLANCE_PROVIDERS_DIR') or '~/.config/glance/providers.d'))
USER_CONFIG = pathlib.Path(os.path.expanduser(os.environ.get('GLANCE_PROVIDERS_FILE') or '~/.config/glance/providers.json'))
PROCESS_SESSION = 'ses_' + secrets.token_hex(12)

class ProviderError(Exception):

    def __init__(self, msg, retry=False, retry_after=None):
        super().__init__(msg)
        self.retry = retry
        self.retry_after = retry_after

def http_error(name, code, body, headers):
    text = body.decode(errors='replace')
    msg = text
    try:
        j = json.loads(text)
        j = j[0] if isinstance(j, list) and j else j
        msg = (j.get('error') or {}).get('message') or msg if isinstance(j, dict) else msg
    except (ValueError, AttributeError):
        pass
    wait = None
    ra = headers.get('Retry-After') if headers else None
    if ra and ra.strip().isdigit():
        wait = int(ra)
    else:
        m = re.search('"retryDelay":\\s*"(\\d+(?:\\.\\d+)?)s"|retry in (\\d+(?:\\.\\d+)?)\\s*s', text)
        if m:
            wait = float(m.group(1) or m.group(2))
    return ProviderError('%s: HTTP %d %s' % (name, code, ' '.join(str(msg).split())[:300]), retry=code == 429 or code >= 500, retry_after=wait)

class Reply:

    def __init__(self, text=None, tool_calls=None, raw=None, usage=None, stop=None):
        self.text = text or None
        self.tool_calls = tool_calls or []
        self.raw = raw
        self.usage = usage or {}
        self.stop = stop

class HostGate:

    def __init__(self, slots):
        self.slots, self.busy, self.queue = (slots, 0, [])
        self.cond = threading.Condition()

    def position(self, ticket):
        with self.cond:
            return self.queue.index(ticket) if ticket in self.queue else -1

    def acquire(self, stopped=lambda: False, on_wait=None):
        ticket = object()
        with self.cond:
            self.queue.append(ticket)
            told = False
            while self.busy >= self.slots or self.queue[0] is not ticket:
                if not told and on_wait:
                    told = True
                    ahead = self.queue.index(ticket) + self.busy
                    self.cond.release()
                    try:
                        on_wait(ahead)
                    finally:
                        self.cond.acquire()
                    continue
                if stopped():
                    self.queue.remove(ticket)
                    self.cond.notify_all()
                    return False
                self.cond.wait(0.25)
            self.queue.pop(0)
            self.busy += 1
            self.cond.notify_all()
            return True

    def release(self):
        with self.cond:
            self.busy -= 1
            self.cond.notify_all()
_gates, _gates_lock = ({}, threading.Lock())

def gate_for(p):
    host = p.get('host')
    if not host:
        return None
    with _gates_lock:
        if host not in _gates:
            _gates[host] = HostGate(int(p.get('slots', 1)))
        return _gates[host]

def load_config():
    cfg = json.loads((HERE / 'providers.json').read_text())
    extra = sorted(PROVIDERS_DIR.glob('*.json')) if PROVIDERS_DIR.is_dir() else []
    for f in extra + ([USER_CONFIG] if USER_CONFIG.exists() else []):
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError, AttributeError):
            continue
        for name, p in data.items():
            if isinstance(p, dict):
                cfg[name] = dict(cfg.get(name, {}), **p)
    return cfg

def public_list():
    out = []
    for name, p in load_config().items():
        if name.startswith('_'):
            continue
        if p.get('api') == 'claude-code' and (not shutil.which('claude')):
            continue
        out.append({'name': name, 'label': p.get('label', name), 'models': p.get('models', []), 'has_key': _key(p, name) is not None or not p.get('key')})
    return out


def fetch_models(name):
    """Fetch available model ids from a configured provider (best effort)."""
    cfg = load_config()
    p = cfg.get(name)
    if not isinstance(p, dict):
        raise ValueError("unknown provider")
    api = p.get("api", "openai")
    if api == "claude-code":
        return list(p.get("models", []))
    base = (p.get("base_url") or "").rstrip("/")
    key = _key(p, name)
    base_headers = {"Accept": "application/json", "User-Agent": "glance/1.0"}
    auth_headers = dict(base_headers)
    if key:
        auth_headers["Authorization"] = "Bearer " + key
    urls = []
    if base.endswith("/v1"):
        urls.append(base + "/models")
        urls.append(base[: -len("/v1")] + "/api/tags")  # ollama fallback
    elif base:
        urls.append(base + "/v1/models")
        urls.append(base + "/models")
        urls.append(base + "/api/tags")
    seen = set()
    out = []
    for url in urls:
        data = None
        for hdrs in ([base_headers, auth_headers] if key else [base_headers]):
            try:
                req = urllib.request.Request(url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=10) as r:
                    raw = r.read().decode("utf-8", "replace")
                data = json.loads(raw)
                break
            except Exception:
                continue
        if data is None:
            continue
        items = []
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            items = data["data"]
        elif isinstance(data, dict) and isinstance(data.get("models"), list):
            items = data["models"]
        elif isinstance(data, list):
            items = data
        for item in items:
            mid = item.get("id") or item.get("name") or item.get("model")
            if isinstance(mid, str) and mid and mid not in seen:
                seen.add(mid)
                out.append(mid)
        if out:
            break
    if not out:
        out = list(p.get("models", []))
    return out


def _own_keys():
    try:
        keys = json.loads(KEYS_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return keys if isinstance(keys, dict) else {}

def _key(p, name=None):
    src = p.get('key')
    if not src:
        return None
    own = _own_keys().get(name or p.get('name'))
    if isinstance(own, str) and own.strip():
        return own.strip()
    env = src.get('env')
    if env and os.environ.get(env):
        return os.environ[env]
    path = src.get('file')
    if path:
        f = pathlib.Path(os.path.expanduser(path))
        if f.exists():
            return f.read_text().strip()
    names = src.get('auth')
    if names:
        try:
            auth = json.loads(AUTH.read_text())
        except (OSError, ValueError):
            auth = {}
        for auth_name in names:
            entry = auth.get(auth_name)
            if isinstance(entry, dict) and entry.get('key'):
                return entry['key']
    return None

def get(name, model=None):
    cfg = load_config()
    if name not in cfg or name.startswith('_'):
        raise ProviderError('unknown provider %r' % name)
    p = dict(cfg[name], name=name)
    p['model'] = model or (p.get('models') or [None])[0]
    gate = gate_for(p)
    if not p['model']:
        raise ProviderError('provider %s has no model' % name)
    if p.get('api') == 'claude-code':
        prov = ClaudeCodeProvider(p)
    elif p.get('api') == 'anthropic':
        prov = AnthropicProvider(p)
    elif p.get('tools') is False:
        prov = JsonActionProvider(p)
    else:
        prov = OpenAIProvider(p)
    prov.gate, prov.host = (gate, p.get('host'))
    prov.context = int(p.get('context', 64000))
    prov.entry = {'provider': name, 'model': p['model']}
    return prov
MAX_CHAIN = 8

def label(prov):
    e = getattr(prov, 'entry', None) or {}
    return '%s/%s' % (e.get('provider'), e.get('model'))

def entries_of(meta):
    out = [e for e in meta.get('models') or [] if isinstance(e, dict) and isinstance(e.get('provider'), str)]
    if not out and meta.get('provider'):
        out = [{'provider': meta['provider'], 'model': meta.get('model')}]
    return out

def _entry(prov, name, model):
    return getattr(prov, 'entry', None) or {'provider': name, 'model': model or getattr(prov, 'model', None)}

def clean_entries(models):
    if not isinstance(models, list) or not models:
        raise ProviderError('at least one model is needed')
    out = []
    for e in models:
        if not isinstance(e, dict) or not isinstance(e.get('provider'), str) or (not e['provider'].strip()):
            raise ProviderError('each model needs a provider')
        name = e['provider'].strip()
        model = e.get('model')
        model = model.strip() if isinstance(model, str) and model.strip() else None
        entry = _entry(get(name, model), name, model)
        if entry not in out:
            out.append(entry)
    if len(out) > MAX_CHAIN:
        raise ProviderError('at most %d models' % MAX_CHAIN)
    return out

def chain(entries):
    out, first = ([], None)
    for e in entries:
        try:
            prov = get(e['provider'], e.get('model'))
            prov.entry = _entry(prov, e['provider'], e.get('model'))
            out.append(prov)
        except ProviderError as err:
            first = first or err
    if not out:
        raise first or ProviderError('no models')
    return out

def to_openai(messages, model=None):
    out = []
    for m in messages:
        raw = m.get('raw')
        if m['role'] == 'assistant' and raw and (raw[0] == 'openai') and (raw[1] == model):
            out.append(raw[2])
        elif m['role'] == 'assistant':
            msg = {'role': 'assistant', 'content': m.get('content')}
            if m.get('tool_calls'):
                msg['tool_calls'] = [{'id': c['id'], 'type': 'function', 'function': {'name': c['name'], 'arguments': json.dumps(c['args'])}} for c in m['tool_calls']]
            out.append(msg)
        elif m['role'] == 'tool':
            out.append({'role': 'tool', 'tool_call_id': m['tool_call_id'], 'content': m['content']})
        else:
            out.append({'role': m['role'], 'content': m['content']})
    return out

def from_openai(data):
    try:
        choice = data['choices'][0]
        msg = choice['message']
    except (KeyError, IndexError, TypeError):
        raise ProviderError('unexpected reply: %s' % json.dumps(data)[:300])
    calls = []
    for c in msg.get('tool_calls') or []:
        fn = c.get('function') or {}
        try:
            args = json.loads(fn.get('arguments') or '{}')
        except ValueError:
            args = {'_invalid_json': fn.get('arguments')}
        if not isinstance(args, dict):
            args = {'_invalid_json': fn.get('arguments')}
        calls.append({'id': c.get('id') or 'call_' + secrets.token_hex(4), 'name': fn.get('name', ''), 'args': args})
    text = msg.get('content')
    if isinstance(text, list):
        text = ''.join((part.get('text', '') for part in text if isinstance(part, dict)))
    native = {k: v for k, v in msg.items() if k not in ('reasoning_content',)}
    native['role'] = 'assistant'
    for c, call in zip(native.get('tool_calls') or [], calls):
        c['id'] = call['id']
    return Reply(text, calls, raw=('openai', None, native), usage=data.get('usage'), stop=choice.get('finish_reason'))

class OpenAIProvider:

    def __init__(self, p):
        self.p = p
        self.name, self.model = (p['name'], p['model'])
        self._context_info = None

    def context_info(self):
        if self._context_info is None:
            try:
                from glance.context_cap import resolve_context_window
                self._context_info = resolve_context_window(self.p, base_url=self.p.get('base_url'))
            except Exception:
                self._context_info = {'window': 32768, 'cap': 28672, 'source': 'fallback'}
        return self._context_info

    def _post(self, body):
        headers = {'Content-Type': 'application/json', 'User-Agent': 'glance/0.1'}
        key = _key(self.p)
        if self.p.get('key') and (not key):
            raise ProviderError('no API key for %s (%s)' % (self.name, self.p['key']))
        if key:
            headers['Authorization'] = 'Bearer ' + key
        for k, v in (self.p.get('headers') or {}).items():
            headers[k] = PROCESS_SESSION if v == '@session' else v
        req = urllib.request.Request(self.p['base_url'].rstrip('/') + '/chat/completions', data=json.dumps(body).encode(), headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=self.p.get('timeout', 300)) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise http_error(self.name, e.code, e.read()[:20000], e.headers)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ProviderError('%s: %s' % (self.name, getattr(e, 'reason', e)), retry=True)
        except ValueError:
            raise ProviderError('%s: reply was not JSON' % self.name)

    def chat(self, messages, tools):
        body = {'model': self.model, 'messages': to_openai(messages, self.model)}
        if tools:
            body['tools'] = [{'type': 'function', 'function': t} for t in tools]
        body.update(self.p.get('extra', {}))
        reply = from_openai(self._post(body))
        reply.raw = ('openai', self.model, reply.raw[2])
        return reply
JSON_PROTOCOL = 'You cannot call tools directly. Each turn, answer with exactly ONE JSON object and nothing else:\n  {"tool": "<name>", "args": {...}}   to use a tool (you will get its result next turn), or\n  {"final": "<short summary for the user>"}   when the task is finished.\nExample: {"tool": "read", "args": {"path": "README.md"}}\nTools (* = required argument):\n'

def first_json_object(text):
    if not text:
        return None
    for start in [m.start() for m in re.finditer('\\{', text)]:
        depth, in_str, esc = (0, False, False)
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == '\\':
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                    except ValueError:
                        break
                    if isinstance(obj, dict):
                        return obj
                    break
    return None

class JsonActionProvider(OpenAIProvider):

    def chat(self, messages, tools):
        from glance import repair
        listing = '\n'.join(('- %s: %s' % (repair.signature(t), t['description']) for t in tools))
        conv = []
        for m in messages:
            if m['role'] == 'system':
                conv.append({'role': 'system', 'content': m['content'] + '\n\n' + JSON_PROTOCOL + listing})
            elif m['role'] == 'assistant':
                conv.append({'role': 'assistant', 'content': m.get('raw_text') or m.get('content') or ''})
            elif m['role'] == 'tool':
                conv.append({'role': 'user', 'content': 'Result of %s:\n%s' % (m['name'], m['content'])})
            else:
                conv.append({'role': 'user', 'content': m['content']})
        body = {'model': self.model, 'messages': conv}
        body.update(self.p.get('extra', {}))
        reply = from_openai(self._post(body))
        raw = reply.text or ''
        obj = repair.repair_json(raw)
        call = repair._as_call(obj, {t['name'] for t in tools}) if obj else None
        if obj and call is None and isinstance(obj.get('tool'), str):
            call = {'name': obj['tool'], 'args': obj.get('args') if isinstance(obj.get('args'), dict) else {}}
        if call:
            r = Reply(None, [dict(call, id='call_' + secrets.token_hex(4))], stop='tool_calls')
        elif obj and 'final' in obj:
            r = Reply(str(obj['final']), [], stop='stop')
        else:
            r = Reply(raw, [], stop='stop')
        r.raw_text = raw
        return r
FALLBACK_MODELS = ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-1', 'claude-opus-5')

def to_anthropic(messages, model):
    system, out = ([], [])
    for m in messages:
        if m['role'] == 'system':
            system.append(m['content'])
        elif m['role'] == 'user':
            out.append({'role': 'user', 'content': m['content']})
        elif m['role'] == 'assistant':
            raw = m.get('raw')
            if raw and raw[0] == 'anthropic' and (raw[1] == model):
                out.append({'role': 'assistant', 'content': raw[2]})
                continue
            blocks = [{'type': 'text', 'text': m['content']}] if m.get('content') else []
            blocks += [{'type': 'tool_use', 'id': c['id'], 'name': c['name'], 'input': c['args']} for c in m.get('tool_calls') or []]
            out.append({'role': 'assistant', 'content': blocks})
        elif m['role'] == 'tool':
            block = {'type': 'tool_result', 'tool_use_id': m['tool_call_id'], 'content': m['content']}
            if m.get('is_error'):
                block['is_error'] = True
            if out and out[-1]['role'] == 'user' and isinstance(out[-1]['content'], list):
                out[-1]['content'].append(block)
            else:
                out.append({'role': 'user', 'content': [block]})
    return ('\n\n'.join(system), out)

def from_anthropic(resp, model):
    if resp.stop_reason == 'refusal':
        cat = getattr(getattr(resp, 'stop_details', None), 'category', None)
        raise ProviderError('the model declined this request (%s)' % (cat or 'no category'))
    text, calls = ([], [])
    for b in resp.content:
        if b.type == 'text':
            text.append(b.text)
        elif b.type == 'tool_use':
            calls.append({'id': b.id, 'name': b.name, 'args': dict(b.input) if isinstance(b.input, dict) else {}})
    usage = {'input_tokens': resp.usage.input_tokens, 'output_tokens': resp.usage.output_tokens}
    return Reply('\n'.join(text), calls, raw=('anthropic', model, resp.content), usage=usage, stop=resp.stop_reason)

class AnthropicProvider:

    def __init__(self, p, client=None):
        self.p = p
        self.name, self.model = (p['name'], p['model'])
        self._client = client

    def client(self):
        if self._client is None:
            try:
                import anthropic
            except ImportError:
                raise ProviderError('the anthropic Python package is not installed')
            key = _key(self.p)
            self._client = anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()
        return self._client

    def chat(self, messages, tools):
        system, msgs = to_anthropic(messages, self.model)
        kw = {'model': self.model, 'max_tokens': self.p.get('max_tokens', 16000), 'messages': msgs, 'tools': [{'name': t['name'], 'description': t['description'], 'input_schema': t['parameters']} for t in tools]}
        if system:
            kw['system'] = system
        if self.p.get('effort'):
            kw['output_config'] = {'effort': self.p['effort']}
        try:
            import anthropic
            errors = (anthropic.RateLimitError, anthropic.InternalServerError, anthropic.APIConnectionError)
            bad = anthropic.APIStatusError
        except ImportError:
            errors, bad = ((), ())
        try:
            if self.model in FALLBACK_MODELS:
                resp = self.client().beta.messages.create(betas=['server-side-fallback-2026-07-01'], fallbacks='default', **kw)
            else:
                resp = self.client().messages.create(**kw)
        except errors as e:
            raise ProviderError('%s: %s' % (self.name, e), retry=True)
        except bad as e:
            raise ProviderError('%s: %s' % (self.name, e))
        return from_anthropic(resp, self.model)

class ClaudeCodeProvider:
    engine = 'claude-code'

    def __init__(self, p):
        self.name, self.model = (p['name'], p['model'])

    def chat(self, messages, specs):
        from glance import claudecode
        prompt = '\n\n'.join((m['content'] for m in messages if isinstance(m.get('content'), str)))
        return claudecode.one_shot(self.model, prompt)
