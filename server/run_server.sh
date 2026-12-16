#!/bin/bash
# run_server.sh — start (or restart) the gpu-fleet job server on this machine.
# Idempotent: kills a previous instance first. Logs append to state/server.log.
set -e
cd "$(dirname "$0")"
PORT=${FLEET_PORT:-8377}
pkill -f 'fleet_server.py' 2>/dev/null || true
sleep 1
mkdir -p state
( nohup python3 fleet_server.py --port "$PORT" >> state/server.log 2>&1 & )
sleep 2
if curl -s --max-time 5 "http://127.0.0.1:$PORT/v1/ping" | grep -q '"ok": true'; then
    echo "fleet server up on port $PORT (state: $(pwd)/state, token: state/token)"
else
    echo "server FAILED to start — check state/server.log"; exit 1
fi