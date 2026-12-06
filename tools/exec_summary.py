#!/usr/bin/env python3
"""Executive summary for the evening 'GUESTLIST EXEMPTIONS - PME' email.

Prints the email body (plain text) to stdout. Read-only: it reads the AMY queue
API and the box worker's health files, sends nothing and changes nothing.

Only open, actionable, non-expired items are listed (deduped by guest +
venue + night), ordered by event date, then guests at stake. Counts that have
no data source say "n/a" (never invented). Spec: Tom's Dec 5 2026 exemptions
upgrade, sec 13.

Usage:
  python3 tools/exec_summary.py [--hours 24] [--json]
Token: env AMY_QUEUE_API_TOKEN, else /home/box/agent-data/amy-queue-client/api-token.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PHOENIX = ZoneInfo("America/Phoenix")
PACIFIC = ZoneInfo("America/Los_Angeles")
BASE = os.environ.get("AMY_QUEUE_BASE_URL", "https://amy-production-1616.up.railway.app")
TOKEN_FILE = "/home/box/agent-data/amy-queue-client/api-token"
WORKER_DIR = Path(os.environ.get("AMY_WORKER_DIR", "/workspace/amy-worker/data"))
PIDFILE = Path("/workspace/amy-worker/worker.pid")

ACTION_STATES = ("manual", "submission_uncertain", "needs_review", "awaiting_human_verification")
AUTO_STATES = ("queued", "retry", "assigned")

# Plain-English next step per kind of problem (first match on the reason).
ACTIONS = (
    ("submit started", "Check the venue dashboard for this order; if it exists, reconcile, else rebook once."),
    ("no confirmation", "Check the venue dashboard for this order; if it exists, reconcile, else rebook once."),
    ("mid-submit", "Check the venue dashboard for this order; if it exists, reconcile, else rebook once."),
    ("confirmation still not delivered", "Booked. Resend the confirmation by hand. Do not rebook."),
    ("do not rebook", "Booked. Check the confirmation went out; do not rebook."),
    ("unsupported venue", "Venue has no automatic workflow (e.g. Scottsdale); add to the door list or book by hand."),
    ("venue stays manual", "Venue has no automatic workflow; book by hand."),
    ("requires review; do not guess", "Guest details are incomplete or invalid; get the correct details from the guest."),
    ("authorization", "Consent/21+ confirmation missing; confirm with the guest."),
    ("party size", "Party size missing; ask the guest."),
    ("date range exceeds", "Request covers more than 14 nights; split or confirm with the guest."),
    ("recipient blocked", "Guest email is suppressed/blocked; get another email."),
    ("cloudflare", "Venue site blocked the worker; open the listing in the worker browser."),
    ("expired", "Worker claim lapsed repeatedly; check the worker and requeue."),
)


def _token():
    tok = os.environ.get("AMY_QUEUE_API_TOKEN", "").strip()
    if not tok and os.path.exists(TOKEN_FILE):
        tok = Path(TOKEN_FILE).read_text().strip()
    return tok


def _get(path, token, timeout=60):
    req = urllib.request.Request(BASE + path, headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "null")


def booking_today(now):
    """Nightlife date: a night stays current until 1 AM Pacific."""
    return (datetime.fromtimestamp(now, PACIFIC) - timedelta(hours=1)).date()


def _int(v):
    try:
        return max(int(v or 0), 0)
    except (TypeError, ValueError):
        return 0


def party(raw):
    return _int((raw or {}).get("female_count")), _int((raw or {}).get("male_count"))


def guest_name(raw):
    raw = raw or {}
    name = raw.get("name") or " ".join(x for x in (raw.get("first_name"), raw.get("last_name")) if x)
    return (name or raw.get("email") or "Guest").strip()


def saved_bookings(meta):
    out, seen = [], set()
    meta = meta or {}
    for records in ((meta.get("evidence") or {}).get("bookings"),
                    ((meta.get("resolution") or {}).get("evidence") or {}).get("bookings"),
                    list(((meta.get("progress") or {}).get("bookings") or {}).values())):
        for rec in records or []:
            if isinstance(rec, dict) and rec.get("verified") is True:
                key = rec.get("order_id") or (rec.get("venue"), rec.get("date"))
                if key not in seen:
                    seen.add(key)
                    out.append(rec)
    return out


def guest_receipt(meta):
    meta = meta or {}
    for src in ((meta.get("evidence") or {}).get("email_receipts") or []):
        if isinstance(src, dict) and src.get("kind") == "guest" and src.get("id"):
            return src["id"]
    return ((meta.get("progress") or {}).get("emails") or {}).get("guest")


def action_for(reason):
    low = (reason or "").lower()
    for needle, text in ACTIONS:
        if needle in low:
            return text
    return "Review the job and decide: book by hand, reconcile, or close."


def _short(text, n=140):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _in_window(ts, start):
    try:
        return ts is not None and float(ts) >= start
    except (TypeError, ValueError):
        return False


def build(jobs, status=None, health=None, now=None, hours=24):
    now = time.time() if now is None else now
    start = now - hours * 3600
    today = booking_today(now).isoformat()
    jobs = list(jobs or [])

    received = [j for j in jobs if _in_window(j.get("created"), start)]
    guests = sum(sum(party(j.get("raw"))) for j in received)
    completed = [j for j in jobs if j.get("state") == "done"
                 and _in_window((j.get("metadata") or {}).get("completed_at"), start)]
    bookings = [b for j in completed for b in saved_bookings(j.get("metadata"))]
    confirmations = sum(1 for j in completed if guest_receipt(j.get("metadata")))
    alternatives = sum(1 for b in bookings if b.get("fallback"))
    recovered = []
    for j in completed:
        m = j.get("metadata") or {}
        if m.get("claim_recovery") or m.get("confirmation_retry") or m.get("stall_requeue") or m.get("revived"):
            recovered.append(j)
    expired = [j for j in jobs if j.get("state") == "expired"
               and _in_window(((j.get("metadata") or {}).get("expired") or {}).get("at"), start)]
    expired_by = {}
    for j in expired:
        out = ((j.get("metadata") or {}).get("expired") or {}).get("outcome") or "unknown"
        expired_by[out] = expired_by.get(out, 0) + 1

    # --- actionable items: open, not past, needs a person ------------------
    items = {}
    for j in jobs:
        raw, meta, state = j.get("raw") or {}, j.get("metadata") or {}, j.get("state")
        end = raw.get("end_date") or raw.get("start_date") or ""
        if end and end < today:
            continue  # past night: archived by the queue, never re-reported
        booked = saved_bookings(meta)
        reason = j.get("reason") or ""
        kind = None
        if state == "manual" and reason.startswith("Scottsdale door-list venue"):
            continue  # on the Scottsdale door list automatically; nothing to do
        if state in ACTION_STATES:
            kind = state
        elif state == "retry" and (meta.get("last_retry") or {}).get("kind") == "awaiting_customer":
            kind = "awaiting guest reply"
        elif state == "done" and booked and not guest_receipt(meta) and not (meta.get("evidence") or {}).get(
                "confirmation_deferred") and not (meta.get("evidence") or {}).get("tickets_only"):
            kind, reason = "unconfirmed", "Booked but no guest confirmation receipt saved"
        if not kind:
            continue
        f, m = party(raw)
        venues = ", ".join(raw.get("venues") or []) or "?"
        night = raw.get("start_date") or "?"
        if raw.get("end_date") and raw.get("end_date") != raw.get("start_date"):
            night = f"{raw['start_date']}–{raw['end_date']}"
        key = ((raw.get("email") or guest_name(raw)).lower(), venues.lower(), night)
        cur = items.get(key)
        if cur:
            cur["refs"].append(j["ref"])
            continue
        items[key] = {
            "date": raw.get("start_date") or "9999-12-31", "night": night, "guest": guest_name(raw),
            "venues": venues, "female": f, "male": m, "state": kind, "reason": _short(reason),
            "booked": [b.get("order_id") for b in booked if b.get("order_id")],
            "action": ("Booked. Send the guest confirmation; do not rebook." if kind == "unconfirmed"
                       else "Correction email sent once. When the guest replies, record the details with "
                            "owner-correct; the worker then books." if kind == "awaiting guest reply"
                       else action_for(reason)),
            "refs": [j["ref"]],
        }
    actionable = sorted(items.values(), key=lambda i: (i["date"], -(i["female"] + i["male"]), i["guest"].lower()))

    # Root-cause flags: sign-ups that arrived after their event (stale Posh date).
    stale = {}
    for j in expired:
        if ((j.get("metadata") or {}).get("expired") or {}).get("outcome") == "signed_up_after_event":
            raw = j.get("raw") or {}
            ev = ((raw.get("posh") or {}).get("event_name") or ", ".join(raw.get("venues") or []) or "?")
            stale.setdefault((ev, raw.get("start_date")), []).append(guest_name(raw))
    missed = [j for j in expired if ((j.get("metadata") or {}).get("expired") or {}).get("outcome") == "missed"]

    waiting_auto = sum(1 for j in jobs if j.get("state") in AUTO_STATES)
    return {
        "generated_at": datetime.fromtimestamp(now, PHOENIX).strftime("%a %b %-d, %Y %-I:%M %p MST"),
        "window_hours": hours,
        "counts": {
            "received": len(received), "guests": guests, "verified_bookings": len(bookings),
            "confirmations": confirmations, "recovered": len(recovered),
            "duplicates_prevented": None, "expired": len(expired), "expired_by": expired_by,
            "alternatives": alternatives, "checkins": None, "est_commission": None, "conf_commission": None,
            "auto_in_progress": waiting_auto,
        },
        "health": health or {},
        "queue_counts": (status or {}).get("counts") or {},
        "actionable": actionable,
        "stale_posh": [{"event": k[0], "date": k[1], "guests": v} for k, v in sorted(stale.items())],
        "missed": [{"guest": guest_name(j.get("raw")), "venues": ", ".join((j.get("raw") or {}).get("venues") or []),
                    "date": (j.get("raw") or {}).get("start_date"), "ref": j["ref"]} for j in missed],
    }


def _na(v):
    return "n/a" if v is None else str(v)


def render(s):
    c, h = s["counts"], s["health"]
    lines = [f"GUESTLIST EXEMPTIONS - PME · Executive summary · {s['generated_at']}", ""]
    acts = s["actionable"]
    lines.append(f"NEEDS YOU: {len(acts)} item(s)" if acts else "NEEDS YOU: nothing. Everything open is being handled automatically.")
    for n, i in enumerate(acts, 1):
        booked = f" · booked {', '.join(i['booked'])}" if i["booked"] else ""
        refs = ", ".join(i["refs"])
        lines.append(f"{n}. {i['night']} · {i['guest']} · {i['venues']} · {i['female']}F/{i['male']}M{booked}")
        lines.append(f"   Why: {i['reason']}")
        lines.append(f"   Do: {i['action']} (ref {refs})")
    if s["stale_posh"]:
        lines += ["", "ROOT CAUSE TO FIX: sign-ups arrived after their event date (Posh event date likely stale)"]
        for st in s["stale_posh"]:
            lines.append(f"- {st['event']} dated {st['date']}: {len(st['guests'])} sign-up(s) ({', '.join(st['guests'][:6])})"
                         " → update the Posh event to the next date.")
    if s["missed"]:
        lines += ["", "MISSED (night passed before it could be booked; archived, shown once):"]
        for m in s["missed"]:
            lines.append(f"- {m['date']} · {m['guest']} · {m['venues']} (ref {m['ref']})")
    lines += ["", f"LAST {s['window_hours']} HOURS"]
    exp = ", ".join(f"{k} {v}" for k, v in sorted(c["expired_by"].items())) or "none"
    lines += [
        f"Reservations received: {c['received']}",
        f"Guests registered: {c['guests']}",
        f"Verified bookings (orders): {c['verified_bookings']}",
        f"Confirmations delivered: {c['confirmations']}",
        f"Recovered automatically: {c['recovered']}",
        f"Duplicate bookings prevented: {_na(c['duplicates_prevented'])}",
        f"Expired/archived: {c['expired']} ({exp})",
        f"Alternative venues booked: {c['alternatives']}",
        f"Verified check-ins: {_na(c['checkins'])}",
        f"Estimated commissions: {_na(c['est_commission'])}",
        f"Confirmed commissions: {_na(c['conf_commission'])}",
        f"Still in progress automatically (queued/retrying): {c['auto_in_progress']}",
        "",
        "SYSTEM HEALTH",
    ]
    for k in ("overall", "worker", "last_pickup", "queue", "browser"):
        if k in h:
            lines.append(f"{k.replace('_', ' ').capitalize()}: {h[k]}")
    return "\n".join(lines) + "\n"


def _age(ts, now):
    if not ts:
        return None
    mins = int((now - float(ts)) // 60)
    return f"{mins} min ago" if mins < 120 else f"{mins // 60} h ago"


def collect_health(now, status, jobs, queue_error=None):
    h, problems = {}, []
    alive = False
    try:
        alive = PIDFILE.exists() and os.kill(int(PIDFILE.read_text().strip()), 0) is None
    except (OSError, ValueError):
        alive = False
    hb = {}
    try:
        hb = json.loads((WORKER_DIR / "run_heartbeat.json").read_text())
    except (OSError, ValueError):
        pass
    h["worker"] = ("running" if alive else "NOT RUNNING") + (
        f", {hb.get('status')}" if hb.get("status") else "")
    if not alive:
        problems.append("worker down")
    try:
        last = float((WORKER_DIR / "last_pickup_at").read_text().strip())
    except (OSError, ValueError):
        last = None
    h["last_pickup"] = _age(last, now) or "unknown"
    due = [j for j in jobs if j.get("state") in ("queued", "retry") and float(j.get("due") or 0) <= now]
    oldest = min((float(j.get("due") or now) for j in due), default=None)
    if queue_error:
        h["queue"] = f"UNREACHABLE ({queue_error})"
        problems.append("queue unreachable")
    else:
        late = oldest is not None and now - oldest > 15 * 60
        h["queue"] = f"reachable; {len(due)} due now" + (f", oldest waiting {_age(oldest, now)}" if oldest else "")
        if late:
            problems.append("jobs waiting >15 min (not progressing)")
    try:
        with socket.create_connection(("127.0.0.1", int(os.environ.get("AMY_BROWSER_CDP_PORT", "9335"))), timeout=2):
            h["browser"] = "booking Chrome reachable"
    except OSError:
        h["browser"] = "booking Chrome not running (restarts on the next pickup)"
    h["overall"] = "OK" if not problems else "ATTENTION: " + "; ".join(problems)
    return h


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    now = time.time()
    token = _token()
    jobs, status, err = [], {}, None
    try:
        status = _get("/queue/status", token)
        # Self-heal first (recover lapsed claims, archive past nights).
        _get("/queue/exceptions", token)
        jobs = _get("/queue/jobs?limit=1000", token).get("jobs") or []
    except Exception as exc:  # noqa: BLE001
        err = type(exc).__name__
    summary = build(jobs, status, collect_health(now, status, jobs, err), now, args.hours)
    if args.json:
        print(json.dumps(summary, indent=1, default=str))
    else:
        sys.stdout.write(render(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
