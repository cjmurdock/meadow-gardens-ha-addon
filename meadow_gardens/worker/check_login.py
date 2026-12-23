#!/usr/bin/env python3
"""Session check. Never holds or reserves tee times.

1. Loads the Chronogolf dashboard with the saved session.
2. Lists tee times for tomorrow and for tonight's target date (read-only, the
   same request the booking worker makes at 7 PM), so an API block or a changed
   release time shows up before booking.

With --notify it also saves the result and alerts Cameron when something needs him.
"""
import asyncio
import sys
from datetime import timedelta

import db
from book_api import RELEASE_TIME, list_teetimes, now_bc, open_slots, pause_for_session, save_health
from notify import send_alert
from session import SessionRequired, open_dashboard


async def probe(page, date_str, players, label):
    """Print what the listing says; returns the opening time if the date is not open yet."""
    r = await list_teetimes(page, date_str, players)
    if r.get("ok"):
        times = sorted(t.get("start_time", "") for t in r["teetimes"])
        n = len(open_slots(r["teetimes"], "00:00", "23:59"))
        text = f"{len(times)} tee times ({times[0]}–{times[-1]}), {n} open for {players}"
    elif r.get("notOpen"):
        text = f"not open yet, opens at {r['opens']}"
    elif r.get("empty"):
        text = "no tee times listed"
    else:
        text = f"failed: {r.get('error')}"
    print(f"[CHECK] {label} {date_str}: {text}")
    return r.get("opens")


async def check():
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            context = await browser.new_context(timezone_id="Etc/GMT+7", locale="en-CA")
            page = await open_dashboard(context)
            print("[CHECK] Dashboard reached")
            tomorrow = (now_bc() + timedelta(days=1)).strftime("%Y-%m-%d")
            for players in (2, 4):
                await probe(page, tomorrow, players, "Tomorrow")
            target = (now_bc() + timedelta(days=10)).strftime("%Y-%m-%d")
            return await probe(page, target, 2, "Tonight's target")
        finally:
            await browser.close()


def warn_if_paused():
    """A pause outlasts the problem that caused it; do not let it cost a queued date."""
    try:
        if not db.get_session().get("is_paused"):
            return
        today = now_bc()
        soon = db.pending_between(f"{today + timedelta(days=10):%Y-%m-%d}", f"{today + timedelta(days=12):%Y-%m-%d}")
        if soon:
            send_alert(f"The Chronogolf session works, but booking is still paused and {soon[0]['play_date']} is coming "
                      "up. Open Tee Times and press Resume.", title="Booking is still paused",
                      priority="urgent", tags="warning")
    except Exception as exc:
        print(f"[WARN] Could not check for a pause: {type(exc).__name__}")


async def check_twice():
    """One bad answer can be a blip, and a pause needs Cameron to undo it."""
    try:
        return await check()
    except SessionRequired as exc:
        print(f"[CHECK] {exc}; trying once more in a minute")
        await asyncio.sleep(60)
        return await check()


async def main(notify):
    try:
        opens = await (check_twice() if notify else check())
    except SessionRequired as exc:
        print(f"[CHECK] {exc}")
        if notify:
            pause_for_session(str(exc))
            send_alert(str(exc), title="Booking paused: manual sign-in required", priority="urgent", tags="warning,key")
        return 1
    except Exception as exc:
        print(f"[CHECK] Browser or network error: {type(exc).__name__}: {exc}")
        if notify:
            send_alert("The session check could not finish. The add-on log has the details.",
                      title="Session check failed", tags="warning")
        return 1
    if notify:
        save_health(is_healthy=True, last_login=db.now_iso())
        db.set_meta("watch_hold", None)
        warn_if_paused()
        if opens and opens != RELEASE_TIME:
            send_alert(f"Chronogolf says tonight's date opens at {opens}, not 7 PM. The booking worker looks from "
                      "7:00 to 7:08 PM.", title="Release time changed", tags="warning")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main("--notify" in sys.argv)))
