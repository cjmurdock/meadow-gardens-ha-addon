#!/usr/bin/env python3
"""Looks for openings after the 7 PM release. Run by the scheduler every 20 minutes.

- Dates that were not booked (status "watching"): books a time inside the window
  as soon as one opens, until 6 PM the evening before.
- Dates booked outside the window: sends an alert when a time inside it opens. It
  never swaps the booking, because that would mean giving up the tee time held.

Does nothing, and opens no browser, when there is nothing to watch.
"""
import asyncio
import os
from datetime import timedelta

import db
from book_api import (describe_listing, event_day, list_teetimes, now_bc, open_slots, save_booked, save_missed,
                      time_window_minutes, try_slots, watch_until)
from notify import send_alert
from session import SessionRequired, open_dashboard

SLOTS_PER_VISIT = 3


def minutes_of(label):
    """'2:24 PM' to minutes past midnight; None for anything else (old rows say 'manual')."""
    try:
        clock, half = label.split()
        h, m = map(int, clock.split(":"))
        return (h % 12 + (12 if half == "PM" else 0)) * 60 + m
    except (AttributeError, ValueError):
        return None


def outside_window(row):
    at = minutes_of(row["booked_time"])
    return at is not None and not (
        time_window_minutes(row["time_window_start"]) <= at <= time_window_minutes(row["time_window_end"]))


def to_watch():
    """(dates to book, booked dates that could be better). Closes the ones that ran out of time."""
    missing = []
    for row in db.with_status("watching"):
        if now_bc() < watch_until(row["play_date"]):
            missing.append(row)
        elif db.claim(row["id"], "watching"):
            save_missed({**row, "watch": 0}, "Nothing opened inside your window")
    today = f"{now_bc():%Y-%m-%d}"
    better = [r for r in db.with_status("booked", today)
              if r["watch"] and outside_window(r) and now_bc() < watch_until(r["play_date"])]
    return missing, better


async def open_in_window(page, row):
    """(open times inside the window, event description or None). Logs why when there are none."""
    listing = await list_teetimes(page, row["play_date"], row["player_count"])
    teetimes = listing.get("teetimes") or []
    slots = open_slots(teetimes, row["time_window_start"], row["time_window_end"], window_only=True)
    if not slots:
        why = describe_listing(teetimes) if teetimes else listing.get("error") or "no tee times listed"
        print(f"[WATCH] {row['play_date']}: nothing in {row['time_window_start']}–{row['time_window_end']} ({why})")
    return slots, event_day(teetimes)


async def book_opening(page, row):
    slots, event = await open_in_window(page, row)
    if event:
        if db.claim(row["id"], "watching"):
            save_missed(row, event, event=True)
        return
    if not slots:
        return
    print(f"[WATCH] {row['play_date']}: open now: {', '.join(s['display'] for s in slots)}")
    if not db.claim(row["id"], "watching"):
        return  # changed or cancelled on the page a moment ago
    tries = {"log": [], "last": {}, "rejected": 0, "error": None}
    result = None
    try:
        result = await try_slots(page, slots[:SLOTS_PER_VISIT], row["player_count"], tries,
                                 now_bc() + timedelta(minutes=2))
    except SessionRequired:  # blocked before anything was reserved
        db.retry(lambda: db.update_booking(row["id"], status="watching"))
        raise
    if result and result["success"]:
        save_booked(row, result)
    elif result and result["uncertain"]:
        save_missed(row, result["error"], uncertain=True)
    elif tries["rejected"]:
        # Held, then refused: something about this reservation, so do not keep holding times.
        save_missed({**row, "watch": 0}, f"Chronogolf refused the reservation: {tries['error'][:200]}")
    else:
        db.retry(lambda: db.update_booking(row["id"], status="watching"))


async def suggest_better(page, row):
    slots, _ = await open_in_window(page, row)
    seen = (row["better_time"] or "").split(",")
    new = [s["display"] for s in slots if s["display"] not in seen]
    if not new:
        return
    db.update_booking(row["id"], better_time=",".join([*filter(None, seen), *new]))
    send_alert(f"{row['play_date']}: {', '.join(new[:4])} just opened. You hold {row['booked_time']}. To switch, book "
               "the new time on Chronogolf, then cancel the old one.", title="Better tee time open", tags="golf")


async def main():
    if os.environ.get("BOOKING_LIVE_ENABLED") != "1" or db.get_session().get("is_paused") or db.get_meta("watch_hold"):
        return
    missing, better = to_watch()
    if not missing and not better:
        return
    print(f"[WATCH] {len(missing)} to book, {len(better)} booked outside the window")
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            context = await browser.new_context(timezone_id="Etc/GMT+7", locale="en-CA")
            page = await open_dashboard(context)
            for row in missing:
                await book_opening(page, row)
            for row in better:
                await suggest_better(page, row)
        except SessionRequired as exc:
            # Not a pause: the 7 PM run should still get its chance. A passing session check lifts this.
            db.set_meta("watch_hold", str(exc))
            send_alert(f"{exc}. Watching for openings has stopped until the next session check passes.",
                       title="Watching stopped", tags="warning")
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
