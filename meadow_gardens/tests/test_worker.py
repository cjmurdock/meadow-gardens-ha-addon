import asyncio
import json
import os
import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))
import book_api as b
import calendar_sync
import check_login
from calendar_sync import event_body
from session import SessionRequired, normalize_cookies

ENV = {"BOOKING_LIVE_ENABLED": "1", "CHRONOGOLF_COOKIES_FILE": "/unused"}
ROW = {"id": "fake-id", "time_window_start": "12:00", "time_window_end": "14:00", "player_count": 2}


class Clock:
    """Fake B.C. clock that only moves when the code waits."""
    def __init__(self, hms="19:00:01"):
        h, m, s = map(int, hms.split(":"))
        self.now = datetime(2026, 12, 22, h, m, s, tzinfo=b.BC_TIMEZONE)

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)


class Page:
    """Answers listings from `lists` (the last one repeats) and slots from `slots`."""
    def __init__(self, clock, lists, slots=None):
        self.clock, self.lists, self.slots = clock, list(lists), slots or {}
        self.looks, self.tried, self.asked = 0, [], []

    async def evaluate(self, _js, args):
        if "teetimeId" not in args:
            self.looks += 1
            self.asked.append(args["affiliationIds"])
            return self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
        self.tried.append(args["teetimeId"])
        answer = self.slots.get(args["teetimeId"], {"ok": True, "ref": "TEST"})
        if isinstance(answer, list):
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def wait_for_timeout(self, ms):
        await self.clock.sleep(ms / 1000)


def times(*starts, full=False, **extra):
    return {"ok": True, "teetimes": [{"id": t, "start_time": t, "out_of_capacity": full, "format": "normal", **extra}
                                     for t in starts]}


NOT_OPEN = {"notOpen": True, "opens": "19:00"}
HOLD_TIMEOUT = {"ok": False, "step": "freeze", "status": 0, "error": "TimeoutError"}


class FindAndBook(unittest.TestCase):
    def go(self, lists, slots=None, start="12:00", end="14:00", players=2):
        self.clock = Clock()
        self.page = Page(self.clock, lists, slots)
        with patch.object(b, "now_bc", self.clock):
            return asyncio.run(b.find_and_book(self.page, "2027-01-01", start, end, players))

    def test_books_earliest_time_in_window(self):
        r = self.go([times("07:12", "12:08", "12:00", "13:00")])
        self.assertEqual((r["success"], r["time"], r["ref"]), (True, "12:00 PM", "TEST"))
        self.assertEqual((self.page.looks, self.page.tried), (1, ["12:00"]))

    def test_outside_window_takes_nearest_not_earliest(self):
        r = self.go([times("07:12", "14:52", "17:40")], start="15:00", end="17:00")
        self.assertEqual(r["time"], "2:52 PM")

    def test_slot_timeout_moves_on_to_next_slot(self):
        r = self.go([times("12:00", "12:08")], {"12:00": HOLD_TIMEOUT})
        self.assertEqual((r["time"], self.page.tried), ("12:08 PM", ["12:00", "12:08"]))

    def test_keeps_looking_while_full(self):
        r = self.go([times("12:00", full=True)] * 40 + [times("12:00")])
        self.assertTrue(r["success"])
        self.assertEqual(self.page.looks, 41)

    def test_keeps_looking_until_date_opens(self):
        self.assertTrue(self.go([NOT_OPEN] * 30 + [times("12:00")])["success"])

    def test_gives_up_at_708_without_hammering(self):
        for state, words in ((NOT_OPEN, "had not opened"), (times("12:00", full=True), "were full"),
                             ({"empty": True}, "listed no tee times"), ({"error": "HTTP 500", "status": 500}, "HTTP 500")):
            r = self.go([state])
            self.assertFalse(r["success"] or r["uncertain"])
            self.assertIn(words, r["error"])
            self.assertIn("7:08 PM", r["error"])
            self.assertLess(self.page.looks, 70)

    def test_uncertain_reservation_stops_everything(self):
        for answer in ({"ok": False, "uncertain": True, "step": "reservation"}, RuntimeError("page closed")):
            r = self.go([times("12:00", "12:08")], {"12:00": answer})
            self.assertTrue(r["uncertain"])
            self.assertEqual(self.page.tried, ["12:00"])

    def test_failed_slot_is_retried_only_after_a_minute(self):
        r = self.go([times("12:00")], {"12:00": [HOLD_TIMEOUT, {"ok": True, "ref": "R"}]})
        self.assertTrue(r["success"])
        self.assertGreaterEqual(self.clock.now, Clock()() + timedelta(seconds=60))

    def test_stops_after_repeated_refusals(self):
        refused = {"ok": False, "step": "reservation", "status": 422, "error": "HTTP 422 limit reached"}
        starts = [f"12:{m:02d}" for m in range(0, 60, 8)]
        r = self.go([times(*starts)], {t: refused for t in starts})
        self.assertEqual(len(self.page.tried), b.MAX_REJECTIONS)
        self.assertIn("limit reached", r["error"])

    def test_blocked_listing_raises(self):
        with self.assertRaises(SessionRequired):
            self.go([{"accessBlocked": True, "where": "listing", "status": 429}])

    def test_asks_for_the_real_number_of_players(self):
        for n in (1, 2, 4):
            self.go([times("12:00")], players=n)
            self.assertEqual(self.page.asked[0], [b.MEMBER_TYPE_ID] + [b.MEMBER_GUEST_ID] * (n - 1))
        self.go([{"error": "HTTP 422", "status": 422}, times("12:00")], players=4)
        self.assertEqual([len(a) for a in self.page.asked], [4, 2])

    def test_skips_events(self):
        self.assertEqual(b.open_slots(times("12:00", format="shotgun")["teetimes"], "12:00", "14:00"), [])


@patch.dict(os.environ, ENV)
@patch.object(b, "USER_ID", 123)
class Main(unittest.TestCase):
    def go(self, row=ROW, sessions=({"is_paused": False},), result=None, clock="18:50:00", update=None, claim=True):
        self.clock = Clock(clock)
        self.db = Mock(wraps=None)
        self.db.configured.return_value = True
        self.db.retry.side_effect = lambda fn: fn()
        self.db.get_setting.return_value = "10"
        self.db.pending_for.return_value = row
        sessions = list(sessions)
        self.db.get_session.side_effect = lambda: sessions.pop(0) if len(sessions) > 1 else sessions[0]
        self.db.claim.return_value = claim
        self.db.update_booking.side_effect = update
        self.run_ = AsyncMock(return_value=result or b.outcome(True, time="12:00 PM", ref="TEST"))
        with patch.object(b, "db", self.db), patch.object(b, "now_bc", self.clock), \
                patch.object(b.asyncio, "sleep", self.clock.sleep), patch.object(b, "send_ntfy") as self.alert, \
                patch.object(b, "sync_booking") as self.calendar, patch.object(b, "book_tee_time_api", self.run_):
            asyncio.run(b.main())

    def saved(self):
        return self.db.update_booking.call_args.kwargs

    def test_disabled_worker_does_not_touch_the_queue(self):
        with patch.dict(os.environ, {"BOOKING_LIVE_ENABLED": "0"}):
            self.go()
        self.db.pending_for.assert_not_called()
        self.run_.assert_not_called()

    def test_empty_queue_is_quiet_even_when_paused(self):
        self.go(row=None, sessions=({"is_paused": True},))
        self.alert.assert_not_called()
        self.run_.assert_not_called()

    def test_books_and_records(self):
        self.go()
        self.run_.assert_awaited_once_with("2027-01-01", "12:00", "14:00", 2)
        self.assertEqual((self.saved()["status"], self.saved()["booked_time"]), ("booked", "12:00 PM"))
        self.alert.assert_called_once()
        self.calendar.assert_called_once_with("fake-id", "2027-01-01", "12:00 PM", "TEST")

    def test_claimed_elsewhere_is_skipped(self):
        self.go(claim=False)
        self.run_.assert_not_called()

    def test_database_down_after_booking_still_alerts_and_adds_calendar(self):
        self.go(update=ConnectionError("down"))
        self.assertIn("Booked 2027-01-01 at 12:00 PM", self.alert.call_args_list[0].args[0])
        self.calendar.assert_called_once()

    def test_paused_alerts_and_books_once_resumed(self):
        self.go(sessions=[{"is_paused": True}] * 5 + [{"is_paused": False}])
        self.assertEqual(self.alert.call_args_list[0].kwargs["priority"], "urgent")
        self.run_.assert_awaited_once()

    def test_paused_until_the_end_says_so(self):
        self.go(sessions=({"is_paused": True},))
        self.run_.assert_not_called()
        self.assertEqual(self.saved()["status"], "failed")
        self.assertEqual(self.alert.call_count, 2)
        self.assertEqual(self.clock.now.strftime("%H:%M"), "18:58")

    def test_uncertain_result_is_urgent(self):
        self.go(result=b.outcome(uncertain=True, error="may be booked"))
        self.assertEqual(self.alert.call_args.kwargs["priority"], "urgent")
        self.calendar.assert_not_called()


class SessionCheck(unittest.TestCase):
    def go(self, result, session=None, pending=()):
        db = Mock()
        db.get_session.return_value = session or {}
        db.pending_between.return_value = list(pending)
        side = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
        with patch.object(check_login, "check", AsyncMock(**side)), patch.object(check_login, "db", db), \
                patch.object(check_login, "save_health"), patch.object(check_login, "pause_for_session") as self.pause, \
                patch.object(check_login, "send_ntfy") as self.alert:
            return asyncio.run(check_login.main(True))

    def test_healthy_is_quiet(self):
        self.assertEqual(self.go("19:00"), 0)
        self.alert.assert_not_called()

    def test_changed_release_time_alerts(self):
        self.go("20:00")
        self.assertIn("20:00", self.alert.call_args.args[0])

    def test_still_paused_alerts_only_with_a_date_coming(self):
        self.go("19:00", {"is_paused": True})
        self.alert.assert_not_called()
        self.go("19:00", {"is_paused": True}, [{"play_date": "2027-01-02"}])
        self.alert.assert_called_once()

    def test_expired_session_pauses(self):
        self.assertEqual(self.go(SessionRequired("sign in")), 1)
        self.pause.assert_called_once()
        self.alert.assert_called_once()


class Misc(unittest.TestCase):
    def test_health_write_failure_never_raises(self):
        with patch.object(b.db, "set_session", side_effect=ConnectionError("down")):
            b.save_health(is_healthy=True)

    def test_session_excludes_clearance_and_unrelated_cookies(self):
        def cookie(name, domain=".chronogolf.com", **kw):
            return dict(name=name, domain=domain, value="synthetic", **kw)
        raw = {"cookies": [
            cookie("session"), cookie("cf_clearance"), cookie("__cf_bm"),
            cookie("other", "example.invalid"), cookie("expired", expires=1234), None,
        ]}
        self.assertEqual([x["name"] for x in normalize_cookies(raw)], ["session"])

    def test_calendar_timestamp_and_stable_key(self):
        event = event_body("fixture-uuid", "2026-12-04", "11:45 PM", "TEST")
        self.assertEqual(event["start"]["dateTime"], "2026-12-04T23:45:00-07:00")
        self.assertEqual(event["end"]["dateTime"], "2026-12-05T03:45:00-07:00")
        self.assertEqual(event["id"], event_body("fixture-uuid", "2026-12-04", "11:45 PM", None)["id"])

    def test_calendar_rebooking_updates_the_old_event(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.post.return_value.status_code = 409
        with patch.object(calendar_sync, "connect", return_value=(client, "https://cal/events")):
            calendar_sync.sync_booking("id", "2026-12-04", "12:08 PM", "R")
        self.assertEqual(client.put.call_args.kwargs["json"]["status"], "confirmed")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class PageScripts(unittest.TestCase):
    """Runs the in-page JavaScript against a fake fetch."""
    HARNESS = """
    const [src, args, replies] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
    globalThis.document = { querySelector: () => ({ content: 'token' }), body: {} };
    const calls = [];
    globalThis.fetch = async (url) => {
        calls.push(url);
        const r = Object.entries(replies).find(([k]) => new RegExp(k).test(url))?.[1] ?? { status: 200, body: [] };
        if (r.throws) throw new DOMException('timed out', 'TimeoutError');
        const text = typeof r.body === 'string' ? r.body : JSON.stringify(r.body ?? {});
        return { ok: r.status < 300, status: r.status, redirected: false, url: 'https://www.chronogolf.com' + url.split('?')[0],
                 headers: { get: () => null }, json: async () => JSON.parse(text), text: async () => text };
    };
    eval('(' + src + ')')(args).then((result) => console.log(JSON.stringify({ result, calls })));
    """

    def js(self, source, args, replies):
        out = subprocess.run(["node", "-e", self.HARNESS], input=json.dumps([source, args, replies]),
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out.strip().splitlines()[-1])

    def book(self, **replies):
        names = {"freeze": "/freeze$", "options": "/options$", "reservation": "/marketplace/reservations$"}
        return self.js(b.JS_BOOK_SLOT, {"teetimeId": 1, "playerCount": 2, "clubId": 80},
                       {names[k]: v for k, v in replies.items()})["result"]

    def test_listing_states(self):
        args = {"date": "2027-01-01", "courseId": "91", "affiliationIds": [1, 2, 2]}
        opens = {"error": {"message": 'Players "Single Full Play Member" can book this date starting 19:00.'}}
        r = self.js(b.JS_GET_TEETIMES, args, {"teetimes": {"status": 422, "body": opens}})
        self.assertEqual((r["result"]["notOpen"], r["result"]["opens"]), (True, "19:00"))
        self.assertEqual(r["calls"][0].count("affiliation_type_ids[]="), 3)
        for reply, key in (({"status": 200, "body": []}, "empty"), ({"status": 200, "body": [{"id": 1}]}, "ok"),
                           ({"status": 429}, "accessBlocked"), ({"status": 500, "body": "oops"}, "error"),
                           ({"throws": True}, "error")):
            self.assertTrue(self.js(b.JS_GET_TEETIMES, args, {"teetimes": reply})["result"].get(key), key)

    def test_booking_states(self):
        self.assertEqual(self.book(reservation={"status": 201, "body": {"booking_reference": "ABC"}})["ref"], "ABC")
        r = self.book(freeze={"throws": True})
        self.assertEqual((r["ok"], r["step"], r.get("uncertain")), (False, "freeze", None))
        self.assertTrue(self.book(reservation={"throws": True})["uncertain"])
        self.assertTrue(self.book(reservation={"status": 502})["uncertain"])
        r = self.book(reservation={"status": 422, "body": "limit reached"})
        self.assertFalse(r["uncertain"])
        self.assertIn("limit reached", r["error"])
        self.assertTrue(self.book(options={"throws": True}, reservation={"status": 201})["ok"])


if __name__ == "__main__":
    unittest.main()
