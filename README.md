# gpu-fleet — distributed weak-key enumeration

Runs the verified `gpu-enum` enumerator (modes scalar/illbloom/coldcard) across
**multiple heterogeneous GPUs** — this machine (4090 + 2×1080 Ti), LAN boxes, or
rented VPS GPUs — to finish spaces like Ill Bloom 2^40 years-faster than one card.

```
┌────────────────────────────┐        HTTP (token auth)         ┌───────────────────────┐
│ fleet_server.py (:8377)    │ ◄── register / claim / heartbeat ── │ worker.py (Docker)    │
│  • job → batches (sqlite)  │ ◄── data GET (Range, sha256)     │  • 1 container = 1 GPU │
│  • leases, reaper, resume  │ ─── claim w/ resume_start ──────► │  • selftest gate       │
│  • hit ingest + resolve    │ ◄── hit deltas (48B HitRec)      │  • runs enum per batch │
│  • hits-export (keys,600)  │                                   │  • FLEET_WIPE_HITS     │
└────────────────────────────┘                                   └───────────────────────┘
```

**Pull model**: workers claim batches (no inbound connectivity needed to VPSes —
they only dial out). Leases + heartbeats make workers fully dynamic: start/stop
anytime; a dead worker's batch requeues and the next claimant resumes from the
last reported chunk boundary (`resume_ci`). At-least-once execution; duplicate
hits are deduped at export.

**Production server (since 2026-12-16): https://gpu.latentstate.dev** — Docker
container `fleet-server` on the personal VPS (`~/gpu-fleet-server/`, compose in
`server/`, Caddy auto-TLS, state in `server/state/` there: fleet.db, token 600,
hits/, image tarball). Local workers on pc point at it via
`FLEET_SERVER_URL=https://gpu.latentstate.dev`. Admin on the VPS:
`sudo docker exec -e FLEET_STATE_DIR=/state fleet-server python3 fleetctl.py …`.
**Never run the local server while the VPS one is up** (two schedulers = double
leases); local `run_server.sh` = dev/fallback only.

## Layout

| Path | What |
|---|---|
| `build_fat.sh` | multi-arch build (sm_61…sm_90 + PTX) → `build/enum_fat`, copied to `worker/enum` |
| `server/fleet_server.py` | job/batch server (stdlib + sqlite WAL). Prod: VPS container; local dev: `server/run_server.sh` |
| `server/fleetctl.py` | admin CLI (jobs, workers, stats, hit export) |
| `server/state/` | `fleet.db`, `token` (600), `hits/<job>/<batch>__<worker>.bin` (600), `image/` (tarball), `server.log` |
| `worker/` | Dockerfile + `worker.py` + `run_local.sh` (local) + `start_worker.sh` (any machine) + `publish_image.sh` |
| `docs/vps.md` | renting GPUs: image distribution, run command, key-hygiene rules |

## Deploying a new GPU (any machine: LAN or VPS)

Everything ships as the Docker image **`format37/gpufleet`** (Docker Hub, private)
plus an account-free fallback tarball served by the fleet server itself
(`GET /v1/image`, token-gated — every worker must reach the server anyway).

```bash
# on the new machine (docker + nvidia-container-toolkit, no CUDA toolkit needed):
./worker/start_worker.sh --server http://SERVER:8377 \
    --token-file /path/to/server/state/token --gpu all        # or --gpu 0 / --gpu 0,1
```

`start_worker.sh` resolves the image in order: already local → `docker pull`
(Docker Hub; needs `docker login` once for the private repo) → fleet-server
tarball + auto-retag. Then it runs one container per selected GPU
(`--restart unless-stopped`, persistent cache dir, token mounted read-only so it
stays out of `docker inspect`). Watch: `docker logs -f <name>-gpu0`.

Publishing a new image version (after code/binary changes):

```bash
cd worker && ./publish_image.sh     # tags latest+date-sha, pushes Hub, refreshes server tarball
```

Data the workers need: `target_db.bin` + `row_offsets.bin` (from `../data/`) and
`bip39-english.txt` (from `../gpu-enum/data/`) — served by the server over HTTP,
sha256-verified, Range-resumable, cached in the container cache dir. The 2.8 GB
funded TSV stays **server-side**: workers upload raw `HitRec`s (row_idx included)
and `fleetctl hits-export` resolves address+balance exactly like `enum_main.cu`.

## Quick start (this machine)

```bash
cd .../weakkey-hunt/gpu-fleet
bash build_fat.sh                       # once (or after src changes)
# prod server = the VPS (https://gpu.latentstate.dev) — skip the local one unless dev/fallback
bash server/run_server.sh               # dev/fallback only: local job server :8377
cd worker && docker build -t gpufleet:latest . && cd ..
FLEET_SERVER_URL=https://gpu.latentstate.dev bash worker/run_local.sh start 1 2   # workers → VPS server
bash worker/run_local.sh status|logs 1|stop 1
bash worker/run_local.sh status|logs 1|stop 1
```

Workers self-gate: data sha256 → device selftest (scalar+illbloom+coldcard, the
VRAM-trap gate from session 7) → per-claim free-VRAM check (needs db+512 MiB).
A GPU occupied by ollama shows `blocked` and **auto-joins** (5-min re-gate) once
VRAM frees — no container restart needed.

## Jobs

```bash
python3 server/fleetctl.py job-add --id ilb128 --mode illbloom --bits 128 \
    --start 0 --count 1099511627776 --batch-size 268435456 \
    --note "Ill Bloom 2^40"
# import progress from a previous single-process run (skip done prefix exactly):
python3 server/fleetctl.py mark-done-before ilb128 <done_ci> --resume-to <done_ci>
python3 server/fleetctl.py stats        # per-job progress, aggregate rate, ETA
python3 server/fleetctl.py workers      # worker states
python3 server/fleetctl.py job-pause|job-resume|job-remove <id>
```

Batch sizing: smaller = better fault tolerance & rebalancing, more per-batch
overhead (~5–10 s DB load). Default 2^28 ≈ 1–4 h per batch per card. The
straddling-batch `--resume-to` makes checkpoint import exact (no rework).

## Hits & key hygiene

- Worker writes hits to its local file (600) and uploads 48-byte `HitRec`
  deltas; server stores per-(batch,worker) blobs (600, dir 700). No endpoint
  ever returns hit data to workers.
- `python3 server/fleetctl.py hits-export --out .../gpu-enum/hits/fleet_keys.tsv`
  → resolved, deduped TSV in the **same 9-column schema** as `gpu-enum/hits/*.tsv`
  (+ `.provenance.jsonl` sidecar). Inspect keyless: `cut -f1-6`.
- Rented VPSes: `FLEET_WIPE_HITS=1` (default) deletes local hit/ckpt files after
  server ack; wipe the instance when done (see `docs/vps.md`).
- Private keys never appear in stdout/logs — only addresses, ci, rates.

## Failure modes (all tested 2026-12-15/16)

| Event | Behavior |
|---|---|
| Worker killed mid-batch | SIGTERM → enum terminated → chunk-level ckpt kept → batch requeued → next claimant resumes at `resume_ci` (≤1 chunk rework) |
| Worker vanishes (VPS spot) | lease expiry (120 s) → reaper requeues |
| Server restart | state in sqlite; workers retry with backoff; leases re-established via heartbeats |
| Low VRAM (ollama) | worker reports `free_vram`; server skips it for claims; auto-joins when free |
| VRAM reclaimed **mid-run** (ollama reloads during a batch) | watchdog: free <768 MiB after a >1.5 GiB drop → abort batch → clean requeue at last chunk boundary (avoids the silent-garbage trap) |
| Selftest fail | worker blocked (no claims), re-gates every 5 min |
| Hit-upload conflict | worker restarts upload from 0 (server truncates); export dedupes by (job,ci,tag,path) |

## Operational notes

- Server: prod = Docker container on the VPS (`restart: unless-stopped`, state in
  `~/gpu-fleet-server/server/state/` there); dev = nohup (`run_server.sh`).
  Never run both. Workers are `--restart unless-stopped`.
- Only ONE process should enumerate a given job space: the fleet replaces
  `gpu-enum/run/04_run_illbloom.sh` single-process runs (don't run both).
- Public-internet workers: prod server is behind Caddy TLS at
  https://gpu.latentstate.dev (Range streaming verified); tunnels/Tailscale are
  only for a self-hosted dev server. Inside the server container always run
  `fleetctl.py` with `-e FLEET_STATE_DIR=/state` and pass `hits-export --out`
  under `/state` (the in-image default path is ephemeral).
- Watching online: **https://gpu.latentstate.dev/stats** — auto-refreshing page,
  paste the token once (kept in browser localStorage; `?token=` also accepted on
  GETs, which can land it in proxy access logs). Raw JSON: `/v1/status`
  (Bearer header; now includes per-job `hits_records` + `hits_total`).
  `ops/notify_hits.py` polls that endpoint from pc and Telegram-pings (KEYLESS —
  counts/progress only) when the server-side hit total grows; arm with
  `nohup python3 ops/notify_hits.py >> ops/notify_hits.log 2>&1 &`
  (`--once` = single cycle, `--test-msg` = delivery test).
- Rebuild the image after editing `worker.py` or the binary; `run_local.sh
  restart <idx>` picks it up. VPS image transfer: `docs/vps.md`.