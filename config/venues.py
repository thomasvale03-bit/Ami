"""Central venue config (Tom's Dec 5 2026 spec sec 10).

One lookup for aliases, city/timezone, booking provider, operating days,
deadlines, party/gender limits and alternatives. Built from the existing
config/rules.py data (aliases, schedules, urvenue/door/Scottsdale lists,
DEFAULT_ROUTING) plus data/venue_config.json, with per-night terms merged in
from the weekly *-night-rules.json files (liv_rules). Read-only; never
invents a value: unknown venues return None.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from config import rules

CONFIG_PATH = Path(__file__).resolve().parent.parent / "data" / "venue_config.json"
TAO_PROVIDERS = {"tao"}
PROVIDER_LABELS = {"tao": "TAO", "urvenue": "the venue", "door_email": "the venue",
                   "speakeasy": "the venue", "scottsdale_door_list": "the venue"}


@lru_cache(maxsize=1)
def _data():
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {"defaults": {}, "venues": {}}


def canonical(name):
    """Canonical venue name for any alias, or None when unknown."""
    if not name:
        return None
    sc = rules.scottsdale_venue([name])
    if sc:
        return sc
    if rules.is_zouk(name):
        return rules.ZOUK_VENUE
    if rules.is_ghostbar(name):
        return rules.GHOSTBAR_VENUE
    if rules.is_drais(name):
        return "Drai's"
    canon = rules.normalize_venue_name(name)
    venues = _data().get("venues") or {}
    if canon in venues:
        return canon
    low = name.strip().lower()
    for key, entry in venues.items():
        if low == key.lower() or low in [a.lower() for a in entry.get("aliases") or []]:
            return key
    return None


def venue_info(name):
    canon = canonical(name)
    if not canon:
        return None
    d = _data()
    entry = dict(d.get("defaults") or {})
    entry.update((d.get("venues") or {}).get(canon) or {})
    entry["name"] = canon
    aliases = {a for a, v in rules.VENUE_ALIASES.items() if v == canon}
    entry["aliases"] = sorted(aliases | set(entry.get("aliases") or []))
    sched = rules.venue_schedule(canon) or {}
    if sched.get("status") == "verified" and sched.get("days") and "operating_days" not in entry:
        entry["operating_days"] = list(sched["days"])
    if sched.get("closed_days"):
        entry["closed_days"] = sorted(set(entry.get("closed_days") or []) | set(sched["closed_days"]))
    if canon in rules.PAUSED_VENUES:
        entry["paused"] = True
    entry["city"] = "Scottsdale" if rules.scottsdale_venue([canon]) else entry.get("city", "Las Vegas")
    return entry


def provider_for(name):
    info = venue_info(name)
    return (info or {}).get("provider")


def provider_label(name):
    return PROVIDER_LABELS.get(provider_for(name) or "tao", "TAO")


def books_on_tao(name):
    """True only for TAO-portal venues. Scottsdale, urvenue and door venues never."""
    return provider_for(name) in TAO_PROVIDERS


def never_tao(name):
    """True when the config knows this venue books somewhere other than TAO
    (Scottsdale door list, urvenue, door email, Drai's). Unknown names return
    False so existing TAO routing is unchanged; Scottsdale is always known."""
    if rules.scottsdale_venue([name]):
        return True
    provider = provider_for(name)
    return bool(provider) and provider not in TAO_PROVIDERS


def night(name, night_iso):
    """venue_info plus that night's terms from the weekly night-rules files."""
    info = venue_info(name)
    if not info:
        return None
    try:
        import liv_rules
        terms = liv_rules.for_night(info["name"], night_iso)
    except Exception:
        terms = {}
    return {**info, "night": night_iso, "terms": terms,
            "open": rules.venue_open_on(info["name"], __import__("datetime").date.fromisoformat(night_iso))}


def attribution(raw):
    """Promoter credit for a sign-up: explicit promoter, else Posh tracking
    link / promo code, else 'Playmaker' (Tom's own list)."""
    raw = raw or {}
    posh = raw.get("posh") or {}
    for value in (raw.get("promoter"), posh.get("promo_code"), posh.get("tracking_link")):
        v = str(value or "").strip()
        if v and v.lower() not in ("posh", "none", "null"):
            return v
    return "Playmaker"
