"""Read live events from TicketSauce's public events feed (the same data the
promoter "master link" widget shows), so Amy always knows what's actually open
without touching the Cloudflare-gated pages.

The feed is public and unauthenticated:
    https://events.ticketsauce.com/events/events_by_organization/<pid>

It lists every TAO event; the free guest lists are the ones whose name starts
with "Guest List -". Each carries the venue (`location`), local start time,
and the event URL. This is read-only; it cannot sign anyone up.
"""
import json
import logging
import os
import urllib.request
from datetime import datetime

log = logging.getLogger("amy.ticketsauce")

# TAO's TicketSauce organization id (the "pid" in the promoter widget).
ORG_PID = os.environ.get("TICKETSAUCE_PID", "61aa6d22-0a44-4f7b-9a62-5d970ad1213e")
FEED_URL = "https://events.ticketsauce.com/events/events_by_organization/"

# TicketSauce utm_id for the Posh / GuestlistGo paid-ticket account (659390be).
# Public attribution tag, not a credential, and not the UUID in the path.
# Leave unset until that account's tracking id is confirmed; override with
# TAO_PROMOTER_UTM_ID in Railway.
PROMOTER_UTM_ID = os.environ.get("TAO_PROMOTER_UTM_ID", "").strip()
PLAYMAKER_PROMOTER_UTM_ID = "68d79ff587c84397b19f00330a1e6107"
GUEST_LIST_UTM_ID = "6590a01b23484488917953230ad120d9"

GUEST_LIST_PREFIX = "guest list"


def tao_account(raw=None):
    """'playmaker' or 'guestlistgo' for paid-ticket promoter attribution.

    playmakerentertainment.com submission forms (source playmaker, or a
    Gmail-parsed Playmaker notice with no source line) use the Playmaker
    ticket account. Posh orders and guestlistgo.me sign-ups use the
    GuestlistGo ticket account, including Playmaker-branded Posh jobs.
    """
    raw = raw or {}
    try:
        from worker_brand import job_brand
        if job_brand(raw) == "guestlistgo":
            return "guestlistgo"
    except Exception:  # noqa: BLE001 - brand helper missing should not crash tagging
        pass
    try:
        import posh
        if posh.is_posh_order(raw):
            return "guestlistgo"
    except Exception:  # noqa: BLE001
        pass
    source = str(raw.get("source") or "").strip().lower()
    if source in ("posh", "guestlistgo"):
        return "guestlistgo"
    blob = " ".join(str(raw.get(key) or "") for key in (
        "originating_page", "submitted_from", "form_ref", "promoter")).lower()
    if "guestlistgo" in blob.replace(" ", "") or "guestlistgo.me" in blob:
        return "guestlistgo"
    ref = str(raw.get("form_ref") or raw.get("ref") or "").strip().lower()
    if ref.startswith("gg-"):
        return "guestlistgo"
    return "playmaker"


def with_signup_source(guest, raw):
    """Copy source fields from the intake record onto a booking guest dict."""
    out = dict(guest or {})
    if not isinstance(raw, dict):
        return out
    for key in ("source", "promoter", "brand", "hold_brand", "form_ref",
                "originating_page", "posh"):
        if raw.get(key) not in (None, "") and not out.get(key):
            out[key] = raw.get(key)
    return out


def promoter_master_url(raw=None):
    """TAO guest-list master link. Every sign-up source uses the same account."""
    from config import rules
    return rules.TAO_PROMOTER_URL


def ticket_master_url(raw=None):
    """TAO paid-ticket master link for this sign-up's source."""
    from config import rules
    if tao_account(raw) == "playmaker":
        return rules.PLAYMAKER_TAO_PROMOTER_URL
    return rules.GUESTLISTGO_TAO_TICKET_URL


def promoter_utm_id(raw=None):
    """TicketSauce utm_id for a guest-list pass link."""
    from config import rules
    return rules.TAO_PROMOTER_UTM_ID or GUEST_LIST_UTM_ID


def ticket_utm_id(raw=None):
    """TicketSauce utm_id for a paid ticket link, or '' when none is configured."""
    if tao_account(raw) == "playmaker":
        from config import rules
        return rules.PLAYMAKER_TAO_PROMOTER_UTM_ID
    return PROMOTER_UTM_ID


def is_guest_list_pass_url(url):
    """True for a TAO guest-list Pass URL (path contains guest-list)."""
    if not url or "tickets.taogroup.com" not in url:
        return False
    from urllib.parse import urlparse
    return "guest-list" in urlparse(url).path.lower()


def _strip_promoter_tag(url):
    """Drop promoter utm tags so the other account's id cannot stick."""
    if not url or ("utm_id=" not in url and "utm_source=" not in url):
        return url
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    parts = urlsplit(url)
    kept = []
    dropped = False
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "utm_id":
            dropped = True
            continue
        if key == "utm_source" and value == "promoter":
            dropped = True
            continue
        kept.append((key, value))
    if not dropped:
        return url
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


def _tag_url(url, utm):
    url = _strip_promoter_tag(url)
    if not utm or "utm_id=" in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}utm_source=promoter&utm_id={utm}"


def guest_list_link(url, raw=None):
    """Tag a TAO guest-list Pass URL with the current guest-list account."""
    if not url:
        return url
    if "tickets.taogroup.com" not in url:
        return url
    if "/promoter/" in url:
        return promoter_master_url(raw)
    return _tag_url(url, promoter_utm_id(raw))


def ticket_link(url, raw=None):
    """Tag a TAO paid-ticket URL with this sign-up's ticket promoter account.

    Master promoter URLs are replaced with the source-specific ticket master
    (Playmaker keeps its utm query; GuestlistGo / Posh stays a clean path).
    Event links get that account's utm_source=promoter&utm_id=... tag.
    Non-TAO ticket links are left alone.
    """
    if not url:
        return url
    if "tickets.taogroup.com" not in url:
        return url
    if "/promoter/" in url:
        return ticket_master_url(raw)
    return _tag_url(url, ticket_utm_id(raw))


def promoter_link(url, raw=None):
    """Tag a TAO URL for guest-list credit or paid-ticket credit.

    Guest-list Pass URLs use the current guest-list account. Paid ticket
    URLs keep the previous source-specific ticket attribution.
    """
    if is_guest_list_pass_url(url):
        return guest_list_link(url, raw)
    return ticket_link(url, raw)


def _fetch():
    req = urllib.request.Request(
        FEED_URL + ORG_PID,
        headers={"User-Agent": "Mozilla/5.0 (PlaymakerAmy)", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        return json.loads(resp.read().decode())


def live_catalog():
    """{(venue, date): {"url", "event", "event_time"}} for live guest-list
    events. Returns {} on any failure (so callers degrade gracefully)."""
    try:
        payload = _fetch()
    except Exception as exc:  # noqa: BLE001 - a read failure means "unknown", not a crash
        log.info("TicketSauce feed read failed: %s", exc)
        return {}

    catalog = {}
    for wrapper in (payload.get("data") or {}).values():
        event = wrapper.get("Event") or {}
        name = (event.get("name") or "").strip()
        if not name.lower().startswith(GUEST_LIST_PREFIX):
            continue
        if event.get("tickets_active") is False:
            continue
        venue = (event.get("location") or "").strip()
        if not venue:
            continue
        from config import rules
        venue = rules.normalize_venue_name(venue)
        try:
            start = datetime.strptime((event.get("start") or "")[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        catalog.setdefault((venue, start.date()), {
            "url": event.get("url") or event.get("tickets_url") or "",
            "event": name,
            "event_time": start.strftime("%I:%M %p").lstrip("0"),
        })
    return catalog
