"""Phone alerts through ntfy, with the Home Assistant app as the backup.

ntfy is used when ntfy_topic is set. If it can't be reached, or no topic is set,
the alert goes to notify_service instead.
"""
import os
import sys
import time

import requests


def post(name, url, **kwargs):
    """Three tries for outages and server errors; any other refusal is final."""
    for attempt in range(3):
        if attempt:
            time.sleep(3)
        try:
            r = requests.post(url, timeout=15, **kwargs)
            if r.ok:
                return True
            print(f"[ALERT] {name} answered HTTP {r.status_code}: {r.text[:200]}")
            if r.status_code < 500:
                return False
        except requests.RequestException as exc:
            print(f"[ALERT] {name} could not be reached: {type(exc).__name__}")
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
    return post("ntfy", f"{server}/{topic}", data=message.encode(), headers=headers)


def via_home_assistant(message, title, priority, _tags):
    service = os.environ.get("NOTIFY_SERVICE", "").removeprefix("notify.")
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not service or not token:
        return False
    level = "time-sensitive" if priority == "urgent" else "active"
    data = {"push": {"interruption-level": level}, "group": "tee-times"}
    slug = os.environ.get("HOSTNAME", "").replace("-", "_")
    if slug.endswith("_meadow_gardens"):
        data["url"] = f"/{slug}"
    return post("Home Assistant", f"http://supervisor/core/api/services/notify/{service}",
                headers={"Authorization": f"Bearer {token}"}, json={"title": title, "message": message, "data": data})


def send_alert(message, title="Meadow Gardens", priority="high", tags=None):
    """Returns True when a phone alert was accepted. Never raises."""
    for name, send in (("ntfy", via_ntfy), ("Home Assistant", via_home_assistant)):
        if send(message, title, priority, tags):
            print(f"[ALERT] Sent by {name}: {title}: {message}")
            return True
    print(f"[ALERT] NOT SENT: {title}: {message}")
    return False


if __name__ == "__main__":
    if sys.argv[1:] != ["--test"]:
        sys.exit("Usage: notify.py --test")
    sys.exit(0 if send_alert("Test alert from Tee Times. Booking alerts will arrive like this.", "Tee Times test", tags="golf") else 1)
