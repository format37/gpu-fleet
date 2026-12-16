#!/usr/bin/env python3
"""fleet_server.py — job-batch server for the gpu-fleet.

Composes a search space (job) into batches and leases them to GPU workers
that come and go (local docker, LAN, rented VPS). Workers pull:
  - data files (target DB, offsets, wordlist) over HTTP with sha256 verify
  - batch assignments via /v1/claim + /v1/heartbeat (lease-based)
Workers push:
  - progress/rate heartbeats (server keeps resume_ci -> crash resume)
  - raw HitRec hit deltas (/v1/hits); the server resolves address+balance
    locally from the funded index (workers never need the 2.8GB TSV)

stdlib only. State: sqlite WAL in --state-dir; hit blobs chmod 600.
Run:  python3 fleet_server.py [--port 8377] [--bind 0.0.0.0]
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_common as fc

LOG = lambda *a: print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)

# Static, self-contained stats page (GET /stats). No data server-side: the JS
# fetches /v1/status with a token kept in localStorage (or ?token= once in the
# URL). Keyless by construction — /v1/status carries counts/rates only.
STATS_HTML = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>gpu-fleet</title>
<style>
body{font:14px/1.45 system-ui,sans-serif;background:#111;color:#ddd;margin:1.2em}
h1{font-size:1.2em;margin:0 0 .6em}h2{font-size:1em;margin:.9em 0 .3em;color:#9cf}
table{border-collapse:collapse;width:100%}td,th{padding:3px 8px;border-bottom:1px solid #2a2a2a;text-align:left;white-space:nowrap}
th{color:#888;font-weight:600}.hits{color:#fd3;font-weight:700}.muted{color:#666}
#err{color:#f77}#tok input{background:#222;color:#ddd;border:1px solid #444;padding:4px}
button{background:#246;color:#eef;border:0;padding:4px 10px;cursor:pointer}
</style></head><body>
<h1>gpu-fleet <span class=muted id=age></span></h1>
<div id=tok>token: <input id=ti type=password placeholder="paste fleet token"><button onclick="saveTok()">save</button></div>
<div id=err></div><div id=summary class=muted></div>
<div id=jobs></div><div id=workers></div>
<p class=muted><button onclick="load()">refresh</button> · auto-refreshes every 30 s · keys never appear here (counts only)</p>
<script>
const $=id=>document.getElementById(id);
function saveTok(){localStorage.fleet_token=$.ti.value.trim();location.search='';load();}
(function(){const q=new URLSearchParams(location.search).get('token');
 if(q){localStorage.fleet_token=q;history.replaceState({},'','/stats');}
 $.ti.value=localStorage.fleet_token||'';})();
function fmtEta(s){if(s==null)return'-';s=Math.round(s);if(s<=0)return'now';
 const d=Math.floor(s/86400);s-=d*86400;const h=Math.floor(s/3600);s-=h*3600;
 return (d?d+'d':'')+(h?h+'h':'')+(!d&&!h?Math.floor(s/60)+'m':'');}
function row(cells){return '<tr>'+cells.map(c=>'<td>'+c+'</td>').join('')+'</tr>';}
async function load(){
 $('err').textContent='';
 const t=localStorage.fleet_token;
 if(!t){$('summary').textContent='';$('jobs').innerHTML=$('workers').innerHTML='';return;}
 try{
  const r=await fetch('/v1/status?token='+encodeURIComponent(t));
  if(!r.ok){$('err').textContent='HTTP '+r.status+(r.status===401?' — token rejected (regenerate with fleetctl token)':'');return;}
  const s=await r.json();
  $('age').textContent='· updated '+new Date().toLocaleTimeString();
  $('summary').textContent='aggregate '+Math.round(s.aggregate_rate_cand_s||0).toLocaleString()+' cand/s · server time '+new Date(s.time*1000).toLocaleTimeString();
  $('jobs').innerHTML='<h2>jobs</h2><table><tr><th>id</th><th>state</th><th>batches done/total</th><th>%</th><th>hits</th><th>ETA</th></tr>'+
   (s.jobs||[]).map(j=>{const p=j.progress||{},tot=Object.values(p).reduce((a,b)=>a+b,0)||1;
    return row([j.job_id,j.state,(p.done||0)+'/'+tot,(100*(p.done||0)/tot).toFixed(2)+'%',
     '<span class=hits>'+(j.hits_records||0)+'</span>',fmtEta(j.eta_s)]);}).join('')+'</table>';
  $('workers').innerHTML='<h2>workers ('+(s.workers||[]).filter(w=>w.state==='online').length+'/'+(s.workers||[]).length+' online)</h2><table><tr><th>id</th><th>status</th><th>batch</th><th>rate/s</th><th>VRAM free</th><th>gpu</th><th>seen</th></tr>'+
   (s.workers||[]).map(w=>{let g='?';try{g=(JSON.parse(w.info_json||'{}').gpu_name||'?')}catch(e){}
    return row([w.worker_id,w.status,w.current_batch||'-',Math.round(w.rate||0).toLocaleString(),
     Math.round((w.free_vram||0)/1048576)+' MiB',g,Math.round((s.time-(w.last_seen||0)))+'s']);}).join('')+'</table>';
 }catch(e){$('err').textContent=String(e);}
}
load();setInterval(load,30000);
</script></body></html>"""


class Fleet:
    def __init__(self, state_dir, data_dir, wordlist_path, lock=None):
        self.state_dir = state_dir
        self.hits_dir = os.path.join(state_dir, "hits")
        os.makedirs(self.hits_dir, mode=0o700, exist_ok=True)
        os.chmod(self.hits_dir, 0o700)
        self.con = fc.open_db(state_dir)
        self.lock = lock or threading.RLock()
        self.token = fc.get_token(state_dir)
        self.data_dir = os.path.abspath(data_dir)
        self.wordlist_path = os.path.abspath(wordlist_path)
        self.manifest = None            # {name: {size, sha256, path}}
        self.manifest_ready = threading.Event()
        self.started = int(time.time())

    # ---------------- manifest ----------------
    def data_path(self, name):
        if name == "bip39-english.txt":
            return self.wordlist_path
        p = os.path.join(self.data_dir, name)
        return p if os.path.exists(p) else None

    def build_manifest(self):
        man = {}
        for name in fc.DATA_FILES:
            p = self.data_path(name)
            if not p:
                raise SystemExit(f"missing data file {name} (data_dir={self.data_dir})")
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 22), b""):
                    h.update(chunk)
            man[name] = {"size": os.path.getsize(p), "sha256": h.hexdigest()}
        with self.lock:
            self.manifest = man
        self.manifest_ready.set()
        LOG("manifest ready:", ", ".join(f"{k}={v['size']>>20}MiB" for k, v in man.items()))

    def db_size(self):
        with self.lock:
            m = self.manifest
        return m["target_db.bin"]["size"] if m else 537554740

    # ---------------- jobs ----------------
    def job_add(self, job_id, mode, start, count, batch_size, chunk=4194304,
                priority=0, params=None, note=""):
        params = params or {}
        now = int(time.time())
        with self.lock:
            try:
                self.con.execute(
                    "INSERT INTO jobs(job_id,mode,params_json,start,count,batch_size,chunk,priority,state,created_ts,note)"
                    " VALUES(?,?,?,?,?,?,?,?, 'active',?,?)",
                    (job_id, mode, json.dumps(params), start, count, batch_size, chunk, priority, now, note))
            except sqlite3.IntegrityError:
                raise SystemExit(f"job {job_id} already exists")
            n = 0
            for idx, s, c in fc.slice_batches(self.con.execute(
                    "SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()):
                self.con.execute(
                    "INSERT OR IGNORE INTO batches(job_id,idx,start,count) VALUES(?,?,?,?)",
                    (job_id, idx, s, c))
                n += 1
            self.con.commit()
        return n

    # ---------------- worker registry ----------------
    def register(self, worker_id, info):
        now = int(time.time())
        with self.lock:
            self.con.execute(
                "INSERT INTO workers(worker_id,info_json,state,status,last_seen,registered_ts) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(worker_id) DO UPDATE SET info_json=excluded.info_json, state='online', last_seen=excluded.last_seen",
                (worker_id, json.dumps(info), "online", "idle", now, now))
            self.con.commit()

    def touch(self, worker_id, **fields):
        now = int(time.time())
        sets, vals = ["last_seen=?"], [now]
        for k, v in fields.items():
            if k in ("state", "status", "blocked", "selftest", "rate", "free_vram", "current_batch", "info_json"):
                sets.append(f"{k}=?")
                vals.append(v)
        vals.append(worker_id)
        with self.lock:
            self.con.execute(f"UPDATE workers SET {','.join(sets)} WHERE worker_id=?", vals)
            self.con.commit()

    # ---------------- scheduling ----------------
    def _next_pending(self, job_filter=None):
        q = ("SELECT b.*, j.priority, j.state jstate FROM batches b JOIN jobs j ON j.job_id=b.job_id "
             "WHERE b.state='pending' AND j.state='active'")
        args = ()
        if job_filter:
            q += " AND b.job_id=?"
            args = (job_filter,)
        q += " ORDER BY j.priority DESC, j.job_id, b.idx LIMIT 1"
        return self.con.execute(q, args).fetchone()

    def try_claim(self, worker_id, job_filter=None):
        """Lease the next pending batch to worker_id. Returns claim dict or None."""
        need = self.db_size() + fc.VRAM_HEADROOM
        with self.lock:
            w = self.con.execute("SELECT * FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
            if w and w["free_vram"] is not None and w["free_vram"] < need:
                return None                      # worker reported low VRAM
            row = self._next_pending(job_filter)
            if not row:
                return None
            lease_until = int(time.time()) + self.lease_s
            self.con.execute(
                "UPDATE batches SET state='leased', worker_id=?, lease_until=?, attempts=attempts+1, assigned_ts=?"
                " WHERE batch_id=? AND state='pending'",
                (worker_id, lease_until, int(time.time()), row["batch_id"]))
            if self.con.execute("SELECT changes()").fetchone()[0] == 0:
                return None                      # lost the race
            self.con.execute("UPDATE workers SET status='working', current_batch=?, last_seen=?"
                             " WHERE worker_id=?", (row["batch_id"], int(time.time()), worker_id))
            self.con.commit()
            resume_start = max(row["start"], row["resume_ci"] or 0)
            job = self.con.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            return {
                "job_id": job["job_id"], "mode": job["mode"], "params": json.loads(job["params_json"]),
                "batch_id": row["batch_id"], "batch_idx": row["idx"],
                "start": row["start"], "count": row["count"],
                "resume_start": resume_start,
                "chunk": job["chunk"], "attempts": row["attempts"],
                "lease_s": self.lease_s,
            }

    def complete_batch(self, worker_id, batch_id, ok, note=""):
        now = int(time.time())
        with self.lock:
            b = self.con.execute("SELECT * FROM batches WHERE batch_id=? AND worker_id=? AND state='leased'",
                                 (batch_id, worker_id)).fetchone()
            if not b:
                return False
            if ok:
                self.con.execute("UPDATE batches SET state='done', done_ts=?, err=? WHERE batch_id=?",
                                 (now, note[:200], batch_id))
            else:
                self.con.execute("UPDATE batches SET state='pending', worker_id=NULL, lease_until=NULL,"
                                 " err=? WHERE batch_id=?", (note[:200], batch_id))
            self.con.execute("UPDATE workers SET status='idle', current_batch=NULL WHERE worker_id=?", (worker_id,))
            self.con.commit()
            return True

    def heartbeat(self, worker_id, msg):
        """Process a worker heartbeat; renew lease, record progress, hand out claims."""
        now = int(time.time())
        status = msg.get("status", "idle")
        batch_id = msg.get("batch_id")
        with self.lock:
            # a heartbeat proves liveness — restore state='online' so the reaper's
            # offline flip (90 s silence) self-heals on the next heartbeat. Without
            # this, a cold-cache worker (data download > 90 s before its first
            # heartbeat) stays 'offline' forever despite working fine.
            fields = {"status": status, "state": "online"}
            if "blocked" in msg:
                fields["blocked"] = str(msg["blocked"])[:200]
            if "selftest" in msg:
                fields["selftest"] = str(msg["selftest"])[:200]
            if msg.get("rate") is not None:
                fields["rate"] = float(msg["rate"])
            if msg.get("free_vram") is not None:
                fields["free_vram"] = int(msg["free_vram"])
            if batch_id:
                fields["current_batch"] = batch_id
                if msg.get("done_ci") is not None:
                    self.con.execute(
                        "UPDATE batches SET resume_ci=?, last_rate=?, lease_until=?"
                        " WHERE batch_id=? AND worker_id=? AND state='leased'",
                        (int(msg["done_ci"]), float(msg.get("rate") or 0), now + self.lease_s,
                         batch_id, worker_id))
            self.touch(worker_id, **fields)
            claim = None
            completing = msg.get("completing")
            if completing and batch_id:
                ok = completing.get("ok", True)
                self.complete_batch(worker_id, batch_id, ok, completing.get("note", ""))
                if status == "idle" and not msg.get("no_claim"):
                    claim = self.try_claim(worker_id, msg.get("job_filter"))
            elif status == "idle" and not msg.get("no_claim"):
                claim = self.try_claim(worker_id, msg.get("job_filter"))
            self.con.commit()
        return {"lease_ok": True, "server_time": now, "claim": claim}

    # ---------------- hits ----------------
    def hits_path(self, job_id, batch_id, worker_id):
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", worker_id)
        d = os.path.join(self.hits_dir, re.sub(r"[^A-Za-z0-9_.-]", "_", job_id))
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, f"b{batch_id}__{safe}.bin")

    def ingest_hits(self, job_id, batch_id, worker_id, offset, payload, final=False):
        """Append a delta of a worker's hit file. offset must equal current length
        (offset==0 with existing file => truncate & restart). %48 enforced."""
        if len(payload) % fc.HITREC_SIZE:
            raise ValueError("payload length not a multiple of 48")
        path = self.hits_path(job_id, batch_id, worker_id)
        with self.lock:
            cur = os.path.getsize(path) if os.path.exists(path) else 0
            if offset != cur:
                if offset == 0:
                    if cur:
                        with open(path, "r+b") as f:
                            f.truncate(0)
                        cur = 0
                else:
                    return {"ok": False, "conflict": True, "server_len": cur}
            if payload:
                with open(path, "ab") as f:
                    f.write(payload)
                os.chmod(path, 0o600)
            total = os.path.getsize(path) if os.path.exists(path) else 0
            if final:
                self.con.execute("UPDATE batches SET hits_records=? WHERE batch_id=?",
                                 (total // fc.HITREC_SIZE, batch_id))
                self.con.commit()
            return {"ok": True, "server_len": total, "records": total // fc.HITREC_SIZE}

    # ---------------- reaper ----------------
    def reaper_loop(self, interval=10):
        while True:
            time.sleep(interval)
            now = int(time.time())
            try:
                with self.lock:
                    cur = self.con.execute(
                        "UPDATE batches SET state='pending', worker_id=NULL, lease_until=NULL,"
                        " err='lease expired' WHERE state='leased' AND lease_until < ?", (now,))
                    n = cur.rowcount
                    self.con.execute("UPDATE workers SET state='offline' WHERE state='online' AND last_seen < ?",
                                     (now - 90,))
                    self.con.commit()
                if n:
                    LOG(f"reaper: requeued {n} expired lease(s)")
            except Exception as e:  # keep the thread alive
                LOG("reaper error:", e)


class Handler(BaseHTTPRequestHandler):
    server_version = "fleet/1.0"
    fleet: Fleet = None
    lease_s = 120

    def log_message(self, fmt, *args):
        pass

    # ---- helpers ----
    def _send(self, code, body=b"", ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode())

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _authed(self):
        auth = self.headers.get("Authorization", "")
        if auth == "Bearer " + self.fleet.token:
            return True
        # Browsers can't set Authorization headers: for GET/HEAD also accept
        # ?token= (personal stats viewing from a phone). The token may then
        # land in proxy access logs — accepted tradeoff for the /stats page;
        # workers and all POSTs keep using the header.
        if self.command in ("GET", "HEAD"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if (q.get("token") or [""])[0] == self.fleet.token:
                return True
        self._json(401, {"error": "bad token"})
        return False

    # ---- routing ----
    def do_GET(self):
        f = self.fleet
        path = self.path.split("?")[0]
        if path == "/v1/ping":
            return self._json(200, {"ok": True, "time": int(time.time())})
        if path == "/stats":
            return self._send(200, STATS_HTML.encode(), "text/html; charset=utf-8")
        if not self._authed():
            return
        if path == "/v1/manifest":
            if not f.manifest_ready.is_set():
                return self._json(503, {"error": "manifest computing"})
            return self._json(200, {"files": f.manifest, "server_time": int(time.time())})
        if path.startswith("/v1/data/"):
            return self._data(path[len("/v1/data/"):])
        if path == "/v1/status":
            return self._json(200, self._status())
        if path == "/v1/image-info":
            p = os.path.join(f.state_dir, "image", "info.json")
            if os.path.exists(p):
                with open(p, "rb") as fh:
                    return self._send(200, fh.read())
            return self._json(404, {"error": "no image published yet (run worker/publish_image.sh)"})
        if path == "/v1/image":
            p = os.path.join(f.state_dir, "image", "gpufleet.tar.gz")
            if not os.path.exists(p):
                return self._json(404, {"error": "no image published yet (run worker/publish_image.sh)"})
            return self._stream_file(p)
        return self._json(404, {"error": "not found"})

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        f = self.fleet
        path = self.path.split("?")[0]
        if path not in ("/v1/register", "/v1/heartbeat", "/v1/claim", "/v1/hits"):
            return self._json(404, {"error": "not found"})
        if not self._authed():
            return
        # read the body EXACTLY once — /v1/hits carries raw bytes, others JSON
        raw_body = self._body()
        payload = None
        if path != "/v1/hits":
            try:
                payload = json.loads(raw_body.decode() or "{}")
            except Exception:
                payload = None
            if payload is None:
                return self._json(400, {"error": "bad json"})
        try:
            if path == "/v1/register":
                wid = payload.get("worker_id") or "anon"
                f.register(wid, payload.get("info", {}))
                return self._json(200, {"ok": True, "worker_id": wid,
                                        "config": {"lease_s": self.lease_s},
                                        "db_size": f.db_size()})
            if path == "/v1/heartbeat":
                return self._json(200, f.heartbeat(payload.get("worker_id", "anon"), payload))
            if path == "/v1/claim":
                claim = f.try_claim(payload.get("worker_id", "anon"), payload.get("job_filter"))
                return self._json(200 if claim else 204, claim or {})
            if path == "/v1/hits":
                q = dict(kv.split("=", 1) for kv in self.path.split("?", 1)[1].split("&")) if "?" in self.path else {}
                job_id, batch_id = q.get("job_id", ""), int(q.get("batch_id", 0))
                worker_id = q.get("worker_id", "anon")
                offset = int(q.get("offset", 0))
                final = q.get("final") == "1"
                res = f.ingest_hits(job_id, batch_id, worker_id, offset, raw_body, final)
                return self._json(200 if res["ok"] else 409, res)
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            LOG("POST error:", path, e)
            return self._json(500, {"error": "internal"})

    # ---- data file serving with Range ----
    def _data(self, name):
        f = self.fleet
        if name not in fc.DATA_FILES:
            return self._json(404, {"error": "no such data file"})
        if not f.manifest_ready.is_set():
            return self._json(503, {"error": "manifest computing"})
        return self._stream_file(f.data_path(name))

    def _stream_file(self, path):
        size = os.path.getsize(path)
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if not m:
                return self._json(400, {"error": "bad Range"})
            a, b = m.group(1), m.group(2)
            if a:
                start = int(a)
                end = int(b) if b else size - 1
            elif b:                      # suffix range
                start = max(0, size - int(b))
            if start >= size:
                return self._send(416, b"", extra={"Content-Range": f"bytes */{size}"})
            end = min(end, size - 1)
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(1 << 22, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    # ---- status ----
    def _status(self):
        f = self.fleet
        now = int(time.time())
        with f.lock:
            jobs = [dict(r) for r in f.con.execute("SELECT * FROM jobs ORDER BY priority DESC, job_id")]
            workers = [dict(r) for r in f.con.execute("SELECT * FROM workers ORDER BY worker_id")]
            # NB: dict(fetchall()) blew up (3-column rows) — /v1/status 500'd
            # until 2026-12-16; nobody had ever called it.
            agg = {r["state"]: (r["n"], r["c"]) for r in f.con.execute(
                "SELECT state, COUNT(*) n, COALESCE(SUM(count),0) c FROM batches GROUP BY state")}
            rate = sum(w["rate"] or 0 for w in workers
                       if w["status"] == "working" and now - (w["last_seen"] or 0) < 120)
        out = {"time": now, "jobs": [], "workers": workers,
               "batches": {k: {"n": v[0], "candidates": v[1]} for k, v in agg.items()},
               "aggregate_rate_cand_s": rate}
        for j in jobs:
            prog, cand = fc.job_progress(f.con, j["job_id"])
            remaining = cand.get("pending", 0) + cand.get("leased", 0) + cand.get("failed", 0)
            out["jobs"].append({
                "job_id": j["job_id"], "mode": j["mode"], "state": j["state"],
                "space": [j["start"], j["count"]], "batch_size": j["batch_size"],
                "progress": prog, "candidates": cand,
                "hits_records": f.con.execute(
                    "SELECT COALESCE(SUM(hits_records),0) FROM batches WHERE job_id=?",
                    (j["job_id"],)).fetchone()[0],
                "eta_s": (remaining / rate) if (rate > 0 and remaining) else None})
        out["hits_total"] = sum(j["hits_records"] for j in out["jobs"])
        return out


def main():
    ap = argparse.ArgumentParser()
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--port", type=int, default=int(os.environ.get("FLEET_PORT", 8377)))
    ap.add_argument("--bind", default=os.environ.get("FLEET_BIND", "0.0.0.0"))
    ap.add_argument("--state-dir", default=os.path.join(here, "state"))
    ap.add_argument("--data-dir", default=os.path.join(here, "..", "..", "data"),
                    help="dir with target_db.bin + row_offsets.bin (default: weakkey-hunt/data)")
    ap.add_argument("--wordlist", default=os.path.join(here, "..", "..", "gpu-enum", "data", "bip39-english.txt"))
    ap.add_argument("--lease-s", type=int, default=120, help="batch lease seconds (renewed by heartbeat)")
    args = ap.parse_args()

    f = Fleet(args.state_dir, args.data_dir, args.wordlist)
    f.lease_s = args.lease_s
    for name in fc.DATA_FILES:
        if not f.data_path(name):
            raise SystemExit(f"FATAL: missing data file {name} "
                             f"(data_dir={f.data_dir}, wordlist={f.wordlist_path})")
    threading.Thread(target=f.build_manifest, daemon=True).start()
    threading.Thread(target=f.reaper_loop, daemon=True).start()

    Handler.fleet = f
    Handler.lease_s = args.lease_s
    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    srv.daemon_threads = True
    LOG(f"fleet server on {args.bind}:{args.port}  state={args.state_dir}")
    LOG(f"data_dir={f.data_dir} wordlist={f.wordlist_path}")
    LOG(f"token: {os.path.join(args.state_dir, 'token')} (chmod 600)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        LOG("bye")


if __name__ == "__main__":
    main()