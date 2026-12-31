"""Branded HTML versions of guest emails (templates/email/, owner-approved
Oct 2026). Sent as the text/html part alongside the plain-text body, which
stays the fallback (and is what recent_confirmations parses)."""
import html as _h
import re
import os
from datetime import date

from templates.emails import CAPACITY_LINE
from templates import cover_wording

DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "email")
VIP_MIN_PARTY = 1  # VIP block on every confirmation (approved 2026-10-11)


def _read(name):
    with open(os.path.join(DIR, name), encoding="utf-8") as fh:
        s = fh.read()
    if name.startswith("partials/") and s.lstrip().startswith("<!--"):
        s = s.split("-->", 1)[1].lstrip("\n")  # strip the usage comment
    return s


def _fill(tpl, **kw):
    for k, v in kw.items():
        tpl = tpl.replace("{{%s}}" % k, v)
    return tpl


def capacity_note_html():
    """Short capacity line for confirmation HTML (automatic and hand-sent wraps)."""
    return (
        '<p style="margin:12px 0 0 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
        'font-size:14px;line-height:22px;color:#BDBDBD;">'
        f"{_h.escape(CAPACITY_LINE)}</p>"
    )


def _short_date(iso):
    d = date.fromisoformat(iso)
    return f"{d.strftime('%a, %b')} {d.day}"


def nights_block(nights):
    """nights: [(date_label, venue, headliner_or_None)]."""
    row = _read("partials/night_row.html")
    return "".join(_fill(row, date=_h.escape(d), venue=_h.escape(v), headliner=_h.escape(hl or ""))
                   for d, v, hl in nights)


SCOTTSDALE_FOLLOW_UP_SWAPS = (
    ("Hope you had an amazing time in Vegas! Remember us for your next trip.",
     "Hope you had an amazing time at {venue}! Remember us for your next night out."),
    ("we hope you enjoyed the night and that Vegas treated you right.",
     "we hope you enjoyed your night at {venue} in Scottsdale."),
    ("Remember us for your next Vegas trip. We'd love to have you back.",
     "Remember us for your next night out. We'd love to have you back."),
    ("Know someone heading to Vegas?",
     "Know someone who loves a night out?"),
    ("If you know anyone coming to Vegas, we'd love to get referred!",
     "If you know anyone looking for a great night out, we'd love to get referred!"),
    ("Free guest list at the top Las Vegas clubs and dayclubs",
     "Free guest list at top clubs in Scottsdale and Las Vegas"),
)


def render_follow_up(first_name, optin_url="https://playmakerentertainment.com",
                     unsubscribe_url="https://playmakerentertainment.com", venues=()):
    from config import rules
    out = _fill(_read("follow_up.html"), first_name=_h.escape(first_name or "there"),
                optin_url=_h.escape(optin_url, quote=True),
                unsubscribe_url=_h.escape(unsubscribe_url, quote=True))
    scottsdale = rules.scottsdale_venue(venues)
    if scottsdale:
        v = _h.escape(scottsdale)
        for old, new in SCOTTSDALE_FOLLOW_UP_SWAPS:
            out = out.replace(old, new.format(venue=v))
    return cover_wording.reword(out)


FALLBACK_NOTICE = ("Oh No, You Did Not Meet this Venue's GuestList Cut off. "
                   "But we signed you up for another amazing venue!")


def reroute_notice(requested, booked):
    """Closed requested list, rerouted to an open one (Thomas, Nov 28 2026)."""
    return (f"Oh no, we couldn't get you on {requested}, the guest list was already closed. "
            f"But good news, we put you on a different guest list: {booked}.")


def fallback_note_html(fallback_nights=None, headline=None):
    """fallback_nights: True, or a list of night labels (e.g. ["Sat, Oct 17"]).
    Falsy => "" (no change for guests whose nights all matched)."""
    if not fallback_nights:
        return ""
    txt = ""
    if isinstance(fallback_nights, (list, tuple)) and fallback_nights:
        txt = " (" + ", ".join(_h.escape(str(n)) for n in fallback_nights) + ")"
    return _fill(_read("partials/fallback_note.html"), fallback_nights_text=txt,
                 fallback_headline=_h.escape(headline or FALLBACK_NOTICE))


def fallback_note_text(fallback_nights=None):
    """Plain-text version of the fallback notice ("" when not needed)."""
    if not fallback_nights:
        return ""
    if isinstance(fallback_nights, (list, tuple)) and fallback_nights:
        return FALLBACK_NOTICE + " (" + ", ".join(str(n) for n in fallback_nights) + ")"
    return FALLBACK_NOTICE


def render_confirmation(first_name, nights, party_size=1, closed_note=None, fallback_nights=None,
                        fallback_headline=None):
    note = (_fill(_read("partials/closed_note.html"), closed_note_text=_h.escape(closed_note))
            if closed_note else "")
    return _fill(_read("guest_confirmation.html"),
                 fallback_note=fallback_note_html(fallback_nights, fallback_headline),
                 first_name=_h.escape(first_name or "there"),
                 nights_block=nights_block(nights),
                 closed_note=note,
                 vip_block=_read("partials/vip_block.html") if party_size >= VIP_MIN_PARTY else "")


def party_size(female_count, male_count):
    try:
        return int(female_count or 0) + int(male_count or 0)
    except (TypeError, ValueError):
        return 0


def concierge_confirmation_html(first_name, nights, size, drais=None):
    """HTML for emails.guest_confirmation. None when the HTML can't carry
    everything the text does (Drai's door list), so plain text goes alone."""
    if drais or not nights:
        return None
    rows, notes = [], []
    for n in nights:
        venue = n["venue"] + (f" + {n['dayclub']} (daytime)" if n.get("dayclub") else "")
        rows.append((_short_date(n["date"]), venue, n.get("headliner")))
        if n.get("rerouted_from"):
            notes.append(f"{n['rerouted_from']}'s guest list was already closed for same-day "
                         f"sign-ups, so we moved you to {n['venue']}.")
    fb = [_short_date(n["date"]) for n in nights if n.get("fallback")]
    return cover_wording.reword(render_confirmation(first_name, rows, size, " ".join(notes) or None, fallback_nights=fb or None))


def consolidated_confirmation_html(first_name, registrations, drais=None):
    """HTML for emails.consolidated_confirmation (None with Drai's, as above)."""
    if drais or not registrations:
        return None
    first = registrations[0]
    rows = [(_short_date(r["date"]), r["venue"], r.get("event")) for r in registrations]
    fb = list(dict.fromkeys(_short_date(r["date"]) for r in registrations if r.get("fallback")))
    return cover_wording.reword(render_confirmation(first_name, rows, party_size(first.get("female_count"), first.get("male_count")),
                               fallback_nights=fb or None))


def _af_night(date_label):
    return "Saturday" if (date_label or "").lower().startswith("sat") else "Friday"


def _display_first_name(first_name):
    """Capitalize a guest's first name when it arrived in uniform case (ayla / AYLA)."""
    s = " ".join((first_name or "").split())
    if not s:
        return "there"
    if s.islower() or s.isupper() or s[0].islower():
        return s.title()
    return s



def _display_list_name(first_name, last_name=None, full_name=None):
    """Full name for the door card; title-case uniform-case input, skip a bare 'there'."""
    raw = " ".join((full_name or "").split())
    if not raw:
        raw = " ".join(p for p in (
            " ".join((first_name or "").split()),
            " ".join((last_name or "").split()),
        ) if p)
    if not raw or raw.lower() == "there":
        return ""
    return _display_first_name(raw)


def party_breakdown(female_count=None, male_count=None):
    """'Party of 7 — 4 guys, 3 girls'. Omits a zero side; singular/plural correct.
    Empty when both counts are missing or zero."""
    try:
        f = int(female_count or 0)
    except (TypeError, ValueError):
        f = 0
    try:
        m = int(male_count or 0)
    except (TypeError, ValueError):
        m = 0
    if f <= 0 and m <= 0:
        return ""
    parts = []
    if m > 0:
        parts.append(f"{m} guy" if m == 1 else f"{m} guys")
    if f > 0:
        parts.append(f"{f} girl" if f == 1 else f"{f} girls")
    return f"Party of {f + m} — {', '.join(parts)}"


def _party_info_row(label, value, last=False):
    bottom = "10px" if last else "8px"
    value_style = (
        "font-family:'Playfair Display',Georgia,serif;font-size:20px;line-height:26px;"
        "color:#FFFFFF;font-weight:700;"
        if label.lower().startswith("name") else
        "font-family:'Inter',Helvetica,Arial,sans-serif;font-size:15px;line-height:22px;"
        "color:#FFFFFF;font-weight:600;"
    )
    return (
        f"""        <tr>
          <td class="stack" width="34%" valign="middle" style="padding:8px 10px {bottom} 0;font-family:'Inter',Helvetica,Arial,sans-serif;font-size:11px;line-height:16px;letter-spacing:1px;text-transform:uppercase;color:#D40A2C;font-weight:700;">{_h.escape(label)}</td>
          <td class="stack" valign="middle" style="padding:8px 0 {bottom} 0;{value_style}">{_h.escape(value)}</td>
        </tr>
"""
    )


def _party_block(first_name, last_name=None, female_count=None, male_count=None, full_name=None):
    """Name on list / Your group rows for the YOUR NIGHTS card ("" when neither applies)."""
    name = _display_list_name(first_name, last_name, full_name)
    group = party_breakdown(female_count, male_count)
    if not name and not group:
        return ""
    rows = []
    if name:
        rows.append(_party_info_row("Name on list", name, last=not group))
    if group:
        rows.append(_party_info_row("Your group", group, last=True))
    inner = "".join(rows)
    return (
        "        <tr><td class=\"bg-card\" bgcolor=\"#0d0d0d\" "
        "style=\"padding:4px 20px 8px 20px;background-color:#000000;"
        "background-image:linear-gradient(#000000,#000000);\">\n"
        "          <table role=\"presentation\" width=\"100%\" cellpadding=\"0\" "
        "cellspacing=\"0\" border=\"0\">\n"
        + inner
        + "          </table>\n"
        "        </td></tr>\n"
    )


def _party_text_lines(first_name, last_name=None, female_count=None, male_count=None, full_name=None):
    name = _display_list_name(first_name, last_name, full_name)
    group = party_breakdown(female_count, male_count)
    lines = []
    if name:
        lines.append(f"Name on list: {name}")
    if group:
        lines.append(f"Your group: {group}")
    return ("\n" + "\n".join(lines)) if lines else ""


_LONG_DATE = re.compile(
    r"^(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),\s+"
    r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+"
    r"(\d{1,2})(?:,\s*(\d{4}))?$",
    re.I,
)


def _nights_date_label(date_label):
    """Turn 'Saturday, November 28' into the YOUR NIGHTS style 'Sat, Nov 28'."""
    s = (date_label or "").strip()
    m = _LONG_DATE.match(s)
    if not m:
        return s
    from datetime import datetime
    year = int(m.group(4) or date.today().year)
    d = datetime.strptime(
        f"{m.group(1)} {m.group(2)} {int(m.group(3)):02d} {year}", "%A %B %d %Y")
    return f"{d.strftime('%a, %b')} {d.day}"


def _door_show_banner(terms_html=""):
    """Gold door-show banner, with optional venue entry terms under the disclaimer."""
    if terms_html:
        terms_row = (
            '        <tr><td align="center" style="padding:4px 22px 16px 22px;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
            'font-size:13px;line-height:20px;color:#F2EFEB;font-weight:500;text-align:center;">\n'
            f"          {terms_html}\n"
            "        </td></tr>\n"
        )
        disclaimer_pad = "0 22px 0 22px"
    else:
        terms_row = ""
        disclaimer_pad = "0 22px 16px 22px"
    return f"""    <!-- Show this email at the door -->
    <tr><td class="px" style="padding:22px 40px 8px 40px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#A50019" style="width:100%;background-color:#A50019;background-image:#A50019;border-radius:10px;">
        <tr><td align="center" style="padding:16px 22px 4px 22px;font-family:'Inter',Helvetica,Arial,sans-serif;font-size:16px;line-height:22px;color:#F2EFEB;font-weight:700;letter-spacing:0.2px;text-align:center;">
          {DOOR_SHOW_LINE}
        </td></tr>
        <tr><td align="center" style="padding:{disclaimer_pad};font-family:'Inter',Helvetica,Arial,sans-serif;font-size:13px;line-height:18px;color:#F2EFEB;font-weight:500;text-align:center;">
          {DOOR_SHOW_DISCLAIMER}
        </td></tr>
{terms_row}      </table>
    </td></tr>

"""


def _how_to_get_in_steps(steps):
    rows = []
    for i, step in enumerate(steps, 1):
        bottom = "18px" if i < len(steps) else "6px"
        rows.append(
            f"""        <tr>
          <td width="44" valign="top" style="padding:0 14px {bottom} 0;">
            <table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr><td align="center" width="32" height="32" bgcolor="#A50019" style="width:32px;height:32px;border-radius:16px;font-family:'Inter',Helvetica,Arial,sans-serif;font-size:15px;font-weight:700;color:#F2EFEB;">{i}</td></tr></table>
          </td>
          <td valign="top" style="padding:4px 0 {bottom} 0;font-family:'Inter',Helvetica,Arial,sans-serif;font-size:15px;line-height:23px;color:#E6E6E6;">
            {step}
          </td>
        </tr>"""
        )
    return (
        """    <!-- How to get in -->
    <tr><td bgcolor="#000000" class="px bg-card" style="background-color:#000000;background-image:linear-gradient(#000000,#000000);padding:30px 40px 0 40px;">
      <h2 style="margin:0 0 6px 0;font-family:'Playfair Display',Georgia,serif;font-size:24px;line-height:30px;color:#F2EFEB;font-weight:700;">How to get in</h2>
      <table role="presentation" width="60" cellpadding="0" cellspacing="0" border="0"><tr><td height="2" bgcolor="#A50019" style="height:2px;line-height:2px;font-size:0;">&nbsp;</td></tr></table>
    </td></tr>
    <tr><td bgcolor="#000000" class="px bg-card" style="background-color:#000000;background-image:linear-gradient(#000000,#000000);padding:18px 40px 0 40px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
"""
        + "\n".join(rows)
        + """
      </table>
    </td></tr>

"""
    )


def _how_to_get_in_note(html_body):
    return f"""    <!-- How to get in -->
    <tr><td bgcolor="#000000" class="px bg-card" style="background-color:#000000;background-image:linear-gradient(#000000,#000000);padding:30px 40px 0 40px;">
      <h2 style="margin:0 0 6px 0;font-family:'Playfair Display',Georgia,serif;font-size:24px;line-height:30px;color:#F2EFEB;font-weight:700;">How to get in</h2>
      <table role="presentation" width="60" cellpadding="0" cellspacing="0" border="0"><tr><td height="2" bgcolor="#A50019" style="height:2px;line-height:2px;font-size:0;">&nbsp;</td></tr></table>
      <p style="margin:16px 0 0 0;font-family:'Inter',Helvetica,Arial,sans-serif;font-size:15px;line-height:23px;color:#E6E6E6;">{html_body}</p>
    </td></tr>

"""


def _before_you_go(items, heading="Before you go"):
    bullets = "\n".join(
        f'          <p style="margin:0 0 {6 if i < len(items) - 1 else 0}px 0;"><span style="color:#D40A2C;">&#9670;</span>&nbsp; {item}</p>'
        for i, item in enumerate(items)
    )
    return f"""    <!-- Before you go -->
    <tr><td bgcolor="#000000" class="px bg-card" style="background-color:#000000;background-image:linear-gradient(#000000,#000000);padding:28px 40px 0 40px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#19191C;border-left:3px solid #D40A2C;border-radius:6px;">
        <tr><td style="padding:18px 22px;font-family:'Inter',Helvetica,Arial,sans-serif;font-size:14px;line-height:22px;color:#D6D6D6;">
          <p style="margin:0 0 8px 0;font-size:11px;letter-spacing:3px;text-transform:uppercase;color:#D40A2C;font-weight:700;">{_h.escape(heading)}</p>
{bullets}
        </td></tr>
      </table>
    </td></tr>

"""


_SHARE_BLOCK = """    <!-- Share your night -->
    <tr><td class="px" style="padding:28px 40px 0 40px;">
      <p style="margin:0;font-family:'Inter',Helvetica,Arial,sans-serif;font-size:14px;line-height:22px;color:#BDBDBD;">Tag <a href="https://instagram.com/playmaker.entertainment" target="_blank" style="color:#D40A2C;text-decoration:none;font-weight:600;">@playmaker.entertainment</a> on Instagram for a chance to be featured.</p>
    </td></tr>

"""

AF_MAPS_HREF = "https://www.google.com/maps/search/?api=1&amp;query=7419+E+Indian+Plaza%2C+Scottsdale%2C+AZ+85251"
AF_MAPS_URL = "https://www.google.com/maps/search/?api=1&query=7419+E+Indian+Plaza%2C+Scottsdale%2C+AZ+85251"
AF_ADDRESS = "7419 E Indian Plaza, Scottsdale, AZ 85251"
AF_DOORS = "10:15 PM"
AF_FREE_UNTIL = "12:00 AM"


def _render_scottsdale_confirmation(first_name, *, venue_title, preheader, intro,
                                    door_banner, nights, checkin_block, arrive_block,
                                    signoff_extra="", last_name=None, female_count=None,
                                    male_count=None, full_name=None):
    fn = _display_first_name(first_name)
    return _fill(_read("almost_famous.html"),
                 venue_title=_h.escape(venue_title),
                 preheader=_h.escape(preheader),
                 first_name=_h.escape(fn),
                 intro=intro if intro.startswith("<") else _h.escape(intro),
                 door_banner=door_banner,
                 nights_block=nights_block(nights),
                 party_block=_party_block(fn, last_name, female_count, male_count, full_name),
                 checkin_block=checkin_block,
                 arrive_block=arrive_block,
                 share_block=_SHARE_BLOCK,
                 signoff_extra=signoff_extra)


def render_almost_famous(first_name, date_label, last_name=None, female_count=None,
                         male_count=None, full_name=None):
    fn = _display_first_name(first_name)
    night = _af_night(date_label)
    event = f"Almost Famous {night}s"
    short = _nights_date_label(date_label)
    intro = (f"Your name is in for {event} in Old Town Scottsdale. "
             "Show this email when you check in at the door.")
    terms = (
        f"Doors open {AF_DOORS}. Ladies and gentlemen free before {AF_FREE_UNTIL}.<br>"
        f'<a href="{AF_MAPS_HREF}" target="_blank" style="color:#F2EFEB;text-decoration:underline;">{AF_ADDRESS}</a>'
    )
    checkin = _how_to_get_in_steps([
        'Let them know you\'re on <strong style="color:#D40A2C;">THOMAS VALE\'S GUEST LIST</strong> with <strong style="color:#D40A2C;">PLAYMAKER ENTERTAINMENT</strong>.',
        '<strong style="color:#FFFFFF;">Check in, head inside,</strong> and enjoy your night.',
    ])
    arrive = _before_you_go([
        '<strong style="color:#FFFFFF;">Arrive early.</strong> Free guest list admission ends at midnight.',
        "Entry is subject to venue capacity and door policies.",
        '<strong style="color:#FFFFFF;">21+ only. Valid government-issued ID required.</strong>',
    ])
    signoff = ('<p style="margin:0 0 10px 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
               'font-size:14px;line-height:22px;color:#BDBDBD;">Come Early. Stay Late. Make It Almost Famous.</p>\n      ')
    preheader = (f"{fn}, you're on the list for {event}, {date_label}. "
                 f"Doors at {AF_DOORS}, free before midnight.")
    return _render_scottsdale_confirmation(
        fn, venue_title="Almost Famous", preheader=preheader, intro=intro,
        door_banner=_door_show_banner(terms),
        nights=[(short, "Almost Famous", f"{night}s \u00b7 Old Town Scottsdale")],
        checkin_block=checkin, arrive_block=arrive, signoff_extra=signoff,
        last_name=last_name, female_count=female_count, male_count=male_count,
        full_name=full_name)


def render_almost_famous_text(first_name, date_label, last_name=None, female_count=None,
                              male_count=None, full_name=None):
    fn = _display_first_name(first_name)
    night = _af_night(date_label)
    event = f"Almost Famous {night}s"
    short = _nights_date_label(date_label)
    party_lines = _party_text_lines(fn, last_name, female_count, male_count, full_name)
    return f"""GUEST LIST CONFIRMED
You're on the list, {fn}.

Your name is in for {event} in Old Town Scottsdale. Show this email when you check in at the door.

{DOOR_SHOW_LINE.upper()}
{DOOR_SHOW_DISCLAIMER}
Doors open {AF_DOORS}. Ladies and gentlemen free before {AF_FREE_UNTIL}.
Location:   {AF_ADDRESS}
            {AF_MAPS_URL}

YOUR NIGHTS
{short} - Almost Famous: {night}s \u00b7 Old Town Scottsdale
{party_lines}

{CAPACITY_LINE}

HOW TO GET IN
1) Let them know you're on THOMAS VALE'S GUEST LIST with PLAYMAKER ENTERTAINMENT.
2) Check in, head inside, and enjoy your night.

BEFORE YOU GO
- Arrive early. Free guest list admission ends at midnight.
- Entry is subject to venue capacity and door policies.
- 21+ only. Valid government-issued ID required.

Tag @playmaker.entertainment on Instagram for a chance to be featured.
https://instagram.com/playmaker.entertainment

Come Early. Stay Late. Make It Almost Famous.

--
Playmaker Entertainment
playmakerentertainment.com
Questions? Email info@playmakerentertainment.com
Instagram: @playmaker.entertainment
Must be 21+ with valid ID. Entry not guaranteed; all admission at venue discretion.
"""


DOOR_SHOW_LINE = "Please show this email at the door for free entry before midnight."
DOOR_SHOW_DISCLAIMER = "Does not guarantee expedited check-in."

_DOOR_SHOW_BANNER = _door_show_banner()

# Backward-compatible alias for the gold door-show banner (no extra terms).

RIOT_HOUSE_EVENT = "Riot House | Guest List"
RIOT_HOUSE_HOURS = "Doors open 9:15 PM"

RIOT_DETAILS_TEXT = """Open at 9:15 pm
Ladies Free: until 12am
Males Free: until 12am

Tag @playmaker.entertainment on Instagram for a chance to be featured
https://www.instagram.com/playmaker.entertainment/"""


def _riot_nights(nights):
    return [((n if isinstance(n, str) else n[0]), "Riot House",
             f"Guest List \u00b7 Old Town Scottsdale") for n in nights]


def render_riot_house(first_name, nights, last_name=None, female_count=None,
                      male_count=None, full_name=None):
    """Riot House (Scottsdale) guest list confirmation: door check-in, no TAO app/pass steps."""
    fn = _display_first_name(first_name)
    rows = _riot_nights(nights)
    intro = ("Your name is in for Riot House in Old Town Scottsdale. "
             "Show this email when you check in at the door.")
    terms = "Doors open 9:15 PM. Ladies free until 12 AM. Gentlemen free until 12 AM."
    checkin = _how_to_get_in_note(
        'No app or pass needed. Just <strong style="color:#FFFFFF;">check in at the door under your name</strong>, '
        'you\'re on the <strong style="color:#D40A2C;">Playmaker Entertainment</strong> guest list.'
    )
    arrive = _before_you_go([
        '<strong style="color:#FFFFFF;">Arrive early.</strong> Guest list entry is best before the rush.',
        'Bring a <strong style="color:#FFFFFF;">valid government-issued photo ID</strong> showing you\'re 21+.',
        "Admission is subject to the venue's rules, dress code, and capacity.",
    ])
    dates = ", ".join(r[0] for r in rows)
    preheader = f"{fn}, you're on the list for Riot House, {dates}. Just check in at the door under your name."
    return _render_scottsdale_confirmation(
        fn, venue_title="Riot House", preheader=preheader, intro=intro,
        door_banner=_door_show_banner(terms),
        nights=rows, checkin_block=checkin, arrive_block=arrive,
        last_name=last_name, female_count=female_count, male_count=male_count,
        full_name=full_name)


def render_riot_house_text(first_name, nights, last_name=None, female_count=None,
                           male_count=None, full_name=None):
    fn = _display_first_name(first_name)
    lines = [f"{d} - {v}: {hl}" for d, v, hl in _riot_nights(nights)]
    party_lines = _party_text_lines(fn, last_name, female_count, male_count, full_name)
    return (f"GUEST LIST CONFIRMED\nYou're on the list, {fn}.\n\n"
            "Your name is in for Riot House in Old Town Scottsdale. "
            "Show this email when you check in at the door.\n\n"
            f"{DOOR_SHOW_LINE.upper()}\n{DOOR_SHOW_DISCLAIMER}\n"
            "Doors open 9:15 PM. Ladies free until 12 AM. Gentlemen free until 12 AM.\n\n"
            "YOUR NIGHTS\n" + "\n".join(lines) + party_lines +
            "\n\n" + CAPACITY_LINE + "\n\n" + RIOT_DETAILS_TEXT + "\n\n"
            "How to get in: no app or pass needed. Just check in at the door under your name, "
            "you're on the Playmaker Entertainment guest list.\n\n"
            "Before you go:\n"
            "- Arrive early. Guest list entry is best before the rush.\n"
            "- Bring a valid, government-issued 21+ photo ID.\n"
            "- Admission is subject to the venue's rules, dress code, and capacity.\n\n"
            "Questions? Email info@playmakerentertainment.com\n\nPlaymaker Entertainment")



_RIOT_CHECKIN = """    <!-- Riot House check-in -->
    <tr><td bgcolor="#000000" class="px bg-card" style="background-color:#000000;background-image:linear-gradient(#000000,#000000);padding:30px 40px 0 40px;">
      <h2 style="margin:0 0 6px 0;font-family:'Playfair Display',Georgia,serif;font-size:24px;line-height:30px;color:#F2EFEB;font-weight:700;">How to get in</h2>
      <table role="presentation" width="60" cellpadding="0" cellspacing="0" border="0"><tr><td height="2" bgcolor="#A50019" style="height:2px;line-height:2px;font-size:0;">&nbsp;</td></tr></table>
      <p style="margin:16px 0 0 0;font-family:'Inter',Helvetica,Arial,sans-serif;font-size:15px;line-height:23px;color:#E6E6E6;">No app or pass needed. Just <strong style="color:#FFFFFF;">check in at the door under your name</strong>, you're on the <strong style="color:#D40A2C;">Playmaker Entertainment</strong> guest list.</p>
    </td></tr>

"""


def render_scottsdale_venue(first_name, venue_name, nights):
    """Generic Scottsdale venue confirmation (El Hefe, Cake Nightclub, Maya Dayclub)."""
    v_esc = _h.escape(venue_name.upper())
    addr = "4425 N Saddlebag Trail #101 &middot; Scottsdale, AZ 85251" if "el hefe" in venue_name.lower() else "Old Town Scottsdale, AZ"
    details = f"""    <!-- Scottsdale guestlist details -->
    <tr><td bgcolor="#000000" class="px bg-card" style="background-color:#000000;background-image:linear-gradient(#000000,#000000);padding:26px 40px 0 40px;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#19191C" style="border:3px solid #D40A2C;border-radius:10px;background-color:#19191C;background-image:linear-gradient(#19191C,#19191C);">
        <tr><td align="center" style="padding:24px 22px;font-family:'Inter',Helvetica,Arial,sans-serif;color:#F2EFEB;font-size:15px;line-height:24px;">
          <p style="margin:0 0 2px 0;font-size:14px;letter-spacing:3px;color:#D40A2C;font-weight:800;">THOMAS VALE&rsquo;S</p>
          <p style="margin:0;font-family:'Playfair Display',Georgia,serif;font-size:34px;line-height:40px;color:#D40A2C;font-weight:800;letter-spacing:2px;">GUESTLIST</p>
          <p style="margin:2px 0 18px 0;font-size:12px;letter-spacing:3px;text-transform:uppercase;color:#BDBDBD;font-weight:600;">Playmaker Entertainment</p>
          <p style="margin:0;font-family:'Playfair Display',Georgia,serif;font-size:26px;line-height:32px;color:#FFFFFF;font-weight:700;letter-spacing:2px;">{v_esc}</p>
          <p style="margin:0 0 16px 0;font-size:14px;color:#A8A8A8;">{addr}</p>
          <p style="margin:0;">Ladies Free: <strong>before 12am</strong></p>
        </td></tr>
      </table>
    </td></tr>

"""
    rows = [((n if isinstance(n, str) else n[0]), venue_name, f"{venue_name} | Guest List \u00b7 Old Town Scottsdale") for n in nights]
    html = render_confirmation(first_name or "there", rows)
    a = html.index("<!-- How to get passes -->"); b = html.index("<!-- Before you go -->")
    html = html[:a] + _RIOT_CHECKIN + html[b:]
    i = html.index("<!-- Nights -->")
    html = html[:i] + details + "    " + html[i:]
    a = html.index("<!-- Optional VIP upsell (parties of 4+) -->"); b = html.index("<!-- Sign-off -->")
    html = html[:a] + html[b:]
    html = html.replace("Here's how to get your passes for the night.", "Just check in at the door under your name.")
    html = html.replace("Follow the steps to grab your passes before you head out.", "Just check in at the door under your name.")
    html = html.replace("each venue's rules", "the venue's rules")
    return html


def render_scottsdale_venue_text(first_name, venue_name, nights):
    fn = first_name or "there"
    addr = "4425 N Saddlebag Trail #101, Scottsdale, AZ 85251" if "el hefe" in venue_name.lower() else "Old Town Scottsdale, AZ"
    rows = [f"{n if isinstance(n, str) else n[0]} - {venue_name}: {venue_name} | Guest List \u00b7 Old Town Scottsdale" for n in nights]
    return (f"Hi {fn},\n\nYou're on the Playmaker Entertainment guest list for:\n" + "\n".join(rows) +
            "\n\n" + CAPACITY_LINE +
            f"\n\nThomas Vale's GUESTLIST\nPlaymaker Entertainment\n\n{venue_name.upper()}\n{addr}\n\nLadies Free: before 12am\n\n"
            "How to get in: no app or pass needed. Just check in at the door under your name.\n\n"
            "Arrive early and bring a valid, government-issued 21+ photo ID. Guest-list admission is subject to "
            "the venue's rules, dress code, and capacity.\n\nQuestions? Email info@playmakerentertainment.com\n\nPlaymaker Entertainment")



# Scottsdale follow line (Tom, Dec 29 2026): every Scottsdale guest confirmation.
SCOTTSDALE_FOLLOW_URL = "https://www.instagram.com/th3partyplug/"
SCOTTSDALE_FOLLOW_TEXT = ("Make sure to follow @th3partyplug for all your Scottsdale needs!\n"
                          "VIP, guest list, outings and much more!")
SCOTTSDALE_FOLLOW_HTML = (
    '    <!-- Scottsdale follow @th3partyplug -->\n'
    '    <tr><td align="center" bgcolor="#0d0d0d" class="px bg-card" style="background-color:#0d0d0d;background-image:linear-gradient(#0d0d0d,#0d0d0d);padding:28px 40px 0 40px;">\n'
    '      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#19191C" style="border:1px solid #D40A2C;border-radius:10px;background-color:#19191C;background-image:linear-gradient(#19191C,#19191C);">\n'
    '        <tr><td align="center" style="padding:18px 22px;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:15px;line-height:23px;color:#F2EFEB;">\n'
    '          <p style="margin:0;">Make sure to follow <a href="' + SCOTTSDALE_FOLLOW_URL + '" target="_blank" style="color:#D40A2C;text-decoration:none;font-weight:700;">@th3partyplug</a> for all your Scottsdale needs!<br>VIP, guest list, outings and much more!</p>\n'
    '        </td></tr>\n'
    '      </table>\n'
    '    </td></tr>\n\n'
)


def _add_scottsdale_follow_html(html, marker):
    i = html.index(marker)
    i = html.rfind("\n", 0, i) + 1  # start of the marker's line, keeps indentation
    return html[:i] + SCOTTSDALE_FOLLOW_HTML + html[i:]



def _scottsdale_confirmation_email_base(first_name, venue_name, dates_iso,
                                  last_name=None, female_count=None, male_count=None,
                                  full_name=None):
    """Return (subject, text, html) for a Scottsdale confirmation.
    Subjects never contain commas or semicolons so /send-branded accepts them.
    last_name / full_name / female_count / male_count are used on Almost Famous
    and Riot House door cards; other Scottsdale venues ignore them."""
    date_objs = [date.fromisoformat(d) for d in dates_iso]
    if len(date_objs) == 1:
        subj_dates = f"{date_objs[0].strftime('%a %b')} {date_objs[0].day}"
    else:
        subj_dates = f"{date_objs[0].strftime('%a %b')} {date_objs[0].day} to {date_objs[-1].strftime('%a %b')} {date_objs[-1].day}"
    short_labels = [f"{d.strftime('%a, %b')} {d.day}" for d in date_objs]
    vl = (venue_name or "").lower()
    if "almost famous" in vl:
        long_label = f"{date_objs[0].strftime('%A, %B')} {date_objs[0].day}"
        subj = f"You're on the list: Almost Famous \u2014 {subj_dates} \u2014 Playmaker Entertainment"
        return (subj,
                render_almost_famous_text(first_name, long_label, last_name=last_name,
                                          female_count=female_count, male_count=male_count,
                                          full_name=full_name),
                render_almost_famous(first_name, long_label, last_name=last_name,
                                     female_count=female_count, male_count=male_count,
                                     full_name=full_name))
    if "riot house" in vl:
        subj = f"You're on the list: Riot House \u2014 {subj_dates} \u2014 Playmaker Entertainment"
        return (subj,
                render_riot_house_text(first_name, short_labels, last_name=last_name,
                                       female_count=female_count, male_count=male_count,
                                       full_name=full_name),
                render_riot_house(first_name, short_labels, last_name=last_name,
                                  female_count=female_count, male_count=male_count,
                                  full_name=full_name))
    canon = "El Hefe" if "el hefe" in vl else ("Cake Nightclub" if "cake" in vl else ("Maya Dayclub" if "maya" in vl else venue_name))
    subj = f"You're on the list: {canon} \u2014 {subj_dates} \u2014 Playmaker Entertainment"
    return subj, render_scottsdale_venue_text(first_name, canon, short_labels), render_scottsdale_venue(first_name, canon, short_labels)



def _add_scottsdale_follow_text(text, venue_name):
    """Plain-text follow line directly under the venue block (Tom, Dec 29 2026)."""
    vl = (venue_name or "").lower()
    if "almost famous" in vl or "riot house" in vl:
        # Door-banner venue details come right before the YOUR NIGHTS section.
        anchor = "\n\nYOUR NIGHTS\n"
        if anchor in text:
            i = text.index(anchor)
            return text[:i] + "\n\n" + SCOTTSDALE_FOLLOW_TEXT + text[i:]
    else:
        # Guestlist details block ends with the "Ladies Free" line.
        tag = "Ladies Free: before 12am"
        if tag in text:
            i = text.index(tag) + len(tag)
            return text[:i] + "\n\n" + SCOTTSDALE_FOLLOW_TEXT + text[i:]
    return text.rstrip() + "\n\n" + SCOTTSDALE_FOLLOW_TEXT + "\n"


def scottsdale_confirmation_email(first_name, venue_name, dates_iso,
                                  last_name=None, female_count=None, male_count=None,
                                  full_name=None):
    """Scottsdale confirmation with the @th3partyplug follow line (Tom, Dec 29 2026).
    Covers Playmaker and GuestlistGo (GuestlistGo rebrands this same email)."""
    subj, text, html = _scottsdale_confirmation_email_base(
        first_name, venue_name, dates_iso, last_name=last_name,
        female_count=female_count, male_count=male_count, full_name=full_name)
    # Tom, Dec 29 2026: directly under the venue box, before "Your nights".
    marker = "<!-- Nights -->"
    # Tom, Dec 31 2026: no free/comp/complimentary wording in guest emails.
    return (cover_wording.reword(subj), cover_wording.reword(_add_scottsdale_follow_text(text, venue_name)),
            cover_wording.reword(_add_scottsdale_follow_html(html, marker)))

PROMOTER_SLACK_INVITE = (
    "https://join.slack.com/t/playmakerente-frr3522/shared_invite/"
    "zt-4hfdayaac-JRguw6Cuh0S9kpPd06EA4w"
)
PROMOTER_WELCOME_SUBJECT = "Welcome to Playmaker Entertainment – Next Steps"
PROMOTER_WELCOME_PARAS = [
    "We’re so excited that you want to work with Playmaker Entertainment!",
    "As our next step, please join our official Playmaker Slack workspace using the invitation link below:",
    PROMOTER_SLACK_INVITE,
    "Once you join, we’ll add you to our #newhire channel, where you’ll receive onboarding information, updates, and instructions on getting started with the Playmaker team.",
    "Welcome to Playmaker! We’re looking forward to working with you.",
]


def promoter_welcome_text():
    """Exact plain-text wording for new promoter applications."""
    return "\n\n".join(PROMOTER_WELCOME_PARAS)


def render_promoter_welcome():
    """Same PME chrome as guest confirmations (header, logo, colors, footer)."""
    return _read("promoter_welcome.html")


# --- Guest "on hold" status (list not open yet / access code) ---------------

# Cursive lettering wordmark (Thomas Vale, Dec 12 2026). Served by this app
# as a real HTTPS PNG: Gmail and Apple Mail strip data:image URIs.
PLAYMAKER_LOGO_PATH = "/brand/playmaker-lettering.png"
PLAYMAKER_LOGO_URL = "https://amy-production-1616.up.railway.app" + PLAYMAKER_LOGO_PATH

# GuestlistGo (guestlistgo.me), matched to the @guestlistgo Instagram lockup:
# solid #000000, white sans, electric purple #6B2EFF only as the accent.
GUESTLISTGO_LOGO_URL = "https://guestlistgo.me/assets/gg-logo-512.png"
GUESTLISTGO_TAGLINE = "Your night. Your list."
GUESTLISTGO_PURPLE = "#6B2EFF"
GUESTLISTGO_TEXT = "#FFFFFF"
GUESTLISTGO_CARD = "#000000"
GUESTLISTGO_INSTAGRAM = "https://instagram.com/guestlistgo"

GUESTLISTGO_WORDMARK_HTML = (
    '<span style="color:#FFFFFF;font-weight:800;">GUESTLIST</span>'
    '<span style="color:#6B2EFF;font-weight:800;">GO</span>'
    '<span style="color:#FFFFFF;font-weight:800;">.ME</span>'
)

GUESTLISTGO_LOGO_HTML = (
    '    <tr><td align="center" bgcolor="#000000" class="px bg-card" '
    'style="padding:32px 40px 8px 40px;background-color:#000000;'
    'background-image:linear-gradient(#000000,#000000);">\n'
    '      <a href="https://guestlistgo.me" target="_blank" style="text-decoration:none;">\n'
    '        <img class="logo" src="' + GUESTLISTGO_LOGO_URL + '" width="200" height="200" '
    'alt="GuestlistGo" style="display:block;width:200px;max-width:52%;height:auto;border:0;">\n'
    '      </a>\n'
    '      <p style="margin:18px 0 0 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
    'font-size:26px;line-height:30px;letter-spacing:0.5px;">' + GUESTLISTGO_WORDMARK_HTML + '</p>\n'
    '      <p style="margin:10px 0 0 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;'
    'font-size:15px;line-height:22px;letter-spacing:0.2px;color:#FFFFFF;font-weight:600;">'
    + GUESTLISTGO_TAGLINE + '</p>\n'
    '    </td></tr>'
)

GUESTLISTGO_FOOTER_HTML = (
    'Questions? Email <a href="mailto:info@guestlistgo.me" style="color:#FFFFFF;'
    'text-decoration:none;">info@guestlistgo.me</a><br>\n'
    '      <a href="https://guestlistgo.me" target="_blank" style="color:#FFFFFF;'
    'text-decoration:none;">guestlistgo.me</a><br>\n'
    '      <a href="' + GUESTLISTGO_INSTAGRAM + '" target="_blank" style="color:#FFFFFF;'
    'text-decoration:none;">@guestlistgo</a>'
)

HOLD_BRANDS = {
    "playmaker": {
        "name": "Playmaker Entertainment",
        "logo": ('    <tr><td align="center" bgcolor="#000000" class="px bg-card" '
                 'style="padding:26px 28px 2px 28px;background-color:#000000;'
                 'background-image:linear-gradient(#000000,#000000);">\n'
                 '      <a href="https://playmakerentertainment.com" target="_blank" style="text-decoration:none;">\n'
                 '        <img class="logo" src="' + PLAYMAKER_LOGO_URL + '" width="320" height="100" '
                 'alt="Playmaker Entertainment" style="display:block;width:320px;max-width:92%;height:auto;border:0;'
                 'color:#FFFFFF;font-family:Georgia,\'Times New Roman\',serif;font-size:22px;font-weight:bold;">\n'
                 '      </a>\n    </td></tr>'),
        "footer": ('Questions? Email <a href="mailto:info@playmakerentertainment.com" style="color:#D40A2C;'
                   'text-decoration:none;">info@playmakerentertainment.com</a><br>\n'
                   '      <a href="https://playmakerentertainment.com" target="_blank" style="color:#D40A2C;'
                   'text-decoration:none;">playmakerentertainment.com</a>'),
    },
    "guestlistgo": {
        "name": "GuestlistGo",
        "logo": GUESTLISTGO_LOGO_HTML,
        "footer": GUESTLISTGO_FOOTER_HTML,
    },
}


_URL_TOKEN = "\u27e6GGURL{n}\u27e7"
_URL_FIND = re.compile(r"https?://[^\s\"'<>]+", re.I)


def _shield_urls(html):
    """Keep ticket and signup URLs intact while brand words in the copy change."""
    found = []

    def grab(match):
        found.append(match.group(0))
        return _URL_TOKEN.format(n=len(found) - 1)

    return _URL_FIND.sub(grab, html or ""), found


def _restore_urls(html, found):
    for i, url in enumerate(found):
        html = html.replace(_URL_TOKEN.format(n=i), url)
    return html


def _guestlistgo_phrases(text):
    """Swap Playmaker / Thomas Vale guest-facing words. URLs must already be shielded."""
    reps = (
        ("TOM\u2019s V (PME) GUESTLIST", "GUESTLISTGO GUEST LIST"),
        ("TOM's V (PME) GUESTLIST", "GUESTLISTGO GUEST LIST"),
        ("*U R on TOM Vale (PME) guestlist", "*U R on the GuestlistGo guest list"),
        ("THOMAS VALE&#x27;S GUEST LIST", "the GuestlistGo guest list"),
        ("THOMAS VALE&#39;S GUEST LIST", "the GuestlistGo guest list"),
        ("THOMAS VALE&rsquo;S GUEST LIST", "the GuestlistGo guest list"),
        ("THOMAS VALE\u2019S GUEST LIST", "the GuestlistGo guest list"),
        ("THOMAS VALE'S GUEST LIST", "the GuestlistGo guest list"),
        ("THOMAS VALE&#x27;S", "GUESTLISTGO"),
        ("THOMAS VALE&#39;S", "GUESTLISTGO"),
        ("THOMAS VALE&rsquo;S", "GUESTLISTGO"),
        ("THOMAS VALE\u2019S", "GUESTLISTGO"),
        ("THOMAS VALE'S", "GUESTLISTGO"),
        ("Thomas Vale's GUESTLIST", "GuestlistGo guest list"),
        ("Thomas Vale's", "GuestlistGo"),
        ("Thomas Vale", "GuestlistGo"),
        ("TOM Vale", "GuestlistGo"),
        ("(Footfall promoter)", ""),
        ("virtual promoter", ""),
        ("See you in Vegas", ""),
        ("Enjoy Las Vegas!", GUESTLISTGO_TAGLINE),
        ("info@playmakerentertainment.com", "info@guestlistgo.me"),
        ("PlaymakerEntertainment.com", "guestlistgo.me"),
        ("playmakerentertainment.com", "guestlistgo.me"),
        ("PLAYMAKER ENTERTAINMENT&#8217;S", "GUESTLISTGO"),
        ("PLAYMAKER ENTERTAINMENT&rsquo;S", "GUESTLISTGO"),
        ("PLAYMAKER ENTERTAINMENT'S", "GUESTLISTGO"),
        ("PLAYMAKER ENTERTAINMENT\u2019S", "GUESTLISTGO"),
        ("PLAYMAKER ENTERTAINMENT", "GUESTLISTGO"),
        ("Playmaker Entertainment&#8217;s", "GuestlistGo"),
        ("Playmaker Entertainment&rsquo;s", "GuestlistGo"),
        ("Playmaker Entertainment's", "GuestlistGo"),
        ("Playmaker Entertainment\u2019s", "GuestlistGo"),
        ("Playmaker Entertainment", "GuestlistGo"),
        ("@playmaker.entertainment", ""),
        ("Playmaker", "GuestlistGo"),
    )
    for old, new in reps:
        text = text.replace(old, new)
    return text


def _drop_playmaker_social(html):
    html = re.sub(r"<p[^>]*>\(Footfall promoter\)</p>\s*", "", html, flags=re.I)
    html = re.sub(
        r"<p[^>]*>.*?(?:@playmaker\.entertainment|Tag (?:us|US|me) on IG|instagram\.com/playmaker).*?</p>\s*",
        "", html, flags=re.I | re.S)
    return html


def _guestlistgo_legacy_palette(page):
    """Undo the 2027 Playmaker palette (red / charcoal / off-white) before the
    GuestlistGo recolor, so GuestlistGo emails render exactly as before."""
    if not page:
        return page
    pairs = [
        # flat red fills -> the gold fills (and their gradients) GuestlistGo knew
        ("background-color:#A50019;background-image:#A50019;border-radius:14px 14px 0 0;",
         "background-color:#D4AF37;background-image:linear-gradient(90deg,#AA6C08,#F7DD72,#D4AF37,#AA6C08);border-radius:14px 14px 0 0;"),
        ("background:#A50019;background-image:#A50019;",
         "background:#D4AF37;background-image:linear-gradient(90deg,#AA6C08,#F7DD72,#D4AF37,#AA6C08);"),
        ("background-color:#A50019;background-image:#A50019;border-radius:10px;",
         "background-color:#D4AF37;background-image:linear-gradient(#D4AF37,#D4AF37);border-radius:10px;"),
        ("border-radius:30px;background-color:#A50019;background-image:#A50019;",
         "border-radius:30px;background-color:#D4AF37;background-image:linear-gradient(90deg,#C9A84C,#F7DD72,#D4AF37);"),
        ("background-color:#A50019;background-image:#A50019;",
         "background-color:#D4AF37;background-image:linear-gradient(#D4AF37,#F7DD72,#D4AF37);"),
        ("background-color:#19191C;background-image:#19191C;",
         "background-color:#17130a;background-image:linear-gradient(135deg,#1f1909 0%,#0d0d0d 60%,#1f1909 100%);"),
        # outer card border was #2b2414 (GuestlistGo turns it black)
        ("border:1px solid #D40A2C;border-radius:14px;", "border:1px solid #2b2414;border-radius:14px;"),
        # night-row divider was #262214 (GuestlistGo left it alone)
        # closed / fallback note border #5a4a1c and text #E9DDB6 (GuestlistGo left both alone)
        ("border:1px solid #D40A2C;border-radius:8px;", "border:1px solid #5a4a1c;border-radius:8px;"),
        ('font-size:14px;line-height:21px;color:#F2EFEB;">', 'font-size:14px;line-height:21px;color:#E9DDB6;">'),
        ('style="border-bottom:1px solid #3A1A22;">', 'style="border-bottom:1px solid #262214;">'),
        # text that was dark on a gold fill (GuestlistGo turns it white)
        ('font-weight:700;color:#F2EFEB;">', 'font-weight:700;color:#0d0d0d;">'),
        ('<center style="color:#F2EFEB;font-family:Arial', '<center style="color:#0d0d0d;font-family:Arial'),
        ("letter-spacing:1px;text-transform:uppercase;color:#F2EFEB;", "letter-spacing:1px;text-transform:uppercase;color:#0d0d0d;"),
        ("letter-spacing:1px;color:#F2EFEB;text-decoration:none;border-radius:30px", "letter-spacing:1px;color:#0d0d0d;text-decoration:none;border-radius:30px"),
        ("font-size:13px;line-height:20px;color:#F2EFEB;font-weight:500", "font-size:13px;line-height:20px;color:#0d0d0d;font-weight:500"),
        ('style="color:#F2EFEB;text-decoration:underline;">' + AF_ADDRESS, 'style="color:#0d0d0d;text-decoration:underline;">' + AF_ADDRESS),
    ]
    for old_, new_ in pairs:
        page = page.replace(old_, new_)
    for old_, new_ in (
        ("#A50019", "#D4AF37"),
        ("#D40A2C", "#D4AF37"),
        ("#3A1A22", "#241f12"),
        ("#F2EFEB", "#F5F5F5"),
    ):
        page = page.replace(old_, new_)
    # charcoal panels that were #111111 go back to #111111; the rest were
    # #141414 / #1a1508, which GuestlistGo treats the same as #141414.
    for old_, new_ in (
        ('bgcolor="#19191C"', 'bgcolor="#111111"'),
        ("linear-gradient(#19191C,#19191C)", "linear-gradient(#111111,#111111)"),
    ):
        page = page.replace(old_, new_)
    page = page.replace("#19191C", "#141414")
    return page


def apply_guestlistgo_chrome(page, venue_name=None):
    """Recolor a Playmaker guest HTML email as the GuestlistGo Instagram lockup.

    Solid #000000, white sans-serif, #6B2EFF on the arrow wordmark, buttons,
    and rules. Playmaker, Thomas Vale, and promoter wording in the copy is
    removed. URLs (ticket links included) are left as they were.
    """
    if not page:
        return page
    # 2027 Playmaker rebrand: GuestlistGo emails keep their exact previous look.
    # Map the new red palette back to the colours the GuestlistGo rules below expect.
    page = _guestlistgo_legacy_palette(page)
    preheader = (f"You're on the GuestlistGo guest list for {venue_name}."
                 if venue_name else
                 "You're on the GuestlistGo guest list. " + GUESTLISTGO_TAGLINE)
    page = page.replace(
        "You're on the Playmaker guest list. Here's how to get your passes for the night.",
        preheader)
    page = page.replace("You're on the list | Playmaker Entertainment",
                        "You're on the list | GuestlistGo")
    page = page.replace(">Playmaker Entertainment</p>",
                        ">" + GUESTLISTGO_WORDMARK_HTML + "</p>")
    if "<!-- Optional VIP upsell" in page and "<!-- Sign-off -->" in page:
        a = page.index("<!-- Optional VIP upsell")
        z = page.index("<!-- Sign-off -->")
        page = page[:a] + page[z:]
    share = "<!-- Share your night -->"
    if share in page:
        a = page.index(share)
        z = page.find("<!--", a + len(share))
        if z != -1:
            page = page[:a] + page[z:]
    if "<!-- Logo -->" in page and "<!-- Hero -->" in page:
        a = page.index("<!-- Logo -->")
        z = page.index("<!-- Hero -->")
        page = page[:a] + "<!-- Logo -->\n" + GUESTLISTGO_LOGO_HTML + "\n\n" + page[z:]
    if "<!-- Footer -->" in page and "<span" in page:
        a = page.index("<!-- Footer -->")
        fa = page.index(">", page.index("<td", a)) + 1
        fz = page.index("<span", fa)
        page = page[:fa] + "\n      " + GUESTLISTGO_FOOTER_HTML + "<br>\n      " + page[fz:]
    page = _drop_playmaker_social(page)
    page, urls = _shield_urls(page)
    page = _guestlistgo_phrases(page)
    page = _restore_urls(page, urls)
    page = page.replace("font-family:'Playfair Display',Georgia,'Times New Roman',serif",
                        "font-family:'Inter',Helvetica,Arial,sans-serif")
    page = page.replace("font-family:'Playfair Display',Georgia,serif",
                        "font-family:'Inter',Helvetica,Arial,sans-serif")
    page = page.replace(
        "border:2px solid #D4AF37;border-radius:30px;font-family:'Inter',Helvetica,Arial,sans-serif;"
        "font-size:15px;font-weight:700;letter-spacing:1px;color:#D4AF37;",
        "border:0;border-radius:8px;background-color:#6B2EFF;font-family:'Inter',Helvetica,Arial,sans-serif;"
        "font-size:15px;font-weight:700;letter-spacing:0.2px;color:#FFFFFF;")
    # The Instagram post is one black field: no gold bar, no framed card.
    page = page.replace(
        'bgcolor="#D4AF37" style="height:4px;line-height:4px;font-size:0;background-color:#D4AF37;'
        'background-image:linear-gradient(90deg,#AA6C08,#F7DD72,#D4AF37,#AA6C08);',
        'bgcolor="#000000" style="height:4px;line-height:4px;font-size:0;background-color:#000000;'
        'background-image:linear-gradient(#000000,#000000);')
    page = page.replace("border:1px solid #2b2414", "border:1px solid #000000")
    for old, new in (
        ("background:#D4AF37;color:#111111", "background:#6B2EFF;color:#FFFFFF"),
        ("#D4AF37", GUESTLISTGO_PURPLE),
        ("#C9A84C", GUESTLISTGO_PURPLE),
        ("#F7DD72", GUESTLISTGO_PURPLE),
        ("#AA6C08", GUESTLISTGO_PURPLE),
        ("#2b2414", GUESTLISTGO_PURPLE),
        ("#3a3018", GUESTLISTGO_PURPLE),
        ("#241f12", GUESTLISTGO_PURPLE),
        ("#3a2a08", GUESTLISTGO_TEXT),
        ("#0d0d0d", GUESTLISTGO_TEXT),
        ("#1a1508", GUESTLISTGO_CARD),
        ("#17130a", GUESTLISTGO_CARD),
        ("#1f1909", GUESTLISTGO_CARD),
        ("background-color:#141414", "background-color:#000000"),
        ("background-color:#111111", "background-color:#000000"),
        ('bgcolor="#111111"', 'bgcolor="#000000"'),
        ('bgcolor="#141414"', 'bgcolor="#000000"'),
        ("linear-gradient(#111111,#111111)", "linear-gradient(#000000,#000000)"),
        ("linear-gradient(#141414,#141414)", "linear-gradient(#000000,#000000)"),
        ("#F5F5F5", GUESTLISTGO_TEXT),
        ("#E6E6E6", GUESTLISTGO_TEXT),
        ("#D6D6D6", GUESTLISTGO_TEXT),
        ("#BDBDBD", GUESTLISTGO_TEXT),
        ("#8a8a8a", GUESTLISTGO_TEXT),
        ("#A8A8A8", GUESTLISTGO_TEXT),
        ("#CFCFCF", GUESTLISTGO_TEXT),
        ("#5f5f5f", GUESTLISTGO_TEXT),
        ("border-radius:30px", "border-radius:8px"),
        ("border-radius:4px", "border-radius:8px"),
    ):
        page = page.replace(old, new)
    return page


def wrap_guestlistgo_text(title, text):
    """Branded HTML shell for a GuestlistGo plain-text confirmation."""
    blocks = []
    for block in (text or "").split("\n\n"):
        block = block.strip()
        if not block:
            continue
        inner = "<br>".join(_h.escape(line) for line in block.split("\n"))
        blocks.append(_hold_para(inner))
    page = _read("hold_status.html")
    page = _fill(page, TITLE=_h.escape(title or "You're on the list"),
                 PREHEADER=_h.escape(GUESTLISTGO_TAGLINE), LOGO=GUESTLISTGO_LOGO_HTML,
                 EYEBROW="Guest list confirmed", HEADLINE="You're on the list",
                 BODY="\n".join(blocks), SIGNOFF="GuestlistGo", FOOTER=GUESTLISTGO_FOOTER_HTML)
    return apply_guestlistgo_chrome(page)


def _hold_para(text):
    return ('<p style="margin:18px 0 0 0;font-family:\'Inter\',Helvetica,Arial,sans-serif;font-size:16px;'
            f'line-height:24px;color:#BDBDBD;">{text}</p>')


def _ticket_buttons(ticket_links):
    """Gold venue-labeled buttons for tickets-only nights with several links."""
    rows = []
    for label, url in ticket_links or ():
        if not url:
            continue
        esc_u = _h.escape(url, quote=True)
        esc_l = _h.escape(label or "Tickets")
        rows.append(
            '<tr><td style="padding:6px 0;">'
            f'<a href="{esc_u}" target="_blank" '
            'style="display:inline-block;background:#A50019;color:#F2EFEB;'
            "font-family:'Inter',Helvetica,Arial,sans-serif;font-size:15px;font-weight:600;"
            'text-decoration:none;padding:12px 18px;border-radius:4px;line-height:20px;">'
            f'{esc_l}</a></td></tr>'
        )
    if not rows:
        return ""
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:16px 0 0 0;">{"".join(rows)}</table>')


def render_hold_status(first_name, rows, paragraphs, brand="playmaker", ticket_url=None, headline=None,
                       ticket_label="NYE tickets", ticket_links=None):
    """Branded "your request is on hold" email. rows: [(date_label, venue,
    status)], paragraphs: plain-text paragraphs (escaped here).
    ticket_links: optional [(label, url), ...] rendered as venue-labeled buttons."""
    b = HOLD_BRANDS.get(brand) or HOLD_BRANDS["playmaker"]
    items = "".join(
        '<tr><td style="padding:10px 0;border-bottom:1px solid #3A1A22;font-family:\'Inter\',Helvetica,Arial,'
        'sans-serif;font-size:15px;line-height:22px;color:#F2EFEB;">'
        f'<strong>{_h.escape(d)}</strong> &middot; {_h.escape(v)}<br>'
        f'<span style="color:#D40A2C;font-size:13px;">{_h.escape(s)}</span></td></tr>'
        for d, v, s in rows)
    body = [_hold_para(f"Hi {_h.escape(first_name or 'there')},")]
    body.append(_hold_para(_h.escape(paragraphs[0])))
    body.append('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
                f'style="margin:14px 0 0 0;">{items}</table>')
    buttons = _ticket_buttons(ticket_links)
    if buttons:
        body.append(buttons)
    skip_urls = {u for _label, u in (ticket_links or ()) if u}
    for p in paragraphs[1:]:
        if p in skip_urls or p.strip() in skip_urls:
            continue
        html = _h.escape(p)
        if ticket_url and ticket_url in p:
            esc = _h.escape(ticket_url)
            label = _h.escape(ticket_label or "tickets")
            html = html.replace(esc, f'<a href="{esc}" target="_blank" style="color:#D40A2C;'
                                     f'text-decoration:underline;word-break:break-all;">{label}</a>')
        for label, url in (ticket_links or ()):
            if url and url in p:
                esc = _h.escape(url)
                html = html.replace(esc, f'<a href="{esc}" target="_blank" style="color:#D40A2C;'
                                         f'text-decoration:underline;word-break:break-all;">'
                                         f'{_h.escape(label or "tickets")}</a>')
        body.append(_hold_para(html))
    page = _read("hold_status.html")
    page = _fill(page, TITLE=_h.escape(headline or "Your guest list request is on hold"),
                 PREHEADER=_h.escape(paragraphs[0]), LOGO=b["logo"], EYEBROW="Request received",
                 HEADLINE=_h.escape(headline or "On hold for now"), BODY="\n".join(body),
                 SIGNOFF=_h.escape(b["name"]), FOOTER=b["footer"])
    if brand == "guestlistgo":
        page = apply_guestlistgo_chrome(page)
    return page
