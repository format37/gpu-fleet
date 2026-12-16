#!/usr/bin/env python3
"""notify_hits.py — poll the fleet server; Telegram-ping when new hit records land.

Runs on pc (home of tg.py), watches the VPS server at
https://gpu.latentstate.dev/v1/status and fires a Telegram message the moment
the server-side hit total increases (a worker found a weak key).

KEYLESS by design: the message carries counts/progress only — private keys stay
in the 600-bit hit blobs on the server and worker caches until a deliberate
`fleetctl hits-export`.

Usage:
  nohup python3 notify_hits.py >> notify_hits.log 2>&1 &   # the armed watcher
  python3 notify_hits.py --once        # one poll cycle (baseline/refresh)
  python3 notify_hits.py --test-msg    # send a Telegram test ping

Flags: --server URL, --token-file PATH (default ../server/state/token),
       --interval SECONDS (default 60), --state PATH (default ./notify_state.json)
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TG_DIR = os.path.expanduser("~/.claude/skills/telegram-bot")
TG_PY = os.path.join(TG_DIR, "tg.py")
TG_PY_BIN = os.path.join(TG_DIR, ".venv", "bin", "python")


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, file=sys.stderr, flush=True)


def fetch_status(server, token, timeout=30):
    req = urllib.request.Request(server.rstrip("/") + "/v1/status",
                                 headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def send_telegram(text):
    py = TG_PY_BIN if os.path.exists(TG_PY_BIN) else sys.executable
    p = subprocess.run([py, TG_PY, "text", text], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        log("tg.py failed:", (p.stderr or p.stdout or "").strip()[-300:])
    return p.returncode == 0


def fmt_eta(sec):
    if not sec or sec <= 0:
        return "-"
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    return f"{d}d{h}h" if d else (f"{h}h{sec // 60}m" if h else f"{sec // 60}m")


def build_message(s, total, last):
    lines = [f"🔑 gpu-fleet: +{total - last} new hit record(s)! total={total}", ""]
    for j in s.get("jobs", []):
        p = j.get("progress", {})
        tot = sum(p.values()) or 1
        lines.append(
            f"{j['job_id']} [{j['state']}]: hits={j.get('hits_records', 0)} · "
            f"done={100 * p.get('done', 0) / tot:.2f}% · "
            f"rate={round(s.get('aggregate_rate_cand_s', 0)):,}/s · "
            f"ETA={fmt_eta(j.get('eta_s'))}")
    lines += ["", "Keys stay server-side until you export:",
              "VPS: sudo docker exec -e FLEET_STATE_DIR=/state fleet-server "
              "python3 fleetctl.py hits-export --out /state/fleet_keys_<date>.tsv"]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--server", default="https://gpu.latentstate.dev")
    ap.add_argument("--token-file", default=os.path.join(HERE, "..", "server", "state", "token"))
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--state", default=os.path.join(HERE, "notify_state.json"))
    ap.add_argument("--once", action="store_true", help="single poll cycle, then exit")
    ap.add_argument("--test-msg", action="store_true", help="send a Telegram test ping and exit")
    a = ap.parse_args()

    if a.test_msg:
        ok = send_telegram("🔑 gpu-fleet watcher: Telegram ping test — hit notifications armed "
                           "(polling " + a.server + " every " + str(a.interval) + "s).")
        print("test message sent" if ok else "test message FAILED")
        return 0 if ok else 1

    with open(a.token_file) as f:
        token = f.read().strip()

    last = None
    if os.path.exists(a.state):
        try:
            with open(a.state) as f:
                last = json.load(f).get("hits_total")
            log(f"resuming, last seen hits_total={last}")
        except Exception:
            log("state file unreadable — re-baselining silently")

    while True:
        try:
            s = fetch_status(a.server, token)
            total = int(s.get("hits_total", 0))
            if last is None:
                last = total  # first run: baseline without firing
                log(f"baseline set: hits_total={total}")
            elif total > last:
                log(f"NEW HITS: {last} -> {total}")
                if send_telegram(build_message(s, total, last)):
                    log("telegram notification sent")
            last = total
            with open(a.state, "w") as f:
                json.dump({"hits_total": total, "time": int(time.time())}, f)
            os.chmod(a.state, 0o600)
        except Exception as e:
            log("poll error:", e)
        if a.once:
            break
        time.sleep(a.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())