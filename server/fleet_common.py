#!/usr/bin/env python3
"""fleet_common.py — shared schema/config/helpers for gpu-fleet server + fleetctl.

stdlib only. State lives in an sqlite WAL db so the HTTP server and the
fleetctl CLI can run as separate processes safely.
"""
import json
import os
import sqlite3
import struct
import time

HITREC_SIZE = 48          # uint64 ci, uint32 row_idx, 4x uint8, 32x priv[32]
HITREC_FMT = "<QIBBBB32s"
VRAM_HEADROOM = 512 * 1024 * 1024   # same headroom rule as enum_main.cu
SUPPORTED_CAPS = {"6.1", "7.0", "7.2", "7.5", "8.0", "8.6", "8.7", "8.9", "9.0"}

DATA_FILES = ("target_db.bin", "row_offsets.bin", "bip39-english.txt")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  job_id TEXT PRIMARY KEY,
  mode TEXT NOT NULL,
  params_json TEXT NOT NULL DEFAULT '{}',
  start INTEGER NOT NULL,
  count INTEGER NOT NULL,
  batch_size INTEGER NOT NULL,
  chunk INTEGER NOT NULL DEFAULT 4194304,
  priority INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'active',     -- active|paused|removed
  created_ts INTEGER NOT NULL,
  note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS batches(
  batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  start INTEGER NOT NULL,
  count INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',    -- pending|leased|done|failed
  worker_id TEXT,
  lease_until INTEGER,
  resume_ci INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  hits_files INTEGER NOT NULL DEFAULT 0,
  hits_records INTEGER NOT NULL DEFAULT 0,
  assigned_ts INTEGER,
  done_ts INTEGER,
  last_rate REAL,
  err TEXT NOT NULL DEFAULT '',
  UNIQUE(job_id, idx)
);
CREATE INDEX IF NOT EXISTS idx_batches_claim ON batches(job_id, state);
CREATE TABLE IF NOT EXISTS workers(
  worker_id TEXT PRIMARY KEY,
  info_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL DEFAULT 'online',     -- online|offline
  status TEXT NOT NULL DEFAULT 'idle',      -- idle|working|blocked
  blocked TEXT NOT NULL DEFAULT '',
  selftest TEXT NOT NULL DEFAULT '',        -- ok|FAIL:<detail>|''
  rate REAL,
  free_vram INTEGER,
  last_seen INTEGER,
  current_batch INTEGER,
  registered_ts INTEGER
);
"""


def open_db(state_dir):
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, "fleet.db")
    con = sqlite3.connect(path, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=15000")
    con.executescript(SCHEMA)
    con.commit()
    return con


def get_token(state_dir):
    """Return the worker API token, generating it on first use (mode 600)."""
    path = os.path.join(state_dir, "token")
    if os.path.exists(path):
        with open(path) as f:
            tok = f.read().strip()
        if tok:
            return tok
    import secrets
    tok = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    os.chmod(path, 0o600)
    return tok


def slice_batches(job_row):
    """Yield (idx, start, count) for a job's ci space."""
    jstart, jcount, bsz = job_row["start"], job_row["count"], job_row["batch_size"]
    n = (jcount + bsz - 1) // bsz
    for i in range(n):
        s = jstart + i * bsz
        c = min(bsz, jstart + jcount - s)
        yield i, s, c


def job_progress(con, job_id):
    rows = con.execute(
        "SELECT state, COUNT(*) n, COALESCE(SUM(count),0) cand FROM batches WHERE job_id=? GROUP BY state",
        (job_id,)).fetchall()
    prog = {"pending": 0, "leased": 0, "done": 0, "failed": 0}
    cand = {"pending": 0, "leased": 0, "done": 0, "failed": 0}
    for r in rows:
        prog[r["state"]] = r["n"]
        cand[r["state"]] = r["cand"]
    return prog, cand


def parse_hitrec(blob):
    """Parse a 48-byte HitRec blob (already length-validated)."""
    ci, row_idx, tag, path_idx, mode, pad, priv = struct.unpack(HITREC_FMT, blob)
    return {"ci": ci, "row_idx": row_idx, "tag": tag, "path_idx": path_idx,
            "mode": mode, "priv_hex": priv.hex()}


class OffsetResolver:
    """Resolve DB row_idx -> (address, balance_sat) exactly like enum_main.cu's
    resolve_row(): offsets[row_idx] is a byte offset into the funded TSV."""

    def __init__(self, offsets_path, funded_path):
        self.ff = open(funded_path, "rb")
        sz = os.path.getsize(offsets_path)
        if sz % 8:
            raise ValueError("bad offsets file size")
        self.n = sz // 8
        self.fo = open(offsets_path, "rb")

    def resolve(self, row_idx):
        if row_idx >= self.n:
            return None
        self.fo.seek(row_idx * 8)
        off = struct.unpack("<Q", self.fo.read(8))[0]
        self.ff.seek(off)
        line = self.ff.readline()
        if not line:
            return None
        line = line.decode("utf-8", "replace").rstrip("\n")
        addr, _, bal = line.partition("\t")
        try:
            return addr, int(bal)
        except ValueError:
            return addr, 0


def utcnow_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def fmt_int(n):
    return f"{n:,}"


def fmt_eta(sec):
    sec = int(sec)
    if sec <= 0:
        return "-"
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d{h:02d}h"
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m{sec%60:02d}s"