"""TAO-venue queue vs other-venues queue (Tom, Dec 24 2026 10:53 AM Vegas).

Tom: "we need to make new ques. one que for Tao Venues. one que for all the
other venues." And 10:54 AM Vegas: "if you need to make a dedicated worker for
tao name it tao worker. and the worker we have now could be dedicated to all
the other venues we service."

One queue table, two lanes, the same way the Playmaker / GuestlistGo brand
lanes work (worker_brand.py):
  * venue_group="tao"   -> the TAO Worker claims only TAO-venue jobs.
  * venue_group="other" -> the current worker claims only other-venue jobs.
  * no venue_group      -> the historical single shared lane (unchanged).
A job is never moved or rewritten by the split; the lane is computed when a
worker claims. Job states stay exactly as they are.

Which lane a job is in:
  1. metadata.venue_group, when a worker handed the job over (see below).
  2. Otherwise the venue the job will actually be booked at, predicted from
     the requested venue/night with the same rules the worker applies:
       - date venue override (data/date_venue_overrides.json, e.g. every
         Vegas sign-up on 2026-12-24 -> TAO Nightclub),
       - tickets-only nights book nothing,
       - a requested non-TAO nightclub that is closed / no-list that night
         (LIV, XS, Drai's, ZOUK, Ghostbar) falls back to a TAO Group club
         (DEFAULT_ROUTING, OMNIA first), so it is a TAO job,
       - otherwise the requested venue's own booking platform.
     Any TAO night makes the job a TAO job.
  3. Jobs with no venue (review holds) stay with the current worker (other).

Handover: a prediction can be wrong (a list turns out closed on the site).
When the other-venues worker is about to book on tickets.taogroup.com for a
job it holds, it hands the job to the TAO lane instead: state retry, due now,
metadata.venue_group="tao". Nothing is submitted by the handover, and saved
bookings on the job are kept, so the TAO Worker continues where it stopped.
"""
import json
import os
from datetime import date

GROUPS = ("tao", "other")

# Booked on tickets.taogroup.com (data/venue_config.json provider "tao",
# which is also the default provider).
TAO_GROUP_VENUES = {
    "OMNIA Nightclub", "Hakkasan Nightclub", "Marquee Nightclub", "TAO Nightclub",
    "JEWEL Nightclub", "LAVO Party Brunch", "TAO Beach Dayclub", "Marquee Dayclub",
    "OMNIA Dayclub", "Liquid Pool Lounge", "Palm Tree Beach Club",
}
# Booked elsewhere: Speakeasy (LIV, Drai's), urvenue (XS, Encore), door-list
# email (ZOUK, Ghostbar), Scottsdale door lists.
NON_TAO_VENUES = {
    "LIV Nightclub", "LIV Beach", "XS Nightclub", "Encore Beach Club",
    "Encore Beach Club At Night", "ZOUK Nightclub", "Ghostbar", "Drai's",
    "Drai's After Hours", "Almost Famous", "Riot House", "Cake Nightclub",
    "El Hefe", "Maya Dayclub",
}


def normalize_group(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("venue_group must be a string")
    g = value.strip().lower()
    if not g:
        return None
    if g not in GROUPS:
        raise ValueError("venue_group must be 'tao' or 'other'")
    return g


def is_tao_venue(name):
    """True when this venue is booked on tickets.taogroup.com."""
    from config import rules
    if not name:
        return False
    if rules.scottsdale_venue([name]):
        return False
    if rules.is_drais(name) or rules.is_zouk(name) or rules.is_ghostbar(name):
        return False
    canon = rules.normalize_venue_name(name)
    if canon in NON_TAO_VENUES or rules.is_speakeasy_liv(canon) or rules.is_urvenue(canon):
        return False
    if canon in TAO_GROUP_VENUES:
        return True
    try:
        from config import venues as venue_config
        info = venue_config.venue_info(canon)
        if info and info.get("provider"):
            return info.get("provider") == "tao"
    except Exception:  # noqa: BLE001
        pass
    # Unknown venue: not assumed to be TAO.
    return False


def _night_is_tao(venue, night):
    from config import rules
    try:
        night_date = date.fromisoformat(str(night)[:10])
    except ValueError:
        return is_tao_venue(venue)
    if rules.scottsdale_venue([venue]):
        return False
    try:
        if rules.date_tickets_only(night_date, venue):
            return False  # tickets-only: an email, no booking on any site
    except Exception:  # noqa: BLE001
        pass
    override = rules.date_venue_override(night_date, venue)
    if override:
        return is_tao_venue(override)
    if is_tao_venue(venue):
        return True
    canon = rules.normalize_venue_name(venue)
    falls_back = (canon in ("LIV Nightclub", "XS Nightclub") or rules.is_drais(venue)
                  or rules.is_door_venue(venue))
    if falls_back and rules.venue_open_on(canon if not rules.is_drais(venue) else "Drai's", night_date) is False:
        return True  # closed requested club -> DEFAULT_ROUTING fallback, a TAO Group club
    return False


def predict_group(raw):
    import request_plan
    raw = raw or {}
    try:
        pairs = request_plan.requested_pairs(raw)
    except Exception:  # noqa: BLE001 - malformed request: judge by venue names only
        pairs = [(v, raw.get("start_date") or "") for v in (raw.get("venues") or [])]
    if not pairs:
        return "other"
    return "tao" if any(_night_is_tao(v, n) for v, n in pairs) else "other"


def job_group(raw, metadata=None):
    if isinstance(raw, str):
        raw = json.loads(raw)
    if isinstance(metadata, str):
        metadata = json.loads(metadata or "{}")
    pinned = (metadata or {}).get("venue_group")
    if isinstance(pinned, dict):
        pinned = pinned.get("group")
    try:
        pinned = normalize_group(pinned)
    except ValueError:
        pinned = None
    return pinned or predict_group(raw)


def group_from_env(env=None):
    env = os.environ if env is None else env
    return normalize_group(env.get("AMY_WORKER_VENUE_GROUP", ""))


def group_from_payload(payload):
    return normalize_group((payload or {}).get("venue_group"))
