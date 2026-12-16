#!/bin/bash
# gpu-fleet worker entrypoint — one GPU per container.
exec python3 -u /opt/fleet/worker.py