#!/usr/bin/env python3
"""worker.py — gpu-fleet GPU worker (one Docker container = one GPU).

Loop: register -> fetch data (mount or HTTP+sha256) -> selftest gate ->
claim batches (lease) -> run gpu-enum per batch -> stream progress + raw
hit deltas to the server -> report completion. Workers are dynamic: they
can start/stop at any moment; the server requeues expired leases and
resumes batches from the last reported ci.

Env config:
  FLEET_SERVER        http://host:port of the fleet server        (required)
  FLEET_TOKEN         API token                                    (or FLEET_TOKEN_FILE)
  FLEET_WORKER_ID     default: hostname
  FLEET_DEVICE        GPU index inside the container (default 0; scope with NVIDIA_VISIBLE_DEVICES)
  FLEET_DATA_DIR      optional ro mount containing the 3 data files (skips download)
  FLEET_CACHE_DIR     default /var/cache/gpufleet
  FLEET_POLL_IDLE_S   idle claim poll seconds (default 20)
  FLEET_HEARTBEAT_S   working heartbeat seconds (default 10)
  FLEET_WIPE_HITS     1 = delete local hit/ckpt files after server ack (default 1 — VPS hygiene)
  FLEET_SELFTEST      1 = run device selftest gate at startup (default 1)
  FLEET_ENUM          path to enum binary (default /usr/local/bin/fleet-enum)

Hygiene: private keys only ever live in the hits file (chmod 600) and in
HTTP bodies; stdout logs contain addresses/ci/rates only — never keys.
"""
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HITREC_SIZE = 48
VRAM_HEADROOM = 512 * 1024 * 1024
DATA_FILES = ("target_db.bin", "row_offsets.bin", "bip39-english.txt")
PARAM_FLAGS = {
    "bits": "--bits", "wordsz": "--wordsz", "hi_min": "--hi-min", "hi_max": "--hi-max",
    "val_bits": "--val-bits", "k_min": "--k-min", "k_max": "--k-max", "paths": "--paths",
}

STOP = threading.Event()
CURRENT_PROC = [None]   # enum subprocess handle, for graceful SIGTERM


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), msg, flush=True)


# ---------------- HTTP ----------------
class Api:
    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    def call(self, method, path, payload=None, body=None, ctype="application/json", timeout=30):
        url = self.base + path
        data = body if body is not None else (json.dumps(payload).encode() if payload is not None else b"")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.token)
        if data:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                code = r.status
                headers = r.headers
        except urllib.error.HTTPError as e:
            raw = e.read()
            code = e.code
            headers = e.headers
        except Exception as e:
            return None, {"error": str(e)}
        try:
            return code, (json.loads(raw) if raw and headers.get("Content-Type", "").startswith("application/json") else raw)
        except Exception:
            return code, {"raw_len": len(raw)}

    def get_file(self, name, dest, size, sha256=None):
        """Download with Range-resume into dest.part, verify sha256, rename."""
        part = dest + ".part"
        pos = os.path.getsize(part) if os.path.exists(part) else 0
        if pos > size:
            pos = 0
        while not STOP.is_set():
            if pos >= size:
                break
            req = urllib.request.Request(f"{self.base}/v1/data/{name}")
            req.add_header("Authorization", "Bearer " + self.token)
            if pos:
                req.add_header("Range", f"bytes={pos}-")
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    mode = "r+b" if (pos and os.path.exists(part)) else "wb"
                    with open(part, mode) as f:
                        f.seek(pos) if mode == "r+b" else None
                        while not STOP.is_set():
                            chunk = r.read(1 << 22)
                            if not chunk:
                                break
                            f.write(chunk)
                            pos += len(chunk)
                    if pos >= size:
                        break
                    log(f"  {name}: connection closed at {pos:,}/{size:,} — resuming")
            except Exception as e:
                log(f"  {name}: download error {e} at {pos:,} — retrying in 15s")
                time.sleep(15)
        if pos < size:
            return False
        if sha256:
            h = hashlib.sha256()
            with open(part, "rb") as f:
                for c in iter(lambda: f.read(1 << 22), b""):
                    h.update(c)
            if h.hexdigest() != sha256:
                log(f"  {name}: SHA256 MISMATCH — deleting partial")
                os.unlink(part)
                return False
        os.replace(part, dest)
        return True


# ---------------- GPU ----------------
def gpu_info(device):
    q = "index,name,compute_cap,memory.total,memory.used,memory.free"
    try:
        out = subprocess.run(
            ["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits", f"-i={device}"],
            capture_output=True, text=True, timeout=20)
        if out.returncode != 0:
            return None
        idx, name, cap, tot, used, free = [x.strip() for x in out.stdout.split(",")]
        return {"index": idx, "gpu_name": name, "compute_cap": cap,
                "vram_total_mib": int(tot), "vram_used_mib": int(used), "vram_free_mib": int(free)}
    except Exception:
        return None


def free_vram_mib(device):
    g = gpu_info(device)
    return g["vram_free_mib"] if g else None


def free_vram_bytes(device):
    m = free_vram_mib(device)
    return m * 1024 * 1024 if m is not None else None


# ---------------- data ----------------
def ensure_data(api, cache_dir, data_dir, manifest):
    """Return dict name->path. Uses FLEET_DATA_DIR when sizes match, else cache download."""
    paths = {}
    os.makedirs(cache_dir, exist_ok=True)
    for name in DATA_FILES:
        want = manifest["files"].get(name)
        if not want:
            log(f"FATAL: manifest missing {name}")
            sys.exit(2)
        p = None
        if data_dir:
            cand = os.path.join(data_dir, name)
            if os.path.exists(cand) and os.path.getsize(cand) == want["size"]:
                p = cand
        if p is None:
            p = os.path.join(cache_dir, name)
            if not (os.path.exists(p) and os.path.getsize(p) == want["size"]):
                log(f"fetching {name} ({want['size']:,} bytes) ...")
                if not api.get_file(name, p, want["size"], want["sha256"]):
                    log(f"FATAL: could not fetch {name}")
                    sys.exit(2)
                log(f"  {name}: ok")
            else:
                log(f"  {name}: cached")
        paths[name] = p
    return paths


# ---------------- selftest ----------------
def run_selftest(enum_bin, paths, modes):
    """Device-vs-host gate per mode. Returns 'ok' or 'FAIL:<mode>'."""
    ph = os.path.join(os.path.dirname(paths["target_db.bin"]), "funded.placeholder")
    if not os.path.exists(ph):
        open(ph, "wb").close()
    base = [enum_bin, "--db", paths["target_db.bin"], "--offsets", paths["row_offsets.bin"],
            "--funded", ph, "--wordlist", paths["bip39-english.txt"], "--selftest"]
    fails = []
    for mname, extra in modes:
        r = subprocess.run(base + ["--mode", mname] + extra, capture_output=True, text=True, timeout=1800)
        out = r.stdout + r.stderr
        ok = ("SELFTEST PASSED" in out) and r.returncode == 0
        if mname == "scalar" and "FIXTURE scalar-1" in out and "-> OK" not in out:
            ok = False
        for line in out.splitlines():
            if line.startswith(("SELFTEST", "FIXTURE")):
                log(f"  selftest[{mname}] {line}")
        if not ok:
            fails.append(mname)
            tail = [l for l in out.splitlines() if l.strip()][-3:]
            for l in tail:
                log(f"  selftest[{mname}] | {l}")
    return "ok" if not fails else "FAIL:" + ",".join(fails)


# ---------------- batch run ----------------
PROG_RE = re.compile(r"progress=([\d.]+)% done=(\d+) rate=([\d.eE+-]+)/s eta=(\d+)s hits=(\d+)")
CKPT_RE = re.compile(r"resuming from checkpoint: ci=(\d+)")
FIN_RE = re.compile(r"FINISHED hits=(\d+) overflow=(\d+) unmodeled=(\d+)")


class BatchState:
    def __init__(self):
        self.lock = threading.Lock()
        self.start_used = None
        self.done = 0
        self.rate = 0.0
        self.eta = 0
        self.hits = 0
        self.ovf = 0
        self.unm = 0
        self.pct = 0.0
        self.finished = False
        self.rc = None
        self.last_line_ts = 0.0


def reader_thread(proc, st, q):
    try:
        for line in proc.stdout:
            q.put(line)
    except Exception as e:
        log(f"reader thread error (enum output continues; progress reporting may stall): {e}")
    finally:
        q.put(None)   # unblock the monitor loop even if reading died


def run_batch(api, wid, enum_bin, paths, claim, cache_dir, hb_s, device):
    """Run one claimed batch; heartbeats + hit-delta uploads throughout.
    Returns (ok, note)."""
    job_id, batch_id = claim["job_id"], claim["batch_id"]
    bstart, bcount, rstart = claim["start"], claim["count"], claim["resume_start"]
    n_eff = max(0, bstart + bcount - rstart)
    if n_eff == 0:
        return True, "empty after resume"

    hits_dir = os.path.join(cache_dir, "hits")
    ck_dir = os.path.join(cache_dir, "ckpt")
    os.makedirs(hits_dir, exist_ok=True)
    os.makedirs(ck_dir, exist_ok=True)
    hits_path = os.path.join(hits_dir, f"b{batch_id}.bin")
    ckpt_path = os.path.join(ck_dir, f"b{batch_id}.ckpt")
    for p in (hits_path, ckpt_path):
        if os.path.exists(p):
            os.chmod(p, 0o600)

    # uploaded-offset bookkeeping (per batch)
    upath = os.path.join(cache_dir, "hits_uploaded.json")
    ups = {}
    if os.path.exists(upath):
        try:
            ups = json.load(open(upath))
        except Exception:
            ups = {}
    bkey = f"{job_id}/{batch_id}"
    uploaded = int(ups.get(bkey, 0))
    file_size = os.path.getsize(hits_path) if os.path.exists(hits_path) else 0
    if uploaded > file_size:          # cache state inconsistent -> restart upload
        uploaded = 0
        ups[bkey] = 0

    ph = os.path.join(cache_dir, "funded.placeholder")
    if not os.path.exists(ph):
        open(ph, "wb").close()

    cmd = [enum_bin, "--db", paths["target_db.bin"], "--offsets", paths["row_offsets.bin"],
           "--funded", ph, "--wordlist", paths["bip39-english.txt"],
           "--mode", claim["mode"]]
    for k, flag in PARAM_FLAGS.items():
        if k in claim.get("params", {}):
            cmd += [flag, str(claim["params"][k])]
    cmd += ["--start", str(rstart), "--count", str(n_eff), "--chunk", str(claim["chunk"]),
            "--hits-bin", hits_path, "--checkpoint", ckpt_path]

    log(f"batch {batch_id} job={job_id} ci=[{rstart:,} .. {rstart+n_eff:,}) mode={claim['mode']} "
        f"attempt={claim.get('attempts')}")
    st = BatchState()
    st.start_used = rstart
    q = queue.Queue()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, encoding="utf-8", errors="replace")
    CURRENT_PROC[0] = proc
    claim_free = free_vram_bytes(device)   # watchdog baseline (mid-run reclaim detection)
    threading.Thread(target=reader_thread, args=(proc, st, q), daemon=True).start()

    def upload_hits(force_final=False):
        nonlocal uploaded
        size = os.path.getsize(hits_path) if os.path.exists(hits_path) else 0
        sendable = (size // HITREC_SIZE) * HITREC_SIZE
        if sendable <= uploaded and not force_final:
            return True
        with open(hits_path, "rb") as f:
            f.seek(uploaded)
            data = f.read(sendable - uploaded)
        code, res = api.call("POST", f"/v1/hits?job_id={job_id}&batch_id={batch_id}"
                                    f"&worker_id={urllib.parse.quote(wid)}&offset={uploaded}"
                                    f"&final={'1' if force_final else '0'}",
                             body=data, ctype="application/octet-stream", timeout=120)
        if code == 409 and isinstance(res, dict) and res.get("conflict"):
            # server-side file diverged (e.g. cache wiped): restart from 0 (server truncates)
            log(f"  hits upload conflict (server_len={res.get('server_len')}) — restarting upload from 0")
            uploaded = 0
            return upload_hits(force_final)
        if code != 200:
            log(f"  hits upload failed: {code} {res}")
            return False
        uploaded = sendable
        ups[bkey] = uploaded
        tmp = upath + ".tmp"
        json.dump(ups, open(tmp, "w"))
        os.replace(tmp, upath)
        if sendable:
            log(f"  hits uploaded: {sendable:,} bytes ({sendable//HITREC_SIZE} records)")
        return True

    last_hb = 0.0
    unexpected = [0]
    while True:
        try:
            line = q.get(timeout=1.0)
        except queue.Empty:
            line = None
        if line is None:
            if proc.poll() is not None:
                break
            # no output for a while: still heartbeat
        else:
            m = CKPT_RE.search(line)
            if m:
                st.start_used = int(m.group(1))
                log(f"  enum resumed internally at ci={st.start_used:,}")
                continue
            m = PROG_RE.search(line)
            if m:
                st.pct = float(m.group(1))
                st.done = int(m.group(2))
                st.rate = float(m.group(3))
                st.eta = int(m.group(4))
                st.hits = int(m.group(5))
                st.last_line_ts = time.time()
                continue
            m = FIN_RE.search(line)
            if m:
                st.hits = int(m.group(1))
                st.ovf = int(m.group(2))
                st.unm = int(m.group(3))
                st.finished = True
                log(f"  enum FINISHED hits={st.hits} overflow={st.ovf} unmodeled={st.unm}")
                continue
            if line.startswith("HIT "):
                log(f"  {line.strip()}")   # address+ci only — no key material
                continue
            if line.startswith(("WARNING", "CUDA error", "FATAL")):
                log(f"  enum: {line.strip()}")
                continue
            # startup lines (mode=... db_rows=...) — log once
            if line.startswith("mode="):
                log(f"  enum: {line.strip()}")
                continue
            if line.strip() and unexpected[0] < 5:
                unexpected[0] += 1
                log(f"  enum?: {line.strip()[:160]!r}")

        now = time.time()
        if now - last_hb >= hb_s or st.finished:
            last_hb = now
            if not upload_hits():
                pass  # retry next tick
            fv = free_vram_bytes(device)
            # VRAM watchdog: another process (e.g. ollama reload) grabbed VRAM mid-run
            # -> the silent-garbage trap. Abort for a clean requeue (resume_ci keeps
            # chunk-granular progress; the batch re-runs on a quiet GPU).
            if (fv is not None and claim_free is not None
                    and fv < 768 * 1024 * 1024 and claim_free - fv > 1536 * 1024 * 1024):
                log(f"  VRAM watchdog: free dropped {claim_free >> 20}MiB -> {fv >> 20}MiB "
                    f"(mid-run reclaim) — aborting batch for clean requeue")
                st.aborted_vram = True
                if proc.poll() is None:
                    proc.terminate()
            done_ci = (st.start_used or rstart) + st.done
            code, res = api.call("POST", "/v1/heartbeat", payload={
                "worker_id": wid, "status": "working", "batch_id": batch_id,
                "done_ci": done_ci, "rate": st.rate, "free_vram": fv,
            })
            if code is None:
                log(f"  heartbeat error: {res}")
            if st.finished:
                break

    CURRENT_PROC[0] = None
    st.rc = proc.wait()
    # final uploads + completion report
    ok = (st.rc == 0)
    note = f"rc={st.rc} hits={st.hits} done={st.done:,}"
    if ok:
        if not upload_hits(force_final=True):
            ok = False
            note += " hits-upload-failed"
    else:
        upload_hits()   # best-effort keep partial hits (dedup on export)
    if STOP.is_set():
        return False, note + " (stopped)"
    return ok, note


# ---------------- main ----------------
def main():
    base = os.environ.get("FLEET_SERVER")
    if not base:
        log("FATAL: FLEET_SERVER not set")
        sys.exit(2)
    token = os.environ.get("FLEET_TOKEN", "")
    tf = os.environ.get("FLEET_TOKEN_FILE")
    if not token and tf and os.path.exists(tf):
        token = open(tf).read().strip()
    if not token:
        log("FATAL: FLEET_TOKEN/FLEET_TOKEN_FILE not set")
        sys.exit(2)
    wid = os.environ.get("FLEET_WORKER_ID") or os.uname().nodename
    device = int(os.environ.get("FLEET_DEVICE", 0))
    cache_dir = os.environ.get("FLEET_CACHE_DIR", "/var/cache/gpufleet")
    data_dir = os.environ.get("FLEET_DATA_DIR") or None
    poll_s = float(os.environ.get("FLEET_POLL_IDLE_S", 20))
    hb_s = float(os.environ.get("FLEET_HEARTBEAT_S", 10))
    wipe_hits = os.environ.get("FLEET_WIPE_HITS", "1") != "0"
    do_selftest = os.environ.get("FLEET_SELFTEST", "1") != "0"
    enum_bin = os.environ.get("FLEET_ENUM", "/usr/local/bin/fleet-enum")

    api = Api(base, token)
    os.makedirs(cache_dir, exist_ok=True)
    for sub in ("hits", "ckpt"):
        os.makedirs(os.path.join(cache_dir, sub), exist_ok=True)

    def on_term(signum, frame):
        log(f"signal {signum} — stopping (batch requeues; chunk-level progress is saved)")
        STOP.set()
        p = CURRENT_PROC[0]
        if p is not None and p.poll() is None:
            p.terminate()
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)

    # register
    g = gpu_info(device)
    if g is None:
        log(f"FATAL: no GPU visible at device {device} (nvidia-smi failed)")
        sys.exit(2)
    g["hostname"] = os.uname().nodename
    g["docker"] = os.path.exists("/.dockerenv")
    code, res = api.call("POST", "/v1/register", payload={"worker_id": wid, "info": g})
    if code != 200:
        log(f"FATAL: register failed: {code} {res}")
        sys.exit(2)
    log(f"registered as {wid} on {base} — gpu={g['gpu_name']} cap={g['compute_cap']} "
        f"vram={g['vram_total_mib']}MiB")

    # data + manifest
    code, manifest = api.call("GET", "/v1/manifest", timeout=300)
    while code == 503 and not STOP.is_set():
        time.sleep(5)
        code, manifest = api.call("GET", "/v1/manifest", timeout=300)
    if code != 200:
        log(f"FATAL: manifest failed: {code} {manifest}")
        sys.exit(2)
    paths = ensure_data(api, cache_dir, data_dir, manifest)
    db_size = manifest["files"]["target_db.bin"]["size"]
    need_vram = db_size + VRAM_HEADROOM

    # selftest gate
    selftest_res = "skipped"
    last_st_ts = 0.0
    if do_selftest:
        log("running device selftest gate (scalar+illbloom+coldcard) ...")
        selftest_res = run_selftest(enum_bin, paths,
                                    [("scalar", []), ("illbloom", ["--bits", "128"]), ("coldcard", [])])
        last_st_ts = time.time()
        log(f"selftest: {selftest_res}")
        if selftest_res != "ok":
            log("WARNING: selftest FAILED — worker stays blocked; will re-gate when VRAM frees up")

    blocked = ""
    if selftest_res not in ("ok", "skipped"):
        blocked = selftest_res
    log("entering claim loop")
    while not STOP.is_set():
        fv_mib = free_vram_mib(device)
        fv = fv_mib * 1024 * 1024 if fv_mib is not None else None
        vram_low = fv is not None and fv < need_vram
        # retry a failed selftest once VRAM is sufficient (e.g. ollama was stopped),
        # at most every 5 minutes
        if (do_selftest and selftest_res not in ("ok", "skipped") and not vram_low
                and time.time() - last_st_ts > 300):
            last_st_ts = time.time()
            log(f"VRAM sufficient ({fv_mib} MiB free) — re-running selftest gate ...")
            selftest_res = run_selftest(enum_bin, paths,
                                        [("scalar", []), ("illbloom", ["--bits", "128"]), ("coldcard", [])])
            log(f"selftest retry: {selftest_res}")
            blocked = "" if selftest_res == "ok" else selftest_res
        st_now = "blocked" if (blocked or vram_low) else "idle"
        why = blocked or ("low-vram" if vram_low else "")
        code, res = api.call("POST", "/v1/heartbeat", payload={
            "worker_id": wid, "status": st_now, "blocked": why, "selftest": selftest_res,
            "free_vram": fv})
        if code is None:
            log(f"heartbeat error: {res} — retry in {poll_s}s")
            STOP.wait(poll_s)
            continue
        claim = res.get("claim") if isinstance(res, dict) else None
        if not claim:
            STOP.wait(poll_s)
            continue
        if vram_low:
            # we got a claim anyway (server didn't know free_vram yet): report and let lease lapse
            log(f"claim b{claim['batch_id']} but VRAM low ({fv_mib} MiB free) — declining via failed heartbeat")
            api.call("POST", "/v1/heartbeat", payload={"worker_id": wid, "status": "blocked",
                                                       "blocked": "low-vram", "free_vram": fv})
            STOP.wait(poll_s)
            continue
        ok, note = run_batch(api, wid, enum_bin, paths, claim, cache_dir, hb_s, device)
        if STOP.is_set():
            # best-effort completion report so the batch requeues immediately (no re-claim on the way out)
            api.call("POST", "/v1/heartbeat", payload={
                "worker_id": wid, "status": "idle", "batch_id": claim["batch_id"], "no_claim": True,
                "completing": {"ok": False, "note": note},
            }, timeout=10)
            break
        code, res = api.call("POST", "/v1/heartbeat", payload={
            "worker_id": wid, "status": "idle", "batch_id": claim["batch_id"],
            "completing": {"ok": ok, "note": note}})
        log(f"batch {claim['batch_id']} {'DONE' if ok else 'FAILED/REQUEUED'} ({note})")
        if wipe_hits and ok:
            for p in (os.path.join(cache_dir, "hits", f"b{claim['batch_id']}.bin"),
                      os.path.join(cache_dir, "ckpt", f"b{claim['batch_id']}.ckpt")):
                if os.path.exists(p):
                    os.unlink(p)
            upath = os.path.join(cache_dir, "hits_uploaded.json")
            if os.path.exists(upath):
                try:
                    ups = json.load(open(upath))
                    ups.pop(f"{claim['job_id']}/{claim['batch_id']}", None)
                    json.dump(ups, open(upath, "w"))
                except Exception:
                    pass
        if not ok:
            # avoid hot-looping on a failing batch: back off
            STOP.wait(poll_s)


if __name__ == "__main__":
    main()