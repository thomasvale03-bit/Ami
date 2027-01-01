"""MrBlack (themrblack.com) guest-list automation for Riot House & El Hefe (Scottsdale).

Tom (Dec 31 2026): Riot House and El Hefe Posh/website sign-ups go straight into
the AMY queue so the PC other-venues worker adds them to MrBlack right away.

Rules:
- Employer IDs: El Hefe = 8469, Riot House = 8462.
- Resolve event ID dynamically via GET /api/v1/events?date=YYYY-MM-DD&venueId=<emp>,
  falling back to KNOWN_EVENTS only if the API returns nothing.
- Check existing guest-list reservations on that event BEFORE creating anything;
  never create duplicates (match by email, normalized 10-digit phone, or full name).
- Reservation type: Guestlist, booked by signed-in user (Thomas Vale).
- Female and male counts from the order.
- Guest name, email, and phone (always enter phone when present).
- "Send SMS" CHECKED (when phone is present), "Send Email" UNCHECKED.
- Dedicated worker Edge profile on port 9225 (edge-mrblack-profile); never touches
  Tom's personal Edge (port 9222), Chrome, or the TAO worker Edge (port 9224).
- If MrBlack is signed out or the event cannot be resolved, raise MrBlackError so
  the worker moves the job to manual and alerts immediately (never fails silently).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("amy.mrblack")

BASE_URL = "https://themrblack.com"
DEFAULT_CDP_URL = "http://127.0.0.1:9225"

EMPLOYERS: dict[str, int] = {
    "El Hefe": 8469,
    "Riot House": 8462,
}

# Known event IDs (fallback only if /api/v1/events returns empty).
KNOWN_EVENTS: dict[tuple[int, str], int] = {
    (8469, "2026-12-30"): 43097,
    (8469, "2026-12-31"): 43098,
    (8469, "2027-01-01"): 43099,
    (8462, "2026-12-31"): 43063,
    (8462, "2027-01-01"): 43064,
    (8462, "2027-01-16"): 43065,
}


class MrBlackError(RuntimeError):
    """Typed error so the worker routes MrBlack failures to manual + alert."""

    def __init__(self, message: str, *, kind: str = "mrblack"):
        super().__init__(message)
        self.kind = kind


def cdp_url() -> str:
    return (os.environ.get("AMY_MRBLACK_CDP_URL") or "").strip() or DEFAULT_CDP_URL


def employer_id_for(venue: str) -> int:
    from config import rules
    canon = rules.scottsdale_venue([venue]) or venue
    emp = EMPLOYERS.get(canon)
    if not emp:
        raise MrBlackError(f"Unsupported MrBlack venue: {venue!r}", kind="unsupported_venue")
    return emp


def _norm_email(value: str | None) -> str:
    return (value or "").strip().lower()


def _norm_phone(value: str | None) -> str:
    digits = re.sub(r"\D+", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def _norm_name(value: str | None) -> str:
    return " ".join((value or "").strip().lower().split())


def _split_name(guest: dict) -> tuple[str, str]:
    first = (guest.get("first_name") or "").strip()
    last = (guest.get("last_name") or "").strip()
    full = (guest.get("name") or "").strip()
    if not first and full:
        parts = full.split()
        first = parts[0]
        if not last and len(parts) > 1:
            last = " ".join(parts[1:])
    if not first:
        first = "Guest"
    return first, last


def _extract_res_list(payload) -> list[dict]:
    """Normalize MrBlack /api/v1/events/:id/reservations response into a list of dicts."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        out: list[dict] = []
        for key in ("guestlist", "guestList", "reservations", "items", "data", "list"):
            val = payload.get(key)
            if isinstance(val, list):
                out.extend(r for r in val if isinstance(r, dict))
        if out:
            return out
        # Some endpoints return nested dicts of lists (e.g. by status/tab).
        for val in payload.values():
            if isinstance(val, list):
                out.extend(r for r in val if isinstance(r, dict))
        return out
    return []


def find_duplicate(reservations, guest: dict) -> dict | None:
    """Return the existing reservation dict if this guest is already on the event list."""
    items = _extract_res_list(reservations)
    if not items:
        return None
    g_email = _norm_email(guest.get("email"))
    g_phone = _norm_phone(guest.get("phone"))
    first, last = _split_name(guest)
    g_name = _norm_name(f"{first} {last}")

    for res in items:
        status = str(res.get("status") or "").upper()
        if status in ("CANCELLED", "CANCELED", "DELETED", "NO_SHOW_DELETED"):
            continue
        info = res.get("guestInfo") if isinstance(res.get("guestInfo"), dict) else {}
        r_email = _norm_email(info.get("email") or res.get("email") or res.get("guestEmail"))
        r_phone = _norm_phone(info.get("phoneNumber") or info.get("phone") or res.get("phoneNumber") or res.get("phone"))
        r_full = _norm_name(
            res.get("guestFullName")
            or info.get("fullName")
            or f"{info.get('firstName') or res.get('firstName') or ''} {info.get('lastName') or res.get('lastName') or ''}"
        )
        if g_email and r_email and g_email == r_email:
            return res
        if len(g_phone) >= 10 and len(r_phone) >= 10 and g_phone[-10:] == r_phone[-10:]:
            return res
        if g_name and r_full and g_name == r_full:
            return res
    return None


def _ensure_mrblack_edge_cdp(cdp: str) -> None:
    """On Windows, if the dedicated MrBlack Edge (port 9225) is not listening,
    launch it with its own profile. Never touches personal Edge (9222) or TAO Edge (9224)."""
    if os.name != "nt" or ":9225" not in (cdp or ""):
        return
    version_url = "http://127.0.0.1:9225/json/version"
    try:
        with urllib.request.urlopen(version_url, timeout=2) as resp:
            if resp.status == 200:
                return
    except Exception:
        pass
    edge_exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    if not os.path.exists(edge_exe):
        log.warning("MrBlack Edge not found at %s; cannot auto-launch", edge_exe)
        return
    profile_dir = (os.environ.get("AMY_MRBLACK_PROFILE_DIR") or "").strip() or os.path.join(
        os.path.expanduser("~"), "amy-worker", "edge-mrblack-profile"
    )
    os.makedirs(profile_dir, exist_ok=True)
    import subprocess
    subprocess.Popen(
        [
            edge_exe,
            "--remote-debugging-port=9225",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1280,900",
            f"{BASE_URL}/",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(15):
        time.sleep(1)
        try:
            with urllib.request.urlopen(version_url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            continue


def _api_get_json(page, path: str) -> tuple[int, object]:
    """Perform an authenticated GET inside the signed-in browser page."""
    result = page.evaluate(
        """async (path) => {
            const resp = await fetch(path, { credentials: 'include', headers: { 'Accept': 'application/json' } });
            const text = await resp.text();
            let data = null;
            try { data = JSON.parse(text); } catch (e) { data = text; }
            return { status: resp.status, data };
        }""",
        path,
    )
    return int(result.get("status", 0)), result.get("data")


def _check_auth(page) -> dict:
    if not (page.url or "").startswith(BASE_URL):
        page.goto(f"{BASE_URL}/", wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(1500)
    status, data = _api_get_json(page, "/api/v1/user")
    if status != 200 or not isinstance(data, dict) or not data.get("id"):
        raise MrBlackError(
            "MrBlack session is signed out on worker browser (port 9225); "
            "sign in at https://themrblack.com/signin",
            kind="signed_out",
        )
    return data


def resolve_event_id(page, employer_id: int, night: str) -> int:
    """Resolve the MrBlack event ID for (employer_id, YYYY-MM-DD)."""
    status, data = _api_get_json(page, f"/api/v1/events?date={night}&venueId={employer_id}")
    if status == 200 and isinstance(data, dict):
        events = data.get("eventsList") or data.get("events") or []
        if isinstance(events, list) and events:
            # Prefer exact date match if event carries a date/startsAt field.
            for ev in events:
                if isinstance(ev, dict) and ev.get("id"):
                    ev_date = str(ev.get("date") or ev.get("startsAt") or ev.get("startDate") or "")
                    if ev_date.startswith(night):
                        return int(ev["id"])
            for ev in events:
                if isinstance(ev, dict) and ev.get("id"):
                    return int(ev["id"])
    fallback = KNOWN_EVENTS.get((employer_id, night))
    if fallback:
        log.info("MrBlack event fallback for employer=%s date=%s -> %s", employer_id, night, fallback)
        return fallback
    raise MrBlackError(
        f"No MrBlack event found for employer {employer_id} on {night} (API status {status})",
        kind="no_event",
    )


def list_event_reservations(page, event_id: int) -> list[dict]:
    status, data = _api_get_json(page, f"/api/v1/events/{event_id}/reservations")
    if status == 200:
        return _extract_res_list(data)
    log.warning("MrBlack GET /api/v1/events/%s/reservations returned HTTP %s", event_id, status)
    return []


def _add_form_url(employer_id: int, night: str, event_id: int) -> str:
    return (
        f"{BASE_URL}/employer/{employer_id}/reservations/add"
        f"?createRes=true&date={night}&event={event_id}&tab=GUESTLIST&bottleService=TABLE"
    )


def _set_checkbox(locator, desired: bool) -> None:
    if locator.count() == 0:
        return
    cb = locator.first
    current = cb.is_checked()
    if current != desired:
        # Angular checkboxes are often styled inside a <label> with custom <i>.
        try:
            cb.set_checked(desired, force=True, timeout=5000)
        except Exception:
            cb.evaluate(
                "(el, want) => { if (el.checked !== want) el.click(); }",
                desired,
            )


def add_guest(venue: str, night: str, guest: dict, *, ref: str = "", rehearse: bool = False) -> dict:
    """Add one guest party to MrBlack (Riot House or El Hefe) with dedupe and SMS on.

    When rehearse=True, authenticates, resolves the event, checks duplicates, fills
    the reservation form, verifies field values, and stops before clicking submit.
    """
    from config import rules
    canon = rules.scottsdale_venue([venue]) or venue
    emp_id = employer_id_for(canon)
    first, last = _split_name(guest)
    email = (guest.get("email") or "").strip()
    phone_digits = _norm_phone(guest.get("phone"))
    female = max(0, int(guest.get("female_count") or 0))
    male = max(0, int(guest.get("male_count") or 0))

    cdp = cdp_url()
    _ensure_mrblack_edge_cdp(cdp)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(cdp, timeout=15000)
        except Exception as exc:
            raise MrBlackError(
                f"Cannot connect to MrBlack worker browser at {cdp}: {exc}",
                kind="browser_error",
            ) from exc

        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        # Open a working tab (never close the last tab so Edge stays open).
        page = ctx.new_page()
        page.set_default_timeout(20000)
        try:
            user = _check_auth(page)
            event_id = resolve_event_id(page, emp_id, night)
            existing_list = list_event_reservations(page, event_id)
            dup = find_duplicate(existing_list, guest)
            if dup is not None:
                dup_id = dup.get("id") or dup.get("reservationId") or "existing"
                log.info(
                    "MrBlack duplicate detected for %s %s (%s %s) -> reservation %s; skipping add",
                    canon, night, first, last, dup_id,
                )
                return {
                    "verified": True,
                    "venue": canon,
                    "date": night,
                    "system": "mrblack",
                    "order_id": f"mrblack-{dup_id}",
                    "event_id": event_id,
                    "employer_id": emp_id,
                    "party": {"male_count": male, "female_count": female},
                    "duplicate": True,
                    "sms_sent": False,
                    "booked_by": user.get("fullName") or user.get("name") or "Thomas Vale",
                }

            form_url = _add_form_url(emp_id, night, event_id)
            page.goto(form_url, wait_until="domcontentloaded", timeout=25000)
            first_input = page.locator('input[ng-model="reservation.guestInfo.firstName"]').first
            first_input.wait_for(state="visible", timeout=20000)

            # Ensure Guestlist radio is selected (not Bottle Service).
            gl_radio = page.locator('input[name="bsSelector"][value="guestlist"]')
            if gl_radio.count() > 0:
                try:
                    gl_radio.first.check(force=True, timeout=5000)
                except Exception:
                    gl_radio.first.evaluate("el => el.click()")

            first_input.fill(first)
            last_input = page.locator('input[ng-model="reservation.guestInfo.lastName"]').first
            if last:
                last_input.fill(last)

            girls_input = page.locator('input[ng-model="reservation.girlsNumber"]').first
            guys_input = page.locator('input[ng-model="reservation.guysNumber"]').first
            girls_input.fill(str(female))
            guys_input.fill(str(male))

            if phone_digits:
                phone_input = page.locator('input[ng-model="reservation.guestInfo.phoneNumber"]').first
                phone_input.fill(phone_digits)
                page.wait_for_timeout(300)

            if email:
                email_input = page.locator('input[ng-model="reservation.guestInfo.email"]').first
                email_input.fill(email)
                page.wait_for_timeout(300)

            # Send SMS CHECKED (when phone present), Send Email UNCHECKED (Tom's rule).
            sms_cb = page.locator('input[data-ng-model="reservation.notifyMgmtOnArrival"]')
            email_cb = page.locator('input[data-ng-model="reservation.notifyEmailMgmtOnArrival"]')
            if phone_digits:
                _set_checkbox(sms_cb, True)
            _set_checkbox(email_cb, False)

            if rehearse:
                return {
                    "verified": False,
                    "dry_run": True,
                    "venue": canon,
                    "date": night,
                    "system": "mrblack",
                    "event_id": event_id,
                    "employer_id": emp_id,
                    "party": {"male_count": male, "female_count": female},
                    "duplicate": False,
                    "sms_checked": bool(sms_cb.first.is_checked()) if (phone_digits and sms_cb.count() > 0) else False,
                    "email_checked": bool(email_cb.first.is_checked()) if (email and email_cb.count() > 0) else False,
                    "booked_by": user.get("fullName") or user.get("name") or "Thomas Vale",
                }

            submit_btn = page.locator('form[ng-submit="checkAndSubmit()"] button[type="submit"]').first
            if submit_btn.count() == 0:
                submit_btn = page.locator('button:has-text("Create Reservation")').first

            def _is_create_post(resp) -> bool:
                return resp.request.method == "POST" and "/api/v1/reservation" in resp.url

            res_id = None
            try:
                with page.expect_response(_is_create_post, timeout=15000) as resp_info:
                    submit_btn.click()
                resp = resp_info.value
                if resp.status not in (200, 201):
                    raise MrBlackError(
                        f"MrBlack create reservation returned HTTP {resp.status}: {resp.text()[:200]}",
                        kind="form_error",
                    )
                body = resp.json()
                res_id = (body or {}).get("id") if isinstance(body, dict) else None
            except Exception as first_exc:
                # Handle MrBlack's "Change customer" modal when phone already exists in customer DB.
                change_btn = page.locator('button:has-text("Change")')
                if change_btn.count() > 0 and change_btn.first.is_visible():
                    log.info("MrBlack 'Change customer' modal appeared for %s; accepting and submitting", first)
                    change_btn.first.click()
                    page.wait_for_timeout(600)
                    # Re-ensure Send SMS checked and Send Email unchecked after customer swap.
                    if phone_digits:
                        _set_checkbox(sms_cb, True)
                    _set_checkbox(email_cb, False)
                    with page.expect_response(_is_create_post, timeout=15000) as resp_info2:
                        submit_btn.click()
                    resp2 = resp_info2.value
                    if resp2.status not in (200, 201):
                        raise MrBlackError(
                            f"MrBlack create reservation (after customer match) returned HTTP {resp2.status}",
                            kind="form_error",
                        )
                    body2 = resp2.json()
                    res_id = (body2 or {}).get("id") if isinstance(body2, dict) else None
                else:
                    if isinstance(first_exc, MrBlackError):
                        raise
                    raise MrBlackError(
                        f"MrBlack reservation submit failed for {canon} {night}: {first_exc}",
                        kind="form_error",
                    ) from first_exc

            if not res_id:
                raise MrBlackError(
                    f"MrBlack submit returned no reservation id for {canon} {night}",
                    kind="form_error",
                )

            log.info(
                "MrBlack added %s %s (%dF/%dM, sms=%s) to %s %s (event=%s, id=%s)",
                first, last, female, male, bool(phone_digits), canon, night, event_id, res_id,
            )
            return {
                "verified": True,
                "venue": canon,
                "date": night,
                "system": "mrblack",
                "order_id": f"mrblack-{res_id}",
                "event_id": event_id,
                "employer_id": emp_id,
                "party": {"male_count": male, "female_count": female},
                "duplicate": False,
                "sms_sent": bool(phone_digits),
                "booked_by": user.get("fullName") or user.get("name") or "Thomas Vale",
            }
        finally:
            try:
                if len(ctx.pages) > 1:
                    page.close()
            except Exception:
                pass
