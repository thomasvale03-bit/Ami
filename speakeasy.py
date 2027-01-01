"""Speakeasy Manager (manager.spkeasy.com) guest-list automation.

Two callers:

* Drai's After Hours used to be added here. That path is email-only now
  (booking_worker never calls it). `add_guests_for_night` stays for the
  one-shot test and is still gated on SPEAKEASY_AUTO.
* LIV Nightclub and LIV Beach (LIV Dayclub normalizes to LIV Beach) are
  booked by the worker on the FOOTFALL LLC promoter group. XS and Encore
  stay on urvenue.

Login is the operator's own manager account (SPEAKEASY_EMAIL /
SPEAKEASY_PASSWORD). The password is only typed into the password field.

Config (environment, never committed):
    SPEAKEASY_AUTO        = "true" to enable the legacy Drai's auto-add
    SPEAKEASY_EMAIL       = manager login email
    SPEAKEASY_PASSWORD    = manager login password
    SPEAKEASY_LOGIN_URL   = login page (default https://manager.spkeasy.com/login)
    SPEAKEASY_MANAGER_URL = legacy guest-list URL (optional)
    SPEAKEASY_LIV_ORG     = sidebar promoter group (default FOOTFALL LLC)
"""
import hashlib
import logging
import os
import re
from datetime import date, datetime
from pathlib import Path

log = logging.getLogger("amy.speakeasy")

DEFAULT_LOGIN_URL = "https://manager.spkeasy.com/login"
DEFAULT_EVENT_MANAGER_URL = "https://manager.spkeasy.com/event-manager?tab=active"
DEFAULT_MANAGER_URL = "https://manager.spkeasy.com/guest-details"
ORIGIN = "https://manager.spkeasy.com"
FOOTFALL_ORG = "FOOTFALL LLC"
DEFAULT_ORG = "Drais After Hours"
LIV_VENUES = frozenset({"LIV Nightclub", "LIV Beach"})
# Events that start at or after this hour (24h) are LIV Nightclub; earlier
# starts are LIV Beach / LIV Dayclub. 10:30 PM is night, 11:00 AM is day.
NIGHT_START_HOUR = 18
# Live Event Manager ignores these and re-renders ?tab=active (~147 rows).
# load_events must not request them: each extra pass is another full scan.
OTHER_EVENT_TABS = ("past", "closed", "completed")
_ROW_TEXT_JS = "els => els.map(e => e.innerText || '')"

LOGIN_URL = os.environ.get("SPEAKEASY_LOGIN_URL", DEFAULT_LOGIN_URL).strip()
EVENT_MANAGER_URL = os.environ.get("SPEAKEASY_EVENT_MANAGER_URL", DEFAULT_EVENT_MANAGER_URL).strip()
MANAGER_URL = os.environ.get("SPEAKEASY_MANAGER_URL", DEFAULT_MANAGER_URL).strip()
EMAIL = os.environ.get("SPEAKEASY_EMAIL", "").strip()
PASSWORD = os.environ.get("SPEAKEASY_PASSWORD", "")


class SpeakeasyError(Exception):
    """Stopped before Save Guest List was clicked. Nothing was submitted."""


class LoginUnavailable(SpeakeasyError):
    """SPEAKEASY_EMAIL / SPEAKEASY_PASSWORD are not set and there is no saved session."""


class NotPosted(SpeakeasyError):
    """No active event for that date and day-part: the list is not posted yet."""


class NotOpen(SpeakeasyError):
    def __init__(self, status, event=""):
        super().__init__(f"event {event!r} status is {status!r}, not open")
        self.status, self.event = status, event


class SubmissionUncertain(Exception):
    """Save Guest List was clicked but the new row could not be confirmed.
    The worker must not submit again."""


def login_url():
    """Login page. SPEAKEASY_LOGIN_URL overrides the manager.spkeasy.com default."""
    return os.environ.get("SPEAKEASY_LOGIN_URL", DEFAULT_LOGIN_URL).strip() or DEFAULT_LOGIN_URL


def credentials():
    """(email, password) read at call time so a worker env update is picked up."""
    return os.environ.get("SPEAKEASY_EMAIL", "").strip(), os.environ.get("SPEAKEASY_PASSWORD", "")


def has_credentials():
    email, password = credentials()
    return bool(email and password)


def auto_on():
    """True only when the legacy Drai's auto-add is enabled AND fully configured."""
    enabled = os.environ.get("SPEAKEASY_AUTO", "").strip().lower() in ("1", "true", "yes")
    email, password = credentials()
    return enabled and bool(email and password and login_url())


def _browser(p):
    # CHROMIUM_PATH is set in dev; on Railway's Playwright image it's unset and
    # Playwright finds its own Chromium (pass None, same as tao_portal).
    return p.chromium.launch(headless=True, executable_path=os.environ.get("CHROMIUM_PATH") or None)


def _login(page):
    """Log into Speakeasy Manager. Two-step form: email, Continue, password, Sign In.
    A saved browser session that is already past /login is left alone.
    The password is typed only into #password and never put in an exception."""
    page.goto(login_url(), wait_until="domcontentloaded")
    # The login app hydrates slowly; filling earlier leaves "Continue" disabled.
    page.wait_for_timeout(int(os.environ.get("SPEAKEASY_LOAD_WAIT_MS", "8000")))
    if "/login" not in page.url and page.locator("#email").count() == 0:
        return  # saved session (persistent profile): already signed in
    email, password = credentials()
    if not email or not password:
        raise LoginUnavailable("SPEAKEASY_EMAIL/SPEAKEASY_PASSWORD missing")
    # Two-step: email + Continue, then the password page.
    # Still handles the old one-page form (#email + #password together).
    page.fill("#email", email)
    if page.locator("#password").count() == 0:
        button = page.locator("button:has-text('Continue'), button[type=submit]").first
        if button.is_disabled():
            page.locator("#email").press_sequentially(" ")  # nudge the form's change handler
            page.locator("#email").press("Backspace")
        button.click()
        page.wait_for_selector("#password", timeout=20000)
    page.fill("#password", password)
    page.locator("button:has-text('Sign In'), button[type=submit]").first.click()
    page.wait_for_load_state("networkidle", timeout=30000)
    page.wait_for_timeout(1500)


def _parse_shown_date(text, year):
    """Parse the date-nav label like 'Fri, Oct 9' into a date, using `year`."""
    import datetime, re
    m = re.search(r"([A-Za-z]{3,})\s+(\d{1,2})", text or "")
    if not m:
        return None
    mon, day = m.group(1)[:3], int(m.group(2))
    months = {"Jan":1,"Feb":2,"Mar":3,"Apr":4,"May":5,"Jun":6,
              "Jul":7,"Aug":8,"Sep":9,"Oct":10,"Nov":11,"Dec":12}
    if mon not in months:
        return None
    try:
        return datetime.date(year, months[mon], day)
    except ValueError:
        return None


def _goto_date(page, target):
    """Step the date-nav arrows until the shown date is `target` (a date).
    Best-effort; the modal subtitle is the real safety check before saving."""
    import datetime
    date_btn = page.get_by_text(__import__("re").compile(r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun),"), exact=False).first
    for _ in range(120):
        shown = _parse_shown_date(date_btn.inner_text(), target.year)
        if shown == target:
            return True
        arrow = "following-sibling::button[1]" if (shown is None or shown < target) else "preceding-sibling::button[1]"
        try:
            date_btn.locator(f"xpath={arrow}").click(timeout=4000)
        except Exception:
            # fall back to the two nav buttons flanking the date label
            btns = page.locator("header button, nav button, button")
            (btns.nth(1) if (shown is None or shown < target) else btns.nth(0)).click()
        page.wait_for_timeout(500)
    return False


def _set_count(modal, label, n):
    """Set the Men/Women stepper to n: type into its number box if it's an
    input, otherwise click its '+' n times."""
    if n <= 0:
        return
    box = modal.locator(f"xpath=.//*[normalize-space(text())='{label}']/ancestor::div[1]").first
    inp = box.locator("input")
    if inp.count() > 0:
        inp.first.fill(str(n))
        return
    plus = box.get_by_role("button").last  # layout is [− value +]; '+' is last
    for _ in range(n):
        plus.click()
        modal.page.wait_for_timeout(120)


def _add_one(page, date_iso, first, last, male, female):
    """Add one guest for `date_iso` via the 'Add new' dialog. Verifies the
    dialog's own date matches before saving, so a guest is never added to the
    wrong night. Raises on any failure so the caller records it per guest."""
    import datetime
    target = datetime.date.fromisoformat(date_iso)
    page.goto(MANAGER_URL, wait_until="networkidle")
    page.wait_for_timeout(1500)
    _goto_date(page, target)
    page.get_by_role("button", name="Add new").click()
    modal = page.get_by_role("dialog")
    modal.wait_for(timeout=15000)
    # Safety: the modal says "Create a guest for Friday, October 9, 2026."
    subtitle = modal.inner_text()
    shown = None
    import re as _re
    m = _re.search(r"for\s+[A-Za-z]+,\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", subtitle)
    if m:
        try:
            shown = datetime.datetime.strptime(m.group(1), "%B %d, %Y").date()
        except ValueError:
            shown = None
    if shown != target:
        try: modal.get_by_role("button", name="Cancel").click()
        except Exception: pass
        raise RuntimeError(f"dialog date {shown} != target {target}; not adding")
    modal.get_by_placeholder("Enter first name").fill(first)
    modal.get_by_placeholder("Enter last name").fill(last or first)
    _set_count(modal, "Men", int(male or 0))
    _set_count(modal, "Women", int(female or 0))
    modal.get_by_role("button", name="Save Guest List").click()
    page.wait_for_timeout(2000)


def add_guests_for_night(date_iso, guests, force=False):
    """guests: list of {"name", "male", "female"}. Returns per-guest results
    [{"name", "ok", "error"}]. Best-effort: never raises. force=True runs even
    when SPEAKEASY_AUTO is off (used by the one-shot test), as long as creds
    are set."""
    if not force and not auto_on():
        return [{"name": g["name"], "ok": False, "error": "speakeasy auto off"} for g in guests]
    if not has_credentials():
        return [{"name": g["name"], "ok": False, "error": "speakeasy creds not set"} for g in guests]
    from playwright.sync_api import sync_playwright
    results = []
    try:
        with sync_playwright() as p:
            b = _browser(p)
            page = b.new_context(locale="en-US").new_page()
            page.set_default_timeout(20000)
            _login(page)
            for g in guests:
                try:
                    first = g.get("first") or (g.get("name", "").split(" ", 1) + [""])[0]
                    last = g.get("last") or (g.get("name", "").split(" ", 1) + [""])[1]
                    _add_one(page, date_iso, first.strip(), last.strip(),
                             g.get("male", 0), g.get("female", 0))
                    results.append({"name": g["name"], "ok": True, "error": None})
                    log.info("SpeakeasyGo: added %s for %s", g["name"], date_iso)
                except Exception as exc:  # noqa: BLE001 - one guest failing must not sink the batch
                    results.append({"name": g["name"], "ok": False, "error": str(exc)})
                    log.warning("SpeakeasyGo: failed to add %s for %s: %s", g["name"], date_iso, exc)
            b.close()
    except Exception as exc:  # noqa: BLE001 - login/browser failure: fall back to door text
        log.warning("SpeakeasyGo auto-add unavailable (%s); door text still sent", exc)
        return [{"name": g["name"], "ok": False, "error": str(exc)} for g in guests]
    return results


def test_add_guest(date_iso, guest, shot_path="/tmp/speakeasy_test.png"):
    """Run one add with creds (regardless of SPEAKEASY_AUTO) and always capture a
    screenshot so a failure can be seen. Returns {ok, error, screenshot}."""
    if not has_credentials():
        return {"ok": False, "error": "speakeasy creds not set", "screenshot": None}
    from playwright.sync_api import sync_playwright
    out = {"ok": False, "error": None, "screenshot": None}
    try:
        with sync_playwright() as p:
            b = _browser(p)
            page = b.new_context(locale="en-US").new_page()
            page.set_default_timeout(20000)
            try:
                first = guest.get("first") or (guest.get("name", "").split(" ", 1) + [""])[0]
                last = guest.get("last") or (guest.get("name", "").split(" ", 1) + [""])[1]
                _add_one(page, date_iso, first.strip(), last.strip(),
                         guest.get("male", 0), guest.get("female", 0))
                out["ok"] = True
            except Exception as exc:  # noqa: BLE001
                out["error"] = str(exc)
            finally:
                try:
                    page.screenshot(path=shot_path, full_page=True)
                    out["screenshot"] = shot_path
                except Exception:
                    pass
                b.close()
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{out['error'] or ''} / {exc}".strip(" /")
    return out


def _test_add(first, last, male, female, date_iso):
    """One-guest live test. Runs with creds from the environment regardless of
    SPEAKEASY_AUTO, so you can verify before enabling the real flow. Check your
    SpeakeasyGo dashboard for the guest afterward.

        python speakeasy.py test First Last 2 1 2026-10-17
    """
    if not has_credentials():
        print("Set SPEAKEASY_EMAIL and SPEAKEASY_PASSWORD first."); return
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = _browser(p)
        page = b.new_context(locale="en-US").new_page(); page.set_default_timeout(20000)
        try:
            _login(page)
            _add_one(page, date_iso, first, last, int(male), int(female))
            print(f"OK: added {first} {last} ({male}M/{female}F) for {date_iso} — check the dashboard.")
        except Exception as exc:  # noqa: BLE001
            print("FAILED:", exc)
            try:
                page.screenshot(path="/tmp/speakeasy_fail.png")
                print("screenshot: /tmp/speakeasy_fail.png")
            except Exception:
                pass
        finally:
            b.close()


# --- LIV Nightclub / LIV Beach on FOOTFALL LLC (Dec 11 2026) ------------------
# The worker books these on manager.spkeasy.com. The sidebar defaults to
# Drais After Hours; LIV lists live under the FOOTFALL LLC promoter group.
# Every event there is labelled "LIV Las Vegas". Day vs night is the start
# time when both a dayclub and a nightclub are posted for the same date.
# Anything before Save Guest List raises SpeakeasyError (nothing submitted).
# After that click, a row we cannot confirm raises SubmissionUncertain.

_MONTHS = {name.lower(): i for i, name in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August",
     "September", "October", "November", "December"], 1)}


def liv_org():
    return os.environ.get("SPEAKEASY_LIV_ORG", FOOTFALL_ORG).strip() or FOOTFALL_ORG


def event_manager_url(tab="active"):
    base = os.environ.get("SPEAKEASY_EVENT_MANAGER_URL", DEFAULT_EVENT_MANAGER_URL).strip() or DEFAULT_EVENT_MANAGER_URL
    if "tab=" in base and tab == "active":
        return base
    root = base.split("?")[0].rstrip("/")
    if not root.endswith("event-manager"):
        root = ORIGIN + "/event-manager"
    return f"{root}?tab={tab}"


def guest_list_url(night, event_id):
    day = night.isoformat() if hasattr(night, "isoformat") else str(night)[:10]
    return f"{ORIGIN}/guest-details?date={day}&eventId={event_id}"


def confirmation_ref(ref, venue, night):
    """Stable reference. Speakeasy shows no order number."""
    day = night.isoformat() if hasattr(night, "isoformat") else str(night)[:10]
    digest = hashlib.sha256(f"{ref}|{venue}|{day}|speakeasy".encode()).hexdigest()[:8].upper()
    return f"SPK-{digest}"


def canonical_liv(venue):
    from config import rules
    name = rules.normalize_venue_name(venue or "")
    if name not in LIV_VENUES:
        raise SpeakeasyError(f"{venue} is not a Speakeasy LIV venue")
    return name


def org_selected(current, org):
    return org.lower() in (current or "").lower()


def party_plan(male, female):
    """Men / Women / Total for the Add Guest counters. Total must equal the sum.
    The form allows 1..1000."""
    try:
        male, female = int(male or 0), int(female or 0)
    except (TypeError, ValueError) as exc:
        raise SpeakeasyError("party counts invalid") from exc
    if male < 0 or female < 0 or male + female < 1:
        raise SpeakeasyError("party counts invalid")
    if male > 1000 or female > 1000 or male + female > 1000:
        raise SpeakeasyError("party size must be between 1 and 1000")
    return {"Men": male, "Women": female, "Total": male + female}


def stepper_actions(current, target):
    """Button presses that move a –/+ counter from current to target."""
    current, target = int(current), int(target)
    if target > current:
        return ["+"] * (target - current)
    if target < current:
        return ["-"] * (current - target)
    return []


def apply_party(counters, male, female):
    """Set Men and Women, then require Total to equal the sum. Raises before save."""
    plan = party_plan(male, female)
    for label in ("Men", "Women"):
        counter = counters[label]
        for action in stepper_actions(counter.read(), plan[label]):
            counter.press(action)
        got = int(counter.read())
        if got != plan[label]:
            raise SpeakeasyError(f"{label} counter is {got}, expected {plan[label]}")
    total = int(counters["Total"].read())
    if total != plan["Total"]:
        raise SpeakeasyError(
            f"party Total is {total}, expected {plan['Total']} "
            f"({plan['Men']} men + {plan['Women']} women)")
    return plan


def parse_clock(text):
    """(hour, minute) in 24h from the first 'h:mm AM/PM' in text, or None."""
    match = re.search(r"(\d{1,2})(?::(\d{2}))?\s*([AaPp][Mm])", text or "")
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    if hour == 12:
        hour = 0
    if match.group(3).upper() == "PM":
        hour += 12
    return hour, minute


def is_night_start(text):
    """True for an evening start (LIV Nightclub), False for daytime (LIV Beach),
    None when the text has no clock."""
    parsed = parse_clock(text)
    if not parsed:
        return None
    return parsed[0] >= NIGHT_START_HOUR


def _month_num(token):
    token = (token or "").lower()
    if token in _MONTHS:
        return _MONTHS[token]
    for name, num in _MONTHS.items():
        if name.startswith(token[:3]):
            return num
    return None


def _norm_ampm(text):
    text = re.sub(r"\s+", " ", (text or "").strip())
    return re.sub(r"(?i)\s*([ap]m)$", lambda match: " " + match.group(1).upper(), text)


def parse_modal_date(text):
    """Date from 'Create a guest for Sunday, December 13, 2026.'"""
    match = re.search(
        r"for\s+[A-Za-z]+,?\s+([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})", text or "")
    if not match:
        return None
    month = _month_num(match.group(1))
    if not month:
        return None
    try:
        return date(int(match.group(3)), month, int(match.group(2)))
    except ValueError:
        return None


# Event Manager rows are "Name / Upcoming / Sun, Dec 13, 2026 / 10:30 PM PST / LIV Las Vegas"
# with no EVE- code. The code appears only in the event-detail URL after the row is opened.
_ROW_SPLIT = re.compile(r"\s*(?:\n+|[/|])\s*")
_ROW_DATE = re.compile(
    r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s+)?([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})",
    re.I)
_ROW_SKIP = re.compile(
    r"^(?:upcoming|active|closed|open|view|cancelled|canceled|ended|past|guest list|…|\.{2,})$",
    re.I)
GRID_ROW_SELECTOR = "div.grid:has(> button)"
EVENT_LINK_SELECTOR = "a[href*='event-detail']"


def _parse_row_date(text):
    dated = _ROW_DATE.search(text or "")
    if not dated:
        iso = re.search(r"(20\d{2}-\d{2}-\d{2})", text or "")
        return iso.group(1) if iso else None
    month = _month_num(dated.group(1))
    if not month:
        return None
    try:
        return date(int(dated.group(3)), month, int(dated.group(2))).isoformat()
    except ValueError:
        return None


def parse_event_row(text, href=""):
    """One Event Manager row. An EVE- code is optional: the list text does not have one."""
    text = text or ""
    blob = f"{href or ''} {text}"
    code_m = re.search(r"EVE-[A-Z0-9]+", blob, re.I)
    code = code_m.group(0).upper() if code_m else ""
    date_iso = _parse_row_date(text) or _parse_row_date(href or "")
    if not date_iso and not code:
        return None
    timed = re.search(
        r"(\d{1,2}:\d{2}\s*[AP]M)(?:\s*[–—-]\s*(\d{1,2}:\d{2}\s*[AP]M))?",
        text, re.I)
    start = _norm_ampm(timed.group(1)) if timed else ""
    end = _norm_ampm(timed.group(2)) if timed and timed.group(2) else ""
    venue = "LIV Las Vegas" if re.search(r"LIV\s+Las\s+Vegas", text, re.I) else ""
    if re.search(r"\b(closed|cancelled|canceled|ended)\b", text, re.I):
        status = "closed"
    elif re.search(r"\bupcoming\b", text, re.I):
        status = "upcoming"
    else:
        status = ""
    name = ""
    for part in _ROW_SPLIT.split(text):
        part = part.strip()
        if not part or _ROW_SKIP.match(part):
            continue
        if re.fullmatch(r"EVE-[A-Z0-9]+", part, re.I):
            continue
        if re.search(r"\d{1,2}:\d{2}\s*[AP]M", part, re.I):
            continue
        if re.search(r"LIV\s+Las\s+Vegas", part, re.I):
            continue
        if re.search(r"\d{4}", part) and re.search(r"[A-Za-z]{3}", part):
            continue
        name = part
        break
    event_id = ""
    uuid = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", blob, re.I)
    if uuid:
        event_id = uuid.group(0)
    url = href or ""
    if url.startswith("/"):
        url = ORIGIN + url
    return {"code": code, "name": name, "date": date_iso, "start": start, "end": end,
            "venue": venue, "status": status, "event_id": event_id, "url": url,
            "night": is_night_start(start)}


def parse_event_card(text, href=""):
    """One event-manager card or grid row. The list row has no EVE- code."""
    return parse_event_row(text, href)


def parse_manager_text(text):
    """Event cards from a plain-text dump. EVE- chunks, else one dated row."""
    cards = []
    for part in re.split(r"(?=EVE-[A-Z0-9]+)", text or "", flags=re.I):
        if "EVE-" not in part.upper():
            continue
        card = parse_event_row(part, "")
        if card and (card.get("code") or card.get("date")):
            cards.append(card)
    if cards:
        return cards
    if text and len(re.findall(r"20\d{2}", text)) == 1:
        card = parse_event_row(text, "")
        if card and card.get("date"):
            return [card]
    return []


def _is_liv_card(event):
    venue = (event.get("venue") or "").strip()
    if not venue:
        return True
    return bool(re.search(r"\bLIV\b", venue, re.I))


def _is_closed(event):
    if (event.get("tab") or "active") != "active":
        return True
    if event.get("closed"):
        return True
    status = (event.get("status") or "").lower()
    return any(word in status for word in ("closed", "cancel", "ended", "inactive", "past"))


def choose_event(events, venue, night, allow_closed=False):
    """The active FOOTFALL event for this date and day-part.

    One event that day is used when its start matches (or has no time).
    When both a daytime and a nighttime event are posted, LIV Beach takes
    the day start and LIV Nightclub takes the night start. A missing part
    is NotPosted. A matching event that is closed (or only on a past tab)
    is NotOpen, unless allow_closed (the morning report still counts a
    list that remains on the Active tab after the night).
    """
    venue = canonical_liv(venue)
    night_iso = night.isoformat() if hasattr(night, "isoformat") else str(night)[:10]
    want_night = venue == "LIV Nightclub"
    same = [e for e in events or []
            if (e.get("date") or "")[:10] == night_iso and _is_liv_card(e)]
    if not same:
        raise NotPosted(f"no Speakeasy event for {venue} on {night_iso}")
    nights, days, unknown = [], [], []
    for event in same:
        flag = event.get("night")
        if flag is None:
            flag = is_night_start(event.get("start") or "")
        if flag is True:
            nights.append(event)
        elif flag is False:
            days.append(event)
        else:
            unknown.append(event)
    if not nights and not days:
        if len(unknown) == 1:
            pool = unknown
        elif len(unknown) > 1:
            raise SpeakeasyError(
                f"could not tell day from night for {venue} on {night_iso}; nothing submitted")
        else:
            pool = []
    elif want_night:
        pool = nights
    else:
        pool = days
    part = "night" if want_night else "day"
    if not pool:
        raise NotPosted(f"no {part} event for {venue} on {night_iso}")
    # A single event whose time is known and is the wrong part was already
    # excluded above. Unknown-time singles fall through and are used.
    open_ones = [event for event in pool if not _is_closed(event)]
    if not open_ones:
        event = pool[0]
        if not allow_closed:
            raise NotOpen(event.get("status") or "closed", event.get("name") or event.get("code") or "")
        return event
    return open_ones[0]


def name_count(text, first, last):
    name = re.sub(r"\s+", " ", f"{first or ''} {last or ''}".strip()).lower()
    if not name:
        return 0
    return (text or "").lower().count(name)


def footer_total(text):
    """Guest-list footer Total, ignoring the Add Guest 'Total' counter when
    the footer line 'Total N' is present. None when it cannot be read."""
    matches = re.findall(r"(?m)^[^\n]*\bTotal\b[^\d\n]*(\d+)\s*$", text or "", re.I)
    if matches:
        return int(matches[-1])
    matches = re.findall(r"\bTotal\b\s*[:\-]?\s*(\d+)", text or "", re.I)
    if matches:
        return int(matches[-1])
    # Speakeasy's footer puts the number on the line above the word Total
    # ("73\nTotal"). Read that number.
    matches = re.findall(r"(?m)^\s*(\d+)\s*\n\s*Total\s*$", text or "", re.I)
    return int(matches[-1]) if matches else None


def added_confirmed(before, after, first, last):
    """True when the guest's name shows up more times than before the save,
    or the footer Total increased. A pre-existing duplicate name alone is
    not confirmation (the row was already there)."""
    if name_count(after, first, last) > name_count(before, first, last):
        return True
    before_total, after_total = footer_total(before), footer_total(after)
    return before_total is not None and after_total is not None and after_total > before_total


def _guest_row_in(rows, first, last, ref=""):
    """The row for this guest, preferring the one whose note carries this ref."""
    name = re.sub(r"\s+", " ", f"{first or ''} {last or ''}".strip()).lower()
    if not name:
        return ""
    hits = [r for r in rows if name in re.sub(r"\s+", " ", str(r or "")).lower()]
    ref = (ref or "").strip().lower()
    if ref:
        # With a ref, only the row whose note carries it is this booking; a
        # same-name guest from another sign-up does not confirm this save.
        for row in hits:
            if ref in str(row or "").lower():
                return row
        return ""
    return hits[0] if hits else ""


def _rows_after_scroll(page):
    """Every guest-list row, scrolling the virtual list to the end. Read-only."""
    seen, keys = [], set()
    for _ in range(60):
        snap = page.evaluate(_SNAPSHOT_GUEST_LIST_JS) or {}
        if not isinstance(snap, dict):
            break
        for row in snap.get("rows") or []:
            key = re.sub(r"\s+", " ", str(row or "")).strip()
            if key and key not in keys:
                keys.add(key)
                seen.append(key)
        if bool(snap.get("atEnd", True)):
            break
        page.evaluate(_SCROLL_GUEST_LIST_JS)
        _wait(page, 150)
    return seen


def find_guest_row(page, first, last, ref=""):
    """Find this guest's row wherever it is in the list. Read-only: never
    clicks Add new or Save Guest List.

    The list is alphabetical and virtualized, so body text only holds the
    rendered rows (usually the top). Uses the "Search name" box when the page
    has one, then scrolls the whole list if the guest was not found. Returns
    the row text, or "" when the guest is not on the list.
    """
    try:
        box = page.get_by_placeholder("Search name")
        if box.count():
            box = box.first
            try:
                box.fill(f"{first or ''} {last or ''}".strip())
                _wait(page, 1200)
                rows = _rows_after_scroll(page)
            finally:
                try:
                    box.fill("")
                    _wait(page, 500)
                except Exception:  # noqa: BLE001
                    pass
            row = _guest_row_in(rows, first, last, ref)
            if row:
                return row
    except Exception:  # noqa: BLE001 - fall back to scrolling the full list
        pass
    try:
        return _guest_row_in(_rows_after_scroll(page), first, last, ref)
    except Exception:  # noqa: BLE001
        return ""


def guest_names(guest):
    first = (guest.get("first_name") or "").strip()
    last = (guest.get("last_name") or "").strip()
    if not first and guest.get("name"):
        parts = str(guest["name"]).split(" ", 1)
        first = parts[0].strip()
        last = parts[1].strip() if len(parts) > 1 else last
    if not first:
        raise SpeakeasyError("guest first name is empty")
    return first, last


def internal_note(guest, ref, night=None, venue=None):
    """Email and ref in the internal note so a duplicate name can be told apart.
    The form has no email field. Empty when neither is known."""
    email = (guest.get("email") or "").strip()
    ref = (ref or "").strip()
    parts = [part for part in (email, ref) if part]
    # Tom, Dec 31 2026: LIV NYE guest list is for ladies only; guys get
    # reduced cover. Speakeasy has no reduced-cover field, so record it here.
    night = str(night or guest.get("night") or guest.get("date") or "")[:10]
    venue = str(venue or guest.get("venue") or "LIV Nightclub")
    if night == "2026-12-31" and "liv" in venue.lower() and "beach" not in venue.lower():
        parts.append("NYE: ladies on guest list; guys reduced cover")
    return " ".join(parts)


def _wait(page, ms=None):
    page.wait_for_timeout(int(ms if ms is not None else os.environ.get("SPEAKEASY_LOAD_WAIT_MS", "8000")))


def _is_visible(locator):
    try:
        return bool(locator.is_visible())
    except Exception:  # noqa: BLE001
        try:
            return locator.count() > 0
        except Exception:  # noqa: BLE001
            return False


def _name_is(name, text):
    if name is None:
        return False
    if hasattr(name, "search"):
        return bool(name.search(text or ""))
    return str(name).strip().lower() == (text or "").strip().lower()


def _first_visible(locator):
    """First visible match, or None. A locator with no matches is not an error."""
    try:
        count = locator.count()
    except Exception:  # noqa: BLE001
        return None
    for i in range(count):
        item = locator.nth(i)
        if _is_visible(item):
            return item
    return None


def switcher_usable(box, in_mobile_sidebar):
    """True for the on-screen desktop org switcher.

    The mobile copy sits in [class*="mobileSidebar"] at a negative x and
    Playwright still reports is_visible(). A missing box, x < 0, or a
    non-positive width is not a control we can open.
    """
    if in_mobile_sidebar:
        return False
    if not isinstance(box, dict):
        return False
    try:
        x = float(box.get("x"))
        width = float(box.get("width") or 0)
    except (TypeError, ValueError):
        return False
    return x >= 0 and width > 0


def _in_mobile_sidebar(item):
    try:
        return bool(item.evaluate("el => !!el.closest('[class*=\"mobileSidebar\"]')"))
    except Exception:  # noqa: BLE001
        return False


def _switcher_on_screen(item):
    """Desktop button[role=combobox] only. Skips the off-screen mobile twin."""
    if _in_mobile_sidebar(item):
        return False
    try:
        box = item.bounding_box()
    except Exception:  # noqa: BLE001
        box = None
    return switcher_usable(box, False)


def _org_switcher(page):
    """The sidebar org dropdown.

    Live manager.spkeasy.com (Dec 11 2026) renders it as
    <button role="combobox"> whose text is "Drais After Hours" or
    "FOOTFALL LLC". There are two of them: the desktop one, and a mobile
    one inside [class*="mobileSidebar"] drawn off-screen (x < 0) that
    Playwright still calls visible. Opening the popup also mounts an
    <input role="combobox"> search box, so a generic role=combobox match
    would hit the input. Only the on-screen button[role=combobox] is the
    switcher. A plain role=button is the fallback for older markup.
    """
    buttons = page.locator("button[role='combobox']")
    try:
        count = buttons.count()
    except Exception:  # noqa: BLE001
        count = 0
    for i in range(count):
        item = buttons.nth(i)
        if _switcher_on_screen(item):
            return item
    hook = _first_visible(page.locator("[data-testid='org-switcher']"))
    if hook is not None and _switcher_on_screen(hook):
        return hook
    for org in (liv_org(), FOOTFALL_ORG, DEFAULT_ORG):
        button = _first_visible(page.get_by_role("button", name=re.compile(re.escape(org), re.I)))
        if button is not None:
            return button
    return _first_visible(page.get_by_role(
        "button", name=re.compile(r"Venues|Organisations|Organizations|Drais|FOOTFALL", re.I)))


def _visible_switcher_name(page):
    """The org currently shown on the sidebar dropdown, or ''."""
    switcher = _org_switcher(page)
    if switcher is None:
        return ""
    try:
        return re.sub(r"\s+", " ", (switcher.inner_text() or "")).strip()
    except Exception:  # noqa: BLE001
        return ""


def ensure_footfall(page, org=None):
    """Select FOOTFALL LLC in the sidebar. No click when it is already selected.
    Switching persists for the session; the next call sees it and returns.

    The option's accessible name is not exactly "FOOTFALL LLC": the live
    popup row reads "FO / FOOTFALL LLC / Subpromoter".
    """
    org = org or liv_org()
    current = _visible_switcher_name(page)
    if org_selected(current, org):
        return current
    opener = _org_switcher(page)
    if opener is None:
        raise SpeakeasyError("sidebar org switcher not found")
    opener.click()
    # Unanchored: "FO\\nFOOTFALL LLC\\nSubpromoter" must match. An exact
    # ^FOOTFALL LLC$ name does not. Wait for the option instead of a fixed sleep;
    # the off-screen mobile switcher never opens this list.
    name = re.compile(re.escape(org), re.I)
    option = _wait_role(page, "option", name, timeout=5000)
    if option is None:
        option = _wait_role(page, "menuitem", name, timeout=1000)
    if option is None:
        option = _first_visible(page.get_by_text(name))
    if option is None:
        raise SpeakeasyError(f"{org} is not in the sidebar switcher (Promoter groups)")
    option.click()
    page.wait_for_timeout(800)
    current = _visible_switcher_name(page)
    if not org_selected(current, org):
        page.wait_for_timeout(700)
        current = _visible_switcher_name(page)
    if not org_selected(current, org):
        raise SpeakeasyError(f"sidebar shows {current!r} after selecting {org}")
    return current


def _wait_role(page, role, name, timeout=5000):
    """Wait until a role is visible. None on timeout (nothing was clicked)."""
    loc = page.get_by_role(role, name=name)
    try:
        target = loc.first
        target.wait_for(state="visible", timeout=timeout)
    except Exception:  # noqa: BLE001
        return None
    if not _is_visible(target):
        return None
    return target


def _named_control(page, pattern):
    """First visible button or link whose accessible name matches `pattern`.

    Radix/shadcn buttons keep role=button (Add new, Guest list, Cancel, Save).
    The org switcher is the exception and is not looked up here.
    """
    if isinstance(pattern, str):
        pattern = re.compile(pattern, re.I)
    for role in ("button", "link"):
        found = _first_visible(page.get_by_role(role, name=pattern))
        if found is not None:
            return found
    return _first_visible(page.get_by_text(pattern))


def _counter_root(modal, label):
    exact = modal.get_by_text(label, exact=True)
    if exact.count() == 0:
        exact = modal.get_by_text(re.compile(rf"^{re.escape(label)}$", re.I))
    if exact.count() == 0:
        raise SpeakeasyError(f"{label} counter not found")
    node = exact.first
    for _ in range(8):
        parent = node.locator("xpath=..")
        try:
            buttons = parent.get_by_role("button").count()
        except Exception:  # noqa: BLE001
            buttons = 0
        if buttons >= 1:
            return parent
        node = parent
    raise SpeakeasyError(f"{label} counter has no +/- buttons")


def _read_counter(root, label):
    field = root.locator("input")
    if field.count():
        try:
            raw = field.first.input_value()
        except Exception:  # noqa: BLE001
            raw = None
        if raw in (None, ""):
            try:
                raw = field.first.get_attribute("value") or "0"
            except Exception:  # noqa: BLE001
                raw = "0"
        try:
            return int(str(raw).strip() or "0")
        except ValueError as exc:
            raise SpeakeasyError(f"could not read {label} count") from exc
    text = ""
    try:
        text = root.inner_text() or ""
    except Exception as exc:  # noqa: BLE001
        raise SpeakeasyError(f"could not read {label} count") from exc
    nums = [int(n) for n in re.findall(r"\d+", text)]
    if not nums:
        raise SpeakeasyError(f"could not read {label} count")
    return nums[-1]


def _press_counter(root, action):
    plus = action == "+"
    patterns = (
        (re.compile(r"^[+＋]$"), re.compile(r"increase|plus", re.I))
        if plus else
        (re.compile(r"^[–−\-]$"), re.compile(r"decrease|minus", re.I))
    )
    for pattern in patterns:
        button = _first_visible(root.get_by_role("button", name=pattern))
        if button is not None:
            button.click()
            return
    buttons = root.get_by_role("button")
    if buttons.count() == 0:
        raise SpeakeasyError("party counter button not found")
    target = buttons.nth(buttons.count() - 1) if plus else buttons.nth(0)
    target.click()


class _StepCounter:
    def __init__(self, modal, label):
        self.modal = modal
        self.label = label
        self.root = _counter_root(modal, label)

    def read(self):
        return _read_counter(self.root, self.label)

    def press(self, action):
        _press_counter(self.root, action)
        try:
            self.modal.page.wait_for_timeout(80)
        except Exception:  # noqa: BLE001
            pass


def counters_from_modal(modal):
    return {label: _StepCounter(modal, label) for label in ("Total", "Men", "Women")}


def _row_opener(row):
    """The row's first button (the event). The second button is the "…" menu."""
    for sel in ("> button", ":scope > button", "button"):
        try:
            buttons = row.locator(sel)
            if buttons.count():
                return buttons.nth(0)
        except Exception:  # noqa: BLE001
            continue
    return None


def _row_texts(rows, count):
    """Every grid row's text in one CDP call.

    Per-row inner_text is the fallback when evaluate_all is missing, raises,
    or returns a list that does not line up with count (so openers stay on
    the row they were read from). None marks a row whose inner_text raised.
    """
    evaluate_all = getattr(rows, "evaluate_all", None)
    if count and callable(evaluate_all):
        try:
            batched = evaluate_all(_ROW_TEXT_JS)
        except Exception:  # noqa: BLE001
            batched = None
        if isinstance(batched, list) and len(batched) == count:
            return ["" if item is None else str(item) for item in batched]
    texts = []
    for i in range(count):
        try:
            texts.append(rows.nth(i).inner_text() or "")
        except Exception:  # noqa: BLE001
            texts.append(None)
    return texts


def _needs_opener(card, night_iso):
    """Openers are CDP locators. Build one for every row only when no night
    was requested; otherwise only the rows on that date."""
    if not night_iso:
        return True
    return (card.get("date") or "")[:10] == str(night_iso)[:10]


def _harvest_rows(page, seen, night_iso=None):
    """Grid rows first (live Event Manager). Anchor links are the fallback.

    Row text is one evaluate_all round-trip. `_row_opener` runs only for
    `night_iso`, or for every parsed row when `night_iso` is not given.
    """
    found = []
    rows = page.locator(GRID_ROW_SELECTOR)
    try:
        count = rows.count()
    except Exception:  # noqa: BLE001
        count = 0
    for i, text in enumerate(_row_texts(rows, count)):
        if text is None:
            continue
        key = re.sub(r"\s+", " ", text).strip()
        if not key or key in seen:
            continue
        card = parse_event_row(text)
        if not card:
            continue
        card["opener"] = _row_opener(rows.nth(i)) if _needs_opener(card, night_iso) else None
        card["row_text"] = key
        seen.add(key)
        found.append(card)
    if found:
        return found
    links = page.locator(EVENT_LINK_SELECTOR)
    try:
        count = links.count()
    except Exception:  # noqa: BLE001
        count = 0
    for i in range(count):
        link = links.nth(i)
        try:
            href = link.get_attribute("href") or ""
            text = link.inner_text() or ""
        except Exception:  # noqa: BLE001
            continue
        key = href or re.sub(r"\s+", " ", text).strip()
        if not key or key in seen:
            continue
        card = parse_event_row(text, href)
        if not card:
            continue
        card["row_text"] = key
        seen.add(key)
        found.append(card)
    return found


def _reveal_more_events(page):
    """Scroll the list, then a Next/Load more control, so a date below the
    first screen of ~148 active events is still reached. False when nothing
    further can be revealed."""
    rows = page.locator(GRID_ROW_SELECTOR)
    try:
        before = rows.count()
    except Exception:  # noqa: BLE001
        before = 0
    try:
        if before:
            rows.nth(before - 1).scroll_into_view_if_needed()
            page.wait_for_timeout(300)
            if rows.count() > before:
                return True
    except Exception:  # noqa: BLE001
        pass
    nxt = _first_visible(page.get_by_role("button", name=re.compile(r"^Next(?: page)?$|^Load more$|^Show more$", re.I)))
    if nxt is None:
        return False
    try:
        if nxt.is_disabled():
            return False
    except Exception:  # noqa: BLE001
        pass
    nxt.click()
    page.wait_for_timeout(400)
    return True


def _search_events(page, night_iso):
    """Type the date into a search box when the list did not show that night."""
    try:
        day = date.fromisoformat(night_iso)
    except ValueError:
        return False
    query = f"{day.strftime('%b')} {day.day}"
    try:
        box = page.get_by_placeholder(re.compile(r"search", re.I))
        if box.count() == 0:
            box = page.locator("input[type='search'], input[placeholder*='Search' i]")
    except Exception:  # noqa: BLE001
        return False
    field = _first_visible(box)
    if field is None:
        return False
    try:
        field.fill(query)
        page.keyboard.press("Enter")
    except Exception:  # noqa: BLE001
        try:
            field.fill(query)
        except Exception:  # noqa: BLE001
            return False
    page.wait_for_timeout(500)
    return True


def _night_in(cards, night_iso):
    return bool(night_iso) and any((card.get("date") or "")[:10] == night_iso for card in cards)


def collect_cards(page, night_iso=None):
    """Event rows currently rendered, scrolling or paging until `night_iso`
    shows up or the list stops growing.

    Live rows are div.grid > button, with no event-detail link and no EVE-
    code in the text. a[href*='event-detail'] is only a fallback. Row text
    is read in one batch; the row opener is built for `night_iso` only,
    or for every row when no night was given.
    """
    seen, cards = set(), []
    searched = False
    for _ in range(40):
        before = len(cards)
        for card in _harvest_rows(page, seen, night_iso):
            cards.append(card)
        if _night_in(cards, night_iso):
            return cards
        if len(cards) == before:
            if night_iso and not searched and _search_events(page, night_iso):
                searched = True
                continue
            break
        if not _reveal_more_events(page):
            if night_iso and not searched and _search_events(page, night_iso):
                searched = True
                continue
            break
    if cards:
        return cards
    try:
        body = page.locator("body").inner_text() or ""
    except Exception:  # noqa: BLE001
        return []
    return parse_manager_text(body)


def load_events(page, night=None, venue=None):
    """Footfall's Active events for `night`.

    Live Event Manager has Active and Ended. `?tab=past`, `?tab=closed`, and
    `?tab=completed` (OTHER_EVENT_TABS) ignore the query and re-render this
    same Active list, so a night with no LIV event is read once. `venue` is
    for the caller: choose_event(load_events(...), venue, night).
    """
    found = []
    night_iso = None
    if night is not None:
        night_iso = night.isoformat() if hasattr(night, "isoformat") else str(night)[:10]
    tab = "active"
    try:
        page.goto(event_manager_url(tab), wait_until="domcontentloaded")
        _wait(page)
        cards = collect_cards(page, night_iso)
    except SpeakeasyError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SpeakeasyError(f"event manager did not load ({type(exc).__name__})") from exc
    for card in cards:
        card["tab"] = tab
        found.append(card)
    return found


def _event_id_from_url(url):
    match = re.search(r"[?&]eventId=([0-9a-f-]{36})", url or "", re.I)
    return match.group(1) if match else ""


def open_guest_list(page, event, night):
    """Open the night's guest list.

    A grid row has no event-detail URL yet: click its first button, read
    EVE-… from the event-detail URL, then click Guest list. A known eventId
    (no row button) still navigates directly.
    """
    event_id = event.get("event_id")
    opener = event.get("opener")
    if event_id and opener is None:
        page.goto(guest_list_url(event.get("date") or night, event_id), wait_until="domcontentloaded")
        _wait(page)
        return page.url
    if opener is not None:
        opener.click()
        _wait(page)
        found = re.search(r"EVE-[A-Z0-9]+", getattr(page, "url", "") or "", re.I)
        if not found:
            raise SpeakeasyError("event row did not open an event-detail page")
        event["code"] = found.group(0).upper()
        event["url"] = page.url
    else:
        url = event.get("url") or (f"{ORIGIN}/event-detail/{event['code']}?isMode=View" if event.get("code") else "")
        if not url:
            raise SpeakeasyError("event row has no opener")
        if url.startswith("/"):
            url = ORIGIN + url
        page.goto(url, wait_until="domcontentloaded")
        _wait(page)
    button = _named_control(page, re.compile(r"^Guest list$", re.I))
    if button is None:
        button = _named_control(page, re.compile(r"Guest list", re.I))
    if button is None:
        raise SpeakeasyError("Guest list button not found on the event page")
    button.click()
    _wait(page)
    found_id = _event_id_from_url(page.url)
    if found_id:
        event["event_id"] = found_id
    return page.url


def _require_guest_list(page, event):
    button = _named_control(page, re.compile(r"Add new", re.I))
    if button is not None:
        return
    try:
        text = (page.locator("body").inner_text() or "").lower()
    except Exception:  # noqa: BLE001
        text = ""
    if any(word in text for word in ("closed", "not open", "no longer accepting")):
        raise NotOpen("closed", event.get("name") or "")
    raise SpeakeasyError("guest list page did not load (Add new missing)")


def _cancel(modal):
    try:
        button = _named_control(modal, re.compile(r"^\s*Cancel\s*$", re.I))
        if button is not None:
            button.click()
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        modal.page.keyboard.press("Escape")
    except Exception:  # noqa: BLE001
        pass


def fill_guest_modal(modal, first, last, male, female, note, target):
    """Fill Add Guest. Does not click Save Guest List."""
    try:
        text = modal.inner_text() or ""
    except Exception as exc:  # noqa: BLE001
        raise SpeakeasyError("Add Guest dialog could not be read") from exc
    shown = parse_modal_date(text)
    if shown != target:
        raise SpeakeasyError(f"dialog date {shown} != target {target}; not adding")
    modal.get_by_placeholder("Enter first name").fill(first)
    modal.get_by_placeholder("Enter last name").fill(last or first)
    apply_party(counters_from_modal(modal), male, female)
    if note:
        box = modal.get_by_placeholder("Add any internal context for the team")
        if box.count():
            box.first.fill(note)


def _shot(page, path):
    if not path:
        return None
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=path, full_page=True)
        return path
    except Exception:  # noqa: BLE001
        return None


def _read_body(page):
    try:
        return page.locator("body").inner_text() or ""
    except Exception as exc:  # noqa: BLE001
        raise SubmissionUncertain(f"could not read the guest list ({type(exc).__name__})") from exc


def _add_liv_on_page(page, venue, night, guest, *, ref, rehearse=False,
                     screenshot_path=None, before_submit=None):
    """Add one LIV guest on an already logged-in page.

    rehearse=True fills the dialog and clicks Cancel, never Save Guest List.
    A matching name already on the list is not a reason to skip.
    """
    venue = canonical_liv(venue)
    if isinstance(night, str):
        night = date.fromisoformat(night[:10])
    first, last = guest_names(guest)
    male = int(guest.get("male_count") or 0)
    female = int(guest.get("female_count") or 0)
    party_plan(male, female)  # reject a bad party before any navigation
    org = ensure_footfall(page)
    event = choose_event(load_events(page, night, venue), venue, night)
    open_guest_list(page, event, night)
    _require_guest_list(page, event)
    try:
        before = page.locator("body").inner_text() or ""
    except Exception as exc:  # noqa: BLE001 - still before Save Guest List
        raise SpeakeasyError(f"guest list could not be read ({type(exc).__name__})") from exc
    saved = False
    modal = None
    try:
        add_new = _named_control(page, re.compile(r"Add new", re.I))
        if add_new is None:
            raise SpeakeasyError("guest list page did not load (Add new missing)")
        add_new.click()
        modal = page.get_by_role("dialog")
        modal.wait_for(timeout=15000)
        fill_guest_modal(modal, first, last, male, female, internal_note(guest, ref, night, venue), night)
        shot = _shot(page, screenshot_path)
        if rehearse:
            _cancel(modal)
            return {"rehearsal": True, "form_filled": True, "saved": False, "event": event.get("name"),
                    "event_time": event.get("start"), "page_url": page.url, "screenshot": shot,
                    "org": org, "via": "speakeasy"}
        if before_submit:
            before_submit()
        save = _named_control(modal, re.compile(r"Save Guest List", re.I))
        if save is None:
            raise SpeakeasyError("Save Guest List button not found")
        save.click()
        saved = True
        _wait(page, 2000)
        after = _read_body(page)
        if not added_confirmed(before, after, first, last):
            try:
                page.goto(page.url, wait_until="domcontentloaded")
                _wait(page, 1500)
                after = _read_body(page)
            except SubmissionUncertain:
                raise
            except Exception as exc:  # noqa: BLE001
                raise SubmissionUncertain(
                    f"could not re-read the list after Save Guest List ({type(exc).__name__})") from exc
        found_row = ""
        if not added_confirmed(before, after, first, last):
            # The rendered body only shows the top of the alphabetical,
            # virtualized list: look for this guest's row (by name, and this
            # ref in its note) anywhere in the list before giving up.
            found_row = find_guest_row(page, first, last, ref)
        if not added_confirmed(before, after, first, last) and not found_row:
            raise SubmissionUncertain(
                "clicked Save Guest List once but the guest's row is not visible and the count did not increase")
        row = found_row or next((line.strip() for line in after.splitlines()
                    if f"{first} {last}".strip().lower() in line.lower()), f"{first} {last}".strip())
        shot = _shot(page, screenshot_path) or shot
        return {"verified": True, "confirmation_id": confirmation_ref(ref, venue, night),
                "row": row[:200], "event": event.get("name"), "event_time": event.get("start"),
                "page_url": page.url, "screenshot": shot, "org": org, "via": "speakeasy"}
    except SubmissionUncertain:
        raise
    except Exception as exc:
        if exc.__class__.__name__ == "ListingUnreadable" and not saved:
            raise
        if saved:
            raise SubmissionUncertain(
                f"could not confirm the guest after Save Guest List ({type(exc).__name__})") from exc
        if modal is not None:
            _cancel(modal)
        raise


def add_liv_guest(venue, night, guest, *, ref, rehearse=False, screenshot_path=None,
                  before_submit=None, page=None):
    """Sign `guest` up on the LIV Speakeasy list for `night`.

    Uses tao_portal._browser_page (headless Chromium, or the box's persistent
    booking Chrome when AMY_BROWSER_CDP_URL / AMY_BROWSER_PROFILE is set).
    Pass `page` to drive an existing page (tests). rehearse=True does not save.
    """
    canonical_liv(venue)
    if page is not None:
        if "/login" in (getattr(page, "url", "") or "") or not getattr(page, "url", ""):
            _login(page)
        return _add_liv_on_page(page, venue, night, guest, ref=ref, rehearse=rehearse,
                                screenshot_path=screenshot_path, before_submit=before_submit)
    from playwright.sync_api import sync_playwright
    import tao_portal
    with sync_playwright() as playwright:
        closable, browser_page = tao_portal._browser_page(playwright)
        browser_page.set_default_timeout(20000)
        try:
            _login(browser_page)
            return _add_liv_on_page(browser_page, venue, night, guest, ref=ref, rehearse=rehearse,
                                    screenshot_path=screenshot_path, before_submit=before_submit)
        finally:
            try:
                closable.close()
            except Exception:  # noqa: BLE001
                pass


# Guest-list rows: "Yeyman De La Rosa 2 (0m, 2f) (0m, 0f)".
# The leading number is the Guests column (party size, including unisex).
# The second "(Nm, Nf)" is the Check In column. It has no leading total.
_GUEST_CHECK_RE = re.compile(
    r"(?<![\d(])(\d+)\s*\(\s*(\d+)\s*m\s*,\s*(\d+)\s*f\s*\)"
    r"(?:\s*\(\s*(\d+)\s*m\s*,\s*(\d+)\s*f\s*\))?",
    re.I,
)
_SNAPSHOT_GUEST_LIST_JS = r"""() => {
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const local = (c) => {
    const head = String(c || '').split('__')[0];
    const bits = head.split('_');
    return bits[bits.length - 1];
  };
  const has = (el, name) => [...el.classList].some(c => local(c) === name);
  const num = (el) => {
    const t = norm(el && el.textContent);
    return /^\d+$/.test(t) ? Number(t) : null;
  };
  const headers = [...document.querySelectorAll('div')]
    .filter(el => has(el, 'listHeaderCell')).map(el => norm(el.textContent));
  const rows = [...document.querySelectorAll('div')]
    .filter(el => has(el, 'listDataRow')).map(el => norm(el.innerText));
  const totalEl = [...document.querySelectorAll('span,div')].find(el => has(el, 'summaryTotal'));
  const checkins = [...document.querySelectorAll('span,div')]
    .filter(el => has(el, 'summaryCheckInPill')).map(num);
  const scroller = [...document.querySelectorAll('div')].find(el => has(el, 'listTableScroll'));
  const atEnd = !scroller || (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 4);
  return {headers, rows, total: totalEl ? num(totalEl) : null, checkins, atEnd};
}"""
_SCROLL_GUEST_LIST_JS = r"""() => {
  const local = (c) => {
    const head = String(c || '').split('__')[0];
    const bits = head.split('_');
    return bits[bits.length - 1];
  };
  const scroller = [...document.querySelectorAll('div')]
    .find(el => [...el.classList].some(c => local(c) === 'listTableScroll'));
  if (!scroller) return true;
  const step = Math.max(scroller.clientHeight - 40, 200);
  scroller.scrollTop = Math.min(scroller.scrollTop + step, scroller.scrollHeight);
  return scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 4;
}"""


def parse_guest_list_text(text, check_in_present=False):
    """Sum the Guests column and the Check In column from guest-list row text.

    `2 (0m, 2f)` is 2 guests. The following `(0m, 0f)` is 0 checked in.
    The leading number is the party size, so unisex guests are included.
    Checked-in is male + female from the Check In column. None when that
    column is not in the text.
    """
    guests = checked = rows = 0
    saw_check = False
    for match in _GUEST_CHECK_RE.finditer(text or ""):
        guests += int(match.group(1))
        rows += 1
        if match.group(4) is not None:
            checked += int(match.group(4)) + int(match.group(5))
            saw_check = True
        elif check_in_present:
            saw_check = True
    return {"guests": guests, "checked_in": checked if saw_check else None, "rows": rows}


def _check_in_header(headers):
    for header in headers or []:
        if re.fullmatch(r"check\s*in", str(header or "").strip(), re.I):
            return True
    return False


def _pill_total(checkins):
    if not isinstance(checkins, list) or not checkins:
        return None
    nums = []
    for item in checkins:
        if isinstance(item, bool) or not isinstance(item, int):
            return None
        nums.append(item)
    return sum(nums)


def combine_guest_counts(parsed, summary, header_ok):
    """Prefer each row's Check In cell. Use the footer when the virtual list
    did not mount every row. The footer sums that same column."""
    summary = summary or {}
    total = summary.get("total")
    if isinstance(total, bool) or not isinstance(total, int):
        total = None
    pills = _pill_total(summary.get("checkins"))
    rows = int(parsed.get("rows") or 0)
    guests = int(parsed.get("guests") or 0)
    checked = parsed.get("checked_in")
    if total is not None and (rows == 0 or total > guests):
        guests = total
        if pills is not None:
            checked = pills
    elif checked is None and pills is not None:
        checked = pills
    readable = rows > 0 or header_ok or total is not None
    if not readable:
        return {"guests": None, "checked_in": None, "rows": rows}
    if checked is None and header_ok and guests == 0:
        checked = 0
    return {"guests": guests, "checked_in": checked, "rows": rows}


def collect_guest_list_counts(page):
    """Read-only guest totals for the open list. Does not click Add new or Save.

    Scrolls the virtual list so a row below the first screen is still counted.
    A missing Check In column raises SpeakeasyError (the caller must not
    report a fake 0).
    """
    seen, keys = [], set()
    headers, summary = [], {}
    try:
        for _ in range(40):
            snap = page.evaluate(_SNAPSHOT_GUEST_LIST_JS) or {}
            if not isinstance(snap, dict):
                break
            headers = snap.get("headers") or headers
            if isinstance(snap.get("total"), int) and not isinstance(snap.get("total"), bool):
                summary["total"] = snap.get("total")
            if isinstance(snap.get("checkins"), list):
                summary["checkins"] = snap.get("checkins")
            for row in snap.get("rows") or []:
                key = re.sub(r"\s+", " ", str(row or "")).strip()
                if key and key not in keys:
                    keys.add(key)
                    seen.append(key)
            if bool(snap.get("atEnd", True)):
                break
            page.evaluate(_SCROLL_GUEST_LIST_JS)
            _wait(page, 150)
    except SpeakeasyError:
        raise
    except Exception:  # noqa: BLE001
        # A page without the snapshot script can still be read from its text.
        # Rows already collected stay; a later scroll error must not drop them.
        pass
    header_ok = _check_in_header(headers)
    parsed = parse_guest_list_text("\n".join(seen), check_in_present=header_ok)
    if parsed["rows"] == 0 and not seen:
        try:
            body = page.locator("body").inner_text() or ""
        except Exception:  # noqa: BLE001
            body = ""
        if body:
            parsed = parse_guest_list_text(body, check_in_present=header_ok)
            if not header_ok and re.search(r"(?m)^\s*check\s*in\s*$", body, re.I):
                header_ok = True
                parsed = parse_guest_list_text(body, check_in_present=True)
    combined = combine_guest_counts(parsed, summary, header_ok)
    if combined["guests"] is None:
        raise SpeakeasyError("Check In column was not on the guest list")
    return combined


def report_failure_reason(exc):
    """Short reason safe to print. Never includes the page, a login, or a token."""
    if isinstance(exc, LoginUnavailable):
        return "Speakeasy login unavailable"
    if isinstance(exc, NotPosted):
        return "no longer on Speakeasy Active list"
    if isinstance(exc, NotOpen):
        return "LIV event is not open"
    msg = str(exc or "")
    if "Check In column" in msg:
        return "Check In column was not on the guest list"
    if "org switcher" in msg or "FOOTFALL" in msg:
        return "could not switch to FOOTFALL LLC"
    if "event manager did not load" in msg:
        return "Speakeasy event list did not load"
    if "guest list" in msg:
        return "guest list page did not load"
    return "Speakeasy guest list could not be read"


def _read_liv_on_page(page, night):
    """FOOTFALL LLC, Active events, LIV Nightclub. Does not open other tabs."""
    venue = "LIV Nightclub"
    if isinstance(night, str):
        night = date.fromisoformat(night[:10])
    # A fresh tab (the worker's plain Chrome over CDP opens one at
    # about:blank) is not signed in yet, so log in unless the tab is already
    # on Speakeasy Manager past /login. _login leaves a saved session alone.
    url = getattr(page, "url", "") or ""
    if "manager.spkeasy.com" not in url or "/login" in url:
        _login(page)
    org = ensure_footfall(page)
    # allow_closed: the report runs the morning after, and a list can still
    # be on the Active tab after Speakeasy marks the night ended.
    event = choose_event(load_events(page, night, venue), venue, night, allow_closed=True)
    open_guest_list(page, event, night)
    counts = collect_guest_list_counts(page)
    log.info("LIV Speakeasy counts %s guests=%s checked_in=%s code=%s",
             night.isoformat(), counts.get("guests"), counts.get("checked_in"),
             event.get("code") or "")
    return {
        "ok": True,
        "guests": counts["guests"],
        "checked_in": counts["checked_in"],
        "rows": counts.get("rows") or 0,
        "event": event.get("name") or "",
        "code": event.get("code") or "",
        "org": org,
        "tab": "active",
    }


def read_liv_night_counts(night, page=None):
    """Read-only LIV Nightclub totals for `night`.

    Switches to FOOTFALL LLC and uses load_events, which reads only the
    Active list. Does not request any other event tab. Never clicks Add new
    or Save Guest List. Raises SpeakeasyError (or NotPosted / NotOpen /
    LoginUnavailable) when the list cannot be read; callers that print a
    report must show that as unavailable rather than 0.
    """
    if page is not None:
        return _read_liv_on_page(page, night)
    from playwright.sync_api import sync_playwright
    import tao_portal
    with sync_playwright() as playwright:
        closable, browser_page = tao_portal._browser_page(playwright)
        browser_page.set_default_timeout(20000)
        try:
            return _read_liv_on_page(browser_page, night)
        finally:
            try:
                closable.close()
            except Exception:  # noqa: BLE001
                pass


def parse_probe_args(parts):
    """(--probe-speakeasy tokens) -> (YYYY-MM-DD or None, venue words or None)."""
    dates, words = [], []
    for part in parts or []:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", part or ""):
            dates.append(part)
        elif part:
            words.append(part)
    return (dates[-1] if dates else None), (" ".join(words) or None)


def probe(night=None, venue=None):
    """Read-only Speakeasy check. Never clicks Add new or Save Guest List.

    With a LIV venue, switches to FOOTFALL LLC and looks up that date's event.
    Without one, opens the guest-details page for the date (legacy probe).
    """
    import time
    from zoneinfo import ZoneInfo
    email, password = credentials()
    if not night:
        night = datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
    report = {"email_set": bool(email), "password_set": bool(password),
              "login_url": login_url(), "date": night, "venue": venue}
    canon = None
    liv = False
    if venue:
        from config import rules
        canon = rules.normalize_venue_name(venue)
        report["venue"] = canon
        liv = rules.is_speakeasy_liv(canon)
        if not liv:
            report["result"] = f"{canon} is not a Speakeasy LIV venue"
            return report
    if not has_credentials() and os.environ.get("SPEAKEASY_ALLOW_SESSION_ONLY", "").lower() != "true":
        report["result"] = "missing SPEAKEASY_EMAIL/SPEAKEASY_PASSWORD"
        return report
    started = time.time()
    from playwright.sync_api import sync_playwright
    import tao_portal
    with sync_playwright() as playwright:
        closable, page = tao_portal._browser_page(playwright)
        page.set_default_timeout(20000)
        try:
            _login(page)
            report["after_login_url"] = page.url.split("?")[0]
            if liv:
                report["org_before"] = _visible_switcher_name(page)
                report["org"] = ensure_footfall(page)
                try:
                    event = choose_event(load_events(page, night, canon), canon, night)
                    report["event"] = {key: event.get(key) for key in
                                       ("code", "name", "date", "start", "end", "status", "tab", "event_id", "venue")}
                    open_guest_list(page, event, night)
                    body = _read_body(page)
                    report["list_url"] = page.url
                    report["add_new_button"] = _named_control(
                        page, re.compile(r"Add new", re.I)) is not None
                    report["page_chars"] = len(body)
                    report["saved"] = False
                except NotPosted:
                    report["event"] = "not posted"
                except NotOpen as exc:
                    report["event"] = f"not open: {exc.status}"
            else:
                page.goto(f"{ORIGIN}/guest-details?date={night}", wait_until="domcontentloaded")
                _wait(page)
                body = page.locator("body").inner_text()
                report["list_url"] = page.url
                report["login_wall"] = "password" in body.lower() and "sign in" in body.lower()
                report["add_new_button"] = _named_control(page, re.compile(r"Add new", re.I)) is not None
                report["page_chars"] = len(body)
                report["org"] = _visible_switcher_name(page)
        finally:
            try:
                closable.close()
            except Exception:  # noqa: BLE001
                pass
    report["seconds"] = round(time.time() - started)
    return report


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 7 and sys.argv[1] == "test":
        _test_add(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6])
    else:
        print(__doc__)
        print("\nUsage: python speakeasy.py test <First> <Last> <Men> <Women> <YYYY-MM-DD>")
