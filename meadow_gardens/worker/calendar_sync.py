"""Google Calendar events for confirmed bookings. Never contacts Chronogolf."""
import os
import sys
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5
from urllib.parse import quote


def event_id(booking_id):
    return uuid5(NAMESPACE_URL, f"meadow-gardens:{booking_id}").hex


def event_body(booking_id, day, time_label, reference):
    start = datetime.strptime(f"{day} {time_label}", "%Y-%m-%d %I:%M %p")
    start = start.replace(tzinfo=timezone(timedelta(hours=-7)))
    return {
        "id": event_id(booking_id),
        "summary": "Golf at Meadow Gardens",
        "location": "Meadow Gardens Golf Club",
        "description": f"Booking reference: {reference}" if reference else "Booked tee time.",
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(hours=4)).isoformat()},
    }


def connect():
    """(signed-in client, events URL), or None when the calendar is not set up."""
    calendar_id = os.environ.get("GOOGLE_CALENDAR_ID")
    credentials_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not calendar_id and not credentials_file:
        print("[CALENDAR] Not configured")
        return None
    if not calendar_id or not credentials_file:
        raise ValueError("Both Calendar variables must be set")
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    creds = Credentials.from_service_account_file(
        credentials_file, scopes=["https://www.googleapis.com/auth/calendar.events"]
    )
    return AuthorizedSession(creds), f"https://www.googleapis.com/calendar/v3/calendars/{quote(calendar_id, safe='')}/events"


def sync_booking(booking_id, day, time_label, reference):
    connection = connect()
    if not connection:
        return
    client, events = connection
    body = event_body(booking_id, day, time_label, reference)
    with client:
        response = client.post(events, json=body, timeout=20)
        if response.status_code == 409:
            # This date was booked before (maybe cancelled since): bring that event up to date.
            response = client.put(f"{events}/{body['id']}", json={**body, "status": "confirmed"}, timeout=20)
        response.raise_for_status()
    print("[CALENDAR] Event saved")


def remove_booking(booking_id):
    """Delete the event this add-on made for a booking; fine if there is none."""
    connection = connect()
    if not connection:
        return
    client, events = connection
    with client:
        response = client.delete(f"{events}/{event_id(booking_id)}", timeout=20)
        if response.status_code not in (404, 410):
            response.raise_for_status()
    print("[CALENDAR] Event removed" if response.ok else "[CALENDAR] No event to remove")


def test_calendar():
    """Create a clearly labelled test event, confirm it, then delete it."""
    calendar_id = os.environ.get("GOOGLE_CALENDAR_ID")
    credentials_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not calendar_id or not credentials_file:
        print("[CALENDAR TEST] Not configured: set google_calendar_id and google_credentials_file")
        return 1
    if not os.path.isfile(credentials_file):
        print(f"[CALENDAR TEST] Key file not found at {credentials_file}")
        for d in (os.path.dirname(credentials_file), "/share"):
            try:
                print(f"[CALENDAR TEST] {d} contains: {sorted(os.listdir(d))}")
            except OSError as e:
                print(f"[CALENDAR TEST] {d}: {e.strerror}")
        return 1
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    creds = Credentials.from_service_account_file(
        credentials_file, scopes=["https://www.googleapis.com/auth/calendar.events"]
    )
    print(f"[CALENDAR TEST] Service account: {creds.service_account_email}")
    events = f"https://www.googleapis.com/calendar/v3/calendars/{quote(calendar_id, safe='')}/events"
    start = datetime.now(timezone(timedelta(hours=-7))).replace(microsecond=0) + timedelta(days=1)
    body = {
        "summary": "Meadow Gardens calendar test (safe to delete)",
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(minutes=15)).isoformat()},
    }
    with AuthorizedSession(creds) as client:
        r = client.post(events, json=body, timeout=20)
        if r.status_code >= 400:
            print(f"[CALENDAR TEST] Create failed: HTTP {r.status_code} {r.text[:300]}")
            return 1
        event_id = r.json()["id"]
        print("[CALENDAR TEST] Test event created")
        d = client.delete(f"{events}/{event_id}", timeout=20)
        print(f"[CALENDAR TEST] Test event deleted (HTTP {d.status_code})")
    print("[CALENDAR TEST] OK: bookings will be added to this calendar")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--test"]:
        sys.exit(test_calendar())
    from uuid import UUID
    if len(sys.argv) == 3 and sys.argv[1] == "--remove":
        remove_booking(str(UUID(sys.argv[2])))
        sys.exit(0)
    if len(sys.argv) != 2:
        sys.exit("Usage: calendar_sync.py [--remove] QUEUE_UUID | --test")
    import db
    row = db.get_booking(str(UUID(sys.argv[1])))
    if not row or row["status"] != "booked":
        sys.exit("No confirmed queue row found")
    sync_booking(row["id"], row["play_date"], row["booked_time"], row.get("booked_ref"))
