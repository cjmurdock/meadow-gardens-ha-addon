"""Phone alerts through the Home Assistant app, or ntfy when that is not set up.

ntfy.sh topics can be read by anyone who guesses the name, so when it is only the
backup for a failed Home Assistant alert it carries no booking details.
"""
import os
import sys
import time

import requests


def via_home_assistant(message, title, urgent):
    service = os.environ.get("NOTIFY_SERVICE", "").removeprefix("notify.")
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not service or not token:
        return None
    data = {"push": {"interruption-level": "time-sensitive" if urgent else "active"}, "group": "tee-times"}
    slug = os.environ.get("HOSTNAME", "").replace("-", "_")
    if slug.endswith("_meadow_gardens"):
        data["url"] = f"/{slug}"
    for attempt in range(3):
        try:
            r = requests.post(f"http://supervisor/core/api/services/notify/{service}",
                              headers={"Authorization": f"Bearer {token}"},
                              json={"title": title, "message": message, "data": data}, timeout=15)
            if r.ok:
                print(f"[ALERT] Sent: {title}: {message}")
                return True
            print(f"[ALERT] Home Assistant answered HTTP {r.status_code}: {r.text[:200]}")
            if r.status_code < 500:
                break
        except requests.RequestException as exc:
            print(f"[ALERT] Home Assistant could not be reached: {type(exc).__name__}")
        time.sleep(3)
    return False


def via_ntfy(message, title, priority, tags):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return False
    headers = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority}
    if tags:
        headers["Tags"] = tags
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['NTFY_TOKEN']}"
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    try:
        r = requests.post(f"{server}/{topic}", data=message.encode(), headers=headers, timeout=10)
        print(f"[ALERT] ntfy answered HTTP {r.status_code}")
        return r.ok
    except requests.RequestException as exc:
        print(f"[ALERT] ntfy could not be reached: {type(exc).__name__}")
        return False


def send_alert(message, title="Meadow Gardens", priority="high", tags=None):
    """Returns True when some phone alert was accepted. Never raises."""
    sent = via_home_assistant(message, title, priority == "urgent")
    if sent is None:
        sent = via_ntfy(message, title, priority, tags)
    elif not sent:
        sent = via_ntfy("There is an update. Open Tee Times in Home Assistant.", "Meadow Gardens", priority, tags)
    if not sent:
        print(f"[ALERT] NOT SENT: {title}: {message}")
    return sent


if __name__ == "__main__":
    if sys.argv[1:] != ["--test"]:
        sys.exit("Usage: notify.py --test")
    sys.exit(0 if send_alert("Test alert from Tee Times. Booking alerts will arrive like this.", "Tee Times test") else 1)
