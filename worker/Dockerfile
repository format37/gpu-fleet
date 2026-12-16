# gpu-fleet worker image — one container = one GPU.
# Build context must contain: enum (fat multi-arch binary), worker.py, entrypoint.sh
#   (build_fat.sh refreshes ./enum; run_local.sh builds this automatically)
# Runtime needs only the NVIDIA driver libs (injected by nvidia-container-toolkit);
# cudart is statically linked into `enum`.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY enum /usr/local/bin/fleet-enum
COPY worker.py /opt/fleet/worker.py
COPY entrypoint.sh /opt/fleet/entrypoint.sh
RUN chmod 755 /usr/local/bin/fleet-enum /opt/fleet/entrypoint.sh /opt/fleet/worker.py \
    && mkdir -p /var/cache/gpufleet/hits /var/cache/gpufleet/ckpt \
    && chmod 700 /var/cache/gpufleet /var/cache/gpufleet/hits /var/cache/gpufleet/ckpt
ENV FLEET_CACHE_DIR=/var/cache/gpufleet \
    FLEET_DEVICE=0 \
    FLEET_ENUM=/usr/local/bin/fleet-enum
ENTRYPOINT ["/opt/fleet/entrypoint.sh"]