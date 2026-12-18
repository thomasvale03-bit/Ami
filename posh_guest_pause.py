"""PAUSE_POSH_GUEST_EMAILS: pause guest-facing mail for Posh orders only.

Truthy values are ``1``, ``true``, ``yes``, and ``on`` (any case). Unset,
empty, or any other value leaves Posh guest mail on. Bookings, team@
summaries, and website/direct guests are never paused.

A confirmation this switch skips is recorded on the job and is not sent
later, including after the switch is turned back off. Follow-ups resume
for confirmations that were actually sent once the switch is off.
"""
import logging
import os
import re

log = logging.getLogger("amy.posh_pause")

ENV = "PAUSE_POSH_GUEST_EMAILS"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
# Saved on completion evidence so the queue can finish without a guest receipt.
EVIDENCE_FLAG = "posh_guest_email_paused"
# Explicit sources that are never treated as Posh, even if the same address
# also has a Posh job.
NON_POSH_SOURCES = frozenset({
    "website", "direct", "manual", "playmaker", "guestlistgo", "form", "watchdog",
})
_POSH_BODY_RE = re.compile(r"Posh order\s*:|Source:\s*Posh\b", re.I)
_ADDRESS_RE = re.compile(r"<([^>]+)>")


def enabled():
    """True when guest-facing Posh confirmations and follow-ups must not send."""
    return os.environ.get(ENV, "").strip().lower() in _TRUTHY


def is_posh(raw):
    """A Posh order: source Posh, or a nested Posh order number."""
    if not isinstance(raw, dict):
        return False
    if str(raw.get("source") or "").strip().lower() == "posh":
        return True
    posh = raw.get("posh")
    return isinstance(posh, dict) and bool(str(posh.get("order_number") or "").strip())


def guest_suppressed(raw):
    """True when this request's guest-facing mail is paused right now."""
    return enabled() and is_posh(raw)


def source_for(raw):
    """Stable source tag stored on a branded send (``posh``, ``website``, ...)."""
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


def _add_coverage(coverage, email, is_posh_row, start, end):
    email = address_of(email)
    if not email or "@" not in email:
        return
    coverage.setdefault(email, []).append((bool(is_posh_row), *_span(start, end)))


def followup_coverage():
    """email -> [(is_posh, start, end)] from the queue and the job ledger.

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
                    raw.get("start_date"), raw.get("end_date") or raw.get("start_date"))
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
            _add_coverage(coverage, row.get("email"), bool(str(row.get("order_id") or "").strip()), start, end)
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
        return bool(rows) and all(flag for flag, _start, _end in rows)
    posh = other = False
    for flag, start, end in rows:
        if not _covers(start, end, night_s):
            continue
        if flag:
            posh = True
        else:
            other = True
    return posh and not other


def _followup_key(conf):
    email = address_of((conf or {}).get("to"))
    night = (conf or {}).get("last_night")
    if not email or not night:
        return None
    night_s = night.isoformat() if hasattr(night, "isoformat") else str(night)[:10]
    return (email, night_s)


def without_posh_followups(confirmations, coverage=None):
    """Drop Posh confirmations while the pause is on.

    A night stays in the list when any confirmation for that guest and night
    is explicitly non-Posh, so a website follow-up is not swallowed by a Posh
    order on the same address. When the pause is off the list is unchanged.
    """
    confirmations = list(confirmations or [])
    if not enabled():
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
        elif is_posh_confirmation(conf, coverage):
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
