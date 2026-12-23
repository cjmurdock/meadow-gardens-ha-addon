#!/usr/bin/env python3
"""Runs the session checks, the nightly booking and the opening watcher.

One job at a time. The daily jobs start at fixed UTC times; a missed one is not
caught up later. The watcher runs every 20 minutes between 7 AM and 10 PM, or at
once when the page asks for it, and always keeps clear of the nightly run.
"""
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

WORKER_DIR = os.environ.get("WORKER_DIR", "/opt/meadow/worker")
sys.path.insert(0, WORKER_DIR)
import db  # noqa: E402
from book_api import save_missed  # noqa: E402
from notify import send_alert  # noqa: E402

GRACE = timedelta(minutes=2)  # start a run at most 2 min late, else skip it
BC = timezone(timedelta(hours=-7))
STATE_DIR = Path(os.environ.get("BOOKING_STATE_DIR", "/data/state"))
LOG_DIR = STATE_DIR / "logs"
KEEP_DAYS = 30
WATCH_EVERY = timedelta(minutes=20)
WATCH_HOURS = range(7, 22)
WATCH_NOW = STATE_DIR / "watch_now"  # the web app creates this file to ask for a look right away


def parse(hhmm):
    h, m = hhmm.split(":")
    return int(h), int(m)


BOOKING_AT = parse(os.environ.get("BOOKING_START_TIME_UTC", "01:50"))
JOBS = [
    ("midday check", parse(os.environ.get("MIDDAY_CHECK_TIME_UTC", "19:00")),
     ["check_login.py", "--notify"], 4 * 60),
    ("login check", parse(os.environ.get("LOGIN_CHECK_TIME_UTC", "01:30")),
     ["check_login.py", "--notify"], 4 * 60),
    ("booking", BOOKING_AT, ["book_api.py"], 25 * 60),
]


def next_run(now, hm):
    t = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


def near_booking(now):
    """From 25 minutes before the booking worker starts until it must have ended."""
    start = next_run(now, BOOKING_AT)
    return start - now <= timedelta(minutes=25) or now - (start - timedelta(days=1)) < timedelta(minutes=26)


def watch_due(now, last, asked):
    if near_booking(now):
        return False
    return asked or (now.astimezone(BC).hour in WATCH_HOURS and now - last >= WATCH_EVERY)


def stamp():
    """B.C. time to the millisecond: the 7:00:01 race needs exact timing."""
    return datetime.now(BC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def write(line):
    """Print to the add-on log and append to a daily file in /data/state/logs."""
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / f"{datetime.now(BC):%Y-%m-%d}.log", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def prune_logs():
    cutoff = time.time() - KEEP_DAYS * 86400
    for f in LOG_DIR.glob("*.log"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def log(msg):
    write(f"{stamp()} [scheduler] {msg}")


def run(name, args, timeout, quiet=False):
    """Run one worker script. quiet: log nothing when it had nothing to say."""
    if not quiet:
        log(f"starting {name}")
    start = time.monotonic()
    proc = subprocess.Popen([sys.executable, "-u", *args], cwd=WORKER_DIR, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        for line in proc.stdout:
            write(f"{stamp()} [{name.split()[0]}] {line.rstrip()}")
        proc.wait()
    finally:
        timer.cancel()
    if time.monotonic() - start >= timeout:
        log(f"{name} stopped after {timeout // 60} min timeout")
    elif not quiet or proc.returncode:
        log(f"{name} finished with exit code {proc.returncode}")
    recover()


def safely(what, fn):
    try:
        return fn()
    except Exception as exc:
        log(f"{what} failed: {type(exc).__name__}: {exc}")


def recover():
    """No job is running now, so a date still marked "processing" was cut off part way."""
    def close():
        for row in db.with_status("processing"):
            reason = "The run stopped part way. Check your Chronogolf reservations before queueing this date again"
            db.update_booking(row["id"], status="failed", failure_reason=reason)
            log(f"{row['play_date']} was left unfinished")
            send_alert(f"{row['play_date']}: {reason}.", title="Check Chronogolf now", priority="urgent")
    safely("recovery", close)


def catch_missed(now):
    """Dates still waiting after their 7 PM run (the NUC was off, say) move on to watching."""
    if os.environ.get("BOOKING_LIVE_ENABLED") != "1" or near_booking(now):
        return
    local = now.astimezone(BC)
    released = local.date() + timedelta(days=db.ADVANCE_DAYS - (0 if local.hour >= 19 else 1))

    def move():
        for row in db.pending_between("0000", released.isoformat()):
            log(f"{row['play_date']} missed its 7 PM run")
            save_missed(row, "The 7 PM run was missed because the add-on was not running")
    safely("missed-run check", move)


def fill_repeats():
    added = safely("weekly repeats", db.apply_rules)
    if added:
        log(f"weekly repeats added {added} dates")


def main():
    now = datetime.now(timezone.utc)
    schedule = {name: next_run(now, hm) for name, hm, _, _ in JOBS}
    for name, when in schedule.items():
        log(f"next {name}: {when:%Y-%m-%d %H:%M} UTC ({when.astimezone(BC):%H:%M} B.C.)")
    recover()
    last_watch = now - WATCH_EVERY
    last_catch = now - timedelta(hours=1)
    filled_on = None
    while True:
        now = datetime.now(timezone.utc)
        for name, hm, args, timeout in JOBS:
            when = schedule[name]
            if now >= when:
                if now - when <= GRACE:
                    run(name, args, timeout)
                else:
                    log(f"skipped {name}: {when:%H:%M} UTC passed while the add-on was busy or down")
                now = datetime.now(timezone.utc)
                schedule[name] = next_run(now, hm)
                log(f"next {name}: {schedule[name]:%Y-%m-%d %H:%M} UTC")
        today = now.astimezone(BC).date()
        if filled_on != today:
            fill_repeats()
            prune_logs()
            filled_on = today
        if now - last_catch >= timedelta(minutes=10):
            catch_missed(now)
            last_catch = now
        asked = WATCH_NOW.exists()
        if watch_due(now, last_watch, asked):
            WATCH_NOW.unlink(missing_ok=True)
            last_watch = now
            run("watch", ["watch.py"], 5 * 60, quiet=True)
        time.sleep(0.5)


if __name__ == "__main__":
    main()
