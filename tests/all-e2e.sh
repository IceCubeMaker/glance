#!/usr/bin/env bash
# run every glance browser test against scratch servers on :47797 (local machine, capped)
# usage: tests/all-e2e.sh [PROVIDER MODEL]   -- the real model the live and map tests use (default dory dory: a
# provider from your providers.d / providers.json); the other tests use a fake "testbox" provider
LIVE_PROVIDER=${1:-dory} LIVE_MODEL=${2:-dory}
P=$(nix build --no-link --print-out-paths nixpkgs#passt 2>/dev/null | head -1)
cd "$(dirname "$0")/.."
stop() { pid=$(ss -ltnpH 'sport = :47797' | grep -o 'pid=[0-9]*' | cut -d= -f2 | head -1); [ -n "$pid" ] && kill $pid; sleep 0.5; }
mkdir -p /tmp/glance-all
echo '{"testbox": {"label": "Test box", "api": "openai", "base_url": "http://127.0.0.1:9/v1", "models": ["tb-1", "tb-2", "tb-3"]}, "testbox2": {"label": "Test box 2", "api": "openai", "base_url": "http://127.0.0.1:9/v1", "models": ["t2-a", "t2-b"]}}' > /tmp/glance-all/test-providers.json
serve() { stop; rm -rf /tmp/glance-all/state; GLANCE_PROVIDERS_FILE=/tmp/glance-all/test-providers.json GLANCE_STATE=/tmp/glance-all/state GLANCE_PASTA=$P/bin/pasta setsid python3 -m glance.server --port 47797 "$@" > /tmp/glance-all/server.log 2>&1 < /dev/null & sleep 1.5; }
CAP=${GLANCE_CAP:-/etc/nixos/scripts/capped-run.sh}   # a RAM cap wrapper if you have one; else commands run as they are
cap() { if [ -x "$CAP" ]; then "$CAP" -m 1400M -- "$@"; else "$@"; fi; }
run() { cap nix-shell -p 'python3.withPackages(p:[p.websocket-client])' --run "$*" 2>&1 | grep -E 'FAIL|ALL PASS|failed|capped|Error'; }
mkdir -p /tmp/glance-all
echo "== replay"; serve --replay fixtures/demo.jsonl --speed 1; SID=$(head -1 /tmp/glance-all/server.log | awk '{print $3}'); run python3 tests/e2e_cdp.py http://127.0.0.1:47797 $SID /tmp/glance-all/e2e
echo "== layout"; run python3 tests/e2e_layout.py http://127.0.0.1:47797 /tmp/glance-all/layout
echo "== phone permissions"; serve; run python3 tests/e2e_phone_permissions.py http://127.0.0.1:47797 /tmp/glance-all/phone-perm /tmp/glance-all/state
echo "== delete"; serve; run python3 tests/e2e_delete.py http://127.0.0.1:47797 /tmp/glance-all/delete
echo "== world"; run python3 tests/e2e_world.py http://127.0.0.1:47797 /tmp/glance-all/world
echo "== needs"; run python3 tests/e2e_needs.py /tmp/glance-all/needs
echo "== install";run python3 tests/e2e_install.py http://127.0.0.1:47797 /tmp/glance-all/install
echo "== preview"; serve; run python3 tests/e2e_preview.py http://127.0.0.1:47797 /tmp/glance-all/preview
echo "== models"; serve; run python3 tests/e2e_models.py http://127.0.0.1:47797 /tmp/glance-all/models
echo "== tasks"; serve; run python3 tests/e2e_tasks.py http://127.0.0.1:47797 /tmp/glance-all/tasks testbox tb-1
echo "== org"; serve; run python3 tests/e2e_org.py http://127.0.0.1:47797 /tmp/glance-all/org
echo "== ui glitches"; serve; run python3 tests/e2e_ui_glitches.py http://127.0.0.1:47797 /tmp/glance-all/glitches
echo "== text clipping"; run tests/e2e_text_clip.sh
echo "== thought"; serve --replay fixtures/think.jsonl --instant; run python3 tests/e2e_thought.py http://127.0.0.1:47797 /tmp/glance-all/thought
echo "== live"; serve; rm -rf /tmp/glance-all/scratch && mkdir -p /tmp/glance-all/scratch && git -C /tmp/glance-all/scratch init -q && echo s > /tmp/glance-all/scratch/README.md
run python3 tests/e2e_live.py http://127.0.0.1:47797 /tmp/glance-all/scratch /tmp/glance-all/live "$LIVE_PROVIDER" "$LIVE_MODEL"
echo "== map"; serve; rm -rf /tmp/glance-all/w && mkdir -p /tmp/glance-all/w; run python3 tests/e2e_map.py http://127.0.0.1:47797 /tmp/glance-all/w /tmp/glance-all/map "$LIVE_PROVIDER" "$LIVE_MODEL"
stop
