"""Posh webhook -> Amy.

Posh (posh.vip) POSTs each new order to
    https://<railway-domain>/webhooks/posh?token=<POSH_WEBHOOK_TOKEN>

The org webhook URL does not name a brand. /webhooks/posh picks the brand
from the Posh event venue: GuestlistGo only for TAO, Marquee, OMNIA
Nightclub, and Hakkasan; Playmaker for Drai's, XS, LIV, and every other
or unmatched venue. ?brand=playmaker or /webhooks/posh/playmaker keeps
an explicit override. The brand is stamped on the intake message
(BRAND: / SOURCE:) so parse_signup tags the job.

Design (robust on Railway's throwaway disk):
  * The handler checks the token, ignores cancelled / refunded / disputed /
    in-person orders, computes the CORRECT night (see posh_night below), and
    turns the order into the same "NEW POSH SIGNUP" text the Zapier email
    used to carry. It drops that message straight into the intake Gmail
    inbox (Gmail API messages.insert - nothing is emailed to anyone).
  * Amy's normal inbox loop then picks it up exactly like any request:
    posh.parse_signup -> normalize_guest_request -> routing -> assisted
    jobs / concierge emails, labels, and the existing Posh order-number
    dedupe. Gmail is the durable record, so restarts never double-book.
  * Dedupe before inserting: any "NEW POSH SIGNUP" message already in the
    inbox (handled or not) with the same order number, or the same event_id
    + email, means "already have it" and nothing is inserted.

Pure helpers here are unit-tested; the HTTP server lives in serve().
"""
import hmac
import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import amyi
import newsletter
import posh
import posh_lookup

log = logging.getLogger("amy.posh_webhook")
# Cursive Playmaker wordmark for guest emails. Same file the templates reference.
PLAYMAKER_LETTERING_PATH = "/brand/playmaker-lettering.png"
PLAYMAKER_LETTERING_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "templates", "email", "assets", "playmaker-lettering.png")
VEGAS = ZoneInfo("America/Los_Angeles")
SUBJECT = "NEW POSH SIGNUP (webhook)"
WEBHOOK_MARKER = "SOURCE: POSH WEBHOOK"
SIGNATURE_HEADER_RE = re.compile(r"sig|signature|hmac|posh|webhook|secret", re.I)
TOKEN_HEADERS = ("x-amy-token", "x-webhook-token")
MAX_BODY = 256 * 1024
# Brands a Posh webhook may book. Anything else is rejected, not guessed.
POSH_BRANDS = ("guestlistgo", "playmaker")
DEFAULT_BRAND_ENV = "POSH_DEFAULT_BRAND"
# Unbranded /webhooks/posh: decide from the event venue after the body is read.
POSH_BRAND_AUTO = "auto"
# GuestlistGo on Posh is only these TAO Group clubs (Thomas Vale). Nightclub
# plus the listed beach/dayclub rooms. OMNIA Dayclub and every other venue
# stay with Playmaker.
GUESTLISTGO_POSH_VENUES = frozenset({
    "TAO Nightclub",
    "TAO Beach Dayclub",
    "Marquee Nightclub",
    "Marquee Dayclub",
    "OMNIA Nightclub",
    "Hakkasan Nightclub",
})


# --- auth -------------------------------------------------------------------

def expected_token():
    return os.environ.get("POSH_WEBHOOK_TOKEN", "").strip()


def token_ok(path, headers):
    """Shared token from ?token=, X-Amy-Token / X-Webhook-Token, or
    "Authorization: Bearer". Constant-time compare. No token set => reject."""
    want = expected_token()
    if not want:
        return False
    given = (parse_qs(urlparse(path).query).get("token") or [""])[0]
    for h in TOKEN_HEADERS:
        given = given or (headers.get(h) or "")
    auth = headers.get("authorization") or ""
    if not given and auth.lower().startswith("bearer "):
        given = auth[7:]
    return hmac.compare_digest(given.strip().encode(), want.encode())


def normalize_posh_brand(value):
    """'guestlistgo' or 'playmaker'. Empty when value is not one of those."""
    token = str(value or "").strip().lower().replace(" ", "").replace("-", "")
    if token == "guestlistgo":
        return "guestlistgo"
    if token in ("playmaker", "playmakerentertainment"):
        return "playmaker"
    return ""


def default_brand():
    """POSH_DEFAULT_BRAND when it names a known brand.

    Unbranded /webhooks/posh no longer uses this: the venue decides.
    Kept so a leftover env value is still readable. Unset, empty, or
    unrecognized returns playmaker, the unmatched-venue brand.
    """
    raw = os.environ.get(DEFAULT_BRAND_ENV, "")
    if raw is None or str(raw).strip() == "":
        return "playmaker"
    brand = normalize_posh_brand(raw)
    if brand:
        return brand
    log.warning("%s=%r is not guestlistgo or playmaker; using playmaker", DEFAULT_BRAND_ENV, raw)
    return "playmaker"


def brand_from_posh_event(event_name):
    """guestlistgo for the four TAO Group Posh clubs, otherwise playmaker.

    Matching uses posh.venue_from_event, so TAO NC, TAO Beach, Marquee
    Dayclub, DESEO: OMNIA, and Hakkasan Fridays resolve to the canonical
    rooms. Drai's, XS, LIV, other clubs, and unmatched names are Playmaker.
    """
    try:
        venue = posh.venue_from_event(event_name)
    except Exception:  # noqa: BLE001 - a parse failure must not send GuestlistGo mail
        venue = None
    if venue in GUESTLISTGO_POSH_VENUES:
        return "guestlistgo"
    return "playmaker"


def brand_from_posh_payload(payload):
    """Brand for an unbranded Posh webhook body."""
    event_name = ""
    if isinstance(payload, dict):
        event_name = payload.get("event_name") or ""
    return brand_from_posh_event(event_name)


def posh_webhook_brand(path):
    """Intake brand hint for this request.

    None when the path is not /webhooks/posh or /webhooks/posh/<brand>.
    "" when it is, but ?brand= or the path alias is not a known brand.
    guestlistgo or playmaker when the query or path names that brand.
    POSH_BRAND_AUTO when the URL has no brand: the caller then uses
    brand_from_posh_payload. A query brand wins over the path alias.
    """
    parsed = urlparse(path or "")
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2 or parts[0] != "webhooks" or parts[1] != "posh" or len(parts) > 3:
        return None
    query = (parse_qs(parsed.query).get("brand") or [""])[0]
    path_brand = parts[2] if len(parts) == 3 else ""
    if str(query).strip():
        return normalize_posh_brand(query)
    if path_brand:
        return normalize_posh_brand(path_brand)
    return POSH_BRAND_AUTO


def resolve_posh_brand(path_brand, payload):
    """Final intake brand. Explicit URL brand wins; otherwise the venue."""
    if path_brand in POSH_BRANDS:
        return path_brand
    return brand_from_posh_payload(payload)


def signature_header_names(headers):
    """Names (never values) of headers that look like a Posh signature."""
    return sorted(k for k in headers if SIGNATURE_HEADER_RE.search(k) and k.lower() not in TOKEN_HEADERS)


# --- date logic -------------------------------------------------------------

def _time_text(value):
    """String form of a payload time, which may already be a datetime."""
    if isinstance(value, datetime):
        return value.isoformat()
    return value or ""


def _wall_clock(value):
    """Posh event times: by default read the clock time as Las Vegas wall
    time, ignoring the 'Z' (what real Zapier orders showed: a 10:30 PM show
    arrives as T22:30Z). Set POSH_EVENT_START_IS_UTC=true if the webhook
    turns out to send true UTC."""
    text = _time_text(value)
    if not text:
        return None
    try:
        if os.environ.get("POSH_EVENT_START_IS_UTC", "").strip().lower() in ("1", "true", "yes"):
            dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(VEGAS).replace(tzinfo=None)
        return datetime.fromisoformat(text.strip()[:19])
    except ValueError:
        return None


def _instant_in_vegas(value):
    """date_purchased is a real timestamp (UTC 'Z') -> naive Vegas time."""
    text = _time_text(value)
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(VEGAS).replace(tzinfo=None)


def _night(dt):
    return (dt - timedelta(days=1)).date() if dt.hour < posh.NIGHT_ROLLOVER_HOUR else dt.date()


_DATE_PROMPT = re.compile(r"date|night|day|when|visit", re.I)


def date_from_custom_fields(custom_fields, reference):
    """A date the guest typed into a Posh custom question, if any."""
    for f in custom_fields or []:
        if not _DATE_PROMPT.search(f.get("prompt") or ""):
            continue
        answer = (f.get("answer") or "").strip()
        m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", answer)
        if m:
            y, mo, d = map(int, m.groups())
        else:
            m = re.search(r"\b(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?\b", answer)
            if not m:
                continue
            mo, d = int(m.group(1)), int(m.group(2))
            y = int(m.group(3)) if m.group(3) else reference.year
            y = y + 2000 if y < 100 else y
        try:
            found = datetime(y, mo, d).date()
        except ValueError:
            continue
        if not m.lastindex or m.lastindex < 3 or not m.group(3):
            if found < reference.date():  # "10/3" typed in December means next year
                found = found.replace(year=found.year + 1)
        return found
    return None


LATE_NIGHT_RE = re.compile(r"after[\s-]*hours|late[\s-]*night|afterhours", re.I)


def late_night_event(event_name):
    return bool(LATE_NIGHT_RE.search(event_name or ""))


def _utc_to_vegas(value):
    """A 'Z'/offset timestamp converted to naive America/Los_Angeles time."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(VEGAS).replace(tzinfo=None)


def posh_night(event_start, date_purchased=None, event_end=None, custom_fields=None, event_name=None):
    """(night, how) - the Las Vegas night this order is for.

    1. A date answer in custom_fields (prompt mentions date/night/day) wins.
    2. No purchase time, or the event starts on/after the purchase: use
       event_start as-is (a real one-off or a future occurrence).
    3. event_start is before the purchase => it's a recurring series'
       first date. Walk forward in whole weeks (same weekday + start time)
       to the first occurrence that hasn't finished at purchase time (an
       occurrence still running counts; its length comes from event_end,
       else 6 h).
    Starts before 6 AM belong to the previous night (posh.NIGHT_ROLLOVER_HOUR).
    """
    start = _wall_clock(event_start)
    bought = _instant_in_vegas(date_purchased)
    custom = date_from_custom_fields(custom_fields, bought or datetime.now(VEGAS).replace(tzinfo=None))
    if custom:
        return custom, "custom_field"
    if start is None:
        return None, "no_event_start"
    if bought is None or start >= bought:
        return _night(start), "event_start"
    if late_night_event(event_name) and start < bought:
        # After-hours / late-night series (e.g. Drai's After Hours, nightly):
        # Posh's event_start is the series anchor. Convert it from UTC to
        # Vegas time; if that anchor's night is already over at purchase,
        # the order is for the purchase's own Vegas night (purchases before
        # the 6 AM rollover belong to the previous night).
        anchor = _utc_to_vegas(event_start) or start
        anchor_night, bought_night = _night(anchor), _night(bought)
        if anchor_night < bought_night:
            return bought_night, "late_night_purchase_night"
        return anchor_night, "late_night_event_start"
    end = _wall_clock(event_end)
    length = (end - start) if end and end > start and end - start < timedelta(days=1) else timedelta(hours=6)
    weeks = max(0, (bought - (start + length)).days // 7)
    occ = start + timedelta(weeks=weeks)
    while occ + length <= bought:
        occ += timedelta(weeks=1)
    return _night(occ), "recurring_next_occurrence"


REVIEW_RULE = "recurring_guess_needs_review"


def lookup_enabled():
    return os.environ.get("POSH_LOOKUP_ENABLED", "true").strip().lower() in ("1", "true", "yes")


def resolve_night(payload, lookup=None):
    """(night, how, start_local) using the child event's real start first.

    1. Real start of the child event (payload event_id) from its public Posh
       page -> "posh_page". This is the truth for recurring series.
    2. Otherwise posh_night() (custom field / event_start / weekly guess).
       A weekly guess (event_start before the purchase = series anchor) is
       returned as REVIEW_RULE: Amy flags it for the team instead of booking.
    """
    lookup = lookup or (posh_lookup.real_start if lookup_enabled() else (lambda *a, **k: None))
    bought = None
    if payload.get("date_purchased"):
        try:
            bought = datetime.fromisoformat(_time_text(payload["date_purchased"]).strip().replace("Z", "+00:00"))
            bought = bought if bought.tzinfo else bought.replace(tzinfo=timezone.utc)
        except ValueError:
            bought = None
    try:
        try:
            start = lookup(payload.get("event_id"), payload.get("event_name"), bought,
                           event_start=payload.get("event_start"), event_end=payload.get("event_end"))
        except TypeError:  # simple lookups (tests) take three arguments
            start = lookup(payload.get("event_id"), payload.get("event_name"), bought)
    except Exception as exc:  # noqa: BLE001 - a lookup failure just means "fall back"
        log.info("Posh event lookup failed: %s", exc)
        start = None
    if start:
        local = start.astimezone(VEGAS).replace(tzinfo=None)
        return _night(local), "posh_page", local
    night, how = posh_night(payload.get("event_start"), payload.get("date_purchased"),
                            payload.get("event_end"), payload.get("custom_fields"),
                            event_name=payload.get("event_name"))
    if how == "recurring_next_occurrence":
        how = REVIEW_RULE
    elif how != "custom_field" and payload.get("event_id") and lookup_enabled():
        # The child event's own page could not be read, so event_start is only
        # the series anchor Posh sends (El Hefe Jan 29 2027 orders were dated
        # Dec 30 this way, labeled "event_start"). Treat it as a guess too.
        # A date the guest typed (custom_field) is kept.
        how = UNVERIFIED_RULE
    return night, how, None


UNVERIFIED_RULE = "lookup_failed_needs_review"


def needs_review(body):
    body = body or ""
    return f"Night Rule: {REVIEW_RULE}" in body or f"Night Rule: {UNVERIFIED_RULE}" in body


# --- orders already booked outside AMY (hand recon) -------------------------

_HANDLED_FILES = (os.path.join(os.path.dirname(os.path.abspath(__file__)), "config", "posh_handled_orders.txt"),
                  "/data/posh_handled_orders.txt")


def handled_orders():
    """Posh order numbers booked by hand / reconciliation: never turn into jobs."""
    out = {x.strip() for x in os.environ.get("POSH_HANDLED_ORDERS", "").replace(";", ",").split(",") if x.strip()}
    for path in _HANDLED_FILES:
        try:
            with open(path) as fh:
                out |= {ln.split("#")[0].strip() for ln in fh if ln.split("#")[0].strip()}
        except OSError:
            pass
    return out


# --- payload -> request -----------------------------------------------------

def should_ignore(payload):
    """Reason string to skip this payload, or None to process it."""
    kind = payload.get("type")
    if kind != "new_order":
        return f"type {kind!r} is not new_order"
    for flag in ("cancelled", "refunded", "disputed", "isInPersonOrder"):
        if payload.get(flag):
            return f"order is {flag}"
    if not (payload.get("account_email") or "").strip():
        return "no account_email"
    return None


def ticket_names(items):
    return [re.sub(r"\s*,\s*", " ", (i.get("name") or "").strip()) for i in items or [] if i.get("name")]


def to_signup_text(payload, night, how, start_local=None, brand=None):
    """The Zapier-style NEW POSH SIGNUP body posh.parse_signup reads. Event
    Date carries the corrected night at the event's own start time.

    ``brand`` (guestlistgo or playmaker) stamps BRAND and SOURCE so the inbox
    loop tags the job. Omit it for a brand-less body (legacy Zapier shape).
    SOURCE: POSH WEBHOOK stays the webhook marker either way.
    """
    start = start_local or _wall_clock(payload.get("event_start"))
    clock = start.time() if start else datetime.min.time().replace(hour=22)
    corrected = datetime.combine(night, clock)
    if clock.hour < posh.NIGHT_ROLLOVER_HOUR:
        corrected += timedelta(days=1)  # keep "12:30 AM Saturday" for a Friday night
    name = f"{payload.get('account_first_name', '')} {payload.get('account_last_name', '')}".strip()
    lines = [
        "NEW POSH CLIENT", "CLIENT INFORMATION",
        f"Name: {name}", f"Email: {payload.get('account_email', '').strip()}",
        f"Phone: {payload.get('account_phone') or ''}",
        "EVENT INFORMATION",
        f"Event: {payload.get('event_name') or ''}",
        f"Event Date: {corrected.strftime('%Y-%m-%dT%H:%M:%S')}.000Z",
        f"Ticket: {','.join(ticket_names(payload.get('items')))}",
        "ORDER INFORMATION",
        f"Order Number: {payload.get('order_number') or ''}",
        f"Promo Code: {payload.get('promo_code') or ''}",
        f"Tracking Link: {payload.get('tracking_link') or ''}",
        f"Date Purchased: {payload.get('date_purchased') or ''}",
        f"Posh Event ID: {payload.get('event_id') or ''}",
        f"Posh Event Start (raw): {payload.get('event_start') or ''}",
        f"Night Rule: {how}",
    ]
    token = normalize_posh_brand(brand) if brand else ""
    if token:
        lines.append(f"BRAND: {token}")
        lines.append(f"SOURCE: {token}")
    lines.append(WEBHOOK_MARKER)
    return "\n".join(lines)


def webhook_only():
    """POSH_WEBHOOK_ONLY=true: the old Zapier "NEW POSH SIGNUP" emails (wrong
    dates for recurring events) are skipped; only webhook orders are booked."""
    return os.environ.get("POSH_WEBHOOK_ONLY", "").strip().lower() in ("1", "true", "yes")


def is_webhook_signup(body):
    return WEBHOOK_MARKER in (body or "")


def dedupe_query(payload):
    order = (payload.get("order_number") or "").strip()
    email = (payload.get("account_email") or "").strip()
    event_id = (payload.get("event_id") or "").strip()
    parts = []
    if order and event_id:
        parts.append(f'"Order Number: {order}" "{event_id}"')
    elif order:
        parts.append(f'"Order Number: {order}"')
    if event_id and email:
        parts.append(f'"{event_id}" "{email}"')
    if not parts:
        return None
    if webhook_only():  # Zapier copies (wrong dates) don't count
        parts = [f'{p} "{WEBHOOK_MARKER}"' for p in parts]
    return 'subject:"NEW POSH SIGNUP" -in:trash (' + " OR ".join(f"({p})" for p in parts) + ")"


class Intake:
    """Puts orders into the intake inbox. One Gmail client per instance
    (kept off the main loop's client: googleapiclient isn't thread-safe)."""

    def __init__(self, service_factory, intake_email, dry_run=False, lookup=None, on_accept=None):
        self.lookup = lookup
        self.on_accept = on_accept
        self._factory, self._service, self.intake_email, self.dry_run = service_factory, None, intake_email, dry_run
        self._seen = set()
        self._lock = threading.Lock()

    def service(self):
        if self._service is None:
            self._service = self._factory()
        return self._service

    def already_have(self, payload):
        q = dedupe_query(payload)
        if not q:
            return False
        resp = self.service().users().messages().list(userId="me", q=q, maxResults=1).execute()
        return bool(resp.get("messages"))

    def accept(self, payload, brand=None):
        """Returns (status_code, message).

        ``brand`` is guestlistgo or playmaker. Omit it to pick from the
        event venue. The intake message carries BRAND and SOURCE so
        parse_signup tags the job.
        """
        reason = should_ignore(payload)
        if reason:
            return 200, f"ignored: {reason}"
        if str(payload.get("order_number") or "").strip() in handled_orders():
            log.info("Posh order %s already handled (posh_handled_orders); skipping", payload.get("order_number"))
            return 200, "duplicate (already handled)"
        brand = normalize_posh_brand(brand) or brand_from_posh_payload(payload)
        key = (payload.get("order_number") or "", payload.get("event_id") or "",
               (payload.get("account_email") or "").lower())
        night, how, start_local = resolve_night(payload, self.lookup)
        if night is None:
            how = "unknown"
        body = to_signup_text(payload, night, how, start_local, brand=brand) if night else to_signup_text(
            dict(payload, event_start=""), datetime.now(VEGAS).date(), how, brand=brand).replace(
            "Event Date: ", "Event Date: (unknown) ", 1)
        with self._lock:
            if key in self._seen:
                return 200, "duplicate (this run)"
            if self.dry_run:
                self._seen.add(key)
                log.info("[dry run] would add Posh order %s for %s (%s):\n%s", key[0], night, how, body)
                return 200, "dry run"
            if self.already_have(payload):
                self._seen.add(key)
                return 200, "duplicate"
            msg = EmailMessage()
            msg["To"] = self.intake_email
            msg["From"] = self.intake_email
            msg["Subject"] = f"{SUBJECT} #{key[0] or '?'} {payload.get('event_name') or ''}".strip()
            msg.set_content(body)
            import base64
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            self.service().users().messages().insert(
                userId="me", body={"raw": raw, "labelIds": ["INBOX", "UNREAD"]}).execute()
            self._seen.add(key)
        log.info("Posh order %s for %s -> night %s (%s) brand %s", key[0], key[2], night, how, brand)
        event_name = payload.get("event_name") or ""
        from config import rules as _rules
        import speakeasy as _speakeasy
        if (os.environ.get("AMYI_RAW_POSH_PING", "").strip().lower() in ("1", "true", "yes")
                or (_rules.is_drais(event_name) and not _speakeasy.auto_on())):
            _ping_amyi(payload, key, night)
        if callable(getattr(self, "on_accept", None)):
            try:
                self.on_accept()
            except Exception:
                log.exception("on_accept callback failed")
        return 200, "queued"


def party_size(payload):
    """Tickets on the order (sum of quantities when Posh sends them)."""
    total = 0
    for i in payload.get("items") or []:
        try:
            total += int(i.get("quantity") or 1)
        except (TypeError, ValueError):
            total += 1
    return total or ""


def _ping_amyi(payload, key, night):
    """Every new Posh order (all events: Vegas, Drai's, Riot House Scottsdale,
    Almost Famous) pings AMYI once, before any booking filter."""
    name = (f"{payload.get('account_first_name', '')} {payload.get('account_last_name', '')}".strip()
            or payload.get("account_name") or "")
    event = payload.get("event_name") or ""
    try:
        venue = posh.venue_from_event(event) or ""
    except Exception:
        venue = ""
    return amyi.notify("posh_guest", name=name, email=key[2], phone=payload.get("account_phone") or "",
                       event=event, venue=venue or event, dates=str(night or ""),
                       party=party_size(payload), source="posh", ref=key[0] or key[1],
                       order=payload.get("order_number") or "")


# --- Branded send (POST /send-branded) -------------------------------------

BRANDED_MAX_PER_HOUR = 120
_branded_times = []
_branded_lock = threading.Lock()


def branded_from():
    return os.environ.get("BRANDED_FROM_EMAIL", "").strip() or "info@playmakerentertainment.com"


def branded_token_ok(headers):
    """Bearer / X-Amy-Token match on BRANDED_SEND_TOKEN (header only, never query). Unset => reject."""
    want = os.environ.get("BRANDED_SEND_TOKEN", "").strip()
    if not want:
        return False
    given = headers.get("x-amy-token") or ""
    auth = headers.get("authorization") or ""
    if not given and auth.lower().startswith("bearer "):
        given = auth[7:]
    return hmac.compare_digest(given.strip().encode(), want.encode())


def _gmail_call(fn, attempts=4, base_delay=5.0, _sleep=None):
    """Retry Gmail 403/429 rate-limit errors with backoff instead of failing hard."""
    import time
    _sleep = _sleep or time.sleep
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            status = getattr(getattr(e, "resp", None), "status", None)
            limited = status == 429 or (status == 403 and ("rateLimitExceeded" in str(e) or "Quota" in str(e)))
            if not limited or i == attempts - 1:
                raise
            _sleep(min(base_delay * (2 ** i), 60.0))


_zoho_sent = set()


def zoho_configured():
    return bool(os.environ.get("ZOHO_SMTP_USER", "").strip() and os.environ.get("ZOHO_SMTP_PASSWORD", "").strip())


def _zoho_send(to, subject, text, html, sender, bcc=None):
    """Send through Zoho SMTP (465 SSL, then 587 STARTTLS) so Zoho DKIM-signs it. Returns Message-ID."""
    import base64
    import email
    import email.utils
    import smtplib
    import gmail_client
    user = os.environ["ZOHO_SMTP_USER"].strip()
    pw = os.environ["ZOHO_SMTP_PASSWORD"].strip()
    host = os.environ.get("ZOHO_SMTP_HOST", "").strip() or "smtp.zoho.com"
    mid = email.utils.make_msgid(domain=sender.split("@")[-1])
    raw = gmail_client.build_message(to, subject, text, sender, html=html, bcc=bcc, message_id=mid.strip("<>"))["raw"]
    msg = email.message_from_bytes(base64.urlsafe_b64decode(raw))
    msg["Date"] = email.utils.formatdate(localtime=False)
    last = None
    for port in (465, 587):
        try:
            if port == 465:
                s = smtplib.SMTP_SSL(host, port, timeout=15)
            else:
                s = smtplib.SMTP(host, port, timeout=15)
                s.starttls()
            with s:
                s.login(user, pw)
                s.send_message(msg, from_addr=sender, to_addrs=[to] + ([bcc] if bcc else []))
            return mid.strip("<>")
        except smtplib.SMTPAuthenticationError:
            raise
        except Exception as e:  # noqa: BLE001
            import email_suppression
            if email_suppression.is_hard_reject(e):
                raise
            log.warning("Zoho SMTP %s:%s failed: %s: %s", host, port, type(e).__name__, e)
            last = e
    raise last


GUESTLISTGO_FROM = "confirmations@guestlistgo.me"  # only extra sender allowed


def _branded_source(payload, text):
    """Source tag for the branded-send log. Empty when the caller did not say."""
    import posh_guest_pause
    return posh_guest_pause.source_from_payload(payload, text)


def send_branded(service, payload, _sleep=None):
    """Returns (status_code, result). payload: to, subject, html, text."""
    import time
    import gmail_client
    to, subject = (payload.get("to") or "").strip(), (payload.get("subject") or "").strip()
    html, text = payload.get("html") or "", payload.get("text") or ""
    bcc = (payload.get("bcc") or "").strip()
    if not (to and subject and html and text) or "@" not in to or any(c in to + subject for c in "\r\n,;"):
        return 400, "need to (one address), subject, html, text"
    if bcc and ("@" not in bcc or any(c in bcc for c in "\r\n,;")):
        return 400, "need to (one address), subject, html, text"
    import email_suppression
    if email_suppression.is_suppressed(to):
        log.info("Branded send skipped for %s: previously rejected or bounced", to)
        return 422, {"sent": False, "rejected": True, "detail": "rejected address (suppressed; will not retry)"}
    sender, from_name = branded_from(), None
    requested = (payload.get("from") or "").strip().lower()
    if requested == GUESTLISTGO_FROM:
        sender, from_name = GUESTLISTGO_FROM, "GuestlistGo"  # Gmail send-as (relayed via Zoho SMTP)
    elif requested:
        return 400, "from not allowed"
    is_followup = subject.lower().startswith("hope you had fun")
    if subject.lower().startswith(WEBSITE_SUBJECT.lower()):
        subject, dedupe_q = _branded_guestlist_subject_and_dedupe(to, subject, text, payload)
    elif payload.get("dedupe_query"):
        dedupe_q = str(payload["dedupe_query"])
    else:
        dedupe_q = (f"to:{to} {gmail_client.FOLLOW_UP_SEARCH} newer_than:60d"
                    if is_followup else f'to:{to} subject:"{subject}"')
    def _duplicate():
        # Booking worker (report_prior): say which earlier email matched so the
        # job can complete with that receipt instead of stopping at manual.
        if not payload.get("report_prior"):
            return 200, "duplicate (already in Sent)"
        try:
            prior = gmail_client.prior_sent(service, dedupe_q)
        except Exception:  # noqa: BLE001
            log.exception("prior_sent lookup failed")
            prior = None
        return 200, {"sent": False, "duplicate": True, "detail": "duplicate (already in Sent)", "prior": prior}

    if _gmail_call(lambda: gmail_client.already_sent(service, dedupe_q), _sleep=_sleep):
        return _duplicate()
    now = time.time()
    with _branded_lock:
        dup = (to.lower(), subject) in _zoho_sent or (is_followup and (to.lower(), "__followup__") in _zoho_sent)
        if not dup:
            _branded_times[:] = [t for t in _branded_times if now - t < 3600]
            if len(_branded_times) >= BRANDED_MAX_PER_HOUR:
                log.warning("Branded send rate-limited (429) for %s: %d/%d in last hour",
                            to, len(_branded_times), BRANDED_MAX_PER_HOUR)
                return 429, "branded send limit reached, try later"
            _branded_times.append(now)
    if dup:
        return _duplicate()
    if zoho_configured() and not from_name:
        try:
            mid = _zoho_send(to, subject, text, html, sender, bcc=bcc or None)
            with _branded_lock:
                _zoho_sent.add((to.lower(), subject))
                if is_followup:
                    _zoho_sent.add((to.lower(), "__followup__"))
            gmail_client.record_branded_sent(
                to, subject, text, message_id=mid, source=_branded_source(payload, text))
            log.info("Branded email sent via zoho to %s from %s (id %s)", to, sender, mid)
            return 200, {"sent": True, "id": mid, "from": sender, "via": "zoho"}
        except Exception as e:  # noqa: BLE001
            if email_suppression.is_hard_reject(e):
                email_suppression.record(to, reason="rejected", error=f"{type(e).__name__}: {e}", source="zoho")
                log.warning("Branded zoho hard reject for %s (%s: %s); not falling back to gmail",
                            to, type(e).__name__, e)
                return 422, {"sent": False, "rejected": True, "detail": str(e)}
            log.warning("Branded zoho send failed (%s: %s); falling back to gmail", type(e).__name__, e)
    body = (gmail_client.build_message(to, subject, text, sender, html=html, bcc=bcc or None, from_name=from_name) if from_name
            else gmail_client.build_message(to, subject, text, sender, html=html, bcc=bcc or None))
    try:
        resp = _gmail_call(lambda: service.users().messages().send(userId="me", body=body).execute(), _sleep=_sleep)
    except Exception as e:  # noqa: BLE001
        if email_suppression.is_hard_reject(e):
            email_suppression.record(to, reason="rejected", error=f"{type(e).__name__}: {e}", source="gmail")
            log.warning("Branded gmail hard reject for %s (%s: %s)", to, type(e).__name__, e)
            return 422, {"sent": False, "rejected": True, "detail": str(e)}
        raise
    source = _branded_source(payload, text)
    # Only an explicit or detected source is logged on the Gmail path. Logging
    # every Gmail send would make same-subject team notices look like duplicates.
    if source:
        gmail_client.record_branded_sent(
            to, subject, text, message_id=(resp or {}).get("id"), source=source)
    log.info("Branded email sent via gmail to %s from %s (id %s)", to, sender, (resp or {}).get("id"))
    return 200, {"sent": True, "id": (resp or {}).get("id"), "from": sender, "via": "gmail"}




TEAM_COPY_EMAIL = "team@playmakerentertainment.com"
_APPLICANT_EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


def _valid_one_email(value):
    raw = (value or "").strip()
    if not raw or "@" not in raw or any(c in raw for c in "\r\n,; "):
        return ""
    if not _APPLICANT_EMAIL_RE.fullmatch(raw):
        return ""
    return raw.lower()


def promoter_applicant_email(payload):
    """Applicant address from a structured field or the team-notice body."""
    for key in ("applicant_email", "reply_to"):
        got = _valid_one_email(payload.get(key))
        if got:
            return got
    text = payload.get("text") or ""
    m = re.search(r"(?im)^Reply to:\s*(\S+)$", text)
    if m:
        got = _valid_one_email(m.group(1))
        if got:
            return got
    m = re.search(r"(?im)^Email:\s*(\S+)$", text)
    if m:
        got = _valid_one_email(m.group(1))
        if got:
            return got
    return ""


def should_send_promoter_welcome(payload):
    """True for new Playmaker site promoter applications only."""
    if payload.get("send_promoter_welcome") is False:
        return False
    from templates import html_emails
    subj = (payload.get("subject") or "").strip()
    # Never re-trigger on the welcome itself (including the TEST: prefix).
    if subj.lower().startswith("welcome to playmaker") or subj.lower().startswith("test: welcome to playmaker"):
        return False
    if payload.get("send_promoter_welcome") or payload.get("promoter_application"):
        return True
    return subj.lower().startswith("promoter application")


def send_promoter_welcome_email(service, applicant_email, _sleep=None):
    """Branded first-touch welcome; BCC team@; dedupe on applicant email."""
    from templates import html_emails
    email = _valid_one_email(applicant_email)
    if not email:
        return 400, "need applicant email"
    payload = {
        "to": email,
        "subject": html_emails.PROMOTER_WELCOME_SUBJECT,
        "text": html_emails.promoter_welcome_text(),
        "html": html_emails.render_promoter_welcome(),
        "dedupe_query": f'to:{email} subject:"{html_emails.PROMOTER_WELCOME_SUBJECT}"',
    }
    if email != TEAM_COPY_EMAIL:
        payload["bcc"] = TEAM_COPY_EMAIL
    return send_branded(service, payload, _sleep=_sleep)


def maybe_send_promoter_welcome(service, payload, _sleep=None):
    """If payload is a new promoter application, send the welcome once."""
    if not should_send_promoter_welcome(payload):
        return None
    email = promoter_applicant_email(payload)
    if not email:
        log.warning("Promoter application missing applicant email; welcome not sent")
        return None
    # Standing skip list: internal/test addresses and yesso_fuentes.
    local, _, domain = email.partition("@")
    if domain in {"playmakerentertainment.com", "mail.grokbot.com", "grokbot.com"} or local in {"yesso_fuentes", "yessofuentes"} or "yesso_fuentes" in email:
        log.info("Promoter welcome skipped for %s", email)
        return None
    try:
        code, result = send_promoter_welcome_email(service, email, _sleep=_sleep)
        log.info("Promoter welcome %s for %s: %s", code, email, result)
        return code, result
    except Exception:  # noqa: BLE001
        log.exception("Promoter welcome failed for %s", email)
        return None


# --- HTTP server ------------------------------------------------------------

# --- Website form intake (POST /webhooks/website) ---------------------------
# Public browser form (GuestlistGo). No secret token: CORS origin allowlist,
# honeypot, size + rate limits, strict validation. Off unless enabled.
# Same subject/layout as the playmakerentertainment.com contact-form notice so
# gmail_client.SEARCH_QUERY + parse_request pick it up unchanged.
WEBSITE_SUBJECT = "New guest list request submission"
WEBSITE_MAX_BODY = 16 * 1024
WEBSITE_VENUES = {
    "Las Vegas": {"OMNIA", "Hakkasan", "Marquee", "TAO", "JEWEL", "AYU", "Drai's After Hours",
                  "Marquee Dayclub", "TAO Beach Dayclub", "OMNIA Dayclub", "Liquid Pool Lounge",
                  "Palm Tree Beach Club", "LAVO Party Brunch",
                  # Booked by the worker (Thomas, Nov 21 2026). LIV / LIV Beach moved to
                  # Speakeasy Manager on Dec 11 2026; XS and Encore stay on urvenue.me.
                  "LIV", "LIV Beach", "XS", "Encore Beach Club", "Encore Beach Club At Night",
                  # no booking platform: PME/GuestlistGo door confirmation email +
                  # team@ "add to the <venue> list" email from the worker (Thomas, Nov 24 2026)
                  "ZOUK", "Ghostbar"},
    "Scottsdale": {"Almost Famous", "Riot House", "Cake", "El Hefe", "Maya Day Club", "Maya Night Club"},
}
# Notify-only website venues (Thomas, Nov 14 2026): accepted by intake, but the
# only action is one branded team@ email. No Gmail intake insert (so no parse,
# booking job, OMNIA/closed-night fallback, Marquee Dayclub add or guest email).
# Nov 21 2026: LIV, LIV Beach, XS and Encore moved to WEBSITE_VENUES (booked on
# urvenue.me by the worker). Nov 24 2026: ZOUK moved to WEBSITE_VENUES (guest
# confirmation email + team email from the worker, closed nights fall back);
# later the same day Ghostbar moved too ("Now next is GhostBar - Very
# similar!"). No venue is notify-only today; the path stays for future use.
WEBSITE_NOTIFY_ONLY = {
    "Las Vegas": set(),
}
WEBSITE_NOTIFY_ONLY_ALIASES = ()
# Confirmation-email-only website venues: each must be its own request.
WEBSITE_DOOR_VENUES = {"ZOUK", "Ghostbar"}


def is_notify_only(city, venue):
    return venue in WEBSITE_NOTIFY_ONLY.get(city, ())


def _website_venue_ok(city, venue):
    return venue in WEBSITE_VENUES.get(city, ()) or is_notify_only(city, venue)


WEBSITE_SOURCES = {"guestlistgo": "GuestlistGo", "playmaker": "Playmaker"}
# Playmaker site (preview + production) is always allowed next to the env list.
PLAYMAKER_ORIGINS = {"https://playmaker-web-production.up.railway.app",
                     "https://playmakerentertainment.com", "https://www.playmakerentertainment.com"}
WEBSITE_MAX_NIGHTS = 14
_web_times, _web_lock = {}, threading.Lock()


def website_enabled():
    return os.environ.get("WEBSITE_FORM_ENABLED", "").strip() == "1"


def website_origins():
    raw = (os.environ.get("ALLOWED_ORIGINS") or os.environ.get("WEBSITE_FORM_ORIGINS")
           or "https://guestlistgo.me,https://www.guestlistgo.me")
    return {o.strip().rstrip("/") for o in raw.split(",") if o.strip()} | PLAYMAKER_ORIGINS


def website_rate_ok(ip, now=None, per_ip=10, total=200):
    now = now or datetime.now(timezone.utc).timestamp()
    with _web_lock:
        for k in list(_web_times):
            _web_times[k] = [t for t in _web_times[k] if now - t < 3600]
            if not _web_times[k]:
                del _web_times[k]
        if len(_web_times.get(ip, [])) >= per_ip or sum(map(len, _web_times.values())) >= total:
            return False
        _web_times.setdefault(ip, []).append(now)
        return True


WEBSITE_VENUE_ALIASES = (
    ("omnia dayclub", "Las Vegas", "OMNIA Dayclub"),
    ("omnia nightclub", "Las Vegas", "OMNIA"),
    ("omnia", "Las Vegas", "OMNIA"),
    ("hakkasan nightclub", "Las Vegas", "Hakkasan"),
    ("hakkasan", "Las Vegas", "Hakkasan"),
    ("marquee dayclub", "Las Vegas", "Marquee Dayclub"),
    ("marquee nightclub", "Las Vegas", "Marquee"),
    ("marquee", "Las Vegas", "Marquee"),
    ("tao beach dayclub", "Las Vegas", "TAO Beach Dayclub"),
    ("tao beach", "Las Vegas", "TAO Beach Dayclub"),
    ("tao nightclub", "Las Vegas", "TAO"),
    ("tao", "Las Vegas", "TAO"),
    ("jewel nightclub", "Las Vegas", "JEWEL"),
    ("jewel", "Las Vegas", "JEWEL"),
    ("ayu dayclub", "Las Vegas", "AYU"),
    ("ayu", "Las Vegas", "AYU"),
    ("drai's after hours", "Las Vegas", "Drai's After Hours"),
    ("drais after hours", "Las Vegas", "Drai's After Hours"),
    ("drai's", "Las Vegas", "Drai's After Hours"),
    ("liquid pool lounge", "Las Vegas", "Liquid Pool Lounge"),
    ("liquid pool", "Las Vegas", "Liquid Pool Lounge"),
    ("palm tree beach club", "Las Vegas", "Palm Tree Beach Club"),
    ("palm tree beach", "Las Vegas", "Palm Tree Beach Club"),
    ("lavo party brunch", "Las Vegas", "LAVO Party Brunch"),
    ("lavo", "Las Vegas", "LAVO Party Brunch"),
    ("encore beach club at night", "Las Vegas", "Encore Beach Club At Night"),
    ("encore beach club night", "Las Vegas", "Encore Beach Club At Night"),
    ("ebc at night", "Las Vegas", "Encore Beach Club At Night"),
    ("encore at night", "Las Vegas", "Encore Beach Club At Night"),
    ("encore nightclub", "Las Vegas", "Encore Beach Club At Night"),
    ("encore beach club", "Las Vegas", "Encore Beach Club"),
    ("encore dayclub", "Las Vegas", "Encore Beach Club"),
    ("encore beach", "Las Vegas", "Encore Beach Club"),
    ("encore", "Las Vegas", "Encore Beach Club"),
    ("ebc", "Las Vegas", "Encore Beach Club"),
    ("liv beach", "Las Vegas", "LIV Beach"),
    ("liv dayclub", "Las Vegas", "LIV Beach"),
    ("liv nightclub", "Las Vegas", "LIV"),
    ("liv las vegas", "Las Vegas", "LIV"),
    ("liv", "Las Vegas", "LIV"),
    ("zouk nightclub", "Las Vegas", "ZOUK"),
    ("zouk", "Las Vegas", "ZOUK"),
    ("ghostbar rooftop lounge", "Las Vegas", "Ghostbar"),
    ("ghost bar rooftop lounge", "Las Vegas", "Ghostbar"),
    ("ghostbar", "Las Vegas", "Ghostbar"),
    ("ghost bar", "Las Vegas", "Ghostbar"),
    ("xs nightclub", "Las Vegas", "XS"),
    ("xs", "Las Vegas", "XS"),
    ("almost famous", "Scottsdale", "Almost Famous"),
    ("riot house", "Scottsdale", "Riot House"),
    ("cake nightclub", "Scottsdale", "Cake"),
    ("cake", "Scottsdale", "Cake"),
    ("el hefe", "Scottsdale", "El Hefe"),
    ("maya day + nightclub", "Scottsdale", "Maya Day Club"),
    ("maya day club", "Scottsdale", "Maya Day Club"),
    ("maya dayclub", "Scottsdale", "Maya Day Club"),
    ("maya night club", "Scottsdale", "Maya Night Club"),
    ("maya nightclub", "Scottsdale", "Maya Night Club"),
    ("maya", "Scottsdale", "Maya Day Club"),
)


def _match_website_venue(raw_text):
    low = str(raw_text or "").strip().lower()
    if not low:
        return None, None
    for alias, v_city, canonical in WEBSITE_VENUE_ALIASES:
        if low == alias:
            return v_city, canonical
    prio = re.search(r"(?:priority|only)\s*:\s*([a-z0-9' +]+?)(?:\s*\(|,|;|\.|$)", low, re.I)
    if prio:
        p_low = prio.group(1).strip().lower()
        for alias, v_city, canonical in WEBSITE_VENUE_ALIASES:
            if p_low == alias or alias in p_low:
                return v_city, canonical
    best = None
    best_idx = 10**9
    for alias, v_city, canonical in WEBSITE_VENUE_ALIASES:
        m = re.search(r"(?:^|[^a-z0-9])" + re.escape(alias) + r"(?:[^a-z0-9]|$)", low, re.I)
        if m and m.start() < best_idx:
            best_idx = m.start()
            best = (v_city, canonical)
    if best:
        return best
    # Notify-only venues: only when no bookable venue is named (existing behavior unchanged).
    for alias, v_city, canonical in WEBSITE_NOTIFY_ONLY_ALIASES:
        if low == alias or (prio and prio.group(1).strip().lower() == alias):
            return v_city, canonical
    for alias, v_city, canonical in WEBSITE_NOTIFY_ONLY_ALIASES:
        m = re.search(r"(?:^|[^a-z0-9])" + re.escape(alias) + r"(?:[^a-z0-9]|$)", low, re.I)
        if m and m.start() < best_idx:
            best_idx = m.start()
            best = (v_city, canonical)
    return best or (None, None)


def _parse_kv_lines(text):
    out = {}
    for line in str(text or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            k = k.strip().lower()
            if k and k not in out:
                out[k] = v.strip()
    return out


def _branded_guestlist_subject_and_dedupe(to, subject, text, payload):
    if payload.get("dedupe_query"):
        return subject, str(payload["dedupe_query"])
    kv = _parse_kv_lines(text)
    g_name = kv.get("full name") or ""
    g_email = (kv.get("email") or "").lower()
    g_start = kv.get("visit start date") or ""
    g_venue = kv.get("requested venues") or ""
    _, canon_venue = _match_website_venue(g_venue)
    if subject.strip().lower() in (WEBSITE_SUBJECT.lower(), f"{WEBSITE_SUBJECT.lower()} - guestlistgo"):
        brand = "GuestlistGo" if "guestlistgo" in subject.lower() else "Playmaker"
        parts = [WEBSITE_SUBJECT, "-", brand]
        if canon_venue:
            parts.append(canon_venue)
        if g_start:
            parts.append(g_start)
        if g_name or g_email:
            parts.append(f"({g_name or g_email})")
        if len(parts) > 3:
            subject = " ".join(parts)
    if g_email or g_start:
        terms = [f"to:{to}", f'subject:"{WEBSITE_SUBJECT}"']
        if g_email:
            terms.append(f'"{g_email}"')
        if g_start:
            terms.append(f'"{g_start}"')
        return subject, " ".join(terms)
    return subject, f'to:{to} subject:"{subject}"'


def normalize_website_payload(p):
    """Normalize Airo / server-to-server guest list payloads into canonical /webhooks/website fields."""
    if not isinstance(p, dict):
        return {}
    out = dict(p)
    conv = p.get("conversation") if isinstance(p.get("conversation"), dict) else {}
    d = conv.get("data") if isinstance(conv.get("data"), dict) else {}
    u = p.get("user") if isinstance(p.get("user"), dict) else {}
    msgs = conv.get("messages_attributes") if isinstance(conv.get("messages_attributes"), list) else []
    body_text = msgs[0].get("body", "") if msgs and isinstance(msgs[0], dict) else ""
    bf = _parse_kv_lines(body_text)

    orig_page = str(p.get("originatingPage") or p.get("originating_page") or d.get("Originating Page") or bf.get("originating page") or "").strip()
    if "source" not in p or p.get("source") is None or str(p.get("source")).strip() == "":
        promo_hint = f"{p.get('promoter') or ''} {d.get('Promoter First Name') or ''} {orig_page}"
        out["source"] = "guestlistgo" if re.search(r"guestlist\s*go", promo_hint, re.I) else "playmaker"

    if "first_name" not in p and "last_name" not in p:
        first = str(p.get("firstName") or d.get("First Name") or "").strip()
        last = str(p.get("lastName") or d.get("Last Name") or "").strip()
        if not first:
            full = str(p.get("name") or u.get("name") or d.get("Full Name") or bf.get("full name") or "").strip()
            parts = full.split()
            if parts:
                first = parts[0]
                last = " ".join(parts[1:]) if len(parts) > 1 else "-"
        elif not last:
            last = "-"
        out["first_name"] = first
        out["last_name"] = last

    if not out.get("email"):
        out["email"] = p.get("email") or u.get("email") or d.get("Email") or d.get("email") or bf.get("email") or ""
    if not out.get("phone"):
        out["phone"] = p.get("phone") or d.get("Phone") or d.get("phone") or u.get("phone") or bf.get("phone") or ""

    if "date" not in p or not str(p.get("date") or "").strip():
        dates_val = p.get("dates")
        d_start, d_end = "", ""
        if isinstance(dates_val, list) and dates_val:
            d_start, d_end = str(dates_val[0]).strip(), str(dates_val[-1]).strip()
        elif isinstance(dates_val, str) and dates_val.strip():
            iso = re.findall(r"\d{4}-\d{2}-\d{2}", dates_val)
            if iso:
                d_start, d_end = iso[0], iso[-1]
            else:
                 d_start = dates_val.strip()
        out["date"] = str(p.get("start_date") or p.get("startDate") or p.get("visitStartDate") or d.get("Visit Start Date") or d_start or bf.get("visit start date") or "").strip()
        if ("end_date" not in p or not str(p.get("end_date") or "").strip()) and d_end:
            out["end_date"] = d_end
    if "end_date" not in out or not str(out.get("end_date") or "").strip():
        end_candidate = str(p.get("endDate") or p.get("visitEndDate") or d.get("Visit End Date") or bf.get("visit end date") or "").strip()
        if end_candidate:
            out["end_date"] = end_candidate

    if "women" not in p:
        for k in ("females", "girls", "femaleGuests", "female_guests"):
            if p.get(k) is not None:
                out["women"] = p.get(k)
                break
        else:
            if d.get("Female Guests") is not None:
                out["women"] = d.get("Female Guests")
            elif bf.get("female guests") is not None:
                out["women"] = bf.get("female guests")
    if "men" not in p:
        for k in ("males", "guys", "maleGuests", "male_guests"):
            if p.get(k) is not None:
                out["men"] = p.get(k)
                break
        else:
            if d.get("Male Guests") is not None:
                out["men"] = d.get("Male Guests")
            elif bf.get("male guests") is not None:
                out["men"] = bf.get("male guests")

    if "promoter" not in p or not str(p.get("promoter") or "").strip():
        pf = str(p.get("promoterFirstName") or p.get("promoter_first_name") or d.get("Promoter First Name") or bf.get("promoter first name") or "").strip()
        pl = str(p.get("promoterLastName") or p.get("promoter_last_name") or d.get("Promoter Last Name") or bf.get("promoter last name") or "").strip()
        if pf or pl:
            out["promoter"] = f"{pf} {pl}".strip()

    plan_val = next((p.get(k) for k in ("nights", "itinerary", "nightly_plan", "plan") if p.get(k)), None)
    if plan_val is None and bf.get("nightly plan"):
        plan_val = bf.get("nightly plan")
    if plan_val is not None:
        out["plan"] = plan_val
    for key, alts, label in (("promoter_email", ("promoterEmail",), "promoter email"),
                             ("promoter_phone", ("promoterPhone",), "promoter phone")):
        if not str(out.get(key) or "").strip():
            val = next((p.get(a) for a in alts if p.get(a)), None) or d.get(label.title()) or bf.get(label) or ""
            if val:
                out[key] = val

    raw_venue = p.get("venue") if "venue" in p else (p.get("venues") if "venues" in p else (d.get("Venues") or bf.get("requested venues") or ""))
    if isinstance(raw_venue, list):
        raw_venue = ", ".join(str(x).strip() for x in raw_venue if str(x).strip())
    raw_venue = str(raw_venue or "").strip()

    explicit_city = str(p.get("city") or d.get("City") or "").strip()
    if explicit_city in WEBSITE_VENUES and _website_venue_ok(explicit_city, raw_venue):
        out["city"] = explicit_city
        out["venue"] = raw_venue
    elif explicit_city and explicit_city not in WEBSITE_VENUES:
        out["city"] = explicit_city
        out["venue"] = raw_venue
    else:
        matched_city, matched_venue = _match_website_venue(raw_venue)
        is_open_pref = bool(re.search(r"open to (?:all |other )?venues|any venue|all venues", raw_venue, re.I)) or ("venue" not in p and not raw_venue)
        city = explicit_city or ("Scottsdale" if ("scottsdale" in raw_venue.lower() or matched_city == "Scottsdale") else "Las Vegas")
        if matched_venue and _website_venue_ok(city, matched_venue):
            out["city"] = city
            out["venue"] = matched_venue
        elif is_open_pref and city in WEBSITE_VENUES:
            out["city"] = city
            out["venue"] = "Almost Famous" if city == "Scottsdale" else "OMNIA"
        else:
            out["city"] = city
            out["venue"] = raw_venue

    notes = str(p.get("notes") or p.get("comments") or d.get("Additional Comments") or bf.get("additional comments") or "").strip()
    zip_code = str(p.get("zip") or p.get("zipCode") or p.get("zip_code") or d.get("ZIP Code") or bf.get("zip code") or "").strip()
    extra_notes = [notes] if notes else []
    if raw_venue and raw_venue.lower() != str(out.get("venue") or "").lower() and raw_venue.lower() not in notes.lower():
        extra_notes.append(f"Venues: {raw_venue}")
    if orig_page and "partyeveryday" in orig_page.lower() and "partyeveryday" not in notes.lower():
        extra_notes.append(f"Origin: {orig_page}")
    if zip_code and zip_code not in notes:
        extra_notes.append(f"ZIP: {zip_code}")
    if extra_notes:
        out["notes"] = " | ".join(extra_notes)[:500]

    if not out.get("ref"):
        ref_val = str(d.get("Ref") or bf.get("ref") or "").strip()
        if not ref_val:
            m_alert = re.search(r"alert\s*#([A-Za-z0-9_-]+)", f"{out.get('notes') or ''} {body_text}", re.I)
            if m_alert:
                ref_val = f"ped-{m_alert.group(1)}"
        if ref_val:
            out["ref"] = ref_val

    if "age_21_confirmed" not in p:
        auth_val = str(d.get("Authorization Accepted") or p.get("authorizationAccepted") or bf.get("authorization accepted") or "YES").strip().upper()
        out["age_21_confirmed"] = auth_val in ("YES", "TRUE", "1")

    return out


def validate_website(p):
    """Returns (clean_dict, None) or (None, error)."""
    p = normalize_website_payload(p)
    g = lambda k, n=200: str(p.get(k) or "").strip()[:n]
    src = g("source", 40).lower()
    if src not in WEBSITE_SOURCES:
        return None, "unknown source"
    plan, plan_err = _website_plan(p)
    if plan_err:
        return None, plan_err
    if plan:
        # The whole trip is one submission: range = first..last planned date,
        # first planned venue stands in for the single-venue fields.
        p = dict(p, venue=plan[min(plan)][0], city=p.get("city") or _plan_city(plan))
        if not str(p.get("date") or "").strip():
            p["date"] = min(plan)
        if not str(p.get("end_date") or "").strip():
            p["end_date"] = max(plan)
    first, last, email, city, venue, date = g("first_name", 60), g("last_name", 60), g("email", 120).lower(), g("city"), g("venue"), g("date", 10)
    phone = re.sub(r"[^\d+]", "", g("phone", 30))
    if not (first and last):
        return None, "name required"
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]{2,}", email):
        return None, "bad email"
    if not 10 <= len(re.sub(r"\D", "", phone)) <= 15:
        return None, "bad phone"
    if not _website_venue_ok(city, venue):
        return None, "bad city/venue"
    try:
        night = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        return None, "bad date"
    today = datetime.now(VEGAS).date()
    if not today <= night <= today + timedelta(days=90):
        return None, "date out of range"
    end = night
    if g("end_date", 10):
        try:
            end = datetime.strptime(g("end_date", 10), "%Y-%m-%d").date()
        except ValueError:
            return None, "bad end date"
        if not night <= end <= today + timedelta(days=90) or (end - night).days >= WEBSITE_MAX_NIGHTS:
            return None, "end date out of range"
    if plan:
        if min(plan) < night.isoformat() or max(plan) > end.isoformat():
            return None, "nightly plan outside the date range"
        cities = {c for c, vs in WEBSITE_VENUES.items() for v in plan_venues_list(plan) if v in vs}
        if len(cities) != 1 or city not in cities:
            return None, "nightly plan venues must all be in one city"
    try:
        women, men = int(p.get("women") or 0), int(p.get("men") or 0)
    except (TypeError, ValueError):
        return None, "bad party"
    if not (0 <= women <= 30 and 0 <= men <= 30 and women + men >= 1):
        return None, "bad party"
    if p.get("age_21_confirmed") is not True:
        return None, "21+ not confirmed"
    promo = re.sub(r"\s+", " ", re.sub(r"[^\w .'&-]", "", g("promoter", 60))).strip()
    if src != "playmaker" or promo.lower().replace(" ", "") == "guestlistgo":
        promo = ""  # GuestlistGo keeps its fixed promoter; never let a guest pick the GuestlistGo brand
    promo_email = g("promoter_email", 120).lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]{2,}", promo_email):
        promo_email = ""
    promo_phone = re.sub(r"[^\d+]", "", g("promoter_phone", 30))
    if not 10 <= len(re.sub(r"\D", "", promo_phone)) <= 15:
        promo_phone = ""
    if src != "playmaker":
        promo_email = promo_phone = ""  # GuestlistGo has no guest-picked promoter
    ig = re.sub(r"^@", "", g("instagram", 31))
    if ig and not re.fullmatch(r"[A-Za-z0-9._]{1,30}", ig):
        ig = ""
    full_name = first if last == "-" else f"{first} {last}"
    return {"source": src, "promoter": WEBSITE_SOURCES[src], "first_name": first, "last_name": last,
            "name": full_name, "email": email, "phone": phone, "city": city, "venue": venue,
            "event": f"{venue} | Guest List", "night": night, "end": end, "women": women, "men": men,
            "party": women + men, "instagram": ig, "promoter_name": promo, "notes": g("notes", 500),
            "promoter_email": promo_email, "promoter_phone": promo_phone,
            "ref": re.sub(r"[^\w-]", "", g("ref", 40)),
            "plan": plan, "venues": plan_venues_list(plan) if plan else [venue]}, None


def plan_venues_list(plan):
    import request_plan
    return request_plan.plan_venues(plan)


def _plan_city(plan):
    for c, vs in WEBSITE_VENUES.items():
        if all(v in vs for v in plan_venues_list(plan)):
            return c
    return ""


def _website_plan(p):
    """Nightly plan for a multi-night / multi-venue request -> ({iso: [website
    venue names]}, None) or ({}, error). Thomas (Nov 19 2026): a date-range
    request is ONE submission and ONE confirmation, not one per venue/night."""
    import request_plan
    value = p.get("plan")
    if value in (None, "", [], {}):
        return {}, None
    try:
        plan = request_plan.parse_plan(value, normalize=False)
    except ValueError as exc:
        return {}, f"bad nightly plan ({exc})"
    out = {}
    for day, names in plan.items():
        for name in names:
            canon = name if any(name in vs for vs in WEBSITE_VENUES.values()) else _match_website_venue(name)[1]
            if not canon or not any(canon in vs for vs in WEBSITE_VENUES.values()):
                if canon and any(is_notify_only(c, canon) for c in WEBSITE_NOTIFY_ONLY):
                    return {}, "notify-only venues must be their own request"
                return {}, "bad nightly plan venue"
            if canon not in out.setdefault(day, []):
                out[day].append(canon)
    if len(out) > WEBSITE_MAX_NIGHTS:
        return {}, "nightly plan too long"
    names = {v for vs in out.values() for v in vs}
    # Multi-club website requests (Dec 30 2026) may include ZOUK / Ghostbar next
    # to other clubs. They are accepted here and split into their own request
    # by _split_website_groups before delivery, so each door venue still gets
    # its own door confirmation.
    return out, None


def _promoter_lines(c):
    """Playmaker: the guest's optional promoter, split like the Airo form
    (first word / rest). Blank stays blank (no promoter)."""
    parts = (c.get("promoter_name") or "").split(" ", 1)
    return [f"Promoter first name: {parts[0]}", f"Promoter last name: {parts[1] if len(parts) > 1 else ''}",
            *_promoter_contact_lines(c)]


def _promoter_contact_lines(c):
    """Promoter's own contact fields, only when the form sent them (the
    promoter's details, never the guest's phone)."""
    return ([f"Promoter email: {c['promoter_email']}"] if c.get("promoter_email") else []) + \
        ([f"Promoter phone: {c['promoter_phone']}"] if c.get("promoter_phone") else [])


def promoter_label(c):
    """Who the guest named as their promoter (GuestlistGo keeps its brand)."""
    if c.get("source") != "playmaker":
        return c.get("promoter") or "Not provided"
    return c.get("promoter_name") or "Not provided"


def to_website_text(c):
    """Mirror of the playmakerentertainment.com contact-form notice
    (tests/fixtures/new_form.txt). GuestlistGo: Promoter = GuestlistGo plus a
    Source line so Amy brands the guest side as GuestlistGo. Playmaker: no
    promoter, Source: playmaker (dropped by the parser), so Amy treats it
    exactly like a playmakerentertainment.com notice (Playmaker branding)."""
    night, end = c["night"].isoformat(), c.get("end", c["night"]).isoformat()
    comments = c["notes"]
    if c["instagram"]:
        comments = (comments + " | " if comments else "") + "Instagram: @" + c["instagram"]
    pm = c["source"] == "playmaker"
    site = "playmakerentertainment.com" if pm else "guestlistgo.me"
    return "\n".join([
        f" has received a new message -", "", f"From: {c['name']}", "", f"Email: {c['email']}", "",
        f"Submitted From: {site}", "", "---", "",
        "Message: New guest list request submission", "",
        f"Full name: {c['name']}", f"Email: {c['email']}", f"Phone: {c['phone']}", "ZIP code:",
        f"Visit start date: {night}", f"Visit end date: {end}",
        f"Requested venues: {', '.join(c.get('venues') or [c['venue']])}",
        *([f"Nightly plan: {_format_plan(c['plan'])}"] if c.get("plan") else []),
        f"Female guests: {c['women']}", f"Male guests: {c['men']}",
        *(_promoter_lines(c) if pm else [f"Promoter first name: {c['promoter']}", "Promoter last name:"]),
        f"Additional comments: {comments.replace(chr(10), ' ')}",
        "Authorization accepted: YES",
        f"Originating page: {c['promoter']} {c['city']} ({c['venue']})",
        f"Source: {c['source']}", f"Ref: {c['ref']}",
        f"Submission date and time: {datetime.now(VEGAS).strftime('%m/%d/%Y, %I:%M:%S %p')} PT",
        "", "---", "", f"This message came from the {c['promoter']} website form ({site})",
    ])


WEBSITE_RETRY_DELAYS = (1.0, 2.0, 4.0)


def pending_dir():
    """Where website sign-ups wait when Gmail is rate limited. Set
    AMY_PENDING_DIR to a Railway volume path so they survive redeploys."""
    d = os.environ.get("AMY_PENDING_DIR") or ("/data/pending" if os.path.isdir("/data") else
                                              os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "pending"))
    os.makedirs(d, exist_ok=True)
    return d


def _pending_name(key):
    return re.sub(r"[^\w.-]", "_", "-".join(key))[:200] + ".json"


def _delivered_path():
    return os.path.join(pending_dir(), "delivered.txt")


def _delivered(key):
    try:
        with open(_delivered_path()) as fh:
            return "|".join(key) in {line.strip() for line in fh}
    except FileNotFoundError:
        return False


def _mark_delivered(key):
    with open(_delivered_path(), "a") as fh:
        fh.write("|".join(key) + "\n")


def _format_plan(plan):
    import request_plan
    return request_plan.format_plan(plan)


def _venue_label(clean):
    """Subject label: the venue, or 'Hakkasan +3' for a multi-venue trip."""
    venues = clean.get("venues") or [clean["venue"]]
    return clean["venue"] if len(venues) <= 1 else f"{venues[0]} +{len(venues) - 1}"


def _website_key(clean):
    venue = clean["venue"]
    if clean.get("plan"):
        venue = _format_plan(clean["plan"])
    return ("web", clean["ref"] or clean["email"], clean["night"].isoformat(), clean["end"].isoformat(), venue)


def _deliver_website(intake, clean):
    msg = EmailMessage()
    msg["To"] = intake.intake_email
    msg["From"] = intake.intake_email
    msg["Subject"] = f"{WEBSITE_SUBJECT} - {clean['promoter']} {_venue_label(clean)} {clean['night'].isoformat()}"
    msg.set_content(to_website_text(clean))
    import base64
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    intake.service().users().messages().insert(
        userId="me", body={"raw": raw, "labelIds": ["INBOX", "UNREAD"]}).execute()
    key = _website_key(clean)
    intake._seen.add(key)
    try:
        _mark_delivered(key)
    except OSError:
        log.exception("Website form: could not record delivered %s", key)
    notify_team_website(intake.service(), clean, msg["Subject"])
    if callable(getattr(intake, "on_accept", None)):
        try:
            intake.on_accept()
        except Exception:
            log.exception("on_accept callback failed")


def _accept_website_clean(intake, clean, payload, _sleep):
    """Deliver one validated (possibly split) website request. Caller holds intake._lock."""
    import gmail_client
    key = _website_key(clean)
    if key in intake._seen:
        return 200, "duplicate (this run)"
    if intake.dry_run:
        intake._seen.add(key)
        log.info("[dry run] would add website signup %s:\n%s", key, to_website_text(clean))
        return 200, "dry run"
    if _delivered(key):
        intake._seen.add(key)
        return 200, "duplicate"
    path = os.path.join(pending_dir(), _pending_name(key))
    if os.path.exists(path):
        return 200, "queued (pending)"
    for i, delay in enumerate((0.0,) + WEBSITE_RETRY_DELAYS):
        if delay:
            _sleep(delay)
        try:
            _deliver_website(intake, clean)
            return 200, "queued"
        except Exception as e:
            if not gmail_client.is_rate_limited(e):
                raise
            log.warning("Website form: Gmail rate limited (%d/%d) for %s", i + 1, len(WEBSITE_RETRY_DELAYS) + 1, key)
    with open(path + ".tmp", "w") as fh:
        json.dump({"key": list(key), "payload": payload, "saved": datetime.now(timezone.utc).isoformat(),
                   "clean_ref": clean.get("ref") or ""}, fh)
    os.replace(path + ".tmp", path)
    log.warning("Website form: saved %s for retry (Gmail rate limited)", key)
    return 200, "queued (pending)"


def _combine_results(results):
    """One HTTP answer for a request delivered as several group requests."""
    if len(results) == 1:
        return results[0]
    codes = [c for c, _ in results]
    texts = [t for _, t in results]
    if any(t == "queued" for t in texts):
        return 200, "queued"
    if any("pending" in t for t in texts):
        return 200, "queued (pending)"
    return max(codes), texts[0]


def accept_website(intake, payload, _sleep=None):
    import time
    _sleep = _sleep or time.sleep
    clean, err = validate_website(payload)
    if err:
        return 400, err
    if is_notify_only(clean["city"], clean["venue"]):
        return notify_only_website(intake, clean)
    import queue_service
    receipt = None
    if queue_service.enabled() and not intake.dry_run:
        receipt = queue_service.persist_intake("website", payload)

    def _result(code, text):
        if receipt:
            queue_service.finish_intake(receipt, code, text)
        return code, text
    with intake._lock:
        fp = _multi_club_copy_key(clean, payload)
        if fp and (_copy_seen(fp) or _pending_has_copy(fp)):
            log.info("Website form: multi-club copy %s already received; not queued again", clean.get("ref"))
            return _result(200, "duplicate (multi-club copy)")
        parts = _split_website_groups(clean)
        results = [_accept_website_clean(intake, part, payload, _sleep) for part in parts]
        if fp and any(c < 300 for c, _ in results):
            _mark_copy(fp)
        return _result(*_combine_results(results))


NON_PENDING_FILES = {"jobs.json"}
_warned_pending = set()


def _restore_jobs_ledger(d):
    """One-time repair: build 36d3def moved the job ledger to jobs.json.bad.
    Merge it back into jobs.json (rows written since then win)."""
    bad = os.path.join(d, "jobs.json.bad")
    if not os.path.exists(bad):
        return
    try:
        import job_tracker
        with open(bad) as fh:
            old = json.load(fh)
        with job_tracker._lock:
            rows = job_tracker._load()
            merged = dict(old if isinstance(old, dict) else {}, **rows)
            job_tracker._save(merged)
        os.remove(bad)
        log.warning("Job ledger: restored %d row(s) from jobs.json.bad", len(merged))
    except Exception:
        log.exception("Job ledger: restore from jobs.json.bad failed")


def retry_pending_website(intake):
    """Deliver sign-ups saved while Gmail was rate limited. Dedupe-safe:
    a key (pm- ref + night + venue) already delivered is just cleared.
    Returns (delivered, left)."""
    import gmail_client
    done = left = 0
    d = pending_dir()
    _restore_jobs_ledger(d)
    for name in sorted(os.listdir(d)):
        # jobs.json is job_tracker's ledger, not a pending sign-up: it was the
        # source of the every-minute KeyError 'payload'.
        if not name.endswith(".json") or name in NON_PENDING_FILES:
            continue
        path = os.path.join(d, name)
        with intake._lock:
            try:
                with open(path) as fh:
                    item = json.load(fh)
                raw = item.get("payload") if isinstance(item, dict) else None
                if not isinstance(raw, dict):
                    # Not a pending sign-up (no "payload"): log once per file and
                    # skip it, leaving it in place.
                    if name not in _warned_pending:
                        _warned_pending.add(name)
                        log.warning("Website form: %s in pending dir has no 'payload'; skipping", name)
                    continue
                clean, err = validate_website(raw)
                if err:
                    log.error("Website form: dropping invalid pending %s: %s", name, err)
                    os.remove(path)
                    continue
                parts = _split_website_groups(clean)
                want = item.get("clean_ref")
                if len(parts) > 1 and want is not None:
                    parts = [c for c in parts if (c.get("ref") or "") == want] or parts
                keys = [_website_key(c) for c in parts]
                if all(k in intake._seen or _delivered(k) for k in keys):
                    os.remove(path)
                    continue
                for c, k in zip(parts, keys):
                    if not (k in intake._seen or _delivered(k)):
                        _deliver_website(intake, c)
                os.remove(path)
                done += 1
                log.info("Website form: delivered pending %s", keys)
            except Exception as e:
                left += 1
                if gmail_client.is_rate_limited(e):
                    log.warning("Website form: still rate limited; %s waits for next cycle", name)
                    break
                log.exception("Website form: pending %s failed", name)
    return done, left


def notify_only_text(clean):
    """Team notice for a notify-only venue: no phone number (team rule)."""
    night, end = clean["night"].isoformat(), clean.get("end", clean["night"]).isoformat()
    when = night if end == night else f"{night} to {end}"
    return "\n".join([
        "Website guest list sign-up (notify only: no booking, no guest email sent).",
        "",
        f"Guest: {clean['name']}",
        f"Email: {clean['email']}",
        f"Venue: {clean['venue']}",
        f"Date: {when}",
        f"Female guests: {clean['women']}",
        f"Male guests: {clean['men']}",
        f"Promoter: {promoter_label(clean)}",
        *_promoter_contact_lines(clean),
        f"Source: {clean['source']}",
        f"Ref: {clean['ref'] or '-'}",
        "",
        "Handle this request manually with the venue.",
    ])


def notify_only_subject(clean):
    # Must not match gmail_client.SEARCH_QUERY phrases, so Amy never parses it as a request.
    return f"Notify-only website signup: {clean['venue']} {clean['night'].isoformat()} - {clean['name']}"


def notify_only_website(intake, clean):
    """Notify-only venue: one branded email to team@ from info@ and nothing else."""
    from config import rules
    import html as _html
    key = _website_key(clean)
    with intake._lock:
        if key in intake._seen:
            return 200, "duplicate (this run)"
        if intake.dry_run:
            intake._seen.add(key)
            log.info("[dry run] would send notify-only team email %s:\n%s", key, notify_only_text(clean))
            return 200, "dry run (notify only)"
        if _delivered(key):
            intake._seen.add(key)
            return 200, "duplicate"
        text = notify_only_text(clean)
        body = "<br>".join(_html.escape(line) for line in text.split("\n"))
        subject = notify_only_subject(clean)
        tag = clean["ref"] or re.sub(r"[^\w-]", "", clean["email"])
        code, result = send_branded(intake.service(), {
            "to": rules.PLAYMAKER_EMAIL, "subject": subject, "text": text,
            "html": f"<div style=\"font-family:Arial,sans-serif;font-size:15px;line-height:1.5\">{body}</div>",
            "dedupe_query": f'to:{rules.PLAYMAKER_EMAIL} subject:"{subject}" "Ref: {tag}"'})
        if code != 200:
            log.error("Website form: notify-only team email failed for %s: %s %s", key, code, result)
            return 503, "could not notify team, try again"
        intake._seen.add(key)
        try:
            _mark_delivered(key)
        except OSError:
            log.exception("Website form: could not record delivered %s", key)
        log.info("Website form: notify-only %s -> team email (%s)", key, result)
        return 200, "team notified"


def notify_team_website(service, clean, subject):
    """Also send the same notice to the team inbox (team@playmakerentertainment.com)
    via Amy's normal send path. Best effort: a failure here never breaks intake."""
    # Always notify team@ immediately, even in queue mode (Thomas, Nov 9 2026).
    import gmail_client
    from config import rules
    tag = clean["ref"] or re.sub(r"[^\w-]", "", clean["email"])
    try:
        return gmail_client.send_once(
            service, (f"pm-web-{tag}-{clean['night'].isoformat()}@playmakerentertainment.com" if clean["source"] == "playmaker"
             else f"gg-web-{tag}-{clean['night'].isoformat()}@guestlistgo.me"), rules.PLAYMAKER_EMAIL,
            subject, to_website_text(clean), sender=rules.SENDER_EMAIL,
            dedupe_query=f'to:{rules.PLAYMAKER_EMAIL} subject:"{subject}" "Ref: {tag}"')
    except Exception:
        log.exception("Website form: team email to %s failed", rules.PLAYMAKER_EMAIL)
        return False


def make_handler(intake, store=None):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, ctype, data, headers=None):
            data = data.encode() if isinstance(data, str) else data
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def _newsletter_click(self, action, source):
            q = parse_qs(urlparse(self.path).query)
            email = (q.get("e") or [""])[0].strip().lower()
            name = (q.get("n") or [""])[0][:120]
            sig = (q.get("t") or [""])[0]
            if not newsletter.verify(email, action, sig):
                return self._send(400, "text/html; charset=utf-8", newsletter.page("invalid"))
            status = newsletter.ACTIONS[action]
            if store is None:
                return self._send(503, "text/html; charset=utf-8", newsletter.page("invalid"))
            try:
                store.record(email, name, status, source)
            except Exception:
                log.exception("Newsletter %s failed for %s", action, email)
                return self._send(502, "text/html; charset=utf-8", newsletter.page("invalid"))
            self._send(200, "text/html; charset=utf-8", newsletter.page(status, name))

        def _newsletter_export(self):
            headers = {k.lower(): v for k, v in self.headers.items()}
            if not branded_token_ok(headers):
                return self._reply(401, "unauthorized")
            if store is None:
                return self._reply(503, "store unavailable")
            fmt = (parse_qs(urlparse(self.path).query).get("format") or ["json"])[0].lower()
            try:
                ctype, body = newsletter.export(store.all(refresh=True), "csv" if fmt == "csv" else "json")
            except Exception:
                log.exception("Newsletter export failed")
                return self._reply(502, "export failed")
            self._send(200, ctype, body)

        def _brand_logo(self):
            try:
                with open(PLAYMAKER_LETTERING_FILE, "rb") as fh:
                    data = fh.read()
            except OSError:
                return self._reply(404, "not found")
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            # Email clients fetch this once and cache it. A new filename ships a new mark.
            self.send_header("Cache-Control", "public, max-age=604800")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)

        def _reply(self, code, text):
            data = json.dumps({"result": text}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):  # keep tokens in query strings out of logs
            log.info("%s %s", self.command, urlparse(self.path).path)

        def do_GET(self):
            path = urlparse(self.path).path.rstrip("/")
            if path == "/dashboard":
                import queue_dashboard
                code, ctype, body, extra = queue_dashboard.handle("GET", self.path, self.headers)
                return self._send(code, ctype, body, extra)
            if path.startswith("/queue/"):
                import queue_service
                code, result = queue_service.handle("GET", self.path, self.headers, None)
                return self._send(code, "application/json", json.dumps(result).encode())
            if path == "/healthz":
                return self._reply(200, "ok")
            if path == "/newsletter/optin":
                return self._newsletter_click("optin", "follow_up_email")
            if path == "/unsubscribe":
                return self._newsletter_click("unsubscribe", "follow_up_email")
            if path == "/newsletter/export":
                return self._newsletter_export()
            if path == PLAYMAKER_LETTERING_PATH:
                return self._brand_logo()
            self._reply(404, "not found")

        def _send_branded(self):
            headers = {k.lower(): v for k, v in self.headers.items()}
            if not branded_token_ok(headers):
                return self._reply(401, "unauthorized")
            if intake.dry_run:
                return self._reply(503, "dry run: not sending")
            length = int(headers.get("content-length") or 0)
            if length <= 0 or length > 1_000_000:
                return self._reply(400, "bad body")
            try:
                payload = json.loads(self.rfile.read(length).decode())
                if not isinstance(payload, dict):
                    raise ValueError("not an object")
            except ValueError:
                return self._reply(400, "bad json")
            if payload.get("marketing") and store is not None:
                try:
                    if store.is_opted_out(payload.get("to") or ""):
                        return self._reply(200, {"sent": False, "suppressed": "unsubscribed"})
                except Exception:
                    log.exception("Opt-out check failed")
                    return self._reply(502, "opt-out check failed")
            try:
                subj = (payload.get("subject") or "").strip()
                if subj.lower().startswith(WEBSITE_SUBJECT.lower()) and hasattr(intake, "_lock"):
                    kv = _parse_kv_lines(payload.get("text") or "")
                    if kv.get("full name") and kv.get("email") and kv.get("visit start date"):
                        try:
                            accept_website(intake, {
                                "name": kv.get("full name"),
                                "email": kv.get("email"),
                                "phone": kv.get("phone") or "0000000000",
                                "zip": kv.get("zip code") or "",
                                "date": kv.get("visit start date"),
                                "end_date": kv.get("visit end date") or kv.get("visit start date"),
                                "venues": kv.get("requested venues") or "OMNIA",
                                "females": kv.get("female guests") or 0,
                                "males": kv.get("male guests") or 0,
                                "promoterFirstName": kv.get("promoter first name") or "",
                                "promoterLastName": kv.get("promoter last name") or "",
                                "comments": kv.get("additional comments") or "",
                                "originatingPage": kv.get("originating page") or "",
                                "ref": kv.get("ref") or "",
                            })
                        except Exception:
                            log.exception("Branded guest-list intake bridge failed")
                code, result = send_branded(intake.service(), payload)
                if code == 200:
                    welcome = maybe_send_promoter_welcome(intake.service(), payload)
                    if welcome and isinstance(result, dict):
                        result = {**result, "promoter_welcome": {"status": welcome[0], "result": welcome[1]}}
            except Exception:
                log.exception("Branded send failed")
                return self._reply(502, "send failed")
            self._reply(code, result)

        def _cors(self):
            origin = (self.headers.get("Origin") or "").rstrip("/")
            return origin if origin in website_origins() else None

        def do_OPTIONS(self):
            origin = self._cors()
            if (urlparse(self.path).path.rstrip("/") not in ("/webhooks/website", "/newsletter/subscribe")
                    or not origin or not website_enabled()):
                return self._reply(404, "not found")
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Vary", "Origin")
            self.end_headers()

        def _website(self):
            if not website_enabled():
                return self._reply(404, "not found")
            raw_origin = (self.headers.get("Origin") or "").strip().rstrip("/")
            origin = (raw_origin if raw_origin in website_origins() else None) if raw_origin else "https://playmakerentertainment.com"
            if not origin:
                return self._reply(403, "origin not allowed")
            ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            if not website_rate_ok(ip):
                return self._reply(429, "slow down")
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > WEBSITE_MAX_BODY:
                return self._reply(400, "bad body")
            try:
                payload = json.loads(self.rfile.read(length).decode())
                if not isinstance(payload, dict):
                    raise ValueError
            except ValueError:
                return self._reply(400, "bad json")
            if payload.get("company"):  # honeypot
                code, text = 200, "ok"
            else:
                try:
                    code, text = accept_website(intake, payload)
                except Exception:
                    log.exception("Website form failed")
                    code, text = 500, "error"
                if code == 200 and payload.get("newsletter") in (True, "true", "1", 1):
                    self._newsletter_checkbox(payload)
            data = json.dumps({"ok": code == 200, "result": text}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.end_headers()
            self.wfile.write(data)

        def _newsletter_checkbox(self, payload):
            """Guest-list "sign up for the newsletter" box. Never affects the
            guest-list result; someone who unsubscribed earlier stays out."""
            if store is None:
                return
            try:
                name = " ".join(str(payload.get(k) or "").strip() for k in ("first_name", "last_name")).strip()
                res = newsletter.subscribe(store, str(payload.get("email") or ""), name,
                                           "website_guestlist", respect_opt_out=True)
                log.info("Newsletter checkbox on guest-list form: %s", res)
            except Exception:
                log.exception("Newsletter checkbox sign-up failed (guest list unaffected)")

        def _newsletter_subscribe(self):
            """Public email box on the site: POST /newsletter/subscribe {email, name?, company?}."""
            if not website_enabled():
                return self._reply(404, "not found")
            origin = self._cors()
            if not origin:
                return self._reply(403, "origin not allowed")
            ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()

            def out(code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.end_headers()
                self.wfile.write(data)

            if not website_rate_ok("newsletter:" + ip, per_ip=10, total=300):
                return out(429, {"ok": False, "result": "slow down"})
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 4096:
                return out(400, {"ok": False, "result": "bad body"})
            try:
                payload = json.loads(self.rfile.read(length).decode())
                if not isinstance(payload, dict):
                    raise ValueError
            except ValueError:
                return out(400, {"ok": False, "result": "bad json"})
            if payload.get("company"):  # honeypot: look successful, store nothing
                return out(200, {"ok": True, "result": "subscribed"})
            if store is None:
                return out(503, {"ok": False, "result": "unavailable"})
            try:
                res = newsletter.subscribe(store, str(payload.get("email") or ""),
                                           str(payload.get("name") or ""), "website_signup")
            except Exception:
                log.exception("Newsletter subscribe failed")
                return out(502, {"ok": False, "result": "error"})
            if res == "invalid":
                return out(400, {"ok": False, "result": "invalid email"})
            return out(200, {"ok": True, "result": res})

        def _job_done(self, ref):
            headers = {k.lower(): v for k, v in self.headers.items()}
            if not branded_token_ok(headers):
                return self._reply(401, "unauthorized")
            import job_tracker
            from urllib.parse import unquote
            ref = unquote(ref)
            if not ref or job_tracker.get(ref) is None:
                return self._reply(404, {"done": False, "error": "unknown ref"})
            if job_tracker.get(ref).get("queue_owned"):
                return self._reply(409, "Worker jobs require verified worker receipts; not manually completed here")
            row = job_tracker.mark_done(ref)
            return self._reply(200, {"done": True, "ref": ref, "done_at": (row or {}).get("done_at")})

        def do_POST(self):
            if urlparse(self.path).path.startswith("/queue/"):
                import queue_service
                if not queue_service.authorized(self.headers.get("Authorization", "")):
                    return self._reply(401, "unauthorized")
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 65536:
                        return self._reply(400, "invalid body size")
                    payload = json.loads(self.rfile.read(size))
                    code, result = queue_service.handle("POST", self.path, self.headers, payload)
                except (ValueError, TypeError):
                    return self._reply(400, "invalid JSON body")
                return self._send(code, "application/json", json.dumps(result).encode())
            _p = urlparse(self.path).path.rstrip("/")
            if _p.startswith("/jobs/") and _p.endswith("/done") and _p.count("/") == 3:
                return self._job_done(_p[len("/jobs/"):-len("/done")])
            if urlparse(self.path).path.rstrip("/") == "/webhooks/website":
                return self._website()
            if urlparse(self.path).path.rstrip("/") == "/newsletter/subscribe":
                return self._newsletter_subscribe()
            if urlparse(self.path).path.rstrip("/") == "/send-branded":
                return self._send_branded()
            if urlparse(self.path).path.rstrip("/") == "/unsubscribe":  # RFC 8058 one-click
                return self._newsletter_click("unsubscribe", "list_unsubscribe_one_click")
            brand = posh_webhook_brand(self.path)
            if brand is None:
                return self._reply(404, "not found")
            headers = {k.lower(): v for k, v in self.headers.items()}
            sigs = signature_header_names(headers)
            if sigs:
                log.info("Posh webhook signature-like headers present: %s", ", ".join(sigs))
            if not token_ok(self.path, headers):
                return self._reply(401, "unauthorized")
            if not brand:
                return self._reply(400, "unknown brand")
            length = int(headers.get("content-length") or 0)
            if length <= 0 or length > MAX_BODY:
                return self._reply(400, "bad body")
            try:
                payload = json.loads(self.rfile.read(length).decode())
                if not isinstance(payload, dict):
                    raise ValueError("not an object")
            except ValueError:
                return self._reply(400, "bad json")
            brand = resolve_posh_brand(brand, payload)
            import queue_service
            receipt = None
            if queue_service.enabled() and not intake.dry_run:
                try:
                    receipt = queue_service.persist_intake("posh", payload)
                except Exception:
                    log.exception("Posh durable receipt failed; refusing acknowledgement")
                    return self._reply(503, "durable intake unavailable")
            # Posh times out webhooks at ~10 s (HTTP 499) and backs off / drops
            # deliveries after repeated timeouts; the child-event page lookup can
            # take far longer. Ack at once and process on a background thread.
            def _run(p=payload, b=brand):
                try:
                    code, text = intake.accept(p, brand=b)
                    if receipt:
                        queue_service.finish_intake(receipt, code, text)
                    log.info("Posh webhook order %s processed: %s %s", p.get("order_number"), code, text)
                except Exception:
                    log.exception("Posh webhook failed (order %s)", p.get("order_number"))
            if os.environ.get("POSH_WEBHOOK_SYNC", "").strip().lower() in ("1", "true", "yes"):
                try:
                    code, text = intake.accept(payload, brand=brand)
                    if receipt:
                        queue_service.finish_intake(receipt, code, text)
                except Exception:
                    log.exception("Posh webhook failed")
                    return self._reply(500, "error")
                return self._reply(code, text)
            threading.Thread(target=_run, name="posh-accept", daemon=True).start()
            self._reply(200, "accepted")
    return Handler


def serve(intake, port=None, host="0.0.0.0", store=None):
    """Start the webhook server on a daemon thread; returns the server."""
    port = int(port if port is not None else os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer((host, port), make_handler(intake, store))
    threading.Thread(target=server.serve_forever, name="posh-webhook", daemon=True).start()
    log.info("Posh webhook listening on :%d (POST /webhooks/posh brand=venue, GET /healthz, /dashboard, /newsletter/optin, /unsubscribe, /newsletter/export)%s",
             server.server_address[1],
             "" if expected_token() else " - POSH_WEBHOOK_TOKEN not set, every webhook will be rejected")
    return server


# --- Multi-club website requests (Dec 30 2026) -------------------------------
# Playmaker / GuestlistGo now send nights: [{date, venue}] (one entry per
# date+club). Intake already turns that into the request's nightly plan, so one
# job books every planned pair and the guest gets one confirmation.
# Two wrinkles handled here:
#  * Playmaker's $5 admin-fee flow (and the old Airo chat path) forwards one
#    copy per selected club, each carrying the FULL nights list, with refs
#    "<ref>-0", "<ref>-1", ... Only the first copy is delivered.
#  * ZOUK / Ghostbar (door confirmation) and Drai's (Speakeasy) cannot share a
#    job with other clubs (queue policy holds mixed jobs, and the door/Drai's
#    confirmation would replace the normal one), so a mixed plan is split into
#    one request per such group; each group keeps its own nights.
_SPLIT_REF_RE = re.compile(r"^(?P<base>.+)-(?P<idx>\d{1,2})$")
MULTI_CLUB_COPY_WINDOW = 2 * 3600


def _website_group(venue):
    from config import rules
    if rules.is_zouk(venue):
        return "zouk"
    if rules.is_ghostbar(venue):
        return "ghostbar"
    if rules.is_drais(venue):
        return "drais"
    return "main"


def _split_website_groups(clean):
    """[clean] or one clean per venue group when a plan mixes door/Drai's clubs
    with other clubs."""
    plan = clean.get("plan") or {}
    if not plan:
        return [clean]
    groups = {}
    for day in sorted(plan):
        for v in plan[day]:
            groups.setdefault(_website_group(v), {}).setdefault(day, []).append(v)
    if len(groups) <= 1:
        return [clean]
    out = []
    for g in ("main", "drais", "zouk", "ghostbar"):
        sub = groups.get(g)
        if not sub:
            continue
        days = sorted(sub)
        venues = plan_venues_list(sub)
        first = sub[days[0]][0]
        c = dict(clean, plan=sub, venues=venues, venue=first, event=f"{first} | Guest List",
                 night=datetime.strptime(days[0], "%Y-%m-%d").date(),
                 end=datetime.strptime(days[-1], "%Y-%m-%d").date())
        if clean.get("ref"):
            c["ref"] = f"{clean['ref']}-{g}"
        out.append(c)
    return out


def _multi_club_copy_key(clean, payload):
    """Fingerprint of a split copy of a multi-club request, or None.

    Only refs ending in "-<n>" (the per-club copies) qualify, and only when the
    request's nights name more than one club."""
    m = _SPLIT_REF_RE.match(str(clean.get("ref") or ""))
    if not m:
        return None
    plan = clean.get("plan") or {}
    if len({v for vs in plan.values() for v in vs}) < 2:
        return None
    return "|".join(["multiclub", clean["email"], m.group("base"), _format_plan(plan)])


def _copies_path():
    return os.path.join(pending_dir(), "multiclub_copies.txt")


def _copy_seen(fp, now=None):
    now = now or datetime.now(timezone.utc).timestamp()
    try:
        with open(_copies_path()) as fh:
            for line in fh:
                key, _, ts = line.rstrip("\n").rpartition("|")
                try:
                    if key == fp and now - float(ts) < MULTI_CLUB_COPY_WINDOW:
                        return True
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    return False


def _mark_copy(fp):
    try:
        with open(_copies_path(), "a") as fh:
            fh.write(f"{fp}|{datetime.now(timezone.utc).timestamp():.0f}\n")
    except OSError:
        log.exception("Website form: could not record multi-club copy %s", fp)


def _pending_has_copy(fp):
    d = pending_dir()
    for name in os.listdir(d):
        if not name.endswith(".json") or name in NON_PENDING_FILES:
            continue
        try:
            with open(os.path.join(d, name)) as fh:
                item = json.load(fh)
            raw = item.get("payload") if isinstance(item, dict) else None
            if not isinstance(raw, dict):
                continue
            other, err = validate_website(raw)
            if not err and _multi_club_copy_key(other, raw) == fp:
                return True
        except Exception:  # noqa: BLE001 - unreadable pending file: ignore
            continue
    return False
