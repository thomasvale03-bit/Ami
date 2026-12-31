"""Guest + team emails for the Railway booking worker.

Same wording/subjects AMYI used for queue jobs in November 2026
("You're on the Playmaker Entertainment guest list for <date>" to the guest,
"Signed up: <name> — <date>" to team@). Pure functions: no sending here.
"""
import re
from datetime import date

from config import rules
import html as _html

from templates import html_emails
from templates.emails import CAPACITY_LINE
from templates import cover_wording

TEAM_TO = rules.PLAYMAKER_EMAIL
# Never route guest-list mail to these (Thomas, Nov 8 2026: no Jarvis).
BLOCKED_RECIPIENTS = frozenset({"infojarvis@mail.grokbot.com"})
GUESTLISTGO_FROM = "confirmations@guestlistgo.me"
GUESTLISTGO_CONTACT = "Questions? Email info@guestlistgo.me"


# Thomas (Nov 21 2026): guest emails never promise line-jumping of any kind.
LINE_PRIORITY_RE = re.compile(r"skip(?:ping)?[\s-]+(?:the[\s-]+)?(?:line|queue)|line[\s-]+priority"
                              r"|priority[\s-]+(?:entry|line|access)|(?:front|jump|bypass)[\s-]+(?:of[\s-]+)?the[\s-]+line",
                              re.I)


def _long(iso):
    d = date.fromisoformat(iso)
    return f"{d.strftime('%A %B')} {d.day}"


def _month_day(iso):
    d = date.fromisoformat(iso)
    return f"{d.strftime('%B')} {d.day}"


def date_label(start, end):
    if start == end:
        return _month_day(start)
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    if s.month == e.month:
        return f"{_month_day(start)} to {e.day}"
    return f"{_month_day(start)} to {_month_day(end)}"


def _party(female, male):
    parts = []
    if female:
        parts.append(f"{female} female guest{'s' if female != 1 else ''}")
    if male:
        parts.append(f"{male} male guest{'s' if male != 1 else ''}")
    return " and ".join(parts) or "0 guests"


def guest_subject(start, end, brand="playmaker"):
    name = "GuestlistGo" if brand == "guestlistgo" else "Playmaker Entertainment"
    return f"You're on the {name} guest list for {date_label(start, end)}"


def drais_guest_subject(start, end, brand="playmaker"):
    name = "GuestlistGo" if brand == "guestlistgo" else "Playmaker Entertainment"
    return f"You're on the list: Drai's After Hours — {name} ({date_label(start, end)})"


UPDATE_NOTE = "Updated confirmation: this adds your newest booking to anything we sent you before. All orders listed stay active."


def update_subject(subject, bookings):
    """'Updated:' repeat subject (owner rule) made unique by the order IDs it
    covers, so /send-branded never mistakes a new order for an already-sent
    confirmation, while a retry of the same update is still deduped."""
    # urvenue refs (UV-...) are internal and never shown to the guest; those
    # nights are named by venue + date instead, which keeps each update's
    # subject unique for /send-branded dedupe (Thomas, Nov 21 2026).
    ids = sorted({i[:8] for b in bookings if b.get("order_id") and not _hides_order_id(b) for i in order_ids_of(b)})
    uv = sorted({(b["date"], b["venue"]) for b in bookings if _hides_order_id(b)})
    parts = ([f"Order {' + '.join(ids)}"] if ids else []) + [
        f"{v} {date.fromisoformat(d).strftime('%b')} {date.fromisoformat(d).day}" for d, v in uv]
    tail = f" ({' + '.join(parts)})" if parts else ""
    return ("Updated: " + subject + tail).replace(",", "").replace(";", "")


def pending_note(pending, raw=None):
    """Guest-facing line for nights of the same request still waiting for
    their guest list to open (they follow in one Updated confirmation)."""
    if not pending:
        return ""
    items = "; ".join(f"{_long(n)} - {v}" for v, n in sorted(pending, key=lambda p: (p[1], p[0])))
    nye = nye_note([n for _, n in pending], raw=raw)
    return (f"Still to come: {items}. That guest list isn't posted yet. We'll sign you up as soon as "
            "it opens and send you one updated confirmation." + ((" " + nye) if nye else ""))


URVENUE_SYSTEM = "urvenue"


def is_urvenue(b):
    return (b or {}).get("system") == URVENUE_SYSTEM


SPEAKEASY_SYSTEM = "speakeasy"


def _hides_order_id(b):
    """urvenue and Speakeasy LIV refs are internal. Guests see the venue and date."""
    return is_urvenue(b) or is_liv(b) or is_tao_no_order(b)


def order_ids_of(b):
    """Every order behind one booking row (a capped list takes several submissions)."""
    ids = [str(i) for i in (b.get("order_ids") or []) if i]
    return ids or ([str(b["order_id"])] if b.get("order_id") else [])


def order_label(b):
    return " + ".join(order_ids_of(b))


def split_note(bookings):
    """Guest-facing line when part of the party went to a second list."""
    parts = [b for b in bookings if b.get("split_of") and b.get("party")]
    if not parts:
        return ""
    bits = []
    for b in sorted(bookings, key=lambda b: (b["date"], b["venue"])):
        if b.get("party") and (b.get("split_of") or any(x.get("split_of") == b["venue"] and x["date"] == b["date"]
                                                        for x in parts)):
            bits.append(f"{b['venue']} ({_party(b['party'].get('female_count'), b['party'].get('male_count'))})")
    return ("That list only takes so many guests at a time, so your group is split across: "
            + " and ".join(bits) + ". Everyone in your party is on a guest list.")


def is_tao_no_order(b):
    """TAO accepted the guest but issued no order ID (already on the list)."""
    rec = b or {}
    return rec.get("no_order_id") is True or str(rec.get("order_id") or "") == "TAO accepted, no order id"


# Wynn venues booked on urvenue: Wynn emails the guest and the reservation
# lives in the Wynn Resorts app (Thomas, Nov 21 2026). LIV / LIV Beach do not
# get this section.
WYNN_VENUES = frozenset({"XS Nightclub", "Encore Beach Club", "Encore Beach Club At Night"})
WYNN_INTRO = "Your guest list reservation for {names} lives in the Wynn Resorts app."
WYNN_STEPS = (
    ("Check your email.", "Wynn sends you a confirmation once we book you, and you're on the list from that moment."),
    ("Open the Wynn Resorts app.", "Tap the link in that Wynn confirmation. If you don't have the app yet, "
                                   "it takes you to download it first."),
    ("Sign in or join Wynn Rewards with the same email you signed up with.",
     "That's how the app finds your reservation."),
    ("Find it under My Itinerary.", "It's right on the app's home screen."),
    ("Show your QR code at the door.", "One QR code covers your whole reservation. It's tied to your account "
                                       "and can't be transferred."),
)


def is_wynn(b):
    return is_urvenue(b) and b.get("venue") in WYNN_VENUES


def _names(venues):
    venues = list(dict.fromkeys(venues))
    return venues[0] if len(venues) == 1 else ", ".join(venues[:-1]) + " and " + venues[-1]


def _sorted(bookings):
    return sorted(bookings, key=lambda b: (b["date"], b["venue"]))


LIV_VENUES = ("LIV Nightclub", "LIV Beach")
LIV_HEADINGS = {"LIV Nightclub": "LIV @ FONTAINEBLEAU HOTEL", "LIV Beach": "LIV BEACH @ FONTAINEBLEAU HOTEL"}
LIV_TOP = ("TOM\u2019s V (PME) GUESTLIST", "(Footfall promoter)", "", "Save or Screenshot This EMAIL to get in")
LIV_BOTTOM = ("-IMPORTANT-", "\U0001F6A8come earlier to avoid a big line wait & dress to impress\U0001F6A8", "",
              "NO ATHLETIC GEAR", "NO SHORTS(men)", "", "\U0001F525This Email Is Your Ticket \U0001F525", "",
              "*U R on TOM Vale (PME) guestlist", "-Show this EMAIL at Check in & ID")
LIV_NO_TERMS = "Guestlist terms will be confirmed"
TICKET_IN_LINE = LIV_TOP[3]  # this email is the door ticket for LIV / LIV Beach
TICKET_IN_MARK = "<!-- Ticket-in banner -->"
TICKET_IN_EMOJI = "\U0001F39F\uFE0F"  # 🎟️


def is_liv(b):
    """LIV door-ticket nights. Historical rows were system urvenue; new rows
    are system speakeasy (FOOTFALL LLC on manager.spkeasy.com)."""
    rec = b or {}
    return rec.get("venue") in LIV_VENUES and rec.get("system") in (URVENUE_SYSTEM, SPEAKEASY_SYSTEM)


def _liv_day(iso):
    d = date.fromisoformat(iso)
    return f"{d.strftime('%A %b')} {d.day}"


LIV_NYE_DATE = "2026-12-31"
# Tom, Dec 31 2026 9:22 AM PT: LIV NYE guest list is open for ladies only;
# guys get reduced cover. Guest wording avoids free/comp/complimentary.
LIV_NYE_LINES = ("NYE guest list is for ladies only.", "Guys get reduced cover.")
LIV_NYE_UPDATE_NOTE = (
    "Great news \u2014 the LIV Nightclub NYE guest list is now open, and you're on the list! "
    "The NYE guest list is for ladies only; guys get reduced cover. "
    "Please disregard our earlier tickets-only email."
)


def is_liv_nye(b):
    return (b or {}).get("venue") == "LIV Nightclub" and str((b or {}).get("date") or "") == LIV_NYE_DATE


def liv_nights(bookings, rules=None):
    """[(venue, [(night label lines...)], ...)] per LIV venue, Tom's format.
    Terms only from the rules file (never guessed)."""
    import liv_rules
    rules = liv_rules.load() if rules is None else rules
    out = []
    for venue in LIV_VENUES:
        nights = [b for b in _sorted(bookings) if is_liv(b) and b["venue"] == venue]
        if not nights:
            continue
        blocks = []
        for b in nights:
            rule = liv_rules.for_night(venue, b["date"], rules)
            event = rule.get("event") or (b.get("event") or "").strip()
            lines = [f"{_liv_day(b['date'])}" + (f" - {event}" if event else "")]
            if is_liv_nye(b):
                # Ladies-only NYE guest list; never print the rules file's
                # "Comp to start" wording to the guest.
                lines += list(LIV_NYE_LINES)
                if rule.get("cutoff"):
                    lines.append(f"Guestlist til {rule['cutoff']}")
                lines.append("Doors at 10 PM. Subject to capacity.")
                blocks.append(lines)
                continue
            if rule.get("men"):
                lines.append(f"M - {rule['men']}")
            if rule.get("women"):
                lines.append(f"F - {rule['women']}")
            if rule.get("cutoff"):
                lines.append(f"Guestlist til {rule['cutoff']}")
            if not liv_rules.has_terms(rule):
                lines.append(LIV_NO_TERMS)
            if rule.get("notes"):
                lines.append(rule["notes"])
            blocks.append(lines)
        out.append((venue, blocks))
    return out


def liv_missing(bookings, rules=None):
    """LIV / LIV Beach nights in this email with no terms on file."""
    import liv_rules
    rules = liv_rules.load() if rules is None else rules
    return [(b["venue"], b["date"]) for b in _sorted(bookings)
            if is_liv(b) and not liv_rules.has_terms(liv_rules.for_night(b["venue"], b["date"], rules))]


def ticket_in_text():
    """Plain-text ticket-in callout, used at the top of LIV guest emails and
    inside the LIV terms block. Keep TICKET_IN_LINE wording exact."""
    bar = "=" * 32
    return f"{bar}\n{TICKET_IN_EMOJI}  {TICKET_IN_LINE}\n{bar}"


def _ticket_in_banner_html(compact=False):
    """High-contrast table-based ticket-in banner for Gmail / iPhone Mail.

    Explicit bgcolor + linear-gradient backgrounds so the gold border and
    light text stay put. The page declares color-scheme dark on #000000 so
    iOS Mail does not invert the email to white. compact=True is the in-card version.
    """
    e = _html.escape
    pad = "14px 16px 16px 16px" if compact else "20px 18px 22px 18px"
    kicker_size = "11px" if compact else "12px"
    line_size = "18px" if compact else "22px"
    line_height = "24px" if compact else "28px"
    border = "2px" if compact else "3px"
    bar = "4px" if compact else "6px"
    inner = (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'bgcolor="#19191C" style="background-color:#19191C;background-image:linear-gradient(#19191C,#19191C);'
        f'border:{border} solid #D40A2C;border-radius:10px;">\n'
        f'        <tr><td height="{bar}" bgcolor="#A50019" style="height:{bar};line-height:{bar};font-size:0;'
        f'background-color:#A50019;background-image:#A50019;'
        f'border-radius:7px 7px 0 0;">&nbsp;</td></tr>\n'
        f'        <tr><td align="center" bgcolor="#19191C" style="padding:{pad};background-color:#19191C;'
        f'background-image:linear-gradient(#19191C,#19191C);">\n'
        f'          <p style="margin:0 0 8px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
        f'font-size:{kicker_size};line-height:16px;letter-spacing:3px;text-transform:uppercase;'
        f'color:#D40A2C;font-weight:700;">This email is your ticket</p>\n'
        f'          <p style="margin:0;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:{line_size};'
        f'line-height:{line_height};color:#FFFFFF;font-weight:700;">{TICKET_IN_EMOJI} {e(TICKET_IN_LINE)}</p>\n'
        f'        </td></tr>\n'
        f'      </table>'
    )
    if compact:
        return f'      {inner}\n'
    return (
        f'    {TICKET_IN_MARK}\n'
        f'    <tr><td bgcolor="#000000" class="px bg-card" style="background-color:#000000;background-image:'
        f'linear-gradient(#000000,#000000);padding:18px 40px 0 40px;">\n'
        f'      {inner}\n'
        f'    </td></tr>\n\n'
    )


def _inject_ticket_in_banner(page):
    """Place the ticket-in banner just after the greeting/headline, before the
    Your Nights card. No-op when the page has no Nights marker or already has
    the banner."""
    if TICKET_IN_MARK in page or "<!-- Nights -->" not in page:
        return page
    return page.replace("<!-- Nights -->", _ticket_in_banner_html() + "    <!-- Nights -->", 1)


def urvenue_note(bookings, rules=None):
    """Tom's LIV / LIV Beach guest-list text (Thomas, Nov 21 2026)."""
    groups = liv_nights(bookings, rules)
    if not groups:
        return ""
    lines = list(LIV_TOP[:3]) + [ticket_in_text()]
    for venue, blocks in groups:
        lines += ["", LIV_HEADINGS[venue]]
        for block in blocks:
            lines += [""] + block
    lines += [""] + list(LIV_BOTTOM)
    return "\n".join(lines)


def _liv_html(bookings, rules=None):
    groups = liv_nights(bookings, rules)
    if not groups:
        return ""
    e = _html.escape
    p = ('<p style="margin:0 0 4px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:15px;'
         'line-height:23px;color:#E6E6E6;">{}</p>')
    gold = ('<p style="margin:18px 0 8px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:13px;'
            'letter-spacing:2px;color:#D40A2C;font-weight:700;">{}</p>')
    parts = [
        '<p style="margin:0 0 2px 0;font-family:\'Playfair Display\',Georgia,serif;font-size:22px;line-height:28px;'
        f'color:#FFFFFF;font-weight:700;">{e(LIV_TOP[0])}</p>',
        p.format(e(LIV_TOP[1])),
        '<p style="margin:14px 0 0 0;">&nbsp;</p>',
        _ticket_in_banner_html(compact=True).rstrip(),
    ]
    for venue, blocks in groups:
        parts.append(gold.format(e(LIV_HEADINGS[venue])))
        for block in blocks:
            parts.append('<p style="margin:10px 0 2px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
                         f'font-size:15px;color:#FFFFFF;"><strong>{e(block[0])}</strong></p>')
            parts += [p.format(e(x)) for x in block[1:]]
    bottom = [x for x in LIV_BOTTOM]
    parts.append(gold.format(e(bottom[0])))
    parts.append(p.format(e(bottom[1])))
    parts.append('<p style="margin:12px 0 4px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:15px;'
                 f'color:#FFFFFF;font-weight:700;">{e(bottom[3])}<br>{e(bottom[4])}</p>')
    parts.append('<p style="margin:14px 0 4px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:17px;'
                 f'color:#FFFFFF;font-weight:700;">{e(bottom[6])}</p>')
    parts.append(p.format(e(bottom[8]) + "<br>" + e(bottom[9])))
    body = "\n      ".join(parts)
    return ('    <!-- LIV guest list (Tom\'s format) -->\n'
            '    <tr><td bgcolor="#000000" class="px bg-card" style="background-color:#000000;background-image:'
            'linear-gradient(#000000,#000000);padding:30px 40px 0 40px;">\n'
            '      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            'style="background-color:#19191C;border-left:3px solid #D40A2C;border-radius:6px;">'
            '<tr><td style="padding:20px 22px;">\n      ' + body + '\n      </td></tr></table>\n    </td></tr>\n\n')


def _wynn_steps(email=None):
    steps = list(WYNN_STEPS)
    if email:
        head, body = steps[2]
        steps[2] = (head.replace("the same email you signed up with",
                                 f"the same email you signed up with ({email})"), body)
    return steps


XS_VENUES = ("XS Nightclub",)


def xs_terms(bookings, rules=None):
    """[[label, line, ...]] per XS night with terms on Tom's night rules file
    (never guessed: a night with no entry shows nothing)."""
    import liv_rules
    xs = [b for b in _sorted(bookings) if is_urvenue(b) and b.get("venue") in XS_VENUES]
    if not xs:
        return []
    rules = liv_rules.load() if rules is None else rules
    out = []
    for b in xs:
        rule = liv_rules.for_night(b["venue"], b["date"], rules)
        if not liv_rules.has_terms(rule):
            continue
        event = rule.get("event") or (b.get("event") or "").strip()
        lines = [f"XS {_liv_day(b['date'])}" + (f" - {event}" if event else "")]
        if rule.get("women"):
            lines.append(f"F - {rule['women']}")
        if rule.get("men"):
            lines.append(f"M - {rule['men']}")
        if rule.get("cutoff"):
            lines.append(f"Guestlist til {rule['cutoff']}")
        if rule.get("drinks") and rule["drinks"].strip().upper() not in ("N/A", "NA", "NONE", "-"):
            lines.append(f"Drinks - {rule['drinks']}")
        if rule.get("notes"):
            lines.append(rule["notes"])
        out.append(lines)
    return out


def wynn_note(bookings, email=None, rules=None):
    """Plain-text Wynn Resorts app steps for XS / Encore nights (+ XS terms)."""
    venues = [b["venue"] for b in _sorted(bookings) if is_wynn(b)]
    if not venues:
        return ""
    steps = "\n".join(f"{i}. {head} {body}" for i, (head, body) in enumerate(_wynn_steps(email), 1))
    terms = xs_terms(bookings, rules)
    extra = ("\n\nXS guest list terms:\n" + "\n\n".join("\n".join(t) for t in terms)) if terms else ""
    return WYNN_INTRO.format(names=_names(venues)) + "\n" + steps + extra


def _wynn_html(bookings, email=None, rules=None):
    venues = [b["venue"] for b in _sorted(bookings) if is_wynn(b)]
    row = html_emails._read("partials/wynn_steps.html")
    steps = []
    for i, (head, body) in enumerate(_wynn_steps(email), 1):
        steps.append(
            '        <tr>\n'
            '          <td width="44" valign="top" style="padding:0 14px 18px 0;"><table role="presentation" '
            'cellpadding="0" cellspacing="0" border="0"><tr><td align="center" width="32" height="32" bgcolor="#A50019" '
            'style="width:32px;height:32px;border-radius:16px;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
            f'font-size:15px;font-weight:700;color:#F2EFEB;">{i}</td></tr></table></td>\n'
            '          <td valign="top" style="padding:4px 0 18px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
            f'font-size:15px;line-height:23px;color:#E6E6E6;"><strong style="color:#FFFFFF;">{_html.escape(head)}</strong>'
            f'<br>{_html.escape(body)}</td>\n'
            '        </tr>')
    html = (row.replace("{{heading}}", "Your Wynn Resorts app reservation")
               .replace("{{intro}}", _html.escape(WYNN_INTRO.format(names=_names(venues))))
               .replace("{{steps}}", "\n".join(steps)))
    return html + _xs_terms_html(xs_terms(bookings, rules))


def _xs_terms_html(terms):
    if not terms:
        return ""
    e = _html.escape
    p = ('<p style="margin:0 0 4px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:15px;'
         'line-height:23px;color:#E6E6E6;">{}</p>')
    parts = ['<p style="margin:0 0 6px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:13px;'
             'letter-spacing:2px;color:#D40A2C;font-weight:700;">XS GUEST LIST TERMS</p>']
    for block in terms:
        parts.append('<p style="margin:10px 0 2px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
                     f'font-size:15px;color:#FFFFFF;"><strong>{e(block[0])}</strong></p>')
        parts += [p.format(e(x)) for x in block[1:]]
    return ('    <!-- XS guest list terms (Tom\'s night rules) -->\n'
            '    <tr><td bgcolor="#000000" class="px bg-card" style="background-color:#000000;background-image:'
            'linear-gradient(#000000,#000000);padding:12px 40px 0 40px;">\n'
            '      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            'style="background-color:#19191C;border-left:3px solid #D40A2C;border-radius:6px;">'
            '<tr><td style="padding:20px 22px;">\n      ' + "\n      ".join(parts)
            + '\n      </td></tr></table>\n    </td></tr>\n\n')


def _platform_list(b):
    """A night booked on urvenue or Speakeasy LIV, not a TAO order."""
    return is_urvenue(b) or is_liv(b)


def _urvenue_html(page, bookings, email=None, rules=None):
    """urvenue nights: Wynn app steps (XS / Encore) and/or the LIV door-list
    check-in. They replace the TAO passes steps when no TAO night is in the
    email, otherwise they are added after them. Speakeasy LIV uses the same
    door-ticket block as the old urvenue LIV rows."""
    parts = []
    if any(is_wynn(b) for b in bookings):
        parts.append(_wynn_html(bookings, email, rules))
    liv = _liv_html(bookings, rules)
    if liv:
        parts.append(liv)
        page = _inject_ticket_in_banner(page)
    if not parts:
        return page
    only = all(_platform_list(b) for b in bookings)
    a, b = page.index("<!-- How to get passes -->"), page.index("<!-- Before you go -->")
    if only:
        hero = ("Save this email and show it with your ID at check-in." if all(is_liv(x) for x in bookings)
                else "Your check-in details are below.")
        page = page.replace("Follow the steps to grab your passes before you head out.", hero)
        a, b = page.index("<!-- How to get passes -->"), page.index("<!-- Before you go -->")
        return page[:a] + "".join(parts) + page[b:]
    page = _label_tao_steps(page, [x["venue"] for x in _sorted(bookings) if not _platform_list(x)])
    b = page.index("<!-- Before you go -->")
    return page[:b] + "".join(parts) + page[b:]


TAO_LABEL = ('<p style="margin:12px 0 0 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:13px;'
             'letter-spacing:2px;text-transform:uppercase;color:#D40A2C;font-weight:700;">For {names}</p>')


def _label_tao_steps(page, venues):
    """Mixed TAO + urvenue trip: say which venues the TAO pass steps are for."""
    if not venues:
        return page
    a = page.index("<!-- How to get passes -->")
    end = page.index("</table>", a) + len("</table>")   # after the gold divider, not inside it
    return page[:end] + "\n      " + TAO_LABEL.format(names=_html.escape(_names(venues))) + page[end:]


def _card_event(b):
    """Night-card subtitle: urvenue nights also show the start time when known."""
    event = (b.get("event") or "").strip()
    when = (b.get("event_time") or "").strip() if _platform_list(b) else ""
    return " \u00b7 ".join(x for x in (event, when) if x) or b.get("event")


_INTERNAL_REF_RE = re.compile(r"\b(?:SPK|UV)-[A-Za-z0-9]+\b", re.I)
_GUESTLISTGO_LEAK_RE = re.compile(
    r"playmaker|thomas\s+vale|tom\s+vale|virtual\s+promoter|\bpromoters?\b|see you in vegas|\bteam@",
    re.I)


def _strip_internal_refs(body):
    """Guest-facing GuestlistGo copy never shows SPK- / UV- refs."""
    body = re.sub(r"\s*(?:—|-)\s*Order ID (?:SPK|UV)-[A-Za-z0-9]+\b", "", body or "", flags=re.I)
    body = re.sub(r"Order ID (?:SPK|UV)-[A-Za-z0-9]+\b", "on the guest list", body, flags=re.I)
    return _INTERNAL_REF_RE.sub("", body)


def _guestlistgo_visible(subject, text, html):
    blob = f"{subject or ''}\n{text or ''}\n{html or ''}"
    blob = re.sub(r"""href\s*=\s*["'][^"']*["']""", "", blob, flags=re.I)
    blob = html_emails._URL_FIND.sub("", blob)
    return blob


def assert_guestlistgo_guest_copy(subject, text, html, require_capacity=True):
    """GuestlistGo guest mail: no Playmaker, no promoter wording, no internal refs."""
    visible = _guestlistgo_visible(subject, text, html)
    leak = _GUESTLISTGO_LEAK_RE.search(visible)
    if leak:
        raise ValueError(f"GuestlistGo guest email mentions {leak.group(0)!r}")
    ref = _INTERNAL_REF_RE.search(visible)
    if ref:
        raise ValueError(f"GuestlistGo guest email shows internal ref {ref.group(0)}")
    if require_capacity and "subject to capacity" not in f"{text or ''}\n{html or ''}".lower():
        raise ValueError("GuestlistGo confirmation must say subject to capacity")
    joined = f"{subject or ''}\n{text or ''}\n{html or ''}".lower()
    if "info@playmakerentertainment.com" in joined or "see you in vegas" in joined:
        raise ValueError("GuestlistGo guest email still carries Playmaker contact or Vegas sign-off")


def finish_guestlistgo_payload(payload, require_capacity=True):
    """Sender, no team@ cc/bcc, and a last leak check."""
    payload = dict(payload)
    payload["from"] = GUESTLISTGO_FROM
    payload.pop("cc", None)
    payload.pop("bcc", None)
    payload["subject"] = _strip_internal_refs(payload.get("subject") or "")
    payload["text"] = _strip_internal_refs(payload.get("text") or "")
    if payload.get("html"):
        payload["html"] = _strip_internal_refs(payload["html"])
    assert_guestlistgo_guest_copy(payload.get("subject"), payload.get("text"), payload.get("html"),
                                  require_capacity=require_capacity)
    return payload


def _gg_plain(text):
    """Plain-text Playmaker confirmation -> GuestlistGo, leaving URLs alone."""
    lines = []
    for line in (text or "").splitlines():
        low = line.lower()
        if "instagram.com/playmaker" in low or "@playmaker.entertainment" in low:
            continue
        if low.strip().startswith("tag ") and "instagram" in low:
            continue
        lines.append(line)
    shielded, urls = html_emails._shield_urls("\n".join(lines))
    out = html_emails._guestlistgo_phrases(shielded)
    out = html_emails._restore_urls(out, urls)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    if "subject to capacity" not in out.lower():
        out += "\n\n" + CAPACITY_LINE
    if html_emails.GUESTLISTGO_TAGLINE.lower() not in out.lower():
        out += "\n\n" + html_emails.GUESTLISTGO_TAGLINE
    if not out.rstrip().endswith("GuestlistGo"):
        out += "\n\nGuestlistGo"
    return out


def _gg_subject(subject):
    subject = (subject or "").replace("Playmaker Entertainment", "GuestlistGo")
    return subject.replace("Playmaker", "GuestlistGo")


def rebrand_guestlistgo_message(subject, text, html=None):
    """Turn a Playmaker guest confirmation into a GuestlistGo one.

    Used by the Gmail intake paths (Scottsdale, concierge, signup links,
    consolidated confirmation) now that confirmations@guestlistgo.me can send.
    """
    subject = _gg_subject(subject)
    text = _gg_plain(text)
    if html:
        html = html_emails.apply_guestlistgo_chrome(html)
    else:
        html = html_emails.wrap_guestlistgo_text(subject, text)
    assert_guestlistgo_guest_copy(subject, text, html, require_capacity=True)
    return subject, text, html


def _liv_for_guestlistgo(text):
    if not text:
        return text
    text = text.replace("TOM\u2019s V (PME) GUESTLIST", "GUESTLISTGO GUEST LIST")
    text = text.replace("(Footfall promoter)\n", "")
    return text.replace("*U R on TOM Vale (PME) guestlist", "*U R on the GuestlistGo guest list")


def guest_email(request, bookings, update=False, pending=None, raw=None):
    """bookings: [{venue, date, event, event_time, order_id}] (TAO only).
    pending: [(venue, iso)] nights of this request not bookable yet.
    raw: the intake record. GuestlistGo sign-ups (hold_brand) get GuestlistGo
    branding and confirmations@guestlistgo.me instead of Playmaker."""
    gg = hold_brand(raw) == "guestlistgo"
    brand = "guestlistgo" if gg else "playmaker"
    first = request.get("first_name") or "there"
    waiting = pending_note(pending, raw=raw)
    label = date_label(request["start_date"], request["end_date"])
    notice = html_emails.FALLBACK_NOTICE
    rules = None
    if any(is_liv(b) or b.get("venue") in XS_VENUES for b in bookings):
        import liv_rules
        rules = liv_rules.load()  # read at send time: Tom edits it weekly
    liv_text = urvenue_note(bookings, rules)
    if gg:
        liv_text = _liv_for_guestlistgo(liv_text)
    ticket_top = (ticket_in_text() + "\n\n") if liv_text else ""
    liv_nye_update = bool(update and any(is_liv_nye(b) for b in bookings))
    update_note = LIV_NYE_UPDATE_NOTE if liv_nye_update else UPDATE_NOTE
    lines = []
    for b in sorted(bookings, key=lambda b: (b["date"], b["venue"])):
        event = (b.get("event") or "").strip()
        if _platform_list(b) or is_tao_no_order(b) or (gg and _INTERNAL_REF_RE.search(order_label(b) or "")):
            show = ", ".join(x for x in (event, (b.get("event_time") or "").strip()) if x)
            inner = f"{show} — on the guest list" if show else "on the guest list"
        else:
            inner = f"{event} — Order ID {order_label(b)}" if event else f"Order ID {order_label(b)}"
        lines.append(f"{_long(b['date'])} - {b['venue']} ({inner})")
        if b.get("fallback") and not b.get("fallback_from"):
            lines.append(notice)
    reroutes = [html_emails.reroute_notice(b["fallback_from"], b["venue"])
                for b in sorted(bookings, key=lambda b: (b["date"], b["venue"]))
                if b.get("fallback") and b.get("fallback_from")]
    who = "GuestlistGo" if gg else "Playmaker Entertainment"
    contact = GUESTLISTGO_CONTACT if gg else "Questions? Email info@playmakerentertainment.com"
    text = "\n\n".join([
        f"Hi {first},",
        ticket_top + ((update_note + "\n\n") if update else "")
        + (("\n".join(dict.fromkeys(reroutes)) + "\n\n") if reroutes else "")
        + f"You're on the {who} guest list. Here's what you're set for:\n" + "\n".join(lines)
        + "\n\n" + CAPACITY_LINE
        + (("\n\n" + split_note(bookings)) if split_note(bookings) else "")
        + (("\n\n" + waiting) if waiting else "")
        + (("\n\n" + wynn_note(bookings, request["email"], rules)) if wynn_note(bookings) else "")
        + (("\n\n" + liv_text) if liv_text else ""),
        "Arrive early and bring a valid, government-issued 21+ photo ID. Guest-list admission is "
        "subject to each venue's rules, dress code, and capacity.",
        contact,
        who,
    ])
    rows = [(html_emails._short_date(b["date"]), b["venue"], _card_event(b))
            for b in sorted(bookings, key=lambda b: (b["date"], b["venue"]))]
    fallback_nights = [html_emails._short_date(b["date"]) for b in bookings if b.get("fallback")]
    html = html_emails.render_confirmation(
        first, rows, html_emails.party_size(request["female_count"], request["male_count"]),
        " ".join(x for x in ((update_note if update else ""), split_note(bookings), waiting) if x) or None,
        fallback_nights=fallback_nights or None,
        fallback_headline=" ".join(dict.fromkeys(reroutes)) or None)
    html = _urvenue_html(html, bookings, request["email"], rules)
    if gg:
        names = _names([b["venue"] for b in bookings if b.get("venue")])
        html = html_emails.apply_guestlistgo_chrome(html, venue_name=names or None)
    subject = guest_subject(request["start_date"], request["end_date"], brand)
    if update:
        subject = update_subject(subject, bookings)
    for body in (text, html):
        if LINE_PRIORITY_RE.search(body):
            raise ValueError("Guest confirmation must not promise line-jumping")
    # Thomas, Dec 3 2026: no team@ BCC on guest-list confirmation emails.
    payload = {"to": request["email"], "subject": subject, "text": text, "html": html,
               "dedupe_query": f'to:{request["email"]} subject:"{subject}"'}
    payload = cover_wording.reword_payload(payload)  # Tom, Dec 31 2026: no free/comp wording
    if gg:
        return finish_guestlistgo_payload(payload)
    return payload


def team_email(ref, raw, request, bookings, update=False, pending=None):
    name = f"{request.get('first_name', '')} {request.get('last_name', '')}".strip() or raw.get("name", "")
    label = date_label(request["start_date"], request["end_date"])
    source = raw.get("source") or "website"
    posh = raw.get("posh") or {}
    if posh.get("order_number"):
        source = f"Posh #{posh['order_number']} {posh.get('event_name') or ''}".strip()
    nights = []
    import request_plan
    per_night = request_plan.night_parties(raw)
    for b in sorted(bookings, key=lambda b: (b["date"], b["venue"])):
        event = (b.get("event") or "").strip()
        when = f" - {b['event_time']}" if b.get("event_time") else ""
        f, m = request_plan.party_for_night(raw, b["date"], request["female_count"], request["male_count"])
        party_bit = f" ({f}F {m}M)" if per_night else ""
        if len(b.get("splits") or []) > 1:
            party_bit += " — submitted in " + str(len(b["splits"])) + " parts: " + " + ".join(
                f"{sp['party'].get('female_count')}F {sp['party'].get('male_count')}M ({sp['order_id']})"
                for sp in b["splits"])
        if b.get("split_of"):
            bp = b.get("party") or {}
            party_bit += (f" — remainder of the party ({bp.get('female_count')}F {bp.get('male_count')}M), "
                          f"booked here because {b['split_of']} could not take it")
        nights.append(f"{_long(b['date'])} — {b['venue']}" + (f" ({event}{when})" if event else "")
                      + party_bit
                      + (f"\n✅ Added to the {b['venue']} guest list on Speakeasy Manager "
                         f"(FOOTFALL LLC) — Ref {b['order_id']}" if is_liv(b) and b.get("system") == SPEAKEASY_SYSTEM
                         else f"\n✅ Added to the {b['venue']} guest list on urvenue ({b.get('list_item') or 'General List'}, "
                         f"owner Thomas Vale) — Ref {b['order_id']}" if is_urvenue(b)
                         else f"\n✅ Signed up — {b['order_id']}" if is_tao_no_order(b)
                         else f"\n✅ Signed up — Order ID {order_label(b)}")
                      + (f"\n{b['confirmation_url']}" if b.get("confirmation_url") else ""))
    text = "\n".join([
        ("Updated — no action needed. Another order was added for this guest (new order, added venue or "
         "second sign-up for the same night); every order below is active."
         if update else "Signed up — no action needed. AMY's Railway booking worker submitted the night(s) below."),
        "",
        "— Guest details —",
        f"Name: {name}",
        f"Email: {request['email']}",
        f"Party: {_party(request['female_count'], request['male_count'])} (free)",
        f"Promoter: {request.get('promoter') or raw.get('promoter') or 'Not provided'}",
        *_promoter_contact(raw),
        f"Source: {source}",
        "",
        "— Nights —",
        "\n\n".join(nights),
        *(["", "LIV night terms MISSING (sent without M/F/cutoff; add them to the LIV rules file): "
            + "; ".join(f"{v} {n}" for v, n in liv_missing(bookings))] if liv_missing(bookings) else []),
        *(["", "— Waiting (list not posted yet; booked later in one Updated email) —",
            "\n".join(f"{_long(n)} — {v}" for v, n in sorted(pending, key=lambda p: (p[1], p[0])))]
          if pending else []),
        "",
        f"Amy Ref: {ref}",
    ])
    subject = f"Signed up: {name} — {label}"
    if update:
        subject = update_subject(subject, bookings)
    html = "<pre style=\"font-family:Helvetica,Arial,sans-serif;white-space:pre-wrap\">" + \
        _html.escape(text) + "</pre>"
    return cover_wording.reword_payload({"to": TEAM_TO, "subject": subject, "text": text, "html": html,
            "dedupe_query": f'to:{TEAM_TO} subject:"{subject}" "Amy Ref: {ref}"'})


def _promoter_contact(raw):
    """The promoter's own email/phone from the intake form, when given (never
    the guest's phone)."""
    return ([f"Promoter email: {raw['promoter_email']}"] if raw.get("promoter_email") else []) + \
        ([f"Promoter phone: {raw['promoter_phone']}"] if raw.get("promoter_phone") else [])


def alert_email(ref, state, reason, raw):
    to = rules.WATCHDOG_ALERT_TO
    subject = f"AMY worker needs review: {raw.get('name') or ref} ({state})"
    text = "\n".join([
        f"The Railway booking worker stopped on Amy Ref {ref} and marked it {state}.",
        f"Reason: {reason}",
        f"Guest: {raw.get('name', '')} <{raw.get('email', '')}>",
        f"Venues: {', '.join(raw.get('venues') or [])}",
        f"Dates: {raw.get('start_date')} to {raw.get('end_date')}",
        "Nothing will be retried automatically. Review it in GET /queue/exceptions.",
    ])
    html = "<pre style=\"font-family:Helvetica,Arial,sans-serif;white-space:pre-wrap\">" + \
        _html.escape(text) + "</pre>"
    return cover_wording.reword_payload({"to": to, "subject": subject, "text": text, "html": html,
            "dedupe_query": f'to:{to} subject:"{subject}"'})


def allowed_recipient(address):
    return bool(address) and address.strip().lower() not in BLOCKED_RECIPIENTS


# --- Drai's After Hours (SpeakeasyGo list; same emails AMYI sent by hand) ----

DRAIS_TEXT = """PLAYMAKER ENTERTAINMENT'S GUESTLIST
Drai's After Hours @ Vanderpump Hotel - doors open at 1 AM
Free champagne for ladies, 1-2 AM
Ladies: FREE until 3 AM
Guys: FREE until 3 AM with an even ratio (at least one girl per guy)
Reduced cover after 3 AM
At the door, tell them you're on Playmaker Entertainment's guestlist, and bring a valid 21+ photo ID.
Tag us on IG so we can repost your story: @playmaker.entertainment"""
DRAIS_VENUE = "Drai's After Hours"


DRAIS_GG_TEXT = """GUESTLISTGO GUEST LIST
Drai's After Hours @ Vanderpump Hotel - doors open at 1 AM
Free champagne for ladies, 1-2 AM
Ladies: FREE until 3 AM
Guys: FREE until 3 AM with an even ratio (at least one girl per guy)
Reduced cover after 3 AM
At the door, tell them you're on the GuestlistGo guest list, and bring a valid 21+ photo ID.
Your night. Your list."""

DRAIS_GG_DETAILS = """<tr><td align="center" style="padding:0 32px 8px 32px;font-family:Inter,Helvetica,Arial,sans-serif;font-size:13px;letter-spacing:3px;color:#D40A2C;font-weight:800;background-color:#000000;" bgcolor="#000000">&#9660; SHOW THIS AT THE DOOR &#9660;</td></tr>
<tr><td style="padding:0 32px 24px 32px;background-color:#000000;background-image:linear-gradient(#000000,#000000);" bgcolor="#000000">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border:3px solid #D40A2C;border-radius:10px;background-color:#19191C;background-image:linear-gradient(#19191C,#19191C);" bgcolor="#19191C">
<tr><td style="padding:22px 24px;font-family:Inter,Helvetica,Arial,sans-serif;color:#F2EFEB;font-size:15px;line-height:24px;">
<p style="margin:0 0 14px 0;font-family:'Playfair Display',Georgia,serif;font-size:28px;line-height:34px;color:#D40A2C;font-weight:800;letter-spacing:2px;">GUESTLISTGO GUEST LIST</p>
<p style="margin:0 0 10px 0;"><strong style="color:#D40A2C;">Drai&rsquo;s After Hours</strong> @ Vanderpump Hotel &middot; Doors open at 1 AM</p>
<p style="margin:0;">&#127870; Free champagne for ladies, 1&ndash;2 AM</p>
<p style="margin:0;">Ladies: <strong>FREE until 3 AM</strong></p>
<p style="margin:0;">Guys: <strong>FREE until 3 AM</strong> with an even ratio (at least one girl per guy)</p>
<p style="margin:0 0 14px 0;">Reduced cover after 3 AM</p>
<p style="margin:0;">At the door, tell them you&rsquo;re on the <strong style="color:#D40A2C;">GuestlistGo guest list</strong>, and bring a valid 21+ photo ID.</p>
<p style="margin:12px 0 0 0;">Your night. Your list.</p>
</td></tr></table>
</td></tr>
"""


DRAIS_NYE_DATE = "2026-12-31"
DRAIS_NYE_UPDATE_NOTE = (
    "Great news — the Drai's After Hours NYE guest list is now open, and you're on the list! "
    "Please disregard our earlier tickets-only email."
)


def _drais_dates(bookings):
    return sorted({str(b.get("date") or "") for b in (bookings or ()) if b.get("date")})


def _apply_drais_nye_html(details, page, dates):
    if DRAIS_NYE_DATE not in dates:
        return details, page.replace("Follow the steps to grab your passes before you head out.", "Arrive before 3 AM.")
    if dates == [DRAIS_NYE_DATE]:
        details = (details
                   .replace("Doors open at 1 AM", "NYE 2027 &middot; Guest list 10 PM&ndash;12 AM")
                   .replace("FREE until 3 AM", "FREE 10 PM&ndash;12 AM")
                   .replace("Reduced cover after 3 AM", "Reduced cover after 12 AM"))
        return details, page.replace("Follow the steps to grab your passes before you head out.",
                                     "NYE guest list hours: arrive between 10 PM and 12 AM.")
    nye_line = ('<p style="margin:0 0 10px 0;"><strong style="color:#D40A2C;">NYE (Thu Dec 31):</strong> '
                'Guest list 10 PM&ndash;12 AM (arrive before 12 AM; reduced cover after 12 AM)</p>')
    details = details.replace("<p style=\"margin:0 0 14px 0;\">Reduced cover after 3 AM</p>",
                              "<p style=\"margin:0 0 10px 0;\">Reduced cover after 3 AM</p>\n" + nye_line)
    return details, page.replace("Follow the steps to grab your passes before you head out.",
                                 "Arrive before 3 AM (NYE Thu Dec 31: 10 PM–12 AM).")


def _apply_drais_nye_text(text_block, dates):
    if DRAIS_NYE_DATE not in dates:
        return text_block
    if dates == [DRAIS_NYE_DATE]:
        return (text_block
                .replace("doors open at 1 AM", "NYE 2027 - guest list 10 PM-12 AM")
                .replace("FREE until 3 AM", "FREE 10 PM-12 AM")
                .replace("Reduced cover after 3 AM", "Reduced cover after 12 AM"))
    return text_block.replace(
        "Reduced cover after 3 AM",
        "Reduced cover after 3 AM\nNYE (Thu Dec 31): Guest list 10 PM-12 AM (arrive before 12 AM; reduced cover after 12 AM)",
    )


def _drais_html(first, nights, party, brand="playmaker", dates=(), update_note=None):
    page = html_emails.render_confirmation(first, nights, party, closed_note=update_note)
    details = DRAIS_GG_DETAILS if brand == "guestlistgo" else html_emails._read("partials/drais_details.html")
    details, page = _apply_drais_nye_html(details, page, list(dates))
    # Locate the section after text replacements, which can change the page length.
    a, b = page.index("<!-- How to get passes -->"), page.index("<!-- Before you go -->")
    page = page[:a] + details + page[b:]
    if brand == "guestlistgo":
        return html_emails.apply_guestlistgo_chrome(page, venue_name="Drai's After Hours")
    page = (page.replace("https://booketing.com/microsite/pme/", "https://speakeasygo.com/ms/playmaker")
                .replace("Book a VIP Table", "Tickets &amp; VIP Tables"))
    return page


def drais_guest_email(request, bookings, raw=None, update=False):
    gg = hold_brand(raw) == "guestlistgo"
    brand = "guestlistgo" if gg else "playmaker"
    first = request.get("first_name") or "there"
    dates = _drais_dates(bookings)
    nights = [(html_emails._short_date(b["date"]), DRAIS_VENUE, None)
              for b in sorted(bookings, key=lambda b: b["date"])]
    night_lines = "\n".join(f"{d} - {v}" for d, v, _ in nights)
    update_note = DRAIS_NYE_UPDATE_NOTE if (update and DRAIS_NYE_DATE in dates) else (UPDATE_NOTE if update else None)
    intro = f"Hi {first},\n\n{update_note}\n\nYou're on the list for:\n" if update_note else f"Hi {first},\n\nYou're on the list for:\n"
    if gg:
        text = (intro + night_lines
                + "\n\n" + CAPACITY_LINE
                + "\n\n" + _apply_drais_nye_text(DRAIS_GG_TEXT, dates)
                + "\n\n" + GUESTLISTGO_CONTACT + "\n\nGuestlistGo")
    else:
        text = (intro + night_lines
                + "\n\n" + CAPACITY_LINE
                + "\n\n" + _apply_drais_nye_text(DRAIS_TEXT, dates)
                + "\n\nTickets & VIP Tables: https://speakeasygo.com/ms/playmaker"
                "\n\nQuestions? Email info@playmakerentertainment.com\n\nPlaymaker Entertainment")
    html = _drais_html(first, nights, html_emails.party_size(request["female_count"], request["male_count"]),
                       brand, dates=dates, update_note=update_note)
    for body in (html, text):
        low = body.lower()
        if LINE_PRIORITY_RE.search(body) or "discount" in low:
            raise ValueError("Drai's email must not promise line-jumping or discounts")
    subject = drais_guest_subject(request["start_date"], request["end_date"], brand)
    if update:
        subject = f"Updated: {subject}"
    # Thomas, Dec 3 2026: no team@ BCC on "You're on the list:" guest emails.
    payload = {"to": request["email"], "subject": subject, "text": text, "html": html,
               "dedupe_query": f'to:{request["email"]} subject:"{subject}"'}
    # Tom, Dec 31 2026 11:27 AM Arizona: "Drias should not change." Drai's emails keep their
    # earlier wording (e.g. "Ladies: FREE until 3 AM"), so no cover_wording rewording here.
    if gg:
        return finish_guestlistgo_payload(payload)
    return payload


def drais_team_email(ref, raw, request, bookings):
    name = f"{request.get('first_name', '')} {request.get('last_name', '')}".strip() or raw.get("name", "")
    f, m = int(request["female_count"]), int(request["male_count"])
    posh = raw.get("posh") or {}
    source = f"Posh order {posh['order_number']}" if posh.get("order_number") else (raw.get("source") or "website")
    lines = ["ALREADY SIGNED UP — NO ACTION NEEDED", f"Guest: {name}", f"Email: {request['email']}",
             f"Party: {f} women, {m} men",
             f"Promoter: {request.get('promoter') or raw.get('promoter') or 'Not provided'}",
             *_promoter_contact(raw)]
    # Thomas: no phone numbers in emails; Drai's is confirmation-email only (no Speakeasy).
    import request_plan
    per_night = request_plan.night_parties(raw)
    for b in sorted(bookings, key=lambda b: b["date"]):
        nf, nm = request_plan.party_for_night(raw, b["date"], request["female_count"], request["male_count"])
        party_bit = f"({nf}F {nm}M) " if per_night else ""
        lines.append(f"{DRAIS_VENUE}, {date.fromisoformat(b['date']).strftime('%a')} {b['date']} "
                     f"{party_bit}(confirmation email sent, no Speakeasy signup)")
    lines += [f"Source: {source}", f"AMY ref: {ref}"]
    text = "\n".join(lines)
    label = date_label(request["start_date"], request["end_date"])
    subject = f"Signed up: {name} - Drai's AH {label} ({f}F {m}M)".replace(",", "")
    html = "<pre>" + _html.escape(text, quote=False) + "</pre>"
    return {"to": TEAM_TO, "subject": subject, "text": text, "html": html,
            "dedupe_query": f'to:{TEAM_TO} subject:"{subject}" "AMY ref: {ref}"'}



# --- Door-confirmation venues: ZOUK and Ghostbar (Thomas, Nov 24 2026) --------
# No booking platform: Thomas puts guests on the list with the venue himself.
# Website sign-ups get Tom's "Must show this at the door" confirmation (PME
# branding; GuestlistGo branding for guestlistgo.me sign-ups, from
# confirmations@guestlistgo.me with no PME / Playmaker / Thomas Vale mention)
# and team@ gets an "add them to the <venue> list" email. The night's event and
# terms come from <venue>-night-rules.json (read at send time, never guessed);
# with no terms on file the email uses Tom's default line. Closed / no_list
# nights never get here: the worker falls back through DEFAULT_ROUTING.

ZOUK_VENUE = rules.ZOUK_VENUE
ZOUK_PLACE = "Resorts World Las Vegas"
ZOUK_DOORS = "Doors open 10:30 PM (arrive 10 to 11 PM)"
ZOUK_DEFAULT_TERMS = "Everyone free entry until 1:25 AM or earlier"
ZOUK_DEFAULT_CUTOFF = "1:30 AM"
ZOUK_LINE_NOTE = "Guest list line is indoors by Redtail and can extend to the giant Sphere."
ZOUK_SHOW_EMAIL = "Show this email at the door with your ID."
SHOW_EMAIL = ZOUK_SHOW_EMAIL
ZOUK_ADMISSION = ("Bring a valid, government-issued 21+ photo ID. Guest-list admission is subject to "
                  "the venue's rules, dress code, and capacity.")
DOOR_ADMISSION = ZOUK_ADMISSION
PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")

# Ghostbar (Thomas, Nov 24 2026, t1223u): "Academy- Thomas Vale. Ghostbar
# Rooftop Lounge @ Palms: CONFIRMED on Thomas Vale's Guestlist 9pm-1am. All
# free. Arrive early with your entire group, dress code will be enforced."
GHOSTBAR_VENUE = rules.GHOSTBAR_VENUE
GHOSTBAR_NAME = "Ghostbar Rooftop Lounge"
GHOSTBAR_PLACE = "Palms Casino Resort"
GHOSTBAR_DEFAULT_HOURS = "9 PM to 1 AM"
GHOSTBAR_DEFAULT_TERMS = "All free"
GHOSTBAR_ARRIVE = "Arrive early with your entire group; dress code will be enforced."


def _ghostbar_lead(night, brand):
    who = "the GuestlistGo guest list" if brand == "guestlistgo" else "Thomas Vale's guest list"
    return [f"CONFIRMED on {who}", night["hours"]]


DOOR_VENUES = {
    "zouk": {"venue": ZOUK_VENUE, "name": ZOUK_VENUE, "short": "ZOUK", "place": ZOUK_PLACE,
             "default_terms": ZOUK_DEFAULT_TERMS, "default_cutoff": ZOUK_DEFAULT_CUTOFF,
             "default_hours": "", "lead": lambda night, brand: [ZOUK_DOORS], "note": ZOUK_LINE_NOTE},
    "ghostbar": {"venue": GHOSTBAR_VENUE, "name": GHOSTBAR_NAME, "short": "Ghostbar", "place": GHOSTBAR_PLACE,
                 "default_terms": GHOSTBAR_DEFAULT_TERMS, "default_cutoff": "1 AM",
                 "default_hours": GHOSTBAR_DEFAULT_HOURS, "lead": _ghostbar_lead, "note": GHOSTBAR_ARRIVE},
}


def door_venue_key(venue):
    """'zouk' / 'ghostbar' for a confirmation-email-only venue, else None."""
    if rules.is_zouk(venue):
        return "zouk"
    if rules.is_ghostbar(venue):
        return "ghostbar"
    return None


def door_guest_subject(key, start, end, brand="playmaker"):
    name = "GuestlistGo" if brand == "guestlistgo" else "Playmaker Entertainment"
    return f"You're on the list: {DOOR_VENUES[key]['name']} — {name} ({date_label(start, end)})"


def zouk_guest_subject(start, end, brand="playmaker"):
    return door_guest_subject("zouk", start, end, brand)


def ghostbar_guest_subject(start, end, brand="playmaker"):
    return door_guest_subject("ghostbar", start, end, brand)


def is_door_row(b, key=None):
    """A ZOUK / Ghostbar night confirmed by email only (never a fallback club's order)."""
    b = b or {}
    k = door_venue_key(b.get("venue"))
    return bool(k) and (key is None or k == key) and b.get("system") == "email_only"


def is_zouk_row(b):
    return is_door_row(b, "zouk")


def is_ghostbar_row(b):
    return is_door_row(b, "ghostbar")


def door_rows_key(rows):
    """The door venue a job's email-only rows belong to (one per job), or None."""
    for r in rows or []:
        if is_door_row(r):
            return door_venue_key(r.get("venue"))
    return None


def _ampm(text):
    """'1:30am' -> '1:30 AM', '1am' -> '1 AM' (Tom's rules file style -> email style)."""
    return re.sub(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b\.?",
                  lambda m: f"{m.group(1)}{':' + m.group(2) if m.group(2) else ''} {m.group(3).upper()}M",
                  str(text or "").strip(), flags=re.I)


def _zouk_term(text):
    t = _ampm(text)
    return re.sub(r"^comp(?=\s+until\b|\s*$)", "Complimentary entry", t, flags=re.I)


def _hours(text):
    """'9pm-1am' -> '9 PM to 1 AM'."""
    t = _ampm(text)
    return re.sub(r"\s*(?:-|–|—|\bto\b)\s*", " to ", t, count=1) if t else ""


def door_night(key, iso, rule=None):
    """Door details for one night from Tom's rules entry (or {}):
    {'event': 'Friday 11/27 James Hype', 'terms': [...], 'cutoff': '1:30 AM', 'hours': ...}."""
    import liv_rules
    spec = DOOR_VENUES[key]
    rule = liv_rules.for_night(spec["venue"], iso) if rule is None else rule
    d = date.fromisoformat(iso)
    event = (rule.get("event") or "").strip()
    if event.upper() == "CLOSED":
        event = ""
    terms = []
    women, men = rule.get("women"), rule.get("men")
    if women and men and _zouk_term(women).lower() == _zouk_term(men).lower():
        terms.append(f"Everyone: {_zouk_term(women)}")
    else:
        if women:
            terms.append(f"Ladies: {_zouk_term(women)}")
        if men:
            terms.append(f"Guys: {_zouk_term(men)}")
    if rule.get("cutoff") and not terms:
        terms.append(f"Guest list until {_ampm(rule['cutoff'])}")
    if not terms:
        terms.append(spec["default_terms"])
    if rule.get("drinks"):
        terms.append(_ampm(rule["drinks"]))
    return {"event": f"{d.strftime('%A')} {d.month:02d}/{d.day:02d}" + (f" {event}" if event else ""),
            "terms": terms, "cutoff": _ampm(rule.get("cutoff")) or spec["default_cutoff"],
            "hours": _hours(rule.get("hours")) or spec["default_hours"],
            "has_terms": bool(women or men or rule.get("cutoff") or rule.get("hours"))}


def zouk_night(iso, rule=None):
    return door_night("zouk", iso, rule)


def ghostbar_night(iso, rule=None):
    return door_night("ghostbar", iso, rule)


def door_lines(key, request, raw, iso, brand="playmaker", rule=None):
    """Tom's door text for one night (plain text lines). Tom (Nov 24 2026):
    no confirmation block; the email itself is shown at the door."""
    spec = DOOR_VENUES[key]
    night = door_night(key, iso, rule)
    head = ["MUST SHOW THIS AT THE DOOR!", ""]
    head += ["GUESTLISTGO GUEST LIST"] if brand == "guestlistgo" else ["THOMAS VALE'S LIST", "ACADEMY"]
    return head + [
        "", spec["name"], spec["place"], night["event"],
        "", *spec["lead"](night, brand), *night["terms"],
        "", spec["note"],
    ]


def zouk_door_lines(request, raw, iso, brand="playmaker", rule=None):
    return door_lines("zouk", request, raw, iso, brand, rule)


ZOUK_LIST_STYLE = ("font-family:'Playfair Display',Georgia,serif;font-size:34px;line-height:40px;"
                   "color:#D40A2C;font-weight:800;letter-spacing:2px;")
DOOR_LIST_STYLE = ZOUK_LIST_STYLE


def _zouk_door_html(lines):
    """Gold 'show this at the door' card (same look as the Drai's card)."""
    e = _html.escape
    top = lines[2:]
    blank = [n for n, x in enumerate(top) if x == ""]
    brand_lines, venue_lines = top[:blank[0]], top[blank[0] + 1:blank[1]]
    door, line_note = top[blank[1] + 1:blank[2]], top[blank[2] + 1:]
    p = '<p style="margin:0;">{}</p>'
    out = ['<tr><td align="center" style="padding:26px 32px 8px 32px;font-family:Inter,Helvetica,Arial,sans-serif;'
           'font-size:13px;letter-spacing:3px;color:#D40A2C;font-weight:800;background-color:#000000;" '
           'bgcolor="#000000">&#9660; MUST SHOW THIS AT THE DOOR &#9660;</td></tr>',
           '<tr><td style="padding:0 32px 8px 32px;background-color:#000000;background-image:linear-gradient('
           '#000000,#000000);" bgcolor="#000000">',
           '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border:3px '
           'solid #D40A2C;border-radius:10px;background-color:#19191C;background-image:linear-gradient(#19191C,'
           '#19191C);" bgcolor="#19191C">',
           '<tr><td style="padding:22px 24px;font-family:Inter,Helvetica,Arial,sans-serif;color:#F2EFEB;'
           'font-size:15px;line-height:24px;">']
    if len(brand_lines) == 2:
        # Tom (Nov 24 2026, t1220u): THOMAS VALE'S LIST styled exactly like ACADEMY.
        out.append(f'<p style="margin:0;{ZOUK_LIST_STYLE}">{e(brand_lines[0])}</p>')
        out.append(f'<p style="margin:0 0 14px 0;{ZOUK_LIST_STYLE}">{e(brand_lines[1])}</p>')
    else:
        out.append('<p style="margin:0 0 14px 0;font-family:\'Playfair Display\',Georgia,serif;font-size:28px;'
                   f'line-height:34px;color:#D40A2C;font-weight:800;letter-spacing:2px;">{e(brand_lines[0])}</p>')
    out.append(f'<p style="margin:0;"><strong style="color:#D40A2C;">{e(venue_lines[0])}</strong> &middot; '
               f'{e(venue_lines[1])}</p>')
    out.append(f'<p style="margin:0 0 12px 0;"><strong>{e(venue_lines[2])}</strong></p>')
    for x in door:
        if x.startswith("CONFIRMED on "):
            out.append(f'<p style="margin:0;"><strong style="color:#D40A2C;">{e(x)}</strong></p>')
        else:
            out.append(p.format(e(x)))
    out.append(f'<p style="margin:12px 0 0 0;">{e(" ".join(line_note))}</p>')
    out.append('</td></tr></table>\n</td></tr>')
    return "\n".join(out) + "\n"


def _zouk_brand_html(page, brand, venue_name=ZOUK_VENUE):
    """Swap the PME template's brand pieces for GuestlistGo (logo, purple
    palette, sign-off, footer) and drop the PME VIP block."""
    if brand != "guestlistgo":
        return page
    return html_emails.apply_guestlistgo_chrome(page, venue_name=venue_name)


def door_guest_email(key, request, bookings, raw=None, pending=None):
    """bookings: the job's rows. The door venue's nights (email_only) get Tom's
    door card; any other night (a closed night's fallback club) is listed
    with its order like the normal confirmation."""
    spec = DOOR_VENUES[key]
    vname, short = spec["name"], spec["short"]
    raw = raw or {}
    brand = hold_brand(raw)
    gg = brand == "guestlistgo"
    import liv_rules
    nights_rules = liv_rules.load()  # read at send time: Tom edits it weekly
    first = request.get("first_name") or "there"
    rows = sorted(bookings, key=lambda b: (b["date"], b["venue"]))
    door_rows = [b for b in rows if is_door_row(b, key)]
    other = [b for b in rows if not is_door_row(b, key)]
    list_lines, cards, door_text = [], [], []
    for b in rows:
        if is_door_row(b, key):
            list_lines.append(f"{html_emails._short_date(b['date'])} - {vname}")
        else:
            event = (b.get("event") or "").strip()
            oid = f"Order ID {order_label(b)}" if b.get("order_id") and not is_tao_no_order(b) else "on the guest list"
            list_lines.append(f"{html_emails._short_date(b['date'])} - {b['venue']} ("
                              + (f"{event} — {oid}" if event else oid) + ")")
            if b.get("fallback"):
                list_lines.append(html_emails.FALLBACK_NOTICE)
    for b in door_rows:
        rule = liv_rules.for_night(spec["venue"], b["date"], nights_rules)
        lines = door_lines(key, request, raw, b["date"], brand, rule)
        door_text.append("\n".join(lines))
        cards.append(_zouk_door_html(lines))
    waiting = pending_note(pending, raw=raw)
    tao_note = ""
    if other:
        tao_note = (f"For {_names([b['venue'] for b in other])}: download the TAO Group Hospitality Rewards app, "
                    "sign up with this same email address, and open Ticket Wallet. Your passes will be waiting there.")
    text = "\n\n".join(x for x in [
        f"Hi {first},",
        "You're on the list for:\n" + "\n".join(list_lines),
        CAPACITY_LINE,
        waiting,
        "\n\n".join(door_text),
        SHOW_EMAIL if door_rows else "",
        tao_note,
        DOOR_ADMISSION,
        GUESTLISTGO_CONTACT if gg else "Questions? Email info@playmakerentertainment.com",
        "GuestlistGo" if gg else "Playmaker Entertainment",
    ] if x)
    night_rows = [(html_emails._short_date(b["date"]), b["venue"] if not is_door_row(b, key) else vname,
                   (door_night(key, b["date"], liv_rules.for_night(spec["venue"], b["date"], nights_rules))["event"]
                    if is_door_row(b, key) else _card_event(b)))
                  for b in rows]
    fallback_nights = [html_emails._short_date(b["date"]) for b in other if b.get("fallback")]
    page = html_emails.render_confirmation(
        first, night_rows, html_emails.party_size(request["female_count"], request["male_count"]),
        waiting or None, fallback_nights=fallback_nights or None)
    door = "".join(cards)
    a = page.index("    <!-- How to get passes -->")
    if other:
        show = ('<tr><td class="px" style="padding:8px 40px 4px 40px;"><p style="margin:0;font-family:\'Inter\','
                'Helvetica,Arial,sans-serif;font-size:15px;line-height:22px;color:#F2EFEB;font-weight:700;">'
                f'{_html.escape(SHOW_EMAIL)}</p></td></tr>\n')
        page = page[:a] + door + show + "\n" + page[a:]
    else:
        z = page.index("    <!-- Before you go -->")
        page = page[:a] + door + "\n" + page[z:]
        page = page.replace("Follow the steps to grab your passes before you head out.", SHOW_EMAIL)
    html = _zouk_brand_html(page, brand, vname)
    subject = door_guest_subject(key, request["start_date"], request["end_date"], brand)
    for body in (text, html):
        low = body.lower()
        if LINE_PRIORITY_RE.search(body) or "jarvis" in low:
            raise ValueError(f"{short} email must not promise line-jumping or mention Jarvis")
        if "show this text" in low or "your confirmation" in low:
            raise ValueError(f"{short} email: no confirmation block and no 'Show this text' (Tom, Nov 24 2026)")
        if door_rows and low.count("show this email at the door") != 1:
            raise ValueError(f"{short} email must say 'Show this email at the door' exactly once")
        if "subject to capacity" not in low:
            raise ValueError(f"{short} email must say subject to capacity")
        if gg and ("playmaker" in low or "thomas vale" in low or "pme" in re.findall(r"[a-z]+", low)):
            raise ValueError(f"GuestlistGo {short} email must not mention PME, Playmaker or Thomas Vale")
    if PHONE_RE.search(text) or any(PHONE_RE.search(c) for c in cards):
        raise ValueError(f"{short} email must not include phone numbers")
    payload = {"to": request["email"], "subject": subject, "text": text, "html": html,
               "dedupe_query": f'to:{request["email"]} subject:"{subject}"'}
    payload = cover_wording.reword_payload(payload)  # Tom, Dec 31 2026: no free/comp wording
    if gg:
        return finish_guestlistgo_payload(payload)
    return payload


def zouk_guest_email(request, bookings, raw=None, pending=None):
    return door_guest_email("zouk", request, bookings, raw=raw, pending=pending)


def ghostbar_guest_email(request, bookings, raw=None, pending=None):
    return door_guest_email("ghostbar", request, bookings, raw=raw, pending=pending)


def door_team_email(key, ref, raw, request, bookings):
    """team@: the guest got their door confirmation; add them to the venue's
    list with the venue. Every guest detail, never a phone number."""
    import liv_rules
    import request_plan
    spec = DOOR_VENUES[key]
    short = spec["short"]
    raw = raw or {}
    nights_rules = liv_rules.load()
    name = f"{request.get('first_name', '')} {request.get('last_name', '')}".strip() or raw.get("name", "")
    f, m = int(request["female_count"]), int(request["male_count"])
    brand = hold_brand(raw)
    source = raw.get("source") or ("playmaker" if str(raw.get("form_ref") or "").startswith("pm-") else "website")
    posh = raw.get("posh") or {}
    if posh.get("order_number"):
        source = f"Posh order {posh['order_number']}"
    per_night = request_plan.night_parties(raw)
    rows = sorted(bookings, key=lambda b: (b["date"], b["venue"]))
    dates, others = [], []
    for b in rows:
        d = date.fromisoformat(b["date"])
        nf, nm = request_plan.party_for_night(raw, b["date"], request["female_count"], request["male_count"])
        party_bit = f" ({nf}F {nm}M)" if per_night else ""
        if is_door_row(b, key):
            night = door_night(key, b["date"], liv_rules.for_night(spec["venue"], b["date"], nights_rules))
            event = night["event"].split(" ", 2)[2] if night["event"].count(" ") >= 2 else ""
            terms = "" if night["has_terms"] else f" [no {short} rules on file for this night: default terms used]"
            dates.append(f"{d.strftime('%a')} {b['date']}" + (f" ({event})" if event else "") + party_bit + terms)
        else:
            oid = b.get("order_id") or "signed up"
            others.append(f"{d.strftime('%a')} {b['date']} - {b['venue']}"
                          + (f" ({short} closed that night: fallback)" if b.get("fallback") else "")
                          + f" - Order ID {oid}" + party_bit)
    lines = [
        f"ACTION NEEDED: add this guest to the {short} list with the venue.",
        f"AMY sent the guest their {short} confirmation email ({'GuestlistGo' if brand == 'guestlistgo' else 'PME'} "
        f"branding). {short} has no booking platform, so nothing was booked; the guest is not on the venue's list "
        "until the team adds them.",
        "",
        f"Guest: {name}",
        f"Email: {request['email']}",
        f"Venue: {spec['name']}",
        ("Date: " + dates[0]) if len(dates) == 1 else "Dates: " + "; ".join(dates),
        f"Female guests: {f}",
        f"Male guests: {m}",
        f"Promoter: {request.get('promoter') or raw.get('promoter') or 'Not provided'}",
        *_promoter_contact(raw),
        f"Source: {source}",
        f"Ref: {raw.get('form_ref') or '-'}",
    ]
    if others:
        lines += ["", "Also booked by the worker (no action needed):", *others]
    lines += ["", f"AMY ref: {ref}"]
    text = "\n".join(lines)
    label = date_label(request["start_date"], request["end_date"])
    subject = f"Add to {short} list: {name} - {short} {label} ({f}F {m}M)".replace(",", "").replace(";", "")
    html = "<pre style=\"font-family:Helvetica,Arial,sans-serif;white-space:pre-wrap\">" + \
        _html.escape(text, quote=False) + "</pre>"
    return cover_wording.reword_payload({"to": TEAM_TO, "subject": subject, "text": text, "html": html,
            "dedupe_query": f'to:{TEAM_TO} subject:"{subject}" "AMY ref: {ref}"'})


def zouk_team_email(ref, raw, request, bookings):
    return door_team_email("zouk", ref, raw, request, bookings)


def ghostbar_team_email(ref, raw, request, bookings):
    return door_team_email("ghostbar", ref, raw, request, bookings)


# --- Guest "on hold" status email (Thomas, Nov 21 2026) ----------------------
# When a request (or some of its nights) is waiting for a guest list that is
# not open yet, needs an access code, or is closed with no open fallback, the
# guest hears about it once: ONE email per trip/ref covering every held night,
# to the guest with team@ on BCC. A new hold email goes out only when the hold
# materially changes (a new night/venue/status on hold), never per hourly retry.

HOLD_KINDS = ("unposted", "access_code", "closed")
HOLD_STATUS = {
    "unposted": "Guest list isn't open yet",
    "access_code": "This list needs an access code right now",
    "closed": "Guest list isn't open yet",
}
HOLD_SUBJECT_STATUS = {
    "unposted": "list not open yet",
    "access_code": "access code needed",
    "closed": "list not open yet",
}
def is_nye(iso):
    d = date.fromisoformat(iso)
    return d.month == 12 and d.day == 31


def nye_ticket_url(raw=None):
    """TAO paid-ticket master link for this sign-up's source."""
    import ticketsauce
    return ticketsauce.ticket_master_url(raw)


def nye_note(nights, raw=None):
    """Guest line for a New Year's Eve night still waiting (OMNIA has no NYE
    guest list; NYE lists open in late December)."""
    if not any(is_nye(n) for n in nights or ()):
        return ""
    url = nye_ticket_url(raw)
    return ("Heads up for New Year's Eve: OMNIA doesn't have a guest list on NYE, and New Year's Eve "
            "guest lists usually don't open until late December. If you'd rather lock in your NYE plans "
            "now, tickets are here: " + url)


def tickets_only_subject(iso, ticket_venue=None, tickets=None):
    """Stable subject so the same guest is not emailed twice for the same night."""
    d = date.fromisoformat(iso)
    venue = (ticket_venue or "").strip()
    many = len(list(tickets or ())) > 1
    if is_nye(iso) or many or not venue:
        if is_nye(iso) or many:
            subject = "New Year's Eve tickets - all venues"
        else:
            subject = "Your New Year's Eve guest list request - tickets"
    else:
        subject = f"Your {d.strftime('%B')} {d.day} guest list request - tickets at {venue}"
    return subject.replace(",", "").replace(";", "")


def _tickets_only_is_nye(item):
    return is_nye(item.get("date") or "") or not (item.get("ticket_venue") or "").strip() or bool(item.get("tickets"))


def _ticket_label(t):
    return (t.get("label") or t.get("venue") or "Tickets").strip()


def _tag_ticket_url(url, raw=None):
    import ticketsauce
    return ticketsauce.ticket_link(url, raw)


def _item_tickets(item, raw=None):
    tickets = [t for t in (item.get("tickets") or ()) if isinstance(t, dict) and t.get("url")]
    if tickets:
        tagged = []
        for t in tickets:
            row = dict(t)
            row["url"] = _tag_ticket_url(row.get("url"), raw)
            tagged.append(row)
        return tagged
    url = _tag_ticket_url(item.get("url") or "", raw)
    if not url:
        return []
    label = (item.get("ticket_venue") or "").strip() or "tickets"
    return [{"url": url, "label": label, "venue": label}]


def _all_ticket_links(items, raw=None):
    """Unique (label, url) pairs, preferring the longest NYE list when present."""
    nye_lists = [_item_tickets(i, raw=raw) for i in items if _tickets_only_is_nye(i)]
    chosen = max(nye_lists, key=len) if nye_lists else []
    links = []
    seen = set()
    for t in chosen:
        url, label = t.get("url") or "", _ticket_label(t)
        if not url or url in seen:
            continue
        seen.add(url)
        links.append((label, url))
    return links


def _without_ticket_urls(body, urls):
    """Strip ticket URLs (and HTML-escaped forms) before brand-word checks."""
    import html as _html
    out = body
    for url in urls:
        if not url:
            continue
        variants = {
            url, url.lower(),
            _html.escape(url, quote=False), _html.escape(url, quote=False).lower(),
            url.replace("&", "&amp;"), url.replace("&", "&amp;").lower(),
        }
        for variant in variants:
            out = out.replace(variant, "")
    return out


def tickets_only_email(raw, request, items):
    """Guest email for a Vegas night with no guest list: tickets for sale only.

    items: [{date, ticket_venue, url, tickets?, requested_venue?}, ...]
    One email covers the tickets-only nights in this request. Brand follows
    hold_brand (GuestlistGo for guestlistgo.me sign-ups).

    New Year's Eve lists every event Tom is selling, each with a venue label
    and link. Dec 25-style nights still name a single ticket venue
    (e.g. Marquee Nightclub).
    """
    items = list(items or ())
    if not items:
        raise ValueError("tickets_only_email requires at least one night")
    brand = hold_brand(raw)
    name = "GuestlistGo" if brand == "guestlistgo" else "Playmaker Entertainment"
    contact = (GUESTLISTGO_CONTACT if brand == "guestlistgo"
               else "Questions? Email info@playmakerentertainment.com")
    first = request.get("first_name") or "there"
    dates = sorted({i["date"] for i in items})
    nye_links = _all_ticket_links(items, raw=raw)
    urls = []
    for i in items:
        for t in _item_tickets(i, raw=raw):
            if t.get("url"):
                urls.append(t["url"])
    urls = list(dict.fromkeys(urls))
    all_nye = all(_tickets_only_is_nye(i) for i in items)
    ticket_venue = (items[0].get("ticket_venue") or "").strip()
    url = _tag_ticket_url(items[0].get("url") or "", raw) or (urls[0] if urls else "")

    nye_intro = ("Thanks for your guest list request for New Year's Eve. The guest list isn't "
                 "available for New Year's Eve, but if you'd like to book your spot, use one "
                 "of these links to get your tickets:")
    closer_one = "There's nothing else you need to do with us for that night."
    closer_many = "There's nothing else you need to do with us for those nights."

    if len(dates) == 1 and all_nye:
        intro = nye_intro
        subject = tickets_only_subject(dates[0], ticket_venue, [dict(url=u, label=l) for l, u in nye_links])
        paras = [intro]
        for label, turl in nye_links:
            paras.extend([label, turl])
        if not nye_links and url:
            paras.append(url)
        paras.append(closer_one)
        rows = [("New Year's Eve", label, "Tickets for sale") for label, _u in nye_links] or [
            ("New Year's Eve", "New Year's Eve", "Tickets for sale")]
        headline = "New Year's Eve tickets"
        ticket_links = nye_links
    elif len(dates) == 1:
        label = date_label(dates[0], dates[0])
        intro = (f"Thanks for your guest list request for {label}. The guest list isn't available "
                 f"that night, but {ticket_venue} has tickets for sale:")
        subject = tickets_only_subject(dates[0], ticket_venue)
        row_date = _hold_short(dates[0])
        paras = [intro, url, closer_one]
        rows = [(row_date, ticket_venue, "Tickets for sale")]
        headline = f"Tickets at {ticket_venue}"
        ticket_links = [(ticket_venue or "tickets", url)] if url else []
    elif all_nye:
        intro = nye_intro
        subject = "New Year's Eve tickets - all venues"
        subject = subject.replace(",", "").replace(";", "")
        paras = [intro]
        for label, turl in nye_links:
            paras.extend([label, turl])
        paras.append(closer_one)
        rows = [("New Year's Eve", label, "Tickets for sale") for label, _u in nye_links] or [
            ("New Year's Eve", "New Year's Eve", "Tickets for sale")]
        headline = "New Year's Eve tickets"
        ticket_links = nye_links
    else:
        intro = ("Thanks for your guest list request. The guest list isn't available on those "
                 "nights. Here's how to get tickets:")
        subject = "Your guest list request - tickets"
        subject = subject.replace(",", "").replace(";", "")
        paras = [intro]
        rows = []
        ticket_links = []
        seen = set()
        for i in sorted(items, key=lambda x: x["date"]):
            if _tickets_only_is_nye(i):
                if "nye" in seen:
                    continue
                seen.add("nye")
                paras.append("New Year's Eve: the guest list isn't available, but if you'd like to "
                             "book your spot, use one of these links to get your tickets:")
                links = nye_links or [( (i.get("ticket_venue") or "Tickets"), _tag_ticket_url(i.get("url") or "", raw) )]
                for label, turl in links:
                    if not turl:
                        continue
                    paras.extend([label, turl])
                    rows.append(("New Year's Eve", label, "Tickets for sale"))
                    ticket_links.append((label, turl))
            else:
                d, u = i["date"], _tag_ticket_url(i.get("url") or "", raw)
                venue = (i.get("ticket_venue") or "").strip()
                key = (d, u, venue)
                if key in seen:
                    continue
                seen.add(key)
                label = date_label(d, d)
                paras.extend([f"{label}: {venue} has tickets for sale:", u])
                rows.append((_hold_short(d), venue, "Tickets for sale"))
                if u:
                    ticket_links.append((venue or "tickets", u))
        paras.append(closer_many)
        headline = "Tickets"

    text_body = "\n\n".join([
        f"Hi {first},",
        *paras,
        contact,
        name,
    ])
    html = html_emails.render_hold_status(
        first, rows, paras, brand=brand, ticket_url=url if not ticket_links else None,
        headline=headline, ticket_label="tickets", ticket_links=ticket_links or None)
    for body in (text_body, html):
        low = body.lower()
        if LINE_PRIORITY_RE.search(body) or "jarvis" in low:
            raise ValueError("Tickets-only email must not promise line-jumping or mention Jarvis")
        if brand == "guestlistgo" and "playmaker" in _without_ticket_urls(low, urls).lower():
            raise ValueError("GuestlistGo tickets-only email must not mention Playmaker")
    payload = {"to": request["email"], "subject": subject, "text": text_body, "html": html,
               "dedupe_query": f'to:{request["email"]} subject:"{subject}"'}
    payload = cover_wording.reword_payload(payload)  # Tom, Dec 31 2026: no free/comp wording
    if brand == "guestlistgo":
        return finish_guestlistgo_payload(payload, require_capacity=False)
    if request["email"].strip().lower() != TEAM_TO.lower():
        payload["bcc"] = TEAM_TO
    return payload

def hold_brand(raw):
    from worker_brand import job_brand
    return job_brand(raw)


def hold_signature(held):
    return sorted({f"{v}|{n}|{k}" for v, n, k in held})


def _hold_short(iso):
    d = date.fromisoformat(iso)
    return f"{d.strftime('%b')} {d.day}"


def hold_email(ref, raw, request, held, update=False, booked=False):
    """held: [(venue, iso_night, kind)] with kind in HOLD_KINDS."""
    held = sorted({(v, n, k if k in HOLD_KINDS else "unposted") for v, n, k in held}, key=lambda x: (x[1], x[0]))
    brand = hold_brand(raw)
    name = "GuestlistGo" if brand == "guestlistgo" else "Playmaker Entertainment"
    contact = (GUESTLISTGO_CONTACT if brand == "guestlistgo"
               else "Questions? Email info@playmakerentertainment.com")
    first = request.get("first_name") or "there"
    label = date_label(request["start_date"], request["end_date"])
    kinds = {k for _, _, k in held}
    many = len({n for _, n, _ in held}) > 1
    if kinds == {"access_code"}:
        why = ("the guest lists for those dates need an access code right now" if many
               else "the guest list for that date needs an access code right now")
    elif "access_code" in kinds:
        why = "some of those guest lists aren't open yet or need an access code right now"
    else:
        why = ("the guest lists for those dates aren't open yet" if many
               else "the guest list for that date isn't open yet")
    intro = (f"Thanks for your guest list request for {label}. We received it, but {why}, "
             "so your request is on hold for now.")
    if update:
        intro = f"Quick update on your guest list request for {label}: {why}, so your request is on hold for now."
    lines = [f"{_long(n)} - {v}: {HOLD_STATUS[k]}" for v, n, k in held]
    paras = [intro]
    paras.append("We'll sign you up as soon as the list opens and send you a confirmation email. "
                 "There's nothing else you need to do right now.")
    if booked:
        paras.append("Any nights that already went through stay active, and your confirmation email will list everything.")
        paras.append(CAPACITY_LINE)
    nye = nye_note([n for _, n, _ in held], raw=raw)
    if nye:
        paras.append(nye)
    text = "\n\n".join([
        f"Hi {first},",
        intro,
        "On hold:\n" + "\n".join(lines),
        *paras[1:],
        contact,
        name,
    ])
    rows = [(_hold_short(n), v, HOLD_STATUS[k]) for v, n, k in held]
    html = html_emails.render_hold_status(first, rows, paras, brand=brand,
                                          ticket_url=nye_ticket_url(raw) if nye else None)
    subject = f"We received your guest list request for {label} - on hold for now"
    if update:
        nights = " + ".join(dict.fromkeys(_hold_short(n) for _, n, _ in held))
        status = " / ".join(dict.fromkeys(HOLD_SUBJECT_STATUS[k] for _, _, k in held))
        subject = f"Updated: guest list request for {label} - {nights} on hold ({status})"
    subject = subject.replace(",", "").replace(";", "")
    for body in (text, html):
        low = body.lower()
        if LINE_PRIORITY_RE.search(body) or "jarvis" in low:
            raise ValueError("Hold email must not promise line-jumping or mention Jarvis")
        if brand == "guestlistgo" and "playmaker" in low:
            raise ValueError("GuestlistGo hold email must not mention Playmaker")
    payload = {"to": request["email"], "subject": subject, "text": text, "html": html,
               "dedupe_query": f'to:{request["email"]} subject:"{subject}"'}
    payload = cover_wording.reword_payload(payload)  # Tom, Dec 31 2026: no free/comp wording
    if brand == "guestlistgo":
        # A hold that already booked nights states capacity. A pure hold does not.
        return finish_guestlistgo_payload(payload, require_capacity=bool(booked))
    if request["email"].strip().lower() != TEAM_TO.lower():
        payload["bcc"] = TEAM_TO
    return payload
