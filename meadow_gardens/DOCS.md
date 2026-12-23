# Meadow Gardens Tee Times

Books queued Meadow Gardens tee times on Chronogolf at 7:00 PM B.C. time, ten days ahead.

## Schedule (B.C. time, fixed UTC-7)
- 12:00 PM and 6:30 PM: session check. Alerts you if the session needs renewing or Chronogolf's release time has changed.
- 6:50 PM: booking worker starts. It lists tee times from 7:00:01 PM and keeps looking until 7:08 PM if the date isn't open yet or every time is full.
- Every 20 minutes, 7 AM to 10 PM: looks for openings, only when there is a date to watch.

Avoid restarting the add-on or updating Home Assistant between 6:25 and 7:16 PM.

## What gets booked
- At 7 PM: the earliest time inside your window. If the window is full, the time nearest to it, unless the date is set to **Only book inside the window**.
- After 7 PM, with **Keep watching** on: a date that wasn't booked is booked as soon as a time inside the window opens, until 6 PM the evening before.
- If you were booked outside your window, you get an alert when a time inside it opens. The add-on never cancels or swaps a booking.
- A date that Chronogolf has already opened can still be added. It is watched right away.
- Event days, such as a shotgun start where every group tees off at once, are never booked or watched. You get an alert saying so.
- **Weekly** queues the same days every week, about four weeks ahead. Cancel a date on the Dashboard to skip that week.

## Alerts that need you
- **Check Chronogolf now**: a reservation was never confirmed, so it may or may not exist. Look at your reservations before queueing that date again.
- **Booking paused**: open Tee Times, renew the session in Settings if needed, press **Check now**, then **Resume**. With a date due that night, you have until 6:58 PM.
- **Watching stopped**: Chronogolf refused a request. Watching starts again after the next session check passes.

## Setup
1. On the Configuration tab, fill in your Chronogolf user ID and where alerts go: `ntfy_topic`, `notify_service` (your phone's notify action, such as `mobile_app_my_phone`), or both.
2. Open **Tee Times** in the sidebar, go to **Settings**, and press **Send test** to try the alert.
3. Paste your Chronogolf session: the `cookie:` request header from Chrome DevTools (Network tab, any chronogolf.com request) or a JSON cookie export. Press **Check now**.
4. Turn on **booking_live_enabled** once the check passes and any other booking automation is off. Two workers must never book the same date.

## Google Calendar (optional)
Copy the service-account JSON to `/share/meadow-gardens/google-calendar.json`, then set `google_credentials_file` to that path and `google_calendar_id` to the calendar ID.

## Where things are kept
The queue, settings and session live in this add-on's private data folder on your Home Assistant machine, which is included in Home Assistant backups. Keep backups password-protected.

Versions before 1.2 kept the queue in Supabase. If `supabase_url` and `supabase_key` are filled in, the first start of 1.2 copies everything over once. After that they are not used and can be cleared.

Alerts go to ntfy when `ntfy_topic` is set. If ntfy can't be reached, or no topic is set, they go to `notify_service`. Anyone who knows or guesses an ntfy.sh topic name can read its alerts, which include booking references.
