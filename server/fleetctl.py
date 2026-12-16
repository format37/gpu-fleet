#!/usr/bin/env python3
"""fleetctl.py — admin CLI for the gpu-fleet (talks to the state db directly).

Examples:
  fleetctl.py token
  fleetctl.py job-add --id ilb128 --mode illbloom --bits 128 --start 0 --count 1099511627776 --batch-size 268435456
  fleetctl.py job-list
  fleetctl.py stats
  fleetctl.py workers
  fleetctl.py mark-done-before ilb128 2826960896
  fleetctl.py hits-export --out /path/keys.tsv
  fleetctl.py hits-stats
  fleetctl.py job-pause ilb128 / job-resume ilb128 / requeue <batch_id>
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_common as fc

HERE = os.path.dirname(os.path.abspath(__file__))
# FLEET_STATE_DIR lets the VPS container point fleetctl at the mounted /state
# (inside the image HERE=/srv/fleet has no state/ — the bind mount is /state).
STATE = os.environ.get("FLEET_STATE_DIR") or os.path.join(HERE, "state")


def db():
    con = fc.open_db(STATE)
    return con


def cmd_token(args):
    tok = fc.get_token(STATE)
    print(tok if not args.regen else f"token (existing): {tok}")


def cmd_job_add(args):
    con = db()
    f = _FleetLike(con)
    params = {}
    for k in ("bits", "wordsz", "hi_min", "hi_max", "val_bits", "k_min", "k_max", "paths"):
        v = getattr(args, k, None)
        if v is not None:
            params[k] = v
    n = f.job_add(args.id, args.mode, args.start, args.count, args.batch_size,
                  chunk=args.chunk, priority=args.priority, params=params, note=args.note or "")
    print(f"job {args.id}: {n} batches of <= {args.batch_size:,} candidates "
          f"(space [{args.start:,} .. {args.start+args.count:,}))")


class _FleetLike:
    """Minimal shim so fleetctl can reuse Fleet.job_add logic without the HTTP parts."""
    def __init__(self, con):
        self.con = con
        import threading
        self.lock = threading.RLock()

    def job_add(self, job_id, mode, start, count, batch_size, chunk, priority, params, note):
        now = int(time.time())
        with self.lock:
            self.con.execute(
                "INSERT INTO jobs(job_id,mode,params_json,start,count,batch_size,chunk,priority,state,created_ts,note)"
                " VALUES(?,?,?,?,?,?,?,?, 'active',?,?)",
                (job_id, mode, json.dumps(params), start, count, batch_size, chunk, priority, now, note))
            n = 0
            for idx, s, c in fc.slice_batches(self.con.execute(
                    "SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()):
                self.con.execute("INSERT OR IGNORE INTO batches(job_id,idx,start,count) VALUES(?,?,?,?)",
                                 (job_id, idx, s, c))
                n += 1
            self.con.commit()
        return n


def cmd_job_list(args):
    con = db()
    rows = con.execute("SELECT * FROM jobs ORDER BY priority DESC, job_id").fetchall()
    if not rows:
        print("no jobs")
        return
    for j in rows:
        prog, cand = fc.job_progress(con, j["job_id"])
        nb = sum(prog.values()) or 1
        tot_cand = sum(cand.values()) or 1
        donepct = 100.0 * cand.get("done", 0) / tot_cand
        print(f"{j['job_id']:<12} {j['mode']:<9} {j['state']:<7} pr={j['priority']:<3} "
              f"bs={j['batch_size']:,} batches: done={prog['done']}/{nb} "
              f"(cand {donepct:.2f}%) leased={prog['leased']} pending={prog['pending']} failed={prog['failed']} "
              f"params={j['params_json']} {j['note']}")


def _set_job_state(args, state):
    con = db()
    cur = con.execute("UPDATE jobs SET state=? WHERE job_id=?", (state, args.id))
    con.commit()
    print(f"job {args.id}: {cur.rowcount} row(s) -> {state}" if cur.rowcount else f"no job {args.id}")


def cmd_stats(args):
    con = db()
    now = int(time.time())
    workers = con.execute("SELECT * FROM workers ORDER BY worker_id").fetchall()
    rate = sum(w["rate"] or 0 for w in workers if w["status"] == "working" and now - (w["last_seen"] or 0) < 120)
    jobs = con.execute("SELECT * FROM jobs ORDER BY priority DESC, job_id").fetchall()
    print(f"aggregate active rate: {rate:,.0f} cand/s   (workers online: "
          f"{sum(1 for w in workers if w['state']=='online')}/{len(workers)})")
    for w in workers:
        age = now - (w["last_seen"] or 0)
        print(f"  worker {w['worker_id']:<20} {w['state']:<8} {w['status']:<8} "
              f"batch={w['current_batch'] or '-'} rate={w['rate'] or 0:,.0f}/s vram_free={(w['free_vram'] or 0)//(1024*1024):,}MiB "
              f"selftest={w['selftest'] or '-'} blocked={w['blocked'] or '-'} seen={age}s ago "
              f"gpu={json.loads(w['info_json'] or '{}').get('gpu_name','?')} cap={json.loads(w['info_json'] or '{}').get('compute_cap','?')}")
    tot_rem = 0
    for j in jobs:
        prog, cand = fc.job_progress(con, j["job_id"])
        rem = cand.get("pending", 0) + cand.get("leased", 0) + cand.get("failed", 0)
        tot_rem += rem
        eta = fc.fmt_eta(rem / rate) if (rate > 0 and rem) else "-"
        tot = sum(cand.values()) or 1
        print(f"  job {j['job_id']:<12} {j['state']:<7} done={100.0*cand.get('done',0)/tot:6.2f}%  "
              f"pending={prog['pending']:<6} leased={prog['leased']:<4} failed={prog['failed']:<4} eta={eta}")
    if rate > 0 and tot_rem:
        print(f"  => full fleet ETA for all remaining work: {fc.fmt_eta(tot_rem / rate)}")


def cmd_workers(args):
    cmd_stats(args)


def cmd_mark_done_before(args):
    con = db()
    j = con.execute("SELECT * FROM jobs WHERE job_id=?", (args.job_id,)).fetchone()
    if not j:
        return print(f"no job {args.job_id}")
    bs = j["batch_size"]
    cutoff = args.ci - ((args.ci - j["start"]) % bs)      # floor to batch boundary
    if cutoff <= j["start"]:
        return print(f"cutoff {args.ci:,} not past job start {j['start']:,}")
    now = int(time.time())
    cur = con.execute(
        "UPDATE batches SET state='done', done_ts=?, err='imported: done before fleet' "
        "WHERE job_id=? AND state!='done' AND start+count <= ?", (now, args.job_id, cutoff))
    # optionally set resume_ci on the batch straddling args.ci so its redo is skipped exactly
    extra = ""
    if args.resume_to and args.resume_to > cutoff:
        r = con.execute(
            "UPDATE batches SET resume_ci=? WHERE job_id=? AND state!='done' AND start < ? AND start+count > ?",
            (args.resume_to, args.job_id, args.resume_to, cutoff))
        if r.rowcount:
            extra = f"; straddling batch resume_ci={args.resume_to:,} (straddle skipped)"
    con.commit()
    redone = cutoff - j["start"]
    print(f"marked {cur.rowcount} batch(es) done below ci={cutoff:,} ({redone:,} candidates){extra}")


def cmd_requeue(args):
    con = db()
    cur = con.execute("UPDATE batches SET state='pending', worker_id=NULL, lease_until=NULL WHERE batch_id=?",
                      (args.batch_id,))
    con.commit()
    print(f"batch {args.batch_id}: {cur.rowcount} row requeued")


def cmd_worker_remove(args):
    con = db()
    now = int(time.time())
    if args.all_offline:
        rows = con.execute(
            "SELECT worker_id FROM workers WHERE state!='online' OR last_seen IS NULL OR last_seen < ?",
            (now - 120,)).fetchall()
        ids = [r["worker_id"] for r in rows]
        if not ids:
            return print("no offline workers")
    else:
        ids = args.worker_id
        if not ids:
            return print("give worker ids, or --all-offline")
    # free any batches still leased to these workers so they requeue immediately
    freed = 0
    removed = 0
    for wid in ids:
        freed += con.execute(
            "UPDATE batches SET state='pending', worker_id=NULL, lease_until=NULL "
            "WHERE worker_id=? AND state='leased'", (wid,)).rowcount
        removed += con.execute("DELETE FROM workers WHERE worker_id=?", (wid,)).rowcount
    con.commit()
    print(f"removed {removed} worker(s): {', '.join(ids)}"
          + (f"; requeued {freed} leased batch(es)" if freed else ""))


def cmd_job_remove(args):
    con = db()
    leased = con.execute("SELECT COUNT(*) n FROM batches WHERE job_id=? AND state='leased'",
                         (args.id,)).fetchone()["n"]
    if leased and not args.force:
        return print(f"job {args.id} has {leased} leased batch(es) — use --force or wait")
    con.execute("DELETE FROM batches WHERE job_id=?", (args.id,))
    con.execute("DELETE FROM jobs WHERE job_id=?", (args.id,))
    con.commit()
    print(f"job {args.id} removed (hit blobs in state/hits/ are kept)")


def cmd_hits_stats(args):
    con = db()
    hits_dir = os.path.join(STATE, "hits")
    tot_files = tot_bytes = 0
    for job in sorted(os.listdir(hits_dir)) if os.path.isdir(hits_dir) else []:
        for fn in sorted(os.listdir(os.path.join(hits_dir, job))):
            sz = os.path.getsize(os.path.join(hits_dir, job, fn))
            tot_files += 1
            tot_bytes += sz
            print(f"  {job}/{fn}: {sz:,} bytes = {sz//fc.HITREC_SIZE} records")
    print(f"total: {tot_files} file(s), {tot_bytes:,} bytes, {tot_bytes//fc.HITREC_SIZE} records (may contain dups)")
    rows = con.execute("SELECT COUNT(*) n FROM batches WHERE hits_records>0").fetchone()
    print(f"batches with recorded hits: {rows['n']}")


def cmd_hits_export(args):
    con = db()
    hits_dir = os.path.join(STATE, "hits")
    if not os.path.isdir(hits_dir):
        return print("no hits yet")
    # gather (job, batch) -> list of (ci, row_idx, tag, path, mode, priv_hex, file)
    seen = {}
    dupes = 0
    files = []
    for job in sorted(os.listdir(hits_dir)):
        for fn in sorted(os.listdir(os.path.join(hits_dir, job))):
            p = os.path.join(hits_dir, job, fn)
            blob = open(p, "rb").read()
            if len(blob) % fc.HITREC_SIZE:
                print(f"WARN {p}: size {len(blob)} not multiple of 48 — tail truncated", file=sys.stderr)
                blob = blob[:len(blob) // fc.HITREC_SIZE * fc.HITREC_SIZE]
            for i in range(0, len(blob), fc.HITREC_SIZE):
                r = fc.parse_hitrec(blob[i:i + fc.HITREC_SIZE])
                key = (job, r["ci"], r["tag"], r["path_idx"])
                if key in seen:
                    dupes += 1
                    continue
                seen[key] = (r, p)
                files.append((job, fn, r))
    if not files:
        return print("no hit records to export")
    funded = os.path.join(HERE, "..", "..", "data", "funded_by_address.tsv")
    offs = os.path.join(HERE, "..", "..", "data", "row_offsets.bin")
    res = fc.OffsetResolver(offs, funded)
    out = args.out or os.path.join(HERE, "state", "fleet_keys.tsv")
    ts = fc.utcnow_iso()
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    unresolved = 0
    with os.fdopen(fd, "w") as f:
        f.write("# address\tbalance_sat\tmode\tci\ttag\tpath\tprivkey_hex\tverified\tts\n")
        for job, fn, r in files:
            addr_bal = res.resolve(r["row_idx"])
            if addr_bal is None:
                unresolved += 1
                addr, bal = "(unresolved)", 0
            else:
                addr, bal = addr_bal
            mname = {0: "scalar", 1: "illbloom", 2: "coldcard"}.get(r["mode"], str(r["mode"]))
            f.write(f"{addr}\t{bal}\t{mname}\t{r['ci']}\t{r['tag']}\t{r['path_idx']}\t{r['priv_hex']}\t0\t{ts}\n")
    os.chmod(out, 0o600)
    prov = out + ".provenance.jsonl"
    with open(prov, "w") as f:
        for job, fn, r in files:
            f.write(json.dumps({"job": job, "file": fn, **{k: v for k, v in r.items() if k != "priv_hex"}}) + "\n")
    os.chmod(prov, 0o600)
    print(f"exported {len(files)} unique hit(s) ({dupes} dup suppressed, {unresolved} unresolved) -> {out} (600)")
    print(f"provenance -> {prov} (600).  Inspect WITHOUT keys: cut -f1-6 {out} | head")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("token"); p.add_argument("--regen", action="store_true"); p.set_defaults(fn=cmd_token)

    p = sub.add_parser("job-add")
    p.add_argument("--id", required=True)
    p.add_argument("--mode", required=True, choices=["scalar", "illbloom", "coldcard"])
    p.add_argument("--start", type=int, required=True)
    p.add_argument("--count", type=int, required=True)
    p.add_argument("--batch-size", type=int, required=True)
    p.add_argument("--chunk", type=int, default=4194304)
    p.add_argument("--priority", type=int, default=0)
    p.add_argument("--bits", type=int)
    p.add_argument("--wordsz", type=int)
    p.add_argument("--hi-min", dest="hi_min", type=int)
    p.add_argument("--hi-max", dest="hi_max", type=int)
    p.add_argument("--val-bits", dest="val_bits", type=int)
    p.add_argument("--k-min", dest="k_min", type=int)
    p.add_argument("--k-max", dest="k_max", type=int)
    p.add_argument("--paths")
    p.add_argument("--note")
    p.set_defaults(fn=cmd_job_add)

    p = sub.add_parser("job-list"); p.set_defaults(fn=cmd_job_list)
    p = sub.add_parser("job-pause"); p.add_argument("id"); p.set_defaults(fn=lambda a: _set_job_state(a, "paused"))
    p = sub.add_parser("job-resume"); p.add_argument("id"); p.set_defaults(fn=lambda a: _set_job_state(a, "active"))
    p = sub.add_parser("stats"); p.set_defaults(fn=cmd_stats)
    p = sub.add_parser("workers"); p.set_defaults(fn=cmd_workers)
    p = sub.add_parser("mark-done-before"); p.add_argument("job_id"); p.add_argument("ci", type=int)
    p.add_argument("--resume-to", dest="resume_to", type=int, default=0,
                   help="exact ci to resume the straddling batch from (skip already-done prefix)")
    p.set_defaults(fn=cmd_mark_done_before)
    p = sub.add_parser("job-remove"); p.add_argument("id"); p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_job_remove)
    p = sub.add_parser("requeue"); p.add_argument("batch_id", type=int); p.set_defaults(fn=cmd_requeue)
    p = sub.add_parser("worker-remove")
    p.add_argument("worker_id", nargs="*", help="worker ids to remove")
    p.add_argument("--all-offline", action="store_true", help="remove every offline/stale (>120s) worker")
    p.set_defaults(fn=cmd_worker_remove)
    p = sub.add_parser("hits-stats"); p.set_defaults(fn=cmd_hits_stats)
    p = sub.add_parser("hits-export"); p.add_argument("--out"); p.set_defaults(fn=cmd_hits_export)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()