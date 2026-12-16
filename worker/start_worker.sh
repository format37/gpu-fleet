#!/bin/bash
# start_worker.sh — universal gpu-fleet worker launcher for ANY docker machine
# (this box, another LAN machine, or a rented VPS). One container per GPU.
#
# Usage:
#   ./start_worker.sh --server http://SERVER:8377 --token-file /path/to/token [--gpu 0,1|all] [options]
#   FLEET_SERVER=... FLEET_TOKEN=... ./start_worker.sh --gpu all
#
# Options:
#   --server URL        fleet server (or FLEET_SERVER env)
#   --token TOK         worker API token (or FLEET_TOKEN env)
#   --token-file PATH   token file — mounted read-only into the container (keeps it out of `docker inspect`)
#   --gpu LIST          GPU indices ("0", "0,2", "all" = every visible GPU; default all)
#   --id-prefix NAME    container/worker names <prefix>-gpu<N> (default: hostname)
#   --image TAG         image to run (default format37/gpufleet:latest)
#   --cache-dir DIR     host cache root (default ~/.cache/gpufleet)
#   --dry-run           resolve image + print docker commands, don't run
#
# Image resolution order: already local -> docker pull -> fleet server tarball
# (/v1/image, token-gated) with auto-retag. So it works with or without a
# Docker Hub login, as long as the machine can reach the fleet server.
set -euo pipefail

SERVER=${FLEET_SERVER:-}
TOKEN=${FLEET_TOKEN:-}
TOKEN_FILE=${FLEET_TOKEN_FILE:-}
GPU_SEL=all
ID_PREFIX=$(hostname -s 2>/dev/null || echo fleet)
IMAGE=${IMAGE:-format37/gpufleet:latest}
CACHE_ROOT=${CACHE_ROOT:-$HOME/.cache/gpufleet}
DRY=0

while [ $# -gt 0 ]; do
    case "$1" in
        --server) SERVER=$2; shift 2;;
        --token) TOKEN=$2; shift 2;;
        --token-file) TOKEN_FILE=$2; shift 2;;
        --gpu) GPU_SEL=$2; shift 2;;
        --id-prefix) ID_PREFIX=$2; shift 2;;
        --image) IMAGE=$2; shift 2;;
        --cache-dir) CACHE_ROOT=$2; shift 2;;
        --dry-run) DRY=1; shift;;
        -h|--help) sed -n '2,20p' "$0"; exit 0;;
        *) echo "unknown arg: $1" >&2; exit 2;;
    esac
done

[ -n "$SERVER" ] || { echo "need --server (or FLEET_SERVER)" >&2; exit 2; }
[ -n "$TOKEN" ] || [ -n "$TOKEN_FILE" ] || { echo "need --token / --token-file (or FLEET_TOKEN)" >&2; exit 2; }
command -v docker >/dev/null || { echo "docker not found" >&2; exit 1; }

# ---- nvidia runtime preflight ----
# Containers only see GPUs when the nvidia runtime is registered with docker
# (start_worker passes --gpus device=N, which needs it regardless of the
# daemon's default-runtime). Without it the worker crash-loops inside the
# container with "FATAL: no GPU visible at device 0" — fail here instead.
if ! docker info 2>/dev/null | grep -qi nvidia; then
    echo "ERROR: docker has no nvidia runtime registered — containers would see no GPU" >&2
    echo "       (the worker would crash-loop: 'FATAL: no GPU visible at device 0')." >&2
    echo "       Fix: install nvidia-container-toolkit, then:" >&2
    echo "         sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker" >&2
    exit 1
fi

# ---- GPU selection ----
if command -v nvidia-smi >/dev/null 2>&1; then
    ALL_GPUS=$(nvidia-smi --query-gpu=index --format=csv,noheader | tr -d ' ')
else
    ALL_GPUS=""
fi
if [ "$GPU_SEL" = "all" ]; then
    GPUS="$ALL_GPUS"
    [ -n "$GPUS" ] || { echo "no GPUs visible (nvidia-smi failed / no NVIDIA driver?)" >&2; exit 1; }
else
    GPUS=$(echo "$GPU_SEL" | tr ',' ' ')
fi

# ---- image resolution: local -> pull -> server tarball ----
ensure_image() {
    if docker image inspect "$IMAGE" >/dev/null 2>&1; then
        echo "image: $IMAGE (local)"
        return 0
    fi
    echo "image: $IMAGE not local — trying docker pull ..."
    if docker pull "$IMAGE" >/dev/null 2>&1; then
        echo "  pulled from registry"
        return 0
    fi
    if [ -n "$TOKEN" ]; then AUTH="Authorization: Bearer $TOKEN"; else AUTH="Authorization: Bearer $(cat "$TOKEN_FILE")"; fi
    echo "  pull failed — trying fleet server tarball (/v1/image) ..."
    TMP=$(mktemp /tmp/gpufleet.XXXXXX.tar.gz)
    curl -fsSL --max-time 1800 -H "$AUTH" -o "$TMP" "$SERVER/v1/image" || {
        echo "  server tarball fetch failed (publish an image first: worker/publish_image.sh)" >&2
        rm -f "$TMP"; return 1; }
    docker load < "$TMP"
    rm -f "$TMP"
    if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
        LATEST=$(docker images --format '{{.Repository}}:{{.Tag}}' | grep -E 'gpufleet.*:latest' | head -1)
        [ -n "$LATEST" ] && { echo "  retaging $LATEST -> $IMAGE"; docker tag "$LATEST" "$IMAGE"; }
    fi
    docker image inspect "$IMAGE" >/dev/null 2>&1 || { echo "  image $IMAGE still missing after load" >&2; return 1; }
    echo "  loaded from fleet server"
}

ensure_image

# ---- launch one container per GPU ----
for idx in $GPUS; do
    name="${ID_PREFIX}-gpu${idx}"
    cache="$CACHE_ROOT/gpu${idx}"
    RUN=(docker run -d --name "$name" --restart unless-stopped
         --gpus "device=$idx"
         --add-host host.docker.internal:host-gateway
         -e NVIDIA_VISIBLE_DEVICES="$idx" -e FLEET_DEVICE=0
         -e FLEET_SERVER="$SERVER" -e FLEET_WORKER_ID="$name"
         -v "$cache:/var/cache/gpufleet")
    if [ -n "$TOKEN_FILE" ]; then
        RUN+=(-v "$TOKEN_FILE:/run/secrets/fleet_token:ro" -e FLEET_TOKEN_FILE=/run/secrets/fleet_token)
    else
        RUN+=(-e FLEET_TOKEN="$TOKEN")
    fi
    RUN+=("$IMAGE")
    if [ "$DRY" = 1 ]; then
        printf 'DRY-RUN (image %s):\n  %s\n' "$IMAGE" "$(printf '%q ' "${RUN[@]}")"
        continue
    fi
    mkdir -p "$cache"
    docker rm -f "$name" >/dev/null 2>&1 || true
    "${RUN[@]}" >/dev/null
    echo "started $name on GPU $idx — watch: docker logs -f $name"
done

if [ "$DRY" = 0 ]; then
    TOK_HINT=${TOKEN:-<TOKEN>}
    echo "done. Verify it joined — the log must reach 'registered as ...' + a claim:"
    echo "  docker logs -f $name"
    echo "  curl -s -H \"Authorization: Bearer $TOK_HINT\" $SERVER/v1/status   # or open $SERVER/stats"
    echo "note: server/fleetctl.py reads the SERVER state db — only meaningful on the server host."
fi