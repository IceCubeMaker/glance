#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

GUARD="${UI_TEXT_GUARD:-$HOME/.config/opencode/tools/ui-text-guard}"
if [[ ! -x "$GUARD" ]]; then
  echo "FAIL: ui-text-guard not executable: $GUARD"
  echo "Set UI_TEXT_GUARD to the opencode ui-text-guard path."
  exit 2
fi

PORT="${GLANCE_TEXT_CLIP_PORT:-}"
if [[ -z "$PORT" ]]; then
  PORT="$(python3 - <<'PY'
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
PY
)"
fi

OUT="${GLANCE_TEXT_CLIP_OUT:-/tmp/glance-text-clip-$PORT}"
STATE="$OUT/state"
SHOTS="$OUT/shots"
mkdir -p "$STATE" "$SHOTS"

GLANCE_STATE="$STATE" python3 -m glance.server --port "$PORT" --replay fixtures/demo.jsonl --instant >"$OUT/server.log" 2>&1 &
SERVER_PID=$!
cleanup() {
  kill "$SERVER_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 50); do
  if curl -fsS "http://127.0.0.1:$PORT/" >/dev/null 2>&1; then break; fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "FAIL: glance server exited; see $OUT/server.log"
    tail -40 "$OUT/server.log"
    exit 2
  fi
  sleep 0.2
done
curl -fsS "http://127.0.0.1:$PORT/" >/dev/null

DESKTOP_STEPS='[{"wait":1500},{"type":"[id=pick-path]","text":"/home/franz/glance"},{"click":"[id=pick-go]"},{"wait":900},{"type":"[id=proj-name]","text":"Clip Proj"},{"click":"[id=proj-create]"},{"wait":1200},{"click":"[id=new]"},{"wait":300},{"type":"[name=title]","text":"Very long verification agent title that must wrap or remain fully readable"},{"type":"[name=identity]","text":"This is a deliberately long identity prompt used to verify that text inside the new-agent dialog wraps, grows, or scrolls instead of being clipped by a fixed-height container."},{"click":"[id=go]"},{"wait":1200},{"type":".add-task textarea","text":"A very long task description with a long unbroken token Supercalifragilisticexpialidocious and enough words to force wrapping inside the task editor."},{"wait":500}]'
MOBILE_STEPS='[{"click":"[id=menu]","force":true},{"wait":500}]'

desktop_rc=0
mobile_rc=0
"$GUARD" --require --url "http://127.0.0.1:$PORT/" --viewport 1366x900 --steps "$DESKTOP_STEPS" --timeout 35 --screenshot-dir "$SHOTS/desktop" --json >"$OUT/desktop.json" || desktop_rc=$?
"$GUARD" --require --url "http://127.0.0.1:$PORT/" --viewport 390x844 --steps "$MOBILE_STEPS" --auto --max-actions 8 --timeout 35 --screenshot-dir "$SHOTS/mobile" --json >"$OUT/mobile.json" || mobile_rc=$?

summarize() {
  local name="$1" file="$2"
  python3 - "$name" "$file" <<'PY'
import json, sys
name, path = sys.argv[1], sys.argv[2]
failed = False
try:
    data = json.load(open(path, encoding="utf-8"))
except Exception as exc:
    print(f"FAIL {name}: no JSON result ({exc})")
    raise SystemExit(1)
if data.get("runtimeError"):
    print(f"FAIL {name}: {str(data['runtimeError'])[:300]}")
    failed = True
for run in data.get("runs", []):
    for f in run.get("findings", []):
        sample = (f.get("samples") or [f.get("text", "")])[0]
        print(f"{f['severity'].upper()} {name} {run.get('viewport')} {f.get('selector')} {sample[:110]!r} — {f.get('message', '')[:180]}")
        if f.get("severity") == "error":
            failed = True
    for interaction in run.get("interactions", []):
        if interaction.get("ok"):
            continue
        phase = str(interaction.get("phase", ""))
        line = f"WARN {name} interaction {interaction.get('selector')}: {str(interaction.get('error', ''))[:180]}"
        if phase.startswith("hover") or phase.startswith("focus"):
            print(line)
        else:
            print(f"FAIL {name} interaction {interaction.get('selector')} ({phase}): {str(interaction.get('error', ''))[:180]}")
            failed = True
raise SystemExit(1 if failed else 0)
PY
}

summary_fail=0
summarize desktop "$OUT/desktop.json" || summary_fail=1
summarize mobile "$OUT/mobile.json" || summary_fail=1

if [[ "$desktop_rc" -ne 0 || "$mobile_rc" -ne 0 || "$summary_fail" -ne 0 ]]; then
  echo "FAIL: text clipping guard failed (desktop=$desktop_rc mobile=$mobile_rc summary=$summary_fail); evidence: $OUT"
  echo "Server log tail:"
  tail -20 "$OUT/server.log" || true
  exit 1
fi

echo "ALL PASS: Glance text remains readable after desktop and mobile interactions; evidence: $OUT"
