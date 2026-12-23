#!/usr/bin/env python3
"""Nightly tee-time booking for Meadow Gardens Golf Club, through Chronogolf's web API.

The requests run inside a signed-in browser page (see session.py).

1. Find the queued date that opens tonight (today + 10 days). Stop if there is none.
2. If booking is paused, alert and wait until 6:58 PM for it to be resumed.
3. Open the dashboard, then hold until 7:00:01 PM.
4. List tee times. Keep looking until 7:08 PM while the date is not open yet, the
   list is empty, or every time is full (other golfers' holds expire).
5. Try open times: inside the window first, then the nearest to it. Each one is
   freeze, options, reservation (201 = booked).
6. Send the alert, update the queue, add the calendar event. If nothing was booked,
   watch.py keeps looking for openings inside the window until the evening before.
"""

import asyncio
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

import db
from notify import send_alert
from session import open_dashboard, SessionRequired
from calendar_sync import sync_booking

# B.C. remains UTC-7 year-round from March 8, 2026. Use an explicit
# offset for future bookings so stale system/pytz data cannot delay the
# 19:00 release by an hour after November 1.
BC_TIMEZONE = timezone(timedelta(hours=-7), name="Pacific time")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
# Meadow Gardens club / course constants
CLUB_ID         = 80
COURSE_ID       = "91"
USER_ID         = int(os.environ.get("CHRONOGOLF_USER_ID") or 0)
MEMBER_TYPE_ID  = 481        # Single Full Play Member
MEMBER_GUEST_ID = 91728      # Member Guest

# Static fallback pricing (used when /reservations/options response is unparseable)
PRODUCT_ID           = 628
PRODUCT_RULE_MEMBER  = 1179778   # member round product rule id
PRODUCT_RULE_GUEST   = 1347950   # guest round product rule id
GUEST_UNIT_PRICE     = 60        # guest green fee (CAD)

RELEASE_TIME       = "19:00"
KEEP_TRYING        = timedelta(minutes=8)   # after 7:00:01 PM; the scheduler stops the run at 7:15
RESUME_BY          = (18, 58)               # last moment a paused system can be resumed for tonight
MAX_SLOT_ATTEMPTS  = 30
MAX_REJECTIONS     = 5                      # held but refused: the request is the problem, not the slot
SLOT_RETRY_AFTER   = timedelta(seconds=60)
SHOTGUN_GROUPS     = 4                      # this many listings at one start time means an event
EVENT_SURE_AFTER   = 15                     # seconds of seeing only an event before giving up on the date


def now_bc():
    return datetime.now(BC_TIMEZONE)


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def parse_start_time(t24):
    """Convert '13:30' → (810, '1:30 PM')."""
    h, m = map(int, t24.split(":"))
    total = h * 60 + m
    period = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    display = f"{h12}:{m:02d} {period}"
    return total, display


def time_window_minutes(time_str):
    """Convert 'HH:MM' to total minutes past midnight."""
    h, m = map(int, time_str.split(":"))
    return h * 60 + m


# ---------------------------------------------------------------------------
# Tee-time listing
# ---------------------------------------------------------------------------

# One listing request. Returns one of:
#   { accessBlocked, ... } | { ok: true, teetimes } | { notOpen: true, opens, message }
#   { empty: true } | { error, status }
JS_GET_TEETIMES = """
async ({ date, courseId, affiliationIds }) => {
    const url = '/marketplace/clubs/80/teetimes?date=' + date + '&course_id=' + courseId
              + affiliationIds.map((id) => '&affiliation_type_ids[]=' + id).join('') + '&nb_holes=18';
    try {
        const r = await fetch(url, { headers: { 'Accept': 'application/json' }, signal: AbortSignal.timeout(5000) });
        if ([401, 403, 429].includes(r.status) || r.redirected || r.headers.get('cf-mitigated') === 'challenge') {
            return { accessBlocked: true, where: 'listing', status: r.status, redirected: r.redirected,
                     url: new URL(r.url).pathname, cf: r.headers.get('cf-mitigated') };
        }
        if (r.ok) {
            const data = await r.json();
            return Array.isArray(data) && data.length ? { ok: true, teetimes: data } : { empty: true };
        }
        const body = (await r.text().catch(() => '')).replace(/\\s+/g, ' ');
        const opens = body.match(/can book this date starting (\\d{1,2}:\\d{2})/);
        if (opens) return { notOpen: true, opens: opens[1], message: body.slice(0, 200) };
        return { status: r.status, error: 'HTTP ' + r.status + (body ? ' — ' + body.slice(0, 300) : '') };
    } catch (e) {
        return { status: 0, error: e.name + ': ' + e.message };
    }
}
"""


def affiliations(player_count):
    """One id per player: the member, then guests. Decides what counts as full."""
    return [MEMBER_TYPE_ID] + [MEMBER_GUEST_ID] * (max(1, min(4, player_count)) - 1)


async def list_teetimes(page, date_str, player_count=2):
    async def ask(ids):
        result = await page.evaluate(JS_GET_TEETIMES,
                                     {"date": date_str, "courseId": COURSE_ID, "affiliationIds": ids})
        if result.get("accessBlocked"):
            detail = describe_block(result)
            print(f"[BLOCKED] {detail}")
            raise SessionRequired(f"Chronogolf blocked the {detail}; check manually")
        return result

    ids = affiliations(player_count)
    result = await ask(ids)
    if result.get("error") and 400 <= result.get("status", 0) < 500 and player_count != 2:
        print(f"[LIST] Listing for {player_count} players refused ({result['error']}); asking for 2 instead")
        result = await ask(affiliations(2))
    return result


def event_times(teetimes):
    """Ids of listings that belong to an event: a special format, or a shotgun start, where
    many groups share one start time. (Two groups at once is just a two-tee start.)"""
    starts = Counter(t["start_time"] for t in teetimes)
    return {t["id"] for t in teetimes
            if t.get("format") not in ("normal", None) or starts[t["start_time"]] >= SHOTGUN_GROUPS}


def event_day(teetimes):
    """What to tell Cameron when every listing belongs to an event; None on any other day."""
    if not teetimes or len(event_times(teetimes)) < len(teetimes):
        return None
    starts = sorted({t["start_time"] for t in teetimes}, key=time_window_minutes)
    when = parse_start_time(starts[0])[1]
    return ("Looks like an event day: " + (f"all {len(teetimes)} tee times start at {when}" if len(starts) == 1
                                           else f"all {len(teetimes)} tee times are held for an event"))


def describe_listing(teetimes):
    """One line for the log: how many are open, full or taken by an event."""
    events = event_times(teetimes)
    full = sum(bool(t.get("out_of_capacity")) for t in teetimes if t["id"] not in events)
    text = f"{len(teetimes)} listed: {len(teetimes) - len(events) - full} open, {full} full, {len(events)} event"
    formats = sorted({str(t.get("format")) for t in teetimes if t["id"] in events})
    return text + (f" (format {', '.join(formats)})" if formats else "")


def open_slots(teetimes, time_start, time_end, window_only=False):
    """Bookable times: inside the window earliest first, then (unless window_only) the nearest to it."""
    lo, hi = time_window_minutes(time_start), time_window_minutes(time_end)
    slots, events = [], event_times(teetimes)
    for t in teetimes:
        if t.get("out_of_capacity") or t["id"] in events:  # capacity is judged for the players asked for
            continue
        minutes, display = parse_start_time(t["start_time"])
        distance = max(lo - minutes, minutes - hi, 0)
        if distance and window_only:
            continue
        slots.append({"id": t["id"], "total_minutes": minutes, "display": display, "distance": distance})
    return sorted(slots, key=lambda s: (s["distance"], s["total_minutes"]))


def wait_before_next_look(elapsed):
    """Seconds between listings: quick at first, then easy on the server."""
    if elapsed < 15:
        return 1
    return 5 if elapsed < 120 else 15


# ---------------------------------------------------------------------------
# JavaScript for page.evaluate() — freeze + options + reservation
# ---------------------------------------------------------------------------

# Executes the full 3-step booking sequence for a single teetime slot:
#   1. POST /private_api/teetimes/{id}/freeze
#   2. POST /marketplace/reservations/options  (extracts product_rule_ids dynamically;
#      falls back to static values if parsing fails)
#   3. POST /marketplace/reservations          (201 = success)
#
# Returns: { ok, step, status, ref, error, memberProductRuleId, guestProductRuleId }
JS_BOOK_SLOT = """
async (args) => {
    const {
        teetimeId, playerCount, userId,
        memberTypeId, guestTypeId,
        clubId, productId,
        productRuleMember, productRuleGuest, guestUnitPrice
    } = args;

    /* Helper: read current CSRF token.
     * Chronogolf's AngularJS app stores it in $http.defaults.headers.common,
     * NOT in a <meta name="csrf-token"> tag (that tag is absent on the dashboard SPA).
     * We try both paths to be safe. */
    const getCsrf = () => {
        // Path 1: AngularJS $http defaults (primary on dashboard)
        try {
            const injector = angular.element(document.body).injector();
            const h = injector.get('$http').defaults.headers;
            const t = (h.common && h.common['X-CSRF-Token'])
                   || (h.post   && h.post['X-CSRF-Token'])
                   || (h.common && h.common['X-Csrf-Token']);
            if (t) return t;
        } catch (e) { /* angular not ready or different page */ }
        // Path 2: Rails meta tag fallback
        const meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.content : null;
    };

    const baseHeaders = {
        'Accept': 'application/json',
        'Content-Type': 'application/json',
    };
    const accessBlocked = (response) => [401, 403, 429].includes(response.status)
        || response.redirected || response.headers.get('cf-mitigated') === 'challenge';
    const blocked = (where, response) => ({
        accessBlocked: true, where, status: response.status, redirected: response.redirected,
        url: new URL(response.url).pathname, cf: response.headers.get('cf-mitigated')
    });

    /* ---- Step 1: Freeze slot ---- */
    const csrf1 = getCsrf();
    if (!csrf1) return { ok: false, step: 'csrf', error: 'No CSRF token found on page' };

    const why = async (response) => {
        const body = (await response.text().catch(() => '')).replace(/\\s+/g, ' ').slice(0, 200);
        return 'HTTP ' + response.status + (body ? ' — ' + body : '');
    };

    let freezeResp;
    try {
        freezeResp = await fetch('/private_api/teetimes/' + teetimeId + '/freeze', {
            method: 'POST',
            signal: AbortSignal.timeout(10000),
            headers: { ...baseHeaders, 'X-CSRF-Token': csrf1 },
            body: '{}'
        });
    } catch (e) {
        /* Nothing is reserved yet, so the next slot is safe to try. */
        return { ok: false, step: 'freeze', status: 0, error: 'Holding the slot failed: ' + e.name };
    }
    if (accessBlocked(freezeResp)) return blocked('freeze', freezeResp);
    if (!freezeResp.ok) {
        return {
            ok: false, step: 'freeze',
            status: freezeResp.status,
            error: 'Freeze returned ' + await why(freezeResp)
        };
    }

    /* ---- Step 2: Get options (dynamic product_rule_ids and unit_prices) ---- */
    let memberProductRuleId = productRuleMember;
    let guestProductRuleId  = productRuleGuest;
    let memberUnitPriceDyn  = 0;            // member green fee is always free
    let guestUnitPriceDyn   = guestUnitPrice; // static fallback; overridden below

    try {
        const csrf2 = getCsrf() || csrf1;
        const roundsForOpts = [
            { affiliation_type_id: String(memberTypeId), extras: [], discounts: [] }
        ];
        for (let i = 1; i < playerCount; i++) {
            roundsForOpts.push({
                affiliation_type_id: String(guestTypeId), extras: [], discounts: []
            });
        }
        const optsResp = await fetch('/marketplace/reservations/options', {
            method: 'POST',
            signal: AbortSignal.timeout(10000),
            headers: { ...baseHeaders, 'X-CSRF-Token': csrf2 },
            body: JSON.stringify({
                nb_holes: '18',
                rounds_attributes: roundsForOpts,
                source: 'chronogolf',
                medium: 'dashboard',
                teetime_id: String(teetimeId)
            })
        });
        if (accessBlocked(optsResp)) return blocked('options', optsResp);
        if (optsResp.ok) {
            const opts = await optsResp.json();
            /* The options endpoint returns an ARRAY; grab the first element. */
            const optsData = Array.isArray(opts) ? opts[0] : opts;
            if (optsData) {
                /* Response uses 'rounds' + 'round_lines' (not rounds_attributes / round_lines_attributes) */
                const rounds = optsData.rounds || optsData.rounds_attributes || [];
                const extractInfo = (r) => {
                    const rls = r.round_lines || r.round_lines_attributes || [];
                    const info = {};
                    if (rls.length > 0) {
                        if (rls[0].product_rule_id)      info.ruleId    = rls[0].product_rule_id;
                        if (rls[0].unit_price !== undefined) info.unitPrice = rls[0].unit_price;
                    }
                    /* Direct field fallback */
                    if (!info.ruleId && r.product_rule_id) info.ruleId = r.product_rule_id;
                    return info;
                };
                if (rounds.length >= 1) {
                    const info = extractInfo(rounds[0]);
                    if (info.ruleId)    memberProductRuleId = info.ruleId;
                    /* member is always free — ignore unit_price from options */
                }
                if (rounds.length >= 2) {
                    const info = extractInfo(rounds[1]);
                    if (info.ruleId)                  guestProductRuleId = info.ruleId;
                    if (info.unitPrice !== undefined) guestUnitPriceDyn  = info.unitPrice;
                }
            }
        }
    } catch (e) {
        /* Options failed — static fallbacks already set above */
        console.log('[API] Options fetch error: ' + e.message + ' — using static fallbacks');
    }

    /* ---- Step 3: Build rounds_attributes (HAR-derived structure) ---- */
    const buildRound = (affTypeId, roundUserId, requiresPayment, productRuleId, unitPrice) => ({
        id: null,
        affiliation_type_id: affTypeId,
        guest: null,
        reservation_id: null,
        state: 'reserved',
        raincheck_issued_at: null,
        user_id: roundUserId,
        cancelled_at: null,
        requires_payment: requiresPayment,
        check_in_medium: null,
        check_in_kiosk_id: null,
        checked_in_at: null,
        fully_refunded: false,
        round_lines_attributes: [{
            id: null,
            round_id: null,
            discount_id: null,
            discount_rule_id: null,
            kit_id: null,
            kit_reference: null,
            product_id: productId,
            product_rule_id: productRuleId,
            original_unit_price: unitPrice,
            unit_price: unitPrice,
            quantity: 1,
            refunded_at: null,
            refundable: false,
            unit_quantity: 1
        }]
    });

    const rounds = [buildRound(memberTypeId, userId, false, memberProductRuleId, 0)];
    for (let i = 1; i < playerCount; i++) {
        rounds.push(buildRound(guestTypeId, null, true, guestProductRuleId, guestUnitPriceDyn));
    }

    /* ---- Step 4: Create reservation ---- */
    const csrf3 = getCsrf() || csrf1;
    const reservPayload = {
        reservation: {
            club_id: clubId,
            teetime_id: teetimeId,
            recurrence_id: null,
            state: 'confirmed',
            holes: 18,
            eligible_for_mobile_self_check_in: false,
            made_online: true,
            origin_reservation_id: null,
            created_user_id: null,
            reminder_chronodeal_chosen_at: null,
            source: 'chronogolf',
            online_note: null,
            booking_reference: null,
            confirmed_at: null,
            cancellable: true,
            editable: true,
            force_online_payment: false,
            discount_type: null,
            club: { id: clubId, name: 'Meadow Gardens Golf Club', currency_code: 'CAD' },
            lottery_choices_attributes: null,
            rounds_attributes: rounds,
            payment_source_id: null,
            payment_source_type: null,
            medium: 'dashboard',
            booking_engine: 1
        }
    };

    let reservResp;
    try {
        reservResp = await fetch('/marketplace/reservations', {
            method: 'POST',
            signal: AbortSignal.timeout(20000),
            headers: { ...baseHeaders, 'X-CSRF-Token': csrf3 },
            body: JSON.stringify(reservPayload)
        });
    } catch (e) {
        /* The request may have reached the server: never try another slot. */
        return { ok: false, uncertain: true, step: 'reservation', status: 0, error: e.name };
    }

    if (accessBlocked(reservResp)) return blocked('reservation', reservResp);
    let ref = null;

    if (reservResp.status === 201) {
        try {
            const body = await reservResp.json();
            ref = body.booking_reference || null;
        } catch (e) {}
    }

    return {
        ok: reservResp.status === 201,
        step: 'reservation',
        status: reservResp.status,
        ref,
        error: reservResp.status !== 201
               ? ('Reservation returned ' + await why(reservResp))
               : null,
        uncertain: reservResp.status !== 201 && (reservResp.ok || reservResp.status >= 500),
        memberProductRuleId,
        guestProductRuleId
    };
}
"""

# ---------------------------------------------------------------------------
# Booking
# ---------------------------------------------------------------------------

async def book_slot(page, slot, player_count):
    """Freeze, options, reservation for one tee time. Never raises except when blocked."""
    try:
        result = await page.evaluate(JS_BOOK_SLOT, {
            "teetimeId":          slot["id"],
            "playerCount":        player_count,
            "userId":             USER_ID,
            "memberTypeId":       MEMBER_TYPE_ID,
            "guestTypeId":        MEMBER_GUEST_ID,
            "clubId":             CLUB_ID,
            "productId":          PRODUCT_ID,
            "productRuleMember":  PRODUCT_RULE_MEMBER,
            "productRuleGuest":   PRODUCT_RULE_GUEST,
            "guestUnitPrice":     GUEST_UNIT_PRICE,
        })
    except Exception as exc:
        # The page went away part way through, so a reservation may have been sent.
        return {"ok": False, "uncertain": True, "step": "page", "error": type(exc).__name__}
    if result.get("accessBlocked"):
        detail = describe_block(result)
        print(f"[BLOCKED] {detail}")
        raise SessionRequired(f"Chronogolf blocked the {detail}; check manually")
    return result


def outcome(success=False, uncertain=False, **fields):
    return {"success": success, "uncertain": uncertain, "time": None, "ref": None, "error": None, **fields}


async def try_slots(page, slots, player_count, tries, deadline):
    """Try each slot once. Returns a finished outcome, or None to keep looking."""
    for slot in slots:
        if now_bc() >= deadline or len(tries["log"]) >= MAX_SLOT_ATTEMPTS:
            return None
        print(f"[BOOK] Trying {slot['display']} (id={slot['id']})")
        tries["log"].append(slot["display"])
        tries["last"][slot["id"]] = now_bc()
        r = await book_slot(page, slot, player_count)
        if r.get("ok"):
            print(f"[BOOK] SUCCESS {slot['display']} ref={r.get('ref')} "
                  f"memberRule={r.get('memberProductRuleId')} guestRule={r.get('guestProductRuleId')}")
            return outcome(True, time=slot["display"], ref=r.get("ref"))
        error = str(r.get("error") or "unknown error")
        print(f"[BOOK] {slot['display']} failed at {r.get('step')}: {error[:300]}")
        tries["error"] = error
        if r.get("uncertain"):
            return outcome(uncertain=True, error=f"Chronogolf did not confirm {slot['display']}, but it may be "
                                                 "booked. Check your reservations before queueing this date again")
        if r.get("step") == "csrf":
            return outcome(error="The Chronogolf page was missing its security token; check the session")
        if r.get("step") == "reservation":
            tries["rejected"] += 1
            if tries["rejected"] >= MAX_REJECTIONS:
                return outcome(error=f"Chronogolf refused {MAX_REJECTIONS} reservations in a row: {error[:200]}")
    return None


async def find_and_book(page, date_str, time_start, time_end, player_count, window_only=False):
    """Keep listing and trying until booked, or until KEEP_TRYING runs out."""
    started = now_bc()
    deadline = started + KEEP_TRYING
    tries = {"log": [], "last": {}, "rejected": 0, "error": None}
    looks, last_state, state = 0, None, ""
    while True:
        listing = await list_teetimes(page, date_str, player_count)
        looks += 1
        if listing.get("ok"):
            slots = open_slots(listing["teetimes"], time_start, time_end, window_only)
            fresh = [s for s in slots if s["id"] not in tries["last"]
                     or now_bc() - tries["last"][s["id"]] >= SLOT_RETRY_AFTER]
            inside = sum(s["distance"] == 0 for s in slots)
            state = f"{describe_listing(listing['teetimes'])}; {inside} open inside {time_start}–{time_end}"
            event = event_day(listing["teetimes"])
            if event and not tries["log"] and (now_bc() - started).total_seconds() >= EVENT_SURE_AFTER:
                print(f"[LIST] Look {looks}: {state}")
                return outcome(error=event, event=True)
            if fresh:
                print(f"[LIST] Look {looks}: {state}")
                done = await try_slots(page, fresh, player_count, tries, deadline)
                if done:
                    return done
            reason = (f"Tried {len(tries['log'])} tee times without a booking. Last answer: {tries['error']}"
                      if tries["log"] else f"No open tee times between {time_start} and {time_end}" if window_only
                      else f"All {len(listing['teetimes'])} tee times were full")
        elif listing.get("notOpen"):
            state = f"not open yet, Chronogolf says {listing['opens']}"
            reason = f"Chronogolf had not opened the date (it says booking starts at {listing['opens']})"
        elif listing.get("empty"):
            state, reason = "empty list", "Chronogolf listed no tee times for the date"
        else:
            state = reason = f"Tee-time list failed: {listing.get('error')}"
        if state != last_state:
            print(f"[LIST] Look {looks}: {state}")
            last_state = state
        now = now_bc()
        if now >= deadline or len(tries["log"]) >= MAX_SLOT_ATTEMPTS:
            print(f"[LIST] Stopped after {looks} looks")
            return outcome(error=f"{reason} (kept trying until {now:%-I:%M %p})")
        await page.wait_for_timeout(wait_before_next_look((now - started).total_seconds()) * 1000)


async def book_tee_time_api(date_str, time_start, time_end, player_count, window_only=False):
    """Open the dashboard, hold until 7:00:01 PM, then book."""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            context = await browser.new_context(
                viewport={"width": 1920, "height": 1080},
                locale="en-CA",
                timezone_id="Etc/GMT+7",  # IANA fixed UTC-7 (Etc sign is reversed)
            )
            page = await open_dashboard(context)
            print("[STEP 1] Dashboard reached")
            save_health(is_healthy=True, last_login=db.now_iso())

            now = now_bc()
            release = now.replace(hour=19, minute=0, second=1, microsecond=0)
            if now < release:
                wait = (release - now).total_seconds()
                print(f"[HOLD] Waiting {wait:.1f}s until 19:00:01 B.C. time")
                await page.wait_for_timeout(int(wait * 1000))
            print(f"[STEP 2] Looking for tee times on {date_str}")
            return await find_and_book(page, date_str, time_start, time_end, player_count, window_only)
        except SessionRequired as exc:
            pause_for_session(str(exc))
            return outcome(error=str(exc))
        except Exception as exc:
            import traceback
            print(f"[ERROR] {exc}\n{traceback.format_exc()}")
            save_health(is_healthy=False, last_failure=db.now_iso())
            return outcome(error=f"{type(exc).__name__}: {exc}")
        finally:
            await browser.close()


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------

def describe_block(d):
    parts = [f"{d.get('where', '?')} request", f"HTTP {d.get('status', '?')}"]
    if d.get("cf"):
        parts.append(f"cf-mitigated={d['cf']}")
    if d.get("redirected"):
        parts.append(f"redirected to {d.get('url')}")
    elif d.get("url"):
        parts.append(f"at {d['url']}")
    return ", ".join(parts)


def save_health(**fields):
    """A status write must never stop a booking."""
    try:
        db.set_session(**fields)
    except Exception as exc:
        print(f"[WARN] Could not save session status: {type(exc).__name__}")


def pause_for_session(reason):
    save_health(is_paused=True, is_healthy=False, pause_reason=reason, last_failure=db.now_iso())


async def wait_for_resume(target_date):
    """A date is queued but booking is paused: say so, and give Cameron until 6:58 PM."""
    now = now_bc()
    limit = now.replace(hour=RESUME_BY[0], minute=RESUME_BY[1], second=0, microsecond=0)
    send_alert(f"Booking is paused and {target_date} is due at 7 PM. Open Tee Times, renew the session if needed, "
              f"and press Resume before {limit:%-I:%M %p}.",
               title="Tee time at risk: booking paused", priority="urgent", tags="warning")
    while now_bc() < limit:
        await asyncio.sleep(10)
        try:
            if not db.get_session().get("is_paused"):
                print("[PAUSED] Resumed in time")
                return True
        except Exception as exc:
            print(f"[WARN] Could not re-check the pause: {type(exc).__name__}")
    return False


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def record(booking_id, **fields):
    try:
        db.retry(lambda: db.update_booking(booking_id, processed_at=db.now_iso(), **fields))
        return True
    except Exception as exc:
        print(f"[WARN] Could not update the queue: {type(exc).__name__}")
        return False


def watch_until(play_date):
    """Openings are watched until 6 PM the evening before."""
    day = datetime.strptime(play_date, "%Y-%m-%d").replace(tzinfo=BC_TIMEZONE)
    return day - timedelta(hours=6)


def save_booked(booking, result):
    """Alert first: nothing after a confirmed reservation may keep it from Cameron."""
    date, ref = booking["play_date"], result.get("ref")
    message = f"Booked {date} at {result['time']}" + (f" (Ref: {ref})" if ref else "")
    print(f"[SUCCESS] {message}")
    send_alert(message, title="Tee time booked", tags="white_check_mark,golf")
    if not record(booking["id"], status="booked", booked_time=result["time"], booked_ref=ref or "",
                  failure_reason=None, better_time=None):
        send_alert(f"{message}, but the queue page could not be updated.", title="Booking saved on Chronogolf only")
    try:
        sync_booking(booking["id"], date, result["time"], ref)
    except Exception as exc:
        print(f"[CALENDAR] Sync failed ({type(exc).__name__}); booking is still confirmed")
        send_alert(f"{date} at {result['time']} is booked, but it could not be added to your calendar.",
                   title="Calendar not updated", priority="default", tags="calendar")


def save_missed(booking, error, uncertain=False, event=False):
    date = booking["play_date"]
    print(f"[FAILED] {error}")
    if event:
        record(booking["id"], status="failed", failure_reason=error)
        send_alert(f"{date}: {error}. Nothing was booked, and this date isn't being watched.",
                   title="Event day, not booked", tags="triangular_flag_on_post")
        return
    if uncertain:
        record(booking["id"], status="failed", failure_reason=error)
        send_alert(f"{date}: {error}", title="Check Chronogolf now", priority="urgent", tags="x")
    elif booking.get("watch") and now_bc() < watch_until(date):
        record(booking["id"], status="watching", failure_reason=error)
        send_alert(f"{date}: {error}. Still watching for openings inside your window.",
                   title="Not booked yet", tags="eyes")
    else:
        record(booking["id"], status="failed", failure_reason=error)
        send_alert(f"{date}: {error}", title="Booking failed", tags="x")


async def main():
    print(f"[RUN] Booking worker, {now_bc():%Y-%m-%d %H:%M:%S}")
    if not USER_ID or not os.environ.get("CHRONOGOLF_COOKIES_FILE"):
        print("[FATAL] CHRONOGOLF_USER_ID and CHRONOGOLF_COOKIES_FILE must be set")
        sys.exit(1)
    if os.environ.get("BOOKING_LIVE_ENABLED") != "1":
        print("[SAFE] Live booking disabled; no queue reads or writes were made")
        return

    try:
        advance_days = int(db.retry(lambda: db.get_setting("booking_advance_days", "10")))
        target_date = (now_bc() + timedelta(days=advance_days)).strftime("%Y-%m-%d")
        print(f"[TARGET] {target_date} (today + {advance_days} days)")
        booking = db.retry(lambda: db.pending_for(target_date))
        if not booking:
            print(f"[SKIP] Nothing queued for {target_date}")
            return
        session = db.retry(db.get_session)
        if session.get("is_paused"):
            print(f"[PAUSED] {session.get('pause_reason') or 'No reason saved'}")
            if not await wait_for_resume(target_date):
                save_missed(booking, "Booking was paused at 7 PM")
                return
            booking = db.retry(lambda: db.pending_for(target_date))
        if not booking or not db.retry(lambda: db.claim(booking["id"])):
            print("[SKIP] The queue entry was changed or already claimed")
            return
    except Exception as exc:
        print(f"[ERROR] Database: {type(exc).__name__}: {exc}")
        send_alert("The booking database could not be reached, so nothing was booked tonight.",
                  title="Booking Error", tags="x")
        return

    start = booking.get("time_window_start") or "12:00"
    end = booking.get("time_window_end") or "14:00"
    players = booking.get("player_count") or 2
    print(f"[BOOKING] {target_date} | {start}–{end} | {players} players | id={booking['id']}")
    result = await book_tee_time_api(target_date, start, end, players, bool(booking.get("window_only")))
    if result["success"]:
        save_booked(booking, result)
    else:
        save_missed(booking, result["error"], result["uncertain"], bool(result.get("event")))


if __name__ == "__main__":
    asyncio.run(main())
