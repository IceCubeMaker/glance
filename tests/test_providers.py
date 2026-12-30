import json
import os
import pathlib
import tempfile
import types
import unittest

from glance import providers as P


class OpenAIFormat(unittest.TestCase):
    def test_round_trip(self):
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "name": "read", "args": {"path": "a"}}]},
                {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "x"}]
        out = P.to_openai(msgs)
        self.assertEqual(out[2]["tool_calls"][0]["function"], {"name": "read", "arguments": '{"path": "a"}'})
        self.assertEqual(out[3], {"role": "tool", "tool_call_id": "c1", "content": "x"})

    def test_parse_reply(self):
        r = P.from_openai({"choices": [{"finish_reason": "tool_calls", "message": {"content": None, "tool_calls": [
            {"id": "", "function": {"name": "bash", "arguments": '{"command": "ls"}'}},
            {"id": "x", "function": {"name": "read", "arguments": "{broken"}}]}}]})
        self.assertEqual(r.tool_calls[0]["args"], {"command": "ls"})
        self.assertTrue(r.tool_calls[0]["id"])            # Gemini sends empty ids
        self.assertIn("_invalid_json", r.tool_calls[1]["args"])
        with self.assertRaises(P.ProviderError):
            P.from_openai({"error": "x"})

    def test_replays_native_message(self):
        """Gemini 3: extra fields on tool calls (thought_signature) must come back unchanged."""
        sig = {"google": {"thought_signature": "abc"}}
        p = P.OpenAIProvider({"name": "g", "model": "gem", "base_url": "http://x"})
        sent = []
        replies = iter([{"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "", "type": "function", "extra_content": sig, "function": {"name": "read", "arguments": "{}"}}]}}]},
            {"choices": [{"message": {"content": "ok"}}]}])
        p._post = lambda body: sent.append(body) or next(replies)
        r = p.chat([{"role": "user", "content": "go"}], [])
        hist = [{"role": "user", "content": "go"},
                {"role": "assistant", "content": None, "tool_calls": r.tool_calls, "raw": r.raw},
                {"role": "tool", "tool_call_id": r.tool_calls[0]["id"], "name": "read", "content": "x"}]
        p.chat(hist, [])
        replayed = sent[1]["messages"][1]
        self.assertEqual(replayed["tool_calls"][0]["extra_content"], sig)
        self.assertEqual(replayed["tool_calls"][0]["id"], r.tool_calls[0]["id"])
        self.assertEqual(sent[1]["messages"][2]["tool_call_id"], r.tool_calls[0]["id"])
        # another model gets the neutral form instead
        self.assertNotIn("extra_content", P.to_openai(hist, "other")[1]["tool_calls"][0])


class HttpErrors(unittest.TestCase):
    def test_retry_delay_and_message(self):
        body = json.dumps([{"error": {"code": 429, "message": "You exceeded your quota", "details": [
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}]}}], indent=2).encode()
        e = P.http_error("gemini", 429, body, {})
        self.assertEqual((e.retry, e.retry_after), (True, 37.0))
        self.assertIn("You exceeded your quota", str(e))
        self.assertEqual(P.http_error("x", 503, b"busy", {"Retry-After": "12"}).retry_after, 12)
        e = P.http_error("x", 400, b'{"error": {"message": "bad"}}', {})
        self.assertEqual((e.retry, str(e)), (False, "x: HTTP 400 bad"))


class JsonProtocol(unittest.TestCase):
    def test_first_json_object(self):
        self.assertEqual(P.first_json_object('sure: {"tool": "read", "args": {"path": "a}b"}} ok'),
                         {"tool": "read", "args": {"path": "a}b"}})
        self.assertIsNone(P.first_json_object("no json {here"))

    def test_provider_turns_text_into_calls(self):
        p = P.JsonActionProvider({"name": "t", "model": "m", "base_url": "http://x"})
        sent = []
        replies = iter(['I will read it. {"tool": "read", "args": {"path": "a.py"}}', '{"final": "done"}'])
        p._post = lambda body: sent.append(body) or {"choices": [{"message": {"content": next(replies)}}]}
        tools = [{"name": "read", "description": "Read", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}]
        r = p.chat([{"role": "system", "content": "sys"}, {"role": "user", "content": "go"}], tools)
        self.assertEqual(r.tool_calls[0]["name"], "read")
        self.assertIn("exactly ONE JSON object", sent[0]["messages"][0]["content"])
        self.assertNotIn("tools", sent[0])
        hist = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"},
                {"role": "assistant", "content": None, "tool_calls": r.tool_calls, "raw_text": r.raw_text},
                {"role": "tool", "tool_call_id": "c", "name": "read", "content": "print(1)"}]
        r2 = p.chat(hist, tools)
        self.assertEqual((r2.text, r2.tool_calls), ("done", []))
        self.assertIn('{"tool": "read"', sent[1]["messages"][2]["content"])
        self.assertEqual(sent[1]["messages"][3]["content"], "Result of read:\nprint(1)")


def block(**kw):
    return types.SimpleNamespace(**kw)


class Anthropic(unittest.TestCase):
    def test_history_conversion(self):
        raw = [block(type="thinking", thinking=""), block(type="tool_use", id="t1", name="read", input={"path": "a"})]
        msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "go"},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "name": "read", "args": {"path": "a"}}],
                 "raw": ("anthropic", "claude-opus-5-5", raw)},
                {"role": "tool", "tool_call_id": "t1", "name": "read", "content": "x"},
                {"role": "assistant", "content": "hm", "tool_calls": [{"id": "t2", "name": "a", "args": {}}, {"id": "t3", "name": "b", "args": {}}]},
                {"role": "tool", "tool_call_id": "t2", "name": "a", "content": "1"},
                {"role": "tool", "tool_call_id": "t3", "name": "b", "content": "2", "is_error": True}]
        system, out = P.to_anthropic(msgs, "claude-opus-5-5")
        self.assertEqual(system, "sys")
        self.assertIs(out[1]["content"], raw)                     # replayed unchanged (thinking blocks kept)
        self.assertEqual(out[3]["content"][1]["type"], "tool_use")
        self.assertEqual([b["tool_use_id"] for b in out[4]["content"]], ["t2", "t3"])   # one user message
        self.assertTrue(out[4]["content"][1]["is_error"])
        _, other = P.to_anthropic(msgs, "claude-haiku-5-5")       # another model: rebuilt from neutral form
        self.assertEqual(other[1]["content"][0]["type"], "tool_use")

    def fake_client(self, resp):
        calls = []

        class Msgs:
            def create(self, **kw):
                calls.append(kw)
                return resp
        c = types.SimpleNamespace(messages=Msgs(), beta=types.SimpleNamespace(messages=Msgs()))
        return c, calls

    def resp(self, stop="end_turn", content=None):
        return block(stop_reason=stop, content=content or [block(type="text", text="hi")],
                     usage=block(input_tokens=1, output_tokens=2), stop_details=block(category="cyber"))

    def test_request_shape_and_fallbacks(self):
        tools = [{"name": "read", "description": "d", "parameters": {"type": "object", "properties": {}}}]
        c, calls = self.fake_client(self.resp(content=[block(type="tool_use", id="t", name="read", input={"path": "a"})]))
        p = P.AnthropicProvider({"name": "anthropic", "model": "claude-opus-5-5", "effort": "medium"}, client=c)
        r = p.chat([{"role": "system", "content": "s"}, {"role": "user", "content": "u"}], tools)
        kw = calls[0]
        self.assertEqual(kw["betas"], ["server-side-fallback-2026-07-01"])
        self.assertEqual(kw["fallbacks"], "default")
        self.assertEqual(kw["output_config"], {"effort": "medium"})
        self.assertEqual(kw["tools"][0]["input_schema"], {"type": "object", "properties": {}})
        self.assertNotIn("tool_choice", kw)
        self.assertEqual(r.tool_calls, [{"id": "t", "name": "read", "args": {"path": "a"}}])
        c2, calls2 = self.fake_client(self.resp())
        P.AnthropicProvider({"name": "anthropic", "model": "claude-haiku-5-5"}, client=c2).chat([{"role": "user", "content": "u"}], [])
        self.assertNotIn("fallbacks", calls2[0])

    def test_refusal_is_an_error(self):
        c, _ = self.fake_client(self.resp(stop="refusal"))
        with self.assertRaises(P.ProviderError) as cm:
            P.AnthropicProvider({"name": "a", "model": "claude-opus-5-5"}, client=c).chat([{"role": "user", "content": "u"}], [])
        self.assertIn("cyber", str(cm.exception))


class Config(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        t = pathlib.Path(self.d.name)
        self.old = P.AUTH, P.USER_CONFIG, P.PROVIDERS_DIR, P.KEYS_FILE
        P.AUTH, P.USER_CONFIG, P.PROVIDERS_DIR, P.KEYS_FILE = t / "auth.json", t / "providers.json", t / "providers.d", t / "keys.json"

    def tearDown(self):
        P.AUTH, P.USER_CONFIG, P.PROVIDERS_DIR, P.KEYS_FILE = self.old
        self.d.cleanup()

    def test_keys_and_overrides(self):
        P.AUTH.write_text(json.dumps({"opencode": {"key": "K1"}}))
        P.USER_CONFIG.write_text(json.dumps({"ollama": {"base_url": "http://other/v1"}, "mine": {"api": "openai", "base_url": "http://m/v1", "models": ["m1"]}}))
        self.assertEqual(P._key({"key": {"auth": ["opencode-go", "opencode"]}}), "K1")
        cfg = P.load_config()
        self.assertEqual(cfg["ollama"]["base_url"], "http://other/v1")
        self.assertEqual(cfg["ollama"]["models"], json.loads((P.HERE / "providers.json").read_text())["ollama"]["models"])
        self.assertEqual(P.get("mine").model, "m1")
        self.assertIsInstance(P.get("ollama"), P.JsonActionProvider)
        self.assertTrue(all("key" not in p or p["key"] is not True for p in P.public_list()))
        with self.assertRaises(P.ProviderError):
            P.get("nope")

    def test_no_personal_providers_built_in(self):
        """Local servers are the user's to add (providers.d or providers.json), never shipped."""
        for name, p in json.loads((P.HERE / "providers.json").read_text()).items():
            if isinstance(p, dict) and p.get("base_url"):
                host = p["base_url"].split("/")[2].split(":")[0]
                self.assertTrue(host in ("127.0.0.1", "localhost") or "." in host and not host[0].isdigit(), (name, host))

    def test_providers_d_then_user_file(self):
        P.PROVIDERS_DIR.mkdir()
        (P.PROVIDERS_DIR / "10-nix.json").write_text(json.dumps({"box": {"api": "openai", "base_url": "http://box:8080/v1", "models": ["a", "b"], "label": "Box"}}))
        (P.PROVIDERS_DIR / "20-broken.json").write_text("{not json")
        P.USER_CONFIG.write_text(json.dumps({"box": {"label": "My box"}}))
        cfg = P.load_config()
        self.assertEqual((cfg["box"]["label"], cfg["box"]["base_url"], cfg["box"]["models"]), ("My box", "http://box:8080/v1", ["a", "b"]))
        self.assertEqual(P.get("box").model, "a")

    def test_own_keys_file_comes_first(self):
        P.AUTH.write_text(json.dumps({"openrouter": {"key": "FROM-OPENCODE"}}))
        self.assertEqual(P._key(P.load_config()["openrouter"], "openrouter"), "FROM-OPENCODE")
        P.KEYS_FILE.write_text(json.dumps({"openrouter": "OWN"}))
        self.assertEqual(P._key(P.load_config()["openrouter"], "openrouter"), "OWN")
        self.assertTrue(next(p for p in P.public_list() if p["name"] == "openrouter")["has_key"])


if __name__ == "__main__":
    unittest.main()
