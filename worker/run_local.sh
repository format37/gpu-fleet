#!/bin/bash
# run_local.sh — launch/stop gpu-fleet worker containers on THIS machine, one per GPU.
#
#   ./run_local.sh start <gpu-index>...     e.g.  ./run_local.sh start 1 2
#   ./run_local.sh stop  <gpu-index>...     e.g.  ./run_local.sh stop 1 2
#   ./run_local.sh status
#   ./run_local.sh build                    (rebuild image after source/binary changes)
#
# Env: FLEET_PORT (default 8377), FLEET_IMAGE (default gpufleet:latest)
# The fleet server must already be running (server/run_server.sh or fleet_server.py).
set -e
cd "$(dirname "$0")"
FLEET_DIR=$(cd .. && pwd)
PORT=${FLEET_PORT:-8377}
IMAGE=${FLEET_IMAGE:-format37/gpufleet:latest}
# default: server on this machine; override to point workers at a VPS-hosted server:
#   FLEET_SERVER_URL=https://fleet.latentstate.dev FLEET_TOKEN_HOST=/path/to/token ./run_local.sh restart 0 1 2
SERVER_URL=${FLEET_SERVER_URL:-http://host.docker.internal:$PORT}
TOKEN_FILE=${FLEET_TOKEN_HOST:-$FLEET_DIR/server/state/token}
CACHE_ROOT=$FLEET_DIR/worker/cache

cmd_build() {
    [ -f enum ] || { echo "enum binary missing — run ../build_fat.sh first"; exit 1; }
    docker build -t "$IMAGE" .
    echo "built $IMAGE"
}

run_one() {
    local idx=$1
    local name="fleet-gpu$idx"
    docker rm -f "$name" >/dev/null 2>&1 || true
    mkdir -p "$CACHE_ROOT/gpu$idx"
    # NVIDIA_VISIBLE_DEVICES scopes the container to one GPU (default runtime = nvidia);
    # inside the container it is device 0.
    docker run -d --name "$name" \
        --restart unless-stopped \
        --add-host host.docker.internal:host-gateway \
        -e NVIDIA_VISIBLE_DEVICES="$idx" \
        -e FLEET_DEVICE=0 \
        -e FLEET_SERVER="$SERVER_URL" \
        -e FLEET_WORKER_ID="$name" \
        -e FLEET_WIPE_HITS=0 \
        -v "$TOKEN_FILE:/run/secrets/fleet_token:ro" \
        -e FLEET_TOKEN_FILE=/run/secrets/fleet_token \
        -v "$CACHE_ROOT/gpu$idx:/var/cache/gpufleet" \
        "$IMAGE"
    echo "started $name on GPU $idx (cache: $CACHE_ROOT/gpu$idx)"
}

stop_one() {
    docker rm -f "fleet-gpu$1" >/dev/null 2>&1 && echo "stopped fleet-gpu$1" || echo "no fleet-gpu$1"
}

case "${1:-}" in
    build) cmd_build ;;
    start)
        [ $# -ge 2 ] || { echo "usage: $0 start <gpu-index>..."; exit 2; }
        [ -f "$TOKEN_FILE" ] || { echo "no token at $TOKEN_FILE — start the server once first"; exit 1; }
        docker image inspect "$IMAGE" >/dev/null 2>&1 || cmd_build
        for g in "${@:2}"; do run_one "$g"; done
        ;;
    stop)
        [ $# -ge 2 ] || { echo "usage: $0 stop <gpu-index>..."; exit 2; }
        for g in "${@:2}"; do stop_one "$g"; done
        ;;
    restart)
        [ $# -ge 2 ] || { echo "usage: $0 restart <gpu-index>..."; exit 2; }
        for g in "${@:2}"; do stop_one "$g"; run_one "$g"; done
        ;;
    status)
        docker ps -a --filter 'name=fleet-gpu' --format '{{.Names}}\t{{.Status}}' || true
        ;;
    logs)
        exec docker logs -f "fleet-gpu${2:-1}"
        ;;
    *)
        echo "usage: $0 {build|start|stop|restart|status|logs <idx>}"; exit 2 ;;
esac