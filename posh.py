"""
Posh signups: "NEW POSH SIGNUP" emails that Zapier sends from the intake
inbox (valeconsultingaz@gmail.com) to team@playmakerentertainment.com.

Zapier template (one field per line):

    NEW POSH CLIENT
    CLIENT INFORMATION
    Name: <first> <last>
    Email: <email>
    Phone: <phone>
    EVENT INFORMATION
    Event: <Posh event name>
    Event Date: <event start, ISO 8601 UTC, e.g. 2026-10-06T05:30:00.000Z>
    Ticket: <ticket name>
    ORDER INFORMATION
    Order Number / Promo Code / Tracking Link / Date Purchased
    SOURCE: POSH

parse_signup() turns it into the same dict gmail_client.parse_request
returns for website submissions, so it runs through the same workflow.
"""
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from config import rules

VEGAS = ZoneInfo("America/Los_Angeles")

# Events that start before this hour (Las Vegas) belong to the previous night.
NIGHT_ROLLOVER_HOUR = 6

FIELDS = {
    "name": "name",
    "email": "email",
    "phone": "phone",
    "event": "event_name",
    "event date": "event_start",
    "ticket": "ticket",
    "order number": "order_number",
    "promo code": "promo_code",
    "tracking link": "tracking_link",
    "date purchased": "date_purchased",
}

LINE_RE = re.compile(r"^[ \t]*([A-Za-z][A-Za-z ]*?)[ \t]*:[ \t]*(.*?)[ \t]*$", re.MULTILINE)

FEMALE_RE = re.compile(r"\b(ladies|lady|female|females|women|woman|girls?)\b", re.I)
MALE_RE = re.compile(r"\b(men|man|male|males|gents?|gentlemen|guys?|boys?)\b", re.I)

# Longest aliases first so "omnia dayclub" wins over "omnia".
VENUE_ALIASES = sorted(rules.VENUE_ALIASES.items(), key=lambda kv: len(kv[0]), reverse=True)


def is_posh_signup(subject, body):
    text = f"{subject or ''}\n{body or ''}"
    return bool(re.search(r"NEW POSH (SIGNUP|CLIENT)|SOURCE:\s*POSH", text, re.I))


def consent_on_file():
    """Set POSH_CONSENT_ON_FILE=true only once the Posh checkout requires the
    guest to confirm 21+ and authorize Playmaker to register them on the TAO
    guest list (TAO authorization sections 3-4). Until then Posh signups go
    to the team instead of being booked."""
    return os.environ.get("POSH_CONSENT_ON_FILE", "").strip().lower() in ("1", "true", "yes")


def _clean(value):
    # An unrendered Zapier placeholder ("{{=gives[...]}}") means no value.
    value = (value or "").strip()
    return "" if not value or "{{" in value else value


def venue_from_event(event_name):
    text = (event_name or "").lower()
    if rules.is_scottsdale(text):
        return None  # Scottsdale event: never map to a Vegas venue
    for alias, venue in VENUE_ALIASES:
        if re.search(r"(?<![a-z])" + re.escape(alias) + r"(?![a-z])", text):
            return venue
    return None


def night_of(event_start):
    """The Las Vegas date of the night an event belongs to.

    Posh sends the event's local wall-clock time with a "Z" suffix (a
    10:30 PM Marquee show arrives as "…T22:30:00.000Z"), so the clock time
    is read as Las Vegas time as-is, not converted from UTC.
    """
    try:
        local = datetime.fromisoformat(event_start.strip()[:19])
    except (AttributeError, ValueError):
        return None
    if local.hour < NIGHT_ROLLOVER_HOUR:
        local -= timedelta(days=1)
    return local.date()


def ticket_counts(tickets):
    """Posh lists every ticket in the order, comma-separated, e.g.
    "Guest List - Female - Free Before 1AM,Guest List - Male - Free Before 1AM".
    Returns (female, male, unknown_ticket_names)."""
    female = male = 0
    unknown = []
    for item in (t.strip() for t in (tickets or "").split(",")):
        if not item:
            continue
        gender = gender_from_ticket(item)
        if gender == "female":
            female += 1
        elif gender == "male":
            male += 1
        else:
            unknown.append(item)
    return female, male, unknown


def gender_from_ticket(ticket):
    female, male = bool(FEMALE_RE.search(ticket or "")), bool(MALE_RE.search(ticket or ""))
    if female and not male:
        return "female"
    if male and not female:
        return "male"
    return None


def _brand_token(value):
    """'guestlistgo' or 'playmaker' when value names one of those brands."""
    token = _clean(value).lower().replace(" ", "").replace("-", "")
    if token in ("guestlistgo",):
        return "guestlistgo"
    if token in ("playmaker", "playmakerentertainment"):
        return "playmaker"
    return ""


def intake_brand(body_text):
    """Brand stamped on a Posh intake body (BRAND: line, else SOURCE: guestlistgo|playmaker).

    ``SOURCE: POSH`` and ``SOURCE: POSH WEBHOOK`` are the Posh markers, not a brand.
    """
    body_text = (body_text or "").replace("\r\n", "\n").replace("\r", "\n")
    brand = source_brand = ""
    for label, value in LINE_RE.findall(body_text):
        key = label.lower().strip()
        token = _brand_token(value)
        if not token:
            continue
        if key == "brand" and not brand:
            brand = token
        elif key == "source" and not source_brand:
            source_brand = token
    return brand or source_brand


def apply_intake_brand(fields, body_text=""):
    """Set source, brand, and hold_brand from the intake body's brand stamp.

    GuestlistGo Posh orders are source/brand/hold_brand ``guestlistgo`` so the
    GuestlistGo worker claims them and the confirmation is GuestlistGo.
    Playmaker stays a Posh order (source ``Posh``) so the existing pause,
    dedupe, and consent gates keep applying. A body with no brand stamp
    (Zapier ``SOURCE: POSH``) is unchanged.
    """
    if not isinstance(fields, dict):
        return fields
    brand = intake_brand(body_text)
    if not brand:
        existing = _brand_token(fields.get("brand") or fields.get("hold_brand") or "")
        brand = existing
    if brand == "guestlistgo":
        fields["source"] = "guestlistgo"
        fields["brand"] = "guestlistgo"
        fields["hold_brand"] = "guestlistgo"
    elif brand == "playmaker":
        fields["source"] = "Posh"
        fields["brand"] = "playmaker"
        fields["hold_brand"] = "playmaker"
    return fields


def is_posh_order(raw):
    """A Posh checkout, including a GuestlistGo-branded webhook order.

    Website and direct GuestlistGo requests have no nested Posh order, so
    they stay off the Posh dedupe, consent, and pause paths.
    """
    if not isinstance(raw, dict):
        return False
    if str(raw.get("source") or "").strip().lower() == "posh":
        return True
    nested = raw.get("posh")
    if not isinstance(nested, dict):
        return False
    if str(nested.get("order_number") or "").strip():
        return True
    return str(nested.get("via") or "").strip().lower() == "webhook"


def parse_signup(message_id, body_text):
    body_text = (body_text or "").replace("\r\n", "\n").replace("\r", "\n")
    posh = {}
    for label, value in LINE_RE.findall(body_text):
        key = FIELDS.get(label.lower().strip())
        if key and key not in posh:
            posh[key] = _clean(value)

    fields = {"source_message_id": message_id, "source": "Posh", "posh": posh}
    name = posh.get("name", "")
    if name:
        parts = name.split(None, 1)
        fields.update(name=name, first_name=parts[0], last_name=parts[1] if len(parts) > 1 else "")
    for key in ("email", "phone"):
        if posh.get(key):
            fields[key] = posh[key]

    night = night_of(posh.get("event_start"))
    if night:
        fields["start_date"] = fields["end_date"] = night.isoformat()

    venue = venue_from_event(posh.get("event_name"))
    # An event that names no known venue (e.g. Scottsdale) keeps its event
    # name as the venue so routing rejects it instead of using the Vegas default.
    event_name = posh.get("event_name")
    fields["venues"] = [venue] if venue else ([event_name] if event_name else [])

    female, male, unknown = ticket_counts(posh.get("ticket"))
    fields["female_count"], fields["male_count"] = str(female), str(male)
    if unknown or not (female or male):
        names = ", ".join(f'"{n}"' for n in unknown) or '"(none)"'
        fields["_action_needed"] = (
            f"Posh ticket {names} doesn't say female or male, so the guest-list type can't be chosen.",
            "Check the Posh order and register this guest manually.",
        )

    if posh.get("date_purchased"):
        fields["submitted_at"] = posh["date_purchased"]
    if consent_on_file():
        fields["authorization"] = "YES"
        fields["originating_page"] = "Posh checkout"

    missing = [f for f in ("email", "start_date") if not fields.get(f)]
    if missing:
        fields["_missing_required"] = missing
    return apply_intake_brand(fields, body_text)
