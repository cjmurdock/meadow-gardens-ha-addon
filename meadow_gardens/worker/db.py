"""Queue, settings, weekly repeats and session state, in a SQLite file on the NUC.

The web app (app/server/storage.ts) uses the same file; the tables are made here.
Earlier versions kept this in Supabase. The first start copies those rows over
once and leaves the originals alone.
"""
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import uuid4

BC = timezone(timedelta(hours=-7))
ADVANCE_DAYS = 10
REPEAT_WEEKS = 4      # how far past the next release weekly repeats are filled in

SCHEMA = """
CREATE TABLE IF NOT EXISTS booking_queue (
    id TEXT PRIMARY KEY,
    play_date TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'watching', 'booked', 'failed', 'cancelled')),
    time_window_start TEXT NOT NULL DEFAULT '12:00',
    time_window_end TEXT NOT NULL DEFAULT '14:00',
    player_count INTEGER NOT NULL DEFAULT 2,
    notes TEXT,
    window_only INTEGER NOT NULL DEFAULT 0,
    watch INTEGER NOT NULL DEFAULT 1,
    rule_id TEXT,
    better_time TEXT,
    created_at TEXT NOT NULL,
    processed_at TEXT,
    booked_time TEXT,
    booked_ref TEXT,
    failure_reason TEXT
);
CREATE TABLE IF NOT EXISTS repeat_rules (
    id TEXT PRIMARY KEY,
    weekday INTEGER NOT NULL UNIQUE CHECK (weekday BETWEEN 0 AND 6),  -- 0 is Sunday
    time_window_start TEXT NOT NULL,
    time_window_end TEXT NOT NULL,
    player_count INTEGER NOT NULL,
    window_only INTEGER NOT NULL DEFAULT 0,
    watch INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS session_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    is_healthy INTEGER NOT NULL DEFAULT 0,
    is_paused INTEGER NOT NULL DEFAULT 0,
    last_login TEXT, last_failure TEXT, pause_reason TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
DEFAULTS = {"default_time_start": "12:00", "default_time_end": "14:00", "default_player_count": "2",
            "booking_advance_days": str(ADVANCE_DAYS)}


def path():
    return os.environ.get("MEADOW_DB", "/data/meadow.db")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def connect():
    con = sqlite3.connect(path(), timeout=10)
    con.row_factory = sqlite3.Row
    return con


def query(sql, args=()):
    with closing(connect()) as con:
        return [dict(r) for r in con.execute(sql, args)]


def write(sql, args=()):
    """Run one change; returns the number of rows it touched."""
    with closing(connect()) as con, con:
        return con.execute(sql, args).rowcount


def _update(table, fields, where, args):
    names = ", ".join(f"{k} = ?" for k in fields)
    return write(f"UPDATE {table} SET {names} WHERE {where}", [*fields.values(), *args])


def retry(fn, tries=3, wait=1, sleep=time.sleep):
    for i in range(tries):
        try:
            return fn()
        except sqlite3.OperationalError as exc:  # another writer is holding the file
            print(f"[DB] {exc} (try {i + 1}/{tries})")
            if i == tries - 1:
                raise
            sleep(wait)


# --- setup ---

def init():
    with closing(connect()) as con, con:
        con.executescript(SCHEMA)
    os.chmod(path(), 0o600)
    if not get_meta("ready"):
        url, key = os.environ.get("SUPABASE_URL", ""), os.environ.get("SUPABASE_KEY", "")
        if url and key:
            import_from_supabase(url, key)
        with closing(connect()) as con, con:
            con.execute("INSERT OR IGNORE INTO session_state (id, updated_at) VALUES (1, ?)", (now_iso(),))
            con.executemany("INSERT OR IGNORE INTO app_settings VALUES (?, ?, ?)",
                            [(k, v, now_iso()) for k, v in DEFAULTS.items()])
        set_meta("ready", now_iso())


def import_from_supabase(url, key):
    """Copy everything over in one transaction. Read-only on the Supabase side."""
    import requests
    headers = {"apikey": key}
    if not key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {key}"

    def rows(table):
        r = requests.get(f"{url.rstrip('/')}/rest/v1/{table}", headers=headers, params={"select": "*"}, timeout=20)
        r.raise_for_status()
        return r.json()

    queue, settings, session = rows("booking_queue"), rows("app_settings"), rows("session_state")
    columns = ("id", "play_date", "status", "time_window_start", "time_window_end", "player_count", "notes",
               "created_at", "processed_at", "booked_time", "booked_ref", "failure_reason")
    marks = ", ".join("?" * len(columns))
    with closing(connect()) as con, con:
        con.executemany(f"INSERT OR IGNORE INTO booking_queue ({', '.join(columns)}) VALUES ({marks})",
                        [[row.get(c) for c in columns] for row in queue])
        con.executemany("INSERT OR IGNORE INTO app_settings VALUES (?, ?, ?)",
                        [(s["key"], s["value"], s.get("updated_at")) for s in settings if s["key"] in DEFAULTS])
        for s in session[:1]:
            con.execute("INSERT OR IGNORE INTO session_state VALUES (1, ?, ?, ?, ?, ?, ?)",
                        (int(bool(s.get("is_healthy"))), int(bool(s.get("is_paused"))), s.get("last_login"),
                         s.get("last_failure"), s.get("pause_reason"), s.get("updated_at")))
    print(f"[DB] Copied {len(queue)} dates and {len(settings)} settings from Supabase")


# --- small values ---

def get_meta(key):
    rows = query("SELECT value FROM meta WHERE key = ?", (key,))
    return rows[0]["value"] if rows else None


def set_meta(key, value):
    if value is None:
        write("DELETE FROM meta WHERE key = ?", (key,))
    else:
        write("INSERT INTO meta VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))


def get_session():
    rows = query("SELECT * FROM session_state WHERE id = 1")
    return rows[0] if rows else {}


def set_session(**fields):
    return _update("session_state", {**fields, "updated_at": now_iso()}, "id = 1", ())


def get_setting(key, default=None):
    rows = query("SELECT value FROM app_settings WHERE key = ?", (key,))
    return rows[0]["value"] if rows else default


# --- queue ---

def pending_for(play_date):
    rows = query("SELECT * FROM booking_queue WHERE play_date = ? AND status = 'pending'", (play_date,))
    return rows[0] if rows else None


def pending_between(first, last):
    return query("SELECT * FROM booking_queue WHERE status = 'pending' AND play_date BETWEEN ? AND ? "
                 "ORDER BY play_date", (first, last))


def with_status(status, from_date="0000"):
    return query("SELECT * FROM booking_queue WHERE status = ? AND play_date >= ? ORDER BY play_date",
                 (status, from_date))


def get_booking(booking_id):
    rows = query("SELECT * FROM booking_queue WHERE id = ?", (booking_id,))
    return rows[0] if rows else None


def claim(booking_id, status="pending"):
    """Move to processing; False if the page changed the row first."""
    return bool(_update("booking_queue", {"status": "processing", "processed_at": now_iso()},
                        "id = ? AND status = ?", (booking_id, status)))


def update_booking(booking_id, **fields):
    return _update("booking_queue", fields, "id = ?", (booking_id,))


# --- weekly repeats ---

def apply_rules(now=None):
    """Queue the coming weeks for each weekly repeat. A date that already has a row, even a
    cancelled one, is left alone, so cancelling one week sticks."""
    now = now or datetime.now(BC)
    first = now.date() + timedelta(days=ADVANCE_DAYS + (1 if (now.hour, now.minute) >= (18, 50) else 0))
    added = 0
    with closing(connect()) as con, con:
        for rule in con.execute("SELECT * FROM repeat_rules").fetchall():
            for n in range(REPEAT_WEEKS * 7):
                day = first + timedelta(days=n)
                if day.isoweekday() % 7 != rule["weekday"]:
                    continue
                added += con.execute(
                    "INSERT OR IGNORE INTO booking_queue (id, play_date, time_window_start, time_window_end, "
                    "player_count, window_only, watch, rule_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (str(uuid4()), day.isoformat(), rule["time_window_start"], rule["time_window_end"],
                     rule["player_count"], rule["window_only"], rule["watch"], rule["id"], now_iso())).rowcount
    return added


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "init":
        for attempt in range(1, 6):
            try:
                init()
                break
            except Exception as exc:
                print(f"[DB] Setup failed (try {attempt}/5): {type(exc).__name__}: {exc}", flush=True)
                if attempt == 5:
                    sys.exit("[DB] Not starting without the existing queue. The add-on will try again.")
                time.sleep(10)
    elif command == "apply-rules":
        print(json.dumps({"added": apply_rules()}))
    else:
        sys.exit("Usage: db.py init | apply-rules")
