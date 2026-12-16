#!/bin/bash
# run_nohup.sh — run the gpu-fleet worker directly on the host (no Docker),
# one background process per GPU, under nohup. For GPU boxes/VPSes that have
# the NVIDIA driver but no Docker.
#
# Needs on the host: python3, nvidia-smi + the NVIDIA driver (libcuda), and the
# `enum` binary next to this script (copy worker/enum + worker/worker.py over,
# or run ../build_fat.sh on an x86-64 box with the CUDA toolkit).
#
#   ./run_nohup.sh start [gpu-index ...|all]   # default: GPU 0; "all" = every visible GPU
#   ./run_nohup.sh stop  [gpu-index ...]       # default: all started here
#   ./run_nohup.sh status
#   ./run_nohup.sh logs <gpu-index>
#
# On `start`, the big read-only data files (target_db.bin, row_offsets.bin,
# bip39-english.txt) are fetched ONCE into a shared dir (resumable), then every
# worker is pointed there via FLEET_DATA_DIR — no per-GPU re-download. Matters on
# a tight uplink: a 4-GPU box fetches ~540MB once, not four times.
#
# Env (override as needed):
#   FLEET_SERVER   fleet server URL      (default https://gpu.latentstate.dev)
#   FLEET_TOKEN_FILE   path to worker API token file   (default ./token)
#   FLEET_TOKEN        token value (alternative to the file)
#   ID_PREFIX      worker/process name prefix          (default hostname -s)
#   CACHE_ROOT     host cache root (one subdir per GPU) (default ~/.cache/gpufleet)
#   FLEET_DATA_DIR shared read-only data dir            (default $CACHE_ROOT/data)
set -euo pipefail
cd "$(dirname "$0")"
HERE=$(pwd)

FLEET_SERVER=${FLEET_SERVER:-https://gpu.latentstate.dev}
FLEET_TOKEN_FILE=${FLEET_TOKEN_FILE:-$HERE/token}
FLEET_TOKEN=${FLEET_TOKEN:-}
ENUM=${FLEET_ENUM:-$HERE/enum}
ID_PREFIX=${ID_PREFIX:-$(hostname -s 2>/dev/null || echo fleet)}
CACHE_ROOT=${CACHE_ROOT:-$HOME/.cache/gpufleet}
RUN_DIR=${RUN_DIR:-$CACHE_ROOT/run}        # pid + log files live here
DATA_DIR=${FLEET_DATA_DIR:-$CACHE_ROOT/data}
DATA_FILES="target_db.bin row_offsets.bin bip39-english.txt"
mkdir -p "$RUN_DIR"

auth_header() {
    if [ -n "$FLEET_TOKEN" ]; then echo "Authorization: Bearer $FLEET_TOKEN"
    else echo "Authorization: Bearer $(cat "$FLEET_TOKEN_FILE")"; fi
}

# Fetch the shared data files once (resumable). Final files appear only after a
# size+sha256 check, so workers reading DATA_DIR never see a partial file.
# Sets STAGED=1 on success (workers then skip their own download).
STAGED=0
stage_data() {
    command -v curl >/dev/null || { echo "curl not found — skipping shared staging; each worker downloads its own copy"; return 0; }
    local auth manifest; auth=$(auth_header)
    manifest=$(curl -fsSL --retry 5 --retry-delay 5 -H "$auth" "$FLEET_SERVER/v1/manifest") \
        || { echo "manifest fetch failed — skipping shared staging; workers download individually"; return 0; }
    mkdir -p "$DATA_DIR"
    local name size sha dest got
    for name in $DATA_FILES; do
        size=$(printf '%s' "$manifest" | python3 -c "import sys,json;print(json.load(sys.stdin)['files']['$name']['size'])") || return 0
        sha=$(printf '%s' "$manifest" | python3 -c "import sys,json;print(json.load(sys.stdin)['files']['$name'].get('sha256',''))") || true
        dest="$DATA_DIR/$name"
        if [ -f "$dest" ] && [ "$(stat -c%s "$dest" 2>/dev/null)" = "$size" ]; then
            echo "data: $name present ($size bytes)"; continue
        fi
        echo "data: fetching $name ($size bytes) -> shared dir (resumable) ..."
        curl -fL --retry 20 --retry-delay 5 --retry-all-errors -C - \
             -H "$auth" -o "$dest.part" "$FLEET_SERVER/v1/data/$name" \
            || { echo "  $name: download failed — skipping shared staging; workers download individually"; return 0; }
        [ "$(stat -c%s "$dest.part" 2>/dev/null)" = "$size" ] \
            || { echo "  $name: size mismatch — skipping shared staging"; rm -f "$dest.part"; return 0; }
        if [ -n "$sha" ] && command -v sha256sum >/dev/null; then
            got=$(sha256sum "$dest.part" | cut -d' ' -f1)
            [ "$got" = "$sha" ] || { echo "  $name: sha256 mismatch — skipping shared staging"; rm -f "$dest.part"; return 0; }
        fi
        mv "$dest.part" "$dest"
        echo "  $name: ok"
    done
    STAGED=1
    echo "shared data ready in $DATA_DIR"
}

run_one() {
    local idx=$1
    local name="${ID_PREFIX}-gpu${idx}"
    local cache="$CACHE_ROOT/gpu${idx}"
    local pidf="$RUN_DIR/$name.pid"
    local logf="$RUN_DIR/$name.log"
    if [ -f "$pidf" ] && kill -0 "$(cat "$pidf")" 2>/dev/null; then
        echo "$name already running (pid $(cat "$pidf"))"; return 0
    fi
    mkdir -p "$cache"
    # CUDA_VISIBLE_DEVICES pins enum to this physical GPU (seen as device 0);
    # FLEET_DEVICE=idx points the worker's nvidia-smi VRAM queries at the same card.
    # (env set via `export` inside a subshell — assignments built by shell
    # expansion are NOT honored as assignments, they become the command name.)
    (
        export CUDA_VISIBLE_DEVICES="$idx" FLEET_DEVICE="$idx" \
               FLEET_SERVER="$FLEET_SERVER" FLEET_WORKER_ID="$name" \
               FLEET_CACHE_DIR="$cache" FLEET_ENUM="$ENUM"
        [ "$STAGED" = 1 ] && export FLEET_DATA_DIR="$DATA_DIR"
        if [ -n "$FLEET_TOKEN" ]; then export FLEET_TOKEN="$FLEET_TOKEN"
        else export FLEET_TOKEN_FILE="$FLEET_TOKEN_FILE"; fi
        exec nohup python3 -u worker.py >>"$logf" 2>&1
    ) &
    echo $! >"$pidf"
    echo "started $name on GPU $idx (pid $(cat "$pidf")) — log: $logf"
}

stop_one() {
    local name="${ID_PREFIX}-gpu${1}"
    local pidf="$RUN_DIR/$name.pid"
    if [ -f "$pidf" ] && kill -0 "$(cat "$pidf")" 2>/dev/null; then
        kill -TERM "$(cat "$pidf")"      # graceful: batch requeues, progress saved
        echo "stopped $name (pid $(cat "$pidf"))"
    else
        echo "no running $name"
    fi
    rm -f "$pidf"
}

case "${1:-}" in
    start)
        command -v python3 >/dev/null || { echo "python3 not found"; exit 1; }
        command -v nvidia-smi >/dev/null || { echo "nvidia-smi not found — no NVIDIA driver?"; exit 1; }
        [ -x "$ENUM" ] || { echo "enum binary missing/not executable at $ENUM"; exit 1; }
        [ -n "$FLEET_TOKEN" ] || [ -f "$FLEET_TOKEN_FILE" ] || { echo "no token: set FLEET_TOKEN or put it at $FLEET_TOKEN_FILE"; exit 1; }
        shift
        if [ "${1:-0}" = "all" ]; then
            mapfile -t gpus < <(nvidia-smi --query-gpu=index --format=csv,noheader | tr -d ' ')
            [ "${#gpus[@]}" -gt 0 ] || { echo "no GPUs visible (nvidia-smi)"; exit 1; }
        else
            gpus=("${@:-0}")
        fi
        stage_data                       # fetch shared data once (sets STAGED)
        for g in "${gpus[@]}"; do run_one "$g"; done ;;
    stop)
        shift
        if [ $# -ge 1 ]; then for g in "$@"; do stop_one "$g"; done
        else for p in "$RUN_DIR"/${ID_PREFIX}-gpu*.pid; do [ -e "$p" ] || continue
                 n=$(basename "$p" .pid); stop_one "${n##*-gpu}"; done; fi ;;
    status)
        shopt -s nullglob
        for p in "$RUN_DIR"/${ID_PREFIX}-gpu*.pid; do
            n=$(basename "$p" .pid); pid=$(cat "$p")
            if kill -0 "$pid" 2>/dev/null; then echo -e "$n\trunning (pid $pid)"
            else echo -e "$n\tdead (stale pid $pid)"; fi
        done ;;
    logs)
        [ $# -ge 2 ] || { echo "usage: $0 logs <gpu-index>"; exit 2; }
        exec tail -f "$RUN_DIR/${ID_PREFIX}-gpu${2}.log" ;;
    *)
        echo "usage: $0 {start [idx...]|stop [idx...]|status|logs <idx>}"; exit 2 ;;
esac
