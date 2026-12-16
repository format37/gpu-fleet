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
| `worker/` | `worker.py` + prebuilt `enum` (committed) + `run_nohup.sh` (bare-metal) + Dockerfile + `run_local.sh`/`start_worker.sh` (Docker) + `publish_image.sh` |
| `docs/vps.md` | renting GPUs: image distribution, run command, key-hygiene rules |

## Deploying a new GPU (any machine: LAN or VPS)

Everything ships as the Docker image **`format37/gpufleet`** (Docker Hub, private)
plus an account-free fallback tarball served by the fleet server itself
(`GET /v1/image`, token-gated — every worker must reach the server anyway).

**Prerequisites on the new machine**: docker + NVIDIA driver +
**nvidia-container-toolkit registered with docker** (no CUDA toolkit needed).
Verify first:

```bash
docker info | grep -i nvidia      # must list an "nvidia" runtime
```

If that prints nothing, containers see **no GPU at all** and the worker
crash-loops with `FATAL: no GPU visible at device 0` before it ever registers —
the #1 deploy failure. Fix (Ubuntu/Debian):

```bash
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor \
    -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list |
    sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' |
    sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
sudo apt-get update && sudo apt-get install -y nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker
```

Then start one worker per GPU. Prod server is `https://gpu.latentstate.dev`;
the token is the server's `state/token` (admin reads it on the VPS:
`sudo docker exec fleet-server cat /state/token`):

```bash
./worker/start_worker.sh --server https://gpu.latentstate.dev \
    --token "$FLEET_TOKEN" --gpu all          # or --gpu 0 / --gpu 0,1
# --token-file /path/to/token also works (mounted read-only; keeps the token
# out of `docker inspect` and shell history).  Self-hosted dev server:
# --server http://SERVER:8377
```

`start_worker.sh` resolves the image in order: already local → `docker pull`
(Docker Hub; needs `docker login` once for the private repo) → fleet-server
tarball + auto-retag. Then it runs one container per selected GPU
(`--gpus device=N`, `--restart unless-stopped`, persistent cache dir). It
preflights the nvidia runtime and refuses to start with a pointer to the fix
above if the toolkit isn't registered.

### Worked example (mock session — new node with one 1080 Ti)

```console
$ ./worker/start_worker.sh --server https://gpu.latentstate.dev --token 9f19…e50d --gpu all
image: format37/gpufleet:latest not local — trying docker pull ...
  pulled from registry
started node-gpu0 on GPU 0 — watch: docker logs -f node-gpu0
done. Verify it joined — the log must reach 'registered as ...' + a claim: ...
```

Worker names are `<hostname>-gpu<N>` (`--id-prefix` overrides). Within a minute
the container log (data files are ~1 GB total, sha256-verified, cached) must
look like this:

```console
$ docker logs -f node-gpu0
2026-12-16T14:31:03 registered as node-gpu0 on https://gpu.latentstate.dev — gpu=NVIDIA GeForce GTX 1080 Ti cap=6.1 vram=11264MiB
2026-12-16T14:31:05 fetching target_db.bin (537,554,740 bytes) ...
2026-12-16T14:32:41   target_db.bin: ok
2026-12-16T14:32:41 fetching row_offsets.bin (479,198,520 bytes) ...
2026-12-16T14:34:02   row_offsets.bin: ok
2026-12-16T14:34:02 fetching bip39-english.txt (13,116 bytes) ...
2026-12-16T14:34:02   bip39-english.txt: ok
2026-12-16T14:34:02 running device selftest gate (scalar+illbloom+coldcard) ...
2026-12-16T14:34:35 selftest: ok
2026-12-16T14:34:35 entering claim loop
2026-12-16T14:34:47 batch 4091 job=ilb128 ci=[1,098,169,450,496 .. 1,098,437,885,952) mode=illbloom attempt=1
```

Anything else is a problem you can read off the log: `FATAL: no GPU visible at
device 0` on a restart loop → nvidia runtime not registered (prerequisites
above); `FATAL: register failed: 401` → wrong token; `selftest: FAIL/blocked`
→ VRAM occupied (e.g. ollama) — the worker auto-re-gates every 5 min.

### Verifying a worker joined — and the fleetctl trap

`server/fleetctl.py` reads the **server's state db directly** (it has no HTTP
mode), so it only shows real data **on the server host** — inside the VPS
container. Run from a worker machine it reads that machine's own (empty)
`server/state/fleet.db` and prints `workers online: 0/0` even when the worker
is mining happily. Check from anywhere with one of:

```console
# 1. any machine, with the token:
$ curl -s -H "Authorization: Bearer $TOK" https://gpu.latentstate.dev/v1/status \
    | jq '.workers[] | {worker_id, state, status, rate}'
{"worker_id": "fleet-gpu0", "state": "online", "status": "working", "rate": 66400.0}
{"worker_id": "node-gpu0",  "state": "online", "status": "working", "rate": 8100.0}

# 2. browser: https://gpu.latentstate.dev/stats  (paste the token once)

# 3. on the VPS, inside the server container:
$ sudo docker exec -e FLEET_STATE_DIR=/state fleet-server python3 fleetctl.py workers
aggregate active rate: 74,500 cand/s   (workers online: 4/4)
  worker fleet-gpu0          online   working  batch=33   rate=66,400/s vram_free=1,073MiB selftest=ok ... gpu=NVIDIA GeForce RTX 4090 cap=8.9
  worker fleet-gpu1          online   working  batch=27   rate=8,120/s  vram_free=10,648MiB selftest=ok ... gpu=NVIDIA GeForce GTX 1080 Ti cap=6.1
  worker fleet-gpu2          online   working  batch=28   rate=8,150/s  vram_free=10,648MiB selftest=ok ... gpu=NVIDIA GeForce GTX 1080 Ti cap=6.1
  worker node-gpu0           online   working  batch=4091 rate=8,100/s  vram_free=10,648MiB selftest=ok ... gpu=NVIDIA GeForce GTX 1080 Ti cap=6.1
```

A worker that misses heartbeats for 120 s is marked `offline` and its batch
requeues automatically — workers are fully dynamic, start/stop anytime.

### Removing stale workers

Offline workers stay in the registry (and on `/stats`) until removed — tear a VPS
down and its `<host>-gpuN` entries linger. Drop them from the server host:

```bash
# sweep every offline/stale (>120s) worker in one go:
sudo docker exec -e FLEET_STATE_DIR=/state fleet-server python3 fleetctl.py worker-remove --all-offline
# or name specific ones:
sudo docker exec -e FLEET_STATE_DIR=/state fleet-server python3 fleetctl.py worker-remove <host>-gpu0 <host>-gpu1
```

Any batch still leased to a removed worker is requeued immediately (it doesn't
wait out the lease). `worker-remove` only touches the registry — hits/jobs are
untouched. Harmless to run against an online worker, but it'll just re-register
on its next heartbeat, so only remove ones you've actually stopped.

### Deploying without Docker (bare-metal / nohup)

For a VPS with **no Docker** (just the NVIDIA driver). `worker.py` is pure Python
stdlib and only drives the prebuilt `enum` binary — no CUDA toolkit, no `pip`, no
build step. The `enum` binary **is committed** (`worker/enum`, fat multi-arch
sm_61…sm_90 + PTX), so a plain `git clone` has everything the worker needs.

`start` first fetches the 3 data files **once** (resumable `curl`) into a shared
`$CACHE_ROOT/data` dir, then points every worker at it via `FLEET_DATA_DIR` — so a
multi-GPU box downloads ~540 MB once, not once per GPU (matters on a tight uplink).
If `curl`/the manifest is unavailable it falls back to each worker downloading its
own copy. Override the shared location with `FLEET_DATA_DIR=/path`.

**Prerequisites on the new machine**: `python3`, `nvidia-smi` + the NVIDIA driver.
That's all (the CUDA runtime is statically linked into `enum`; `libcuda` comes
from the driver). The box must be **x86-64 Linux** (that's the committed binary's
arch).

```bash
git clone <this-repo> && cd gpu-fleet/worker
chmod +x enum run_nohup.sh
echo '<worker-token>' > token       # or: FLEET_TOKEN=... below
                                    # token: sudo docker exec fleet-server cat /state/token
./run_nohup.sh start 0              # one GPU (index 0)
./run_nohup.sh start 0 1 2          # specific GPUs
./run_nohup.sh start all            # every GPU nvidia-smi sees
```

Defaults: server `https://gpu.latentstate.dev`, token read from `./token`, cache
+ logs under `~/.cache/gpufleet/`. Override inline, e.g.
`FLEET_SERVER=http://host:8377 FLEET_TOKEN=9f19…e50d ./run_nohup.sh start 0`.

```bash
./run_nohup.sh logs 0     # tail -f — wait for "registered as ..." then a batch claim
./run_nohup.sh status
./run_nohup.sh stop 0     # graceful SIGTERM: batch requeues, chunk progress saved
```

Verify it joined the same way as Docker workers (curl `/v1/status` or the `/stats`
page above). `run_nohup.sh` pins each process to one physical GPU via
`CUDA_VISIBLE_DEVICES`, so multi-GPU works like the Docker path.

> nohup survives logout but **not a reboot**. For reboot persistence (the
> equivalent of Docker's `--restart unless-stopped`) wrap it in a systemd unit.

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
  Redeploy after server code changes: `cd ~/gpu-fleet-server && git pull &&
  cd server && sudo docker compose up --build -d` — the code is baked into the
  image (`build: .`, so a plain restart would NOT pick it up), while state/data
  are bind-mounted and survive. The bounce takes seconds: workers retry with
  backoff, leases + in-flight batches persist in the sqlite state.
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