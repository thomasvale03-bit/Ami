"""Guest-detail validation and the one-time correction email (Tom's Dec 5
2026 spec sec 7). Never invents customer details: an unusable name, email or
ZIP keeps the job pending and asks the guest once, in the wording Tom used for
the LAVO Brunch guest on Dec 5 2026. Pure functions; the worker sends.
"""
from __future__ import annotations

import html as _html
import re
from datetime import date

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}$")
ZIP_RE = re.compile(r"^\d{5}(-\d{4})?$")
# Jobs whose guest was already asked by hand (never email again).
NO_CORRECTION_EMAIL_REFS = frozenset({"1a1de65fcaa8eb6b"})  # LAVO Dec 12, emailed by Tom Dec 5


def _letters(text):
    return sum(1 for ch in (text or "") if ch.isalpha())


def name_problem(raw):
    """'' when usable; else a short code: 'emoji' (no letters at all) or 'incomplete'."""
    raw = raw or {}
    full = (raw.get("name") or " ".join(x for x in (raw.get("first_name"), raw.get("last_name")) if x) or "").strip()
    first = (raw.get("first_name") or full.split(" ")[0] if full else "").strip()
    if not full or _letters(full) == 0:
        return "emoji"
    if _letters(first) == 0 or _letters(full) < 2:
        return "incomplete"
    return ""


def problems(raw):
    """List of problem codes for a source request: name_emoji / name_incomplete /
    email / zip. Missing ZIP is fine (the default billing ZIP is used)."""
    raw = raw or {}
    out = []
    n = name_problem(raw)
    if n:
        out.append("name_" + n)
    if not EMAIL_RE.match(str(raw.get("email") or "").strip()):
        out.append("email")
    z = str(raw.get("billing_zip") or "").strip()
    if z and not ZIP_RE.match(z):
        out.append("zip")
    return out


def _night_label(iso):
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso or "")
    return d.strftime("%A %B ") + str(d.day)


def _short_night(iso):
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso or "")
    return d.strftime("%a %b ") + str(d.day)


def correction_email(raw, codes, provider="TAO"):
    """Branded PME payload for /send-branded (no commas/semicolons in the subject)."""
    raw = raw or {}
    venue = ", ".join(raw.get("venues") or []) or "guest list"
    venue_short = venue.replace(" Party Brunch", " Brunch").replace(" Nightclub", "")
    night = raw.get("start_date") or ""
    source = "Posh order" if (raw.get("posh") or str(raw.get("source", "")).lower() == "posh") else "sign-up"
    why = []
    if "name_emoji" in codes:
        why.append(f"the name on your {source} is only emojis, and {provider} needs a real name to put you on the list")
    elif "name_incomplete" in codes:
        why.append(f"the name on your {source} isn't a full name, and {provider} needs a real name to put you on the list")
    if "zip" in codes:
        why.append("the ZIP code on your sign-up doesn't look right")
    ask = []
    if any(c.startswith("name_") for c in codes):
        ask.append("Your first and last name as it appears on your ID")
    if "zip" in codes or any(c.startswith("name_") for c in codes):
        ask.append("Your ZIP code")
    reason = " and ".join(why)
    subject = f"Quick fix needed for your {venue_short} guest list - {_short_night(night)}".replace(",", "").replace(";", "")
    paras = [
        "Hi there,",
        f"Thanks for signing up for the {venue} guest list on {_night_label(night)}. "
        f"We couldn't finish your sign-up because {reason}.",
        "Just reply to this email with:\n" + "\n".join(f"- {a}" for a in ask),
        "As soon as we have them, we'll get you on the list and send your confirmation.",
        "Questions? Email info@playmakerentertainment.com",
        "Playmaker Entertainment",
    ]
    text = "\n\n".join(paras)
    html = "".join("<p>" + _html.escape(p).replace("\n", "<br>") + "</p>" for p in paras)
    to = str(raw.get("email") or "").strip()
    return {"to": to, "subject": subject, "text": text, "html": html,
            "dedupe_query": f'to:{to} subject:"{subject}"'}
