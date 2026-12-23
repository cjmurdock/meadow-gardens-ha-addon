"""Queue, settings and session state, stored in Supabase."""
import os
import time
from datetime import datetime, timezone

import requests

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def configured():
    return bool(SUPABASE_URL and SUPABASE_KEY)


def _request(method, table, params, data=None):
    headers = {"apikey": SUPABASE_KEY, "Content-Type": "application/json", "Prefer": "return=representation"}
    if not SUPABASE_KEY.startswith("sb_"):  # only the old JWT keys go in this header
        headers["Authorization"] = f"Bearer {SUPABASE_KEY}"
    r = requests.request(method, f"{SUPABASE_URL}/rest/v1/{table}", headers=headers,
                         params=params, json=data, timeout=15)
    r.raise_for_status()
    return r.json()


def retry(fn, tries=4, wait=5, sleep=time.sleep):
    """Ride out a short database outage; the last error is raised."""
    for i in range(tries):
        try:
            return fn()
        except Exception as exc:
            print(f"[DB] {type(exc).__name__} (try {i + 1}/{tries})")
            if i == tries - 1:
                raise
            sleep(wait)


def get_session():
    rows = _request("GET", "session_state", {"id": "eq.1"})
    return rows[0] if rows else {}


def set_session(**fields):
    return _request("PATCH", "session_state", {"id": "eq.1"}, {**fields, "updated_at": now_iso()})


def get_setting(key, default=None):
    rows = _request("GET", "app_settings", {"key": f"eq.{key}"})
    return rows[0]["value"] if rows else default


def pending_for(play_date):
    rows = _request("GET", "booking_queue", {"play_date": f"eq.{play_date}", "status": "eq.pending"})
    return rows[0] if rows else None


def pending_between(first, last):
    return _request("GET", "booking_queue", {
        "and": f"(play_date.gte.{first},play_date.lte.{last})", "status": "eq.pending", "order": "play_date.asc"})


def get_booking(booking_id):
    rows = _request("GET", "booking_queue", {"id": f"eq.{booking_id}"})
    return rows[0] if rows else None


def claim(booking_id):
    """Pending to processing; False if something else changed the row first."""
    return bool(_request("PATCH", "booking_queue", {"id": f"eq.{booking_id}", "status": "eq.pending"},
                         {"status": "processing", "processed_at": now_iso()}))


def update_booking(booking_id, **fields):
    return _request("PATCH", "booking_queue", {"id": f"eq.{booking_id}"}, fields)
