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

# TicketSauce utm_id for Playmaker's current promoter account. This is a
# public attribution tag, not a credential, and it is not the same value as
# the UUID in TAO_PROMOTER_URL. Leave unset until the live promoter page's
# tracking id is confirmed; override with TAO_PROMOTER_UTM_ID in Railway.
PROMOTER_UTM_ID = os.environ.get("TAO_PROMOTER_UTM_ID", "").strip()
# Retired Playmaker tracking id from the previous promoter master link.
OLD_PROMOTER_UTM_IDS = frozenset({"68d79ff587c84397b19f00330a1e6107"})

GUEST_LIST_PREFIX = "guest list"


def _strip_retired_promoter_tag(url):
    """Drop the previous Playmaker utm_id so old links cannot keep crediting it."""
    if not url or not any(old in url for old in OLD_PROMOTER_UTM_IDS):
        return url
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    parts = urlsplit(url)
    kept = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "utm_id" and value in OLD_PROMOTER_UTM_IDS:
            continue
        if key == "utm_source" and value == "promoter":
            continue
        kept.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


def promoter_link(url):
    """Tag a TAO event/ticket URL with Playmaker's promoter tracking id.

    The master promoter page attributes by its path UUID, so that URL is
    returned clean. Retired utm_id values are stripped. A current
    PROMOTER_UTM_ID is appended only to tickets.taogroup.com event links
    that are not already tagged.
    """
    if not url:
        return url
    url = _strip_retired_promoter_tag(url)
    if "tickets.taogroup.com" not in url:
        return url
    if "/promoter/" in url:
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", parts.fragment))
    if not PROMOTER_UTM_ID or "utm_id=" in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}utm_source=promoter&utm_id={PROMOTER_UTM_ID}"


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
