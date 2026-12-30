#!/usr/bin/env bash
# on myserver (copied to /tmp/glance-run-live.sh), run inside env.sh: live real-model UI test, args PROVIDER MODEL
cd /tmp/glance-run
export GLANCE_STATE=/tmp/glance-run-state
stop() { pid=$(ss -ltnpH "sport = :$1" | grep -o 'pid=[0-9]*' | cut -d= -f2 | head -1); [ -n "$pid" ] && kill "$pid"; sleep 0.5; }
stop 47795; rm -rf "$GLANCE_STATE"
rm -rf /tmp/glance-run-scratch && mkdir -p /tmp/glance-run-scratch && git -C /tmp/glance-run-scratch init -q && echo "# s" > /tmp/glance-run-scratch/README.md && git -C /tmp/glance-run-scratch add -A && git -C /tmp/glance-run-scratch -c user.name=t -c user.email=t@t commit -qm init
GLANCE_PROVIDERS_FILE=/tmp/glance-run-providers.json setsid python3 -m glance.server --port 47795 > /tmp/glance-run-server.log 2>&1 < /dev/null &
sleep 1.5
GLANCE_PROVIDERS_FILE=/tmp/glance-run-providers.json E2E_TURN_WAIT=600 python3 tests/e2e_live.py http://127.0.0.1:47795 /tmp/glance-run-scratch /tmp/glance-run-out/live "$1" "$2"
stop 47795
