"""Runs the booking worker in real Chromium against a fake chronogolf.com.

Every request is answered here; nothing reaches the internet. Run inside the add-on image:
docker run --rm -v "$PWD/tests:/opt/meadow/tests" IMAGE python3 /opt/meadow/tests/e2e_fake_site.py
"""
import asyncio
import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("CHRONOGOLF_USER_ID", "123")
cookies = Path(tempfile.mkdtemp()) / "cookies.json"
cookies.write_text(json.dumps([{"name": "session", "value": "fake", "domain": ".chronogolf.com"}]))
os.environ["CHRONOGOLF_COOKIES_FILE"] = str(cookies)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import book_api as b
from playwright.async_api import BrowserContext

NOT_OPEN = {"error": {"message": 'Players "Single Full Play Member" can book this date starting 19:00.'}}


def slot(time, full=False):
    return {"id": int(time.replace(":", "")), "start_time": time, "out_of_capacity": full, "format": "normal"}


class Site:
    def __init__(self, listings, freeze=None, reservation=(201, {"booking_reference": "FAKE1"})):
        self.listings, self.freeze, self.reservation = list(listings), freeze or {}, reservation
        self.reserved, self.lists = [], 0

    async def answer(self, route):
        path = route.request.url.split("chronogolf.com", 1)[-1].split("?")[0]
        assert route.request.headers.get("cookie", "").startswith("session=fake") or path == "/dashboard"
        if path == "/dashboard":
            return await route.fulfill(content_type="text/html", body='<meta name="csrf-token" content="tok"><h1>Dashboard</h1>')
        if path.endswith("/teetimes"):
            self.lists += 1
            status, body = self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]
        elif path.endswith("/freeze"):
            assert route.request.headers["x-csrf-token"] == "tok"
            status, body = self.freeze.get(path.split("/")[-2], (200, {}))
            if status == "hang":
                return  # never answered: the page's own 10 s timeout has to end it
        elif path.endswith("/options"):
            status, body = 200, [{"rounds": [{"round_lines": [{"product_rule_id": 1}]},
                                             {"round_lines": [{"product_rule_id": 2, "unit_price": 45}]}]}]
        elif path.endswith("/marketplace/reservations"):
            self.reserved.append(json.loads(route.request.post_data)["reservation"])
            status, body = self.reservation
        else:
            status, body = 404, {}
        await route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


async def run(site, players=2, keep=timedelta(seconds=6)):
    original = BrowserContext.new_page

    async def new_page(context):
        await context.route("**/*", site.answer)
        return await original(context)

    now = b.now_bc()
    evening = now.replace(hour=19, minute=0, second=1) - now
    with patch.object(BrowserContext, "new_page", new_page), patch.object(b, "save_health"), \
            patch.object(b, "pause_for_session") as pause, patch.object(b, "KEEP_TRYING", keep), \
            patch.object(b, "now_bc", lambda: b.datetime.now(b.BC_TIMEZONE) + evening):
        result = await b.book_tee_time_api("2027-01-01", "12:00", "14:00", players)
    return result, pause


async def main():
    site = Site([(422, NOT_OPEN), (200, []), (200, [slot("12:00", True)]), (200, [slot("07:12"), slot("12:08"), slot("12:16")])])
    result, _ = await run(site, players=3)
    assert (result["time"], result["ref"]) == ("12:08 PM", "FAKE1"), result
    rounds = site.reserved[0]["rounds_attributes"]
    assert site.reserved[0]["teetime_id"] == 1208 and len(rounds) == 3
    assert [r["round_lines_attributes"][0]["unit_price"] for r in rounds] == [0, 45, 45]
    print("ok: waits through not open, empty and full, then books the window for 3")

    site = Site([(200, [slot("12:00"), slot("12:08")])], freeze={"1200": ("hang", None)})
    result, _ = await run(site, keep=timedelta(seconds=30))
    assert result["time"] == "12:08 PM" and len(site.reserved) == 1, result
    print("ok: a slot that never answers is skipped")

    site = Site([(200, [slot("12:00"), slot("12:08")])], reservation=(502, {}))
    result, _ = await run(site)
    assert result["uncertain"] and len(site.reserved) == 1, result
    print("ok: an unclear reservation is never followed by a second one")

    result, pause = await run(Site([(429, {})]))
    assert not result["success"] and pause.called and "HTTP 429" in result["error"], result
    print("ok: a rate limit pauses booking")

    result, _ = await run(Site([(422, NOT_OPEN)]))
    assert "booking starts at 19:00" in result["error"], result
    print("ok: gives up with the reason")


asyncio.run(main())
