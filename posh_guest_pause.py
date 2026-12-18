"""PAUSE_POSH_GUEST_EMAILS: pause guest-facing mail for Posh orders only.

The value (any case, surrounding whitespace ignored):

* unset, empty, ``0``, ``false``, ``no``, ``off`` — pause off
* ``1``, ``true``, ``yes``, ``on``, ``all``, ``*`` — pause every Posh venue
* a comma-separated club list (``hakkasan,tao,marquee,omnia``) — pause only
  Posh orders whose clubs match those keywords

Matching is case-insensitive tokens, not a substring. ``tao`` matches
TAO Nightclub, TAO Beach, TAO NC, and TAO Dayclub, and does not match a
longer unrelated word. A guest email is paused only when every club it
covers is paused, so a LIV night that also picked up Marquee Dayclub still
sends, and a venue change uses the booked club rather than the club the
guest first asked for.

Bookings, team@ summaries, guest-list adds, and website/direct guests are
never paused. A confirmation this switch skips is recorded on the job and
is not sent later, including after the switch is turned back off. Follow-ups
resume for confirmations that were actually sent once the switch is off.

GuestlistGo Posh orders (source / brand / hold_brand guestlistgo) do not use
this switch. They use GUESTLISTGO_PAUSE_POSH_GUEST_EMAILS, which defaults to
empty (send every GuestlistGo Posh confirmation). Playmaker's 7-day follow-up
never sends for a GuestlistGo confirmation.
"""
import logging
import os
import re

log = logging.getLogger("amy.posh_pause")

ENV = "PAUSE_POSH_GUEST_EMAILS"
# Separate from the Playmaker list. Empty (the default) sends every club.
GUESTLISTGO_ENV = "GUESTLISTGO_PAUSE_POSH_GUEST_EMAILS"
_OFF = frozenset({"", "0", "false", "no", "off"})
_ALL = frozenset({"1", "true", "yes", "on", "all", "*"})
# Saved on completion evidence so the queue can finish without a guest receipt.
EVIDENCE_FLAG = "posh_guest_email_paused"
# Explicit sources that are never treated as Posh, even if the same address
# also has a Posh job.
NON_POSH_SOURCES = frozenset({
    "website", "direct", "manual", "playmaker", "guestlistgo", "form", "watchdog",
})
_POSH_BODY_RE = re.compile(r"Posh order\s*:|Source:\s*Posh\b", re.I)
_ADDRESS_RE = re.compile(r"<([^>]+)>")


def _tokens(text):
    """Lowercase words. Apostrophes are removed so Drai's stays one token."""
    folded = str(text or "").lower().replace("'", "").replace("’", "").replace("`", "")
    return re.findall(r"[a-z0-9]+", folded)


def pause_scope(env=None):
    """``None`` (off), ``"all"``, or a tuple of keyword token-tuples.

    A keyword is one comma-separated club name (``tao``, ``liv beach``).
    Blanket words apply only when they are the entire value, so a list is
    never read as "pause everything". ``env`` selects the switch. The default
    is PAUSE_POSH_GUEST_EMAILS (Playmaker Posh). GuestlistGo orders read
    GUESTLISTGO_PAUSE_POSH_GUEST_EMAILS instead.
    """
    name = ENV if env is None else env
    raw = os.environ.get(name, "").strip().lower()
    if raw in _OFF:
        return None
    if raw in _ALL:
        return "all"
    keywords = []
    seen = set()
    for part in raw.split(","):
        tokens = tuple(_tokens(part))
        if tokens and tokens not in seen:
            seen.add(tokens)
            keywords.append(tokens)
    return tuple(keywords) or None


def enabled():
    """True only for the blanket pause (every Posh venue).

    A club list is not blanket. Use :func:`guest_suppressed` for one order.
    """
    return pause_scope() == "all"


def active():
    """True when any Posh guest mail can be paused (blanket or a club list)."""
    return pause_scope() is not None


def club_matches(name, keywords=None):
    """True when ``name`` contains a pause keyword as whole tokens.

    ``tao`` matches ``TAO Nightclub`` and ``TAO NC``. It does not match
    ``taoist`` or ``LAVO``. A multi-word keyword must appear in order
    (``liv beach`` matches ``LIV Beach``).
    """
    if keywords is None:
        scope = pause_scope()
        if scope == "all":
            return True
        if not scope:
            return False
        keywords = scope
    tokens = _tokens(name)
    if not tokens:
        return False
    token_set = set(tokens)
    for kw in keywords:
        if len(kw) == 1:
            if kw[0] in token_set:
                return True
        else:
            width = len(kw)
            if any(tuple(tokens[i:i + width]) == kw for i in range(len(tokens) - width + 1)):
                return True
    return False


def _is_placeholder(name):
    try:
        from config import rules
        return rules.is_open_venue_placeholder(name)
    except Exception:
        return False


def _venue_list(venues):
    """One club name per entry. A comma-joined ledger field is split."""
    if not venues:
        return ()
    if isinstance(venues, str):
        return tuple(part.strip() for part in re.split(r"[,;]", venues) if part.strip())
    found = []
    for item in venues:
        for part in _venue_list(item):
            if part not in found:
                found.append(part)
    return tuple(found)


def clubs_of(raw):
    """Clubs this request is for, before a booking may move the night.

    A nightly plan, when present, is the target. Otherwise the requested
    venues. The Posh event name is used only when no club was named, which
    is how an unmapped Scottsdale signup still carries Almost Famous.
    """
    if not isinstance(raw, dict):
        return []
    planned = []
    try:
        import request_plan
        planned = [v for v in _venue_list(request_plan.plan_venues(request_plan.raw_plan(raw)))
                   if not _is_placeholder(v)]
    except Exception:
        log.debug("Posh pause could not read the nightly plan", exc_info=True)
    if planned:
        return planned
    names = [v for v in _venue_list(raw.get("venues")) if not _is_placeholder(v)]
    if names:
        return names
    posh = raw.get("posh")
    event = str((posh or {}).get("event_name") or "").strip() if isinstance(posh, dict) else ""
    return [event] if event else []


def clubs_paused(names, scope=None):
    """True when every named club is paused and at least one club is named.

    Blanket pause does not use this: an empty name list still pauses every
    Posh order. A mix (LIV booked beside Marquee Dayclub) is not paused, so
    the club that should still get mail does. ``scope`` defaults to the
    Playmaker switch.
    """
    if scope is None:
        scope = pause_scope()
    if scope is None:
        return False
    if scope == "all":
        return True
    cleaned = [str(name).strip() for name in (names or []) if str(name or "").strip()]
    return bool(cleaned) and all(club_matches(name, scope) for name in cleaned)


def is_posh(raw):
    """A Posh order: source Posh, or a nested Posh order number."""
    if not isinstance(raw, dict):
        return False
    if str(raw.get("source") or "").strip().lower() == "posh":
        return True
    posh = raw.get("posh")
    return isinstance(posh, dict) and bool(str(posh.get("order_number") or "").strip())


def _order_brand(raw):
    """'guestlistgo' or 'playmaker' for this request. Playmaker if it can't be read."""
    try:
        from worker_brand import job_brand
        return job_brand(raw)
    except Exception:
        log.debug("Posh pause could not read the order brand", exc_info=True)
        return "playmaker"


def scope_for(raw):
    """Pause scope for this order. GuestlistGo has its own switch."""
    if _order_brand(raw) == "guestlistgo":
        return pause_scope(GUESTLISTGO_ENV)
    return pause_scope()


def guest_suppressed(raw, clubs=None):
    """True when this request's guest-facing mail is paused right now.

    ``clubs`` is the target the email is about: the booked venue after a
    fallback, the held venue, or the tickets venue. Omit it to use the
    clubs on the request. Website and direct guests are never suppressed.

    PAUSE_POSH_GUEST_EMAILS applies to Playmaker Posh orders only.
    GuestlistGo Posh orders use GUESTLISTGO_PAUSE_POSH_GUEST_EMAILS, which
    is empty unless set, so those confirmations send.
    """
    if not is_posh(raw):
        return False
    scope = scope_for(raw)
    if scope is None:
        return False
    if scope == "all":
        return True
    names = clubs_of(raw) if clubs is None else clubs
    return clubs_paused(names, scope)


def source_for(raw):
    """Stable source tag stored on a branded send (``posh``, ``guestlistgo``, ...).

    A GuestlistGo Posh order is tagged guestlistgo so Playmaker's follow-up
    skips it, even though the nested Posh order number still makes it a Posh
    checkout for booking and dedupe.
    """
    if _order_brand(raw) == "guestlistgo":
        return "guestlistgo"
    if is_posh(raw):
        return "posh"
    src = str((raw or {}).get("source") or "").strip().lower()
    if src:
        return src
    if str((raw or {}).get("form_ref") or "").startswith("pm-"):
        return "direct"
    return "website"


def source_from_payload(payload, text=""):
    """Source to record for one /send-branded call. Empty when it isn't known."""
    explicit = str((payload or {}).get("source") or "").strip().lower()
    if explicit:
        return explicit
    blob = f"{(payload or {}).get('subject') or ''}\n{text or ''}"
    if _POSH_BODY_RE.search(blob):
        return "posh"
    return ""


def address_of(value):
    text = str(value or "").strip()
    match = _ADDRESS_RE.search(text)
    if match:
        text = match.group(1)
    return text.strip().lower()


def _span(start, end):
    start = str(start or "")[:10]
    end = str(end or start or "")[:10]
    if start and end and end < start:
        start, end = end, start
    return start, end


def _add_coverage(coverage, email, is_posh_row, start, end, venues=None):
    email = address_of(email)
    if not email or "@" not in email:
        return
    coverage.setdefault(email, []).append(
        (bool(is_posh_row), *_span(start, end), _venue_list(venues)))


def followup_coverage():
    """email -> [(is_posh, start, end, venues)] from the queue and the job ledger.

    Used to classify confirmations that were sent before branded mail carried
    a source tag. A lookup failure leaves that store out; it never raises.
    """
    coverage = {}
    try:
        import queue_service
        if queue_service.enabled():
            for job in queue_service.store().all_jobs():
                raw = job.get("raw") or {}
                _add_coverage(
                    coverage, raw.get("email"), is_posh(raw),
                    raw.get("start_date"), raw.get("end_date") or raw.get("start_date"),
                    clubs_of(raw))
    except Exception:
        log.exception("Posh follow-up queue lookup failed")
    try:
        import job_tracker
        for row in (job_tracker.all_rows() or {}).values():
            if not isinstance(row, dict):
                continue
            dates = [str(d)[:10] for d in (row.get("dates") or []) if d]
            start = min(dates) if dates else ""
            end = max(dates) if dates else ""
            # Scottsdale Posh rows store the Posh order number. Website rows do not.
            _add_coverage(
                coverage, row.get("email"), bool(str(row.get("order_id") or "").strip()),
                start, end, row.get("venue"))
    except Exception:
        log.exception("Posh follow-up job-ledger lookup failed")
    return coverage


def _covers(start, end, night):
    if not night or not start or not end:
        return False
    return start <= night <= end


def _confirmation_source(conf):
    return str((conf or {}).get("source") or "").strip().lower()


def is_explicit_non_posh(conf):
    return _confirmation_source(conf) in NON_POSH_SOURCES


def is_posh_confirmation(conf, coverage):
    """True when this confirmation is a Posh guest email.

    An explicit source tag wins. Untagged mail is Posh only when a Posh job
    covers that guest and night and no non-Posh job does.
    """
    if not isinstance(conf, dict):
        return False
    src = _confirmation_source(conf)
    if src == "posh" or conf.get("posh") is True:
        return True
    if src in NON_POSH_SOURCES:
        return False
    email = address_of(conf.get("to"))
    night = conf.get("last_night")
    night_s = night.isoformat() if hasattr(night, "isoformat") else str(night or "")[:10]
    rows = (coverage or {}).get(email) or []
    if not night_s:
        return bool(rows) and all(row[0] for row in rows)
    posh = other = False
    for row in rows:
        flag, start, end = row[0], row[1], row[2]
        if not _covers(start, end, night_s):
            continue
        if flag:
            posh = True
        else:
            other = True
    return posh and not other


def coverage_venues(conf, coverage):
    """Posh clubs recorded for this guest and night, when the email named none."""
    email = address_of((conf or {}).get("to"))
    night = (conf or {}).get("last_night")
    night_s = night.isoformat() if hasattr(night, "isoformat") else str(night or "")[:10]
    found = []
    for row in (coverage or {}).get(email) or []:
        flag, start, end = row[0], row[1], row[2]
        venues = row[3] if len(row) > 3 else ()
        if not flag:
            continue
        if night_s and not _covers(start, end, night_s):
            continue
        for venue in venues or ():
            if venue not in found:
                found.append(venue)
    return found


def confirmation_is_guestlistgo(conf):
    """True when this confirmation is GuestlistGo, by source, subject, or sender."""
    if _confirmation_source(conf) == "guestlistgo":
        return True
    blob = " ".join(str((conf or {}).get(k) or "") for k in ("subject", "from")).lower()
    return "guestlistgo" in blob or "confirmations@guestlistgo.me" in blob


def followup_paused(conf, coverage):
    """True when this Posh confirmation's 7-day follow-up must not send.

    Blanket pause skips every Posh confirmation. A club list skips one only
    when every club on it (or, if the email named none, every club on the
    matching Posh job) is paused. A LIV confirmation is kept. An unknown
    club is kept too, so a list never swallows a venue it does not name.
    GuestlistGo confirmations are not paused here. Playmaker's follow-up
    skips them on its own, including clubs on the Playmaker pause list.
    """
    if confirmation_is_guestlistgo(conf):
        return False
    if not is_posh_confirmation(conf, coverage):
        return False
    scope = pause_scope()
    if scope == "all":
        return True
    if not scope:
        return False
    names = [v for v in ((conf or {}).get("venues") or []) if str(v or "").strip()]
    if not names:
        names = coverage_venues(conf, coverage)
    return clubs_paused(names)


def _followup_key(conf):
    email = address_of((conf or {}).get("to"))
    night = (conf or {}).get("last_night")
    if not email or not night:
        return None
    night_s = night.isoformat() if hasattr(night, "isoformat") else str(night)[:10]
    return (email, night_s)


def without_posh_followups(confirmations, coverage=None):
    """Drop paused Posh confirmations.

    Blanket pause drops every Posh confirmation. A club list drops one only
    when every club it covers is paused. A night stays in the list when any
    confirmation for that guest and night is explicitly non-Posh, so a
    website follow-up is not swallowed by a Posh order on the same address.
    When the pause is off the list is unchanged.
    """
    confirmations = list(confirmations or [])
    if pause_scope() is None:
        return confirmations
    if coverage is None:
        coverage = followup_coverage()
    posh_keys = set()
    keep_keys = set()
    for conf in confirmations:
        key = _followup_key(conf)
        if not key:
            continue
        if is_explicit_non_posh(conf):
            keep_keys.add(key)
        elif followup_paused(conf, coverage):
            posh_keys.add(key)
    drop = posh_keys - keep_keys
    if not drop:
        return confirmations
    kept = []
    for conf in confirmations:
        key = _followup_key(conf)
        if key and key in drop:
            log.info("Follow-up skipped for %s (last night %s): Posh guest emails paused", key[0], key[1])
            continue
        kept.append(conf)
    return kept
