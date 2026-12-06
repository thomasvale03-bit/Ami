"""Open issues for the daily GUESTLIST EXEMPTIONS - PME email (~8:30 PM MST).

Tom (Dec 1 2026): when a TAO/urvenue page still will not load after a same-tab
refresh and a new tab, do not drop, hold, or reroute the job. Flag it here so
the evening exemptions email can list it, and leave the job on retry so the
next pickup tries again. Never emails the guest.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("amy.exemptions")

PHOENIX = ZoneInfo("America/Phoenix")
FILENAME = "exemptions.jsonl"

REASON_PAGE_LOAD = "page wouldn't load after refresh + new tab"
SUGGESTED_FIX_PAGE_LOAD = (
    "Leave the job on retry so the next pickup tries again. "
    "If it is still failing at the evening review, open the listing in the "
    "worker browser (refresh or a new tab) and complete the booking by hand; "
    "do not treat the list as closed and do not send a hold email."
)


def path_for(work_dir):
    return Path(work_dir) / FILENAME


def _now_iso(now=None):
    if now is None:
        return datetime.now(PHOENIX).isoformat(timespec="seconds")
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(now, PHOENIX).isoformat(timespec="seconds")
    return str(now)


def flag(work_dir, *, ref, guest, venue, night, reason=REASON_PAGE_LOAD,
         suggested_fix=SUGGESTED_FIX_PAGE_LOAD, email="", party=None, detail="",
         now=None):
    """Record one open exemption (latest write for a ref wins). Returns the record."""
    rec = {
        "ref": ref,
        "guest": guest or "",
        "email": (email or "").strip().lower(),
        "venue": venue or "",
        "date": night or "",
        "reason": reason,
        "suggested_fix": suggested_fix,
        "detail": (detail or "")[:400],
        "party": party or {},
        "status": "open",
        "at": _now_iso(now),
    }
    path = path_for(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, default=str) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    log.warning("EXEMPTION %s: %s — %s %s — %s", rec["ref"], rec["guest"],
                rec["venue"], rec["date"], rec["reason"])
    return rec


def clear(work_dir, ref, now=None):
    """Mark a ref's exemption resolved (e.g. a later pickup booked it)."""
    rec = {"ref": ref, "status": "resolved", "at": _now_iso(now)}
    path = path_for(work_dir)
    if not path.exists():
        return rec
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return rec


def open_items(work_dir):
    """Latest record per ref, only those still open."""
    path = path_for(work_dir)
    if not path.exists():
        return []
    latest = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        ref = rec.get("ref")
        if ref:
            latest[ref] = rec
    return [rec for rec in latest.values() if rec.get("status") == "open"]


def report_lines(items=None, work_dir=None):
    """Plain-text lines for the GUESTLIST EXEMPTIONS - PME email.

    Section header plus one guest/venue/date/reason/suggested-fix line each.
    Empty list when nothing is open.
    """
    items = list(items if items is not None else open_items(work_dir))
    if not items:
        return []
    lines = ["PAGE WOULD NOT LOAD (still on retry; do not close as held or booked)"]
    for rec in items:
        guest = rec.get("guest") or "Guest"
        venue = rec.get("venue") or "unknown venue"
        night = rec.get("date") or "unknown date"
        party = rec.get("party") or {}
        female, male = party.get("female_count"), party.get("male_count")
        party_bit = ""
        if female is not None or male is not None:
            party_bit = f", {female or 0}F/{male or 0}M"
        reason = rec.get("reason") or REASON_PAGE_LOAD
        fix = rec.get("suggested_fix") or SUGGESTED_FIX_PAGE_LOAD
        lines.append(f"{guest} — {venue}, {night}{party_bit} — {reason}. Suggested fix: {fix}")
    return lines
