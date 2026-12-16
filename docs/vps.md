# Renting GPUs for the fleet (VPS guide)

A rented GPU is just another worker: it dials OUT to the fleet server (no inbound
ports on the VPS needed beyond what you already allow). One container = one GPU.

## 0. Make the server reachable

The server listens on `:8377` (plain HTTP + bearer token). Options, best first:

1. **Tailscale** (recommended): join both machines to your tailnet, run the worker
   with `FLEET_SERVER=http://<server-tailnet-ip>:8377`. Encrypted, no port forwards.
2. **SSH reverse tunnel** from the VPS: `ssh -R 8377:127.0.0.1:8377 user@server`
   then `FLEET_SERVER=http://127.0.0.1:8377` (keepalive via `ServerAliveInterval`).
3. **Port forward** + Caddy TLS in front (token still required; plain HTTP on the
   open internet is acceptable only short-term — the token is the only secret).

## 1. Get the worker onto the VPS

Preferred — one script handles image + container (copy `worker/start_worker.sh`
to the VPS, or clone the private repo `format37/gpu-fleet`):

```bash
# on the VPS (NVIDIA driver + nvidia-container-toolkit required; CUDA toolkit NOT):
./start_worker.sh --server http://<server>:8377 \
    --token-file ./token --gpu all --id-prefix fleet-vps1
```

Image resolution inside `start_worker.sh`: local → `docker pull format37/gpufleet:latest`
(Docker Hub private — needs `docker login` once with a read token) → fleet-server
tarball fallback (`GET /v1/image`, token-gated, no registry account at all).
Manual equivalent if you prefer: `docker save gpufleet | gzip | ssh vps docker load`.

## 2. Run / verify

```bash
docker logs -f fleet-vps1-gpu0   # watch: register → data download (~1 GB) → selftest → claims
```

The worker self-gates on the VPS exactly like locally: sha256-verified data,
device selftest per mode (catches driver/toolkit mismatch and the silent-garbage
VRAM mode), free-VRAM check per claim. Heterogeneous rentals are fine — the fat
binary covers sm_61…sm_90 + PTX JIT for newer cards (for sm_100+/Blackwell-class,
rebuild `build_fat.sh` with a newer nvcc adding those `-gencode` arches).

## 3. Key hygiene (session-7 rule, enforced by design)

- The VPS **generates** keys but the server **never sends any key material out**:
  workers upload only their own generated `HitRec`s (48 B/hit).
- `FLEET_WIPE_HITS=1` (default): local hit + checkpoint files are deleted after
  the server acks them.
- Hits on the VPS disk are chmod 600 in the container cache volume; the volume
  dies with the instance.
- **When the job is done (or you stop paying): `docker rm -f fleet-vps1`, delete
  the cache volume, wipe/destroy the instance.** Treat any output you copied out
  manually as secret.
- The token grants: claiming batches, downloading the (public-ish) target DB,
  uploading hits. It does NOT expose other workers' hits or server state.
  Rotate by regenerating `server/state/token` + restarting workers with the new
  value (only matters if the VPS list leaked).

## 4. Scaling down / spot instances

Nothing to do: killed instances simply stop heartbeating; their leases expire
(≤120 s) and batches requeue for other workers, resuming from the last reported
chunk. Prefer spot/preemptible with `--restart unless-stopped`; the fleet treats
them as ephemeral by design.