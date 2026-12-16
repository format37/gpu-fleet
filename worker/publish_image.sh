#!/bin/bash
# publish_image.sh — publish the worker image for convenient deployment:
#   1. tags  format37/gpufleet:latest  +  format37/gpufleet:<date>-<gitsha|manual>
#   2. pushes both to Docker Hub (private repo; requires `docker login` once)
#   3. writes a gz tarball + info.json to ../server/state/image/ so the fleet
#      server can serve it at /v1/image (account-free LAN/offline fallback)
# Usage: ./publish_image.sh [--no-push] [--no-tarball]
set -euo pipefail
cd "$(dirname "$0")"
FLEET_DIR=$(cd .. && pwd)
IMG_DIR=$FLEET_DIR/server/state/image
HUB=${HUB:-format37/gpufleet}
BASE=${BASE:-format37/gpufleet:latest}          # locally built image (run_local.sh build / Dockerfile)

NO_PUSH=0; NO_TARBALL=0
for a in "$@"; do case "$a" in --no-push) NO_PUSH=1;; --no-tarball) NO_TARBALL=1;; esac; done

DATE=$(date -u +%Y.%m.%d)
SHA=$(cd "$FLEET_DIR" && git rev-parse --short HEAD 2>/dev/null || echo manual)
TAG="$DATE-$SHA"

docker image inspect "$BASE" >/dev/null || { echo "no local $BASE — run: docker build -t $BASE ."; exit 1; }
docker tag "$BASE" "$HUB:latest"
docker tag "$BASE" "$HUB:$TAG"
echo "tagged: $HUB:latest  $HUB:$TAG"

if [ "$NO_PUSH" = 0 ]; then
    echo "pushing to Docker Hub ($HUB) ..."
    docker push "$HUB:latest" >/dev/null && echo "  pushed $HUB:latest"
    docker push "$HUB:$TAG"   >/dev/null && echo "  pushed $HUB:$TAG"
else
    echo "skip push (--no-push)"
fi

mkdir -p "$IMG_DIR"
if [ "$NO_TARBALL" = 0 ]; then
    echo "writing tarball for server-side distribution ..."
    TMP=$IMG_DIR/gpufleet.tar.gz.tmp
    docker save "$HUB:latest" "$HUB:$TAG" | gzip -1 > "$TMP"
    mv "$TMP" "$IMG_DIR/gpufleet.tar.gz"
    chmod 644 "$IMG_DIR/gpufleet.tar.gz"
    SIZE=$(stat -c %s "$IMG_DIR/gpufleet.tar.gz")
    SHA256=$(sha256sum "$IMG_DIR/gpufleet.tar.gz" | cut -d' ' -f1)
    python3 - "$IMG_DIR/info.json" <<EOF
import json, sys, time
json.dump({"tags": ["$HUB:latest", "$HUB:$TAG"], "size": $SIZE, "sha256": "$SHA256",
           "published_ts": int(time.time()), "hub": "$HUB"}, open(sys.argv[1], "w"), indent=1)
EOF
    echo "  tarball: $SIZE bytes  sha256=$SHA256"
    echo "  server serves it at /v1/image (restart not needed — read per request)"
else
    echo "skip tarball (--no-tarball)"
fi
echo "OK — deploy anywhere with: worker/start_worker.sh --server http://SERVER:8377 --token-file .../token"