"""
Playmaker Entertainment guest-list operating rules, encoded as data.
Source: Playmaker Guest-List Operating Instructions (v. Sept 2026).
Edit this file, not the logic in rules_engine.py, when a rule changes.
"""

# --- Scope ------------------------------------------------------------

NIGHTCLUBS = [
    "OMNIA Nightclub",
    "Hakkasan Nightclub",
    "JEWEL Nightclub",
    "Marquee Nightclub",
    "TAO Nightclub",
]

DAYLIFE_VENUES = [
    "TAO Beach Dayclub",
    "Marquee Dayclub",
    "OMNIA Dayclub",
    "Liquid Pool Lounge",
    "Palm Tree Beach Club",
    "LAVO Party Brunch",
]

PAUSED_VENUES = {"Drai's"}  # never submit unless explicitly reactivated

# Human-only clubs: the worker never books these. Empty since Nov 21 2026.
MANUAL_VENUES = set()

# Wynn clubs still booked on Playmaker's urvenue.me (UrGuestlist) account.
# LIV Nightclub and LIV Beach moved to Speakeasy Manager on Dec 11 2026
# (SPEAKEASY_LIV_VENUES). ZOUK and Ghostbar are confirmation-email only
# (see ZOUK_VENUE / GHOSTBAR_VENUE below).
URVENUE_VENUES = {
    "XS Nightclub",
    "Encore Beach Club",
    "Encore Beach Club At Night",
}
# urvenue nightclubs: a closed list falls back through DEFAULT_ROUTING
# (OMNIA first) like the TAO nightclubs; the dayclubs go on hold instead.
URVENUE_NIGHTCLUBS = {"XS Nightclub"}

# LIV Nightclub and LIV Beach (LIV Dayclub normalizes to LIV Beach) are
# booked on Speakeasy Manager (manager.spkeasy.com) under the FOOTFALL LLC
# promoter group. LIV Nightclub is a nightclub for fallback; LIV Beach holds
# when the list is closed, same as before the move off urvenue.
SPEAKEASY_LIV_VENUES = {
    "LIV Nightclub",
    "LIV Beach",
}
SPEAKEASY_LIV_NIGHTCLUBS = {"LIV Nightclub"}

# Last night JEWEL may be booked automatically (owner: no JEWEL after Nov 21, 2026).
JEWEL_LAST_NIGHT = "2026-11-21"


# ZOUK Nightclub (Resorts World) has no booking platform: Thomas puts guests
# on the list with the venue himself. Website sign-ups get a PME (or
# GuestlistGo) door confirmation email plus a team@ "add to the ZOUK list"
# email; nothing is submitted anywhere (Thomas, Nov 24 2026). A closed /
# no_list night in zouk-night-rules.json falls back through DEFAULT_ROUTING
# (OMNIA first), like Drai's.
ZOUK_VENUE = "ZOUK Nightclub"


def is_zouk(name):
    key = (name or "").strip().lower()
    return key in ("zouk", "zouk nightclub", "zouk las vegas", "zouk nightclub las vegas")


# Ghostbar Rooftop Lounge (Palms) works exactly like ZOUK (Thomas, Nov 24
# 2026: "Now next is GhostBar - Very similar!"): no booking platform, a door
# confirmation email to the guest and a team@ "add to the Ghostbar list"
# email; a closed / no_list night in ghostbar-night-rules.json falls back
# through DEFAULT_ROUTING (OMNIA first).
GHOSTBAR_VENUE = "Ghostbar"
GHOSTBAR_NAMES = ("ghostbar", "ghost bar", "ghostbar rooftop lounge", "ghost bar rooftop lounge",
                  "ghostbar las vegas", "ghostbar palms", "ghostbar rooftop lounge palms")


def is_ghostbar(name):
    return (name or "").strip().lower() in GHOSTBAR_NAMES


def is_door_venue(name):
    """Confirmation-email-only venues (no booking platform): ZOUK, Ghostbar."""
    return is_zouk(name) or is_ghostbar(name)


def is_drais(name):
    """Drai's has no TAO portal: guests get the Drai's After Hours guest-list
    text in their confirmation instead (owner, Oct 4 2026)."""
    return "drai" in (name or "").lower().replace("’", "").replace("'", "")

ALL_AUTHORIZED_VENUES = set(NIGHTCLUBS) | set(DAYLIFE_VENUES)

# --- Intake -------------------------------------------------------------

INTAKE_EMAIL = "valeconsultingaz@gmail.com"
PLAYMAKER_EMAIL = "team@playmakerentertainment.com"
# 5-min "AMYI job not done" and 15-min ESCALATED watchdog alerts
WATCHDOG_ALERT_TO = __import__("os").environ.get("WATCHDOG_ALERT_TO", PLAYMAKER_EMAIL)
# Wednesday "This Week in Vegas" newsletter list (override with WEEKLY_LINEUP_TO).
NEWSLETTER_EMAIL = "newsletter@playmakerentertainment.com"

# Address Amy sends FROM. Defaults to the intake Gmail. Set AMY_SENDER_EMAIL
# to team@playmakerentertainment.com once that address is verified as a
# "Send mail as" alias (via Zoho SMTP) in the intake Gmail account, so
# confirmations are signed by the real domain and Apple/iCloud stop silently
# dropping them. Until then this stays the Gmail address so sends keep working.
import os as _os
SENDER_EMAIL = _os.environ.get("AMY_SENDER_EMAIL", "").strip() or INTAKE_EMAIL
SUBJECT_MARKERS = [
    "New guest list request submission",
    "New contact form message for Playmaker Entertainment via Guest List Request",
]

# Website/email venue names -> canonical names used in this config.
VENUE_ALIASES = {
    "omnia": "OMNIA Nightclub",
    "omnia nightclub": "OMNIA Nightclub",
    "hakkasan": "Hakkasan Nightclub",
    "hakkasan nightclub": "Hakkasan Nightclub",
    "jewel": "JEWEL Nightclub",
    "jewel nightclub": "JEWEL Nightclub",
    "marquee nightclub": "Marquee Nightclub",
    "marquee": "Marquee Nightclub",
    "marquee dayclub": "Marquee Dayclub",
    "marquee dayclub dome": "Marquee Dayclub",
    "marquee dome": "Marquee Dayclub",
    "omnia dayclub": "OMNIA Dayclub",
    "tao nightclub": "TAO Nightclub",
    "tao": "TAO Nightclub",
    "tao beach": "TAO Beach Dayclub",
    "tao beach dayclub": "TAO Beach Dayclub",
    "liquid pool lounge": "Liquid Pool Lounge",
    "liquid": "Liquid Pool Lounge",
    "palm tree beach club": "Palm Tree Beach Club",
    "palm tree beach": "Palm Tree Beach Club",
    "lavo party brunch": "LAVO Party Brunch",
    "lavo italian restaurant lv": "LAVO Party Brunch",
    "lavo italian restaurant": "LAVO Party Brunch",
    "lavo": "LAVO Party Brunch",
    "liv": "LIV Nightclub",
    "liv nightclub": "LIV Nightclub",
    "xs": "XS Nightclub",
    "xs nightclub": "XS Nightclub",
    "liv beach": "LIV Beach",
    "liv las vegas": "LIV Nightclub",
    "liv dayclub": "LIV Beach",
    "liv beach club": "LIV Beach",
    "encore beach club at night": "Encore Beach Club At Night",
    "encore beach club night": "Encore Beach Club At Night",
    "ebc at night": "Encore Beach Club At Night",
    "encore at night": "Encore Beach Club At Night",
    "encore nightclub": "Encore Beach Club At Night",
    "encore beach club": "Encore Beach Club",
    "encore dayclub": "Encore Beach Club",
    "encore beach": "Encore Beach Club",
    "encore": "Encore Beach Club",
    "ebc": "Encore Beach Club",
    "zouk": "ZOUK Nightclub",
    "zouk nightclub": "ZOUK Nightclub",
    "zouk las vegas": "ZOUK Nightclub",
    "zouk nightclub las vegas": "ZOUK Nightclub",
    **{n: GHOSTBAR_VENUE for n in GHOSTBAR_NAMES},
    "drai's": "Drai's",
    "drais": "Drai's",
    "drai’s": "Drai's",
    "dria's": "Drai's",  # common Posh typo ("Guestlist | Dria's After Hours")
    "drias": "Drai's",
    "dria's after hours": "Drai's After Hours",
    "drias after hours": "Drai's After Hours",
}


# Scottsdale (AZ) venues. Not TAO Las Vegas venues: never route them to a
# Vegas club or create TAO assisted sign-up jobs for them.
SCOTTSDALE_VENUE_KEYWORDS = (
    "scottsdale",
    "almost famous",
    "riot house",
    "riothouse",
    "el hefe",
    "elhefe",
    "cake nightclub",
    "cake",
    "maya dayclub",
    "maya",
)

OPEN_VENUE_PLACEHOLDERS = {
    "open / any (ask guest)",
    "open / any",
    "open/any",
    "open to all venues",
    "open to any venue",
    "open venues",
    "open",
    "any",
    "any venue",
    "all venues",
    "none",
    "n/a",
    "tbd",
}


def is_open_venue_placeholder(name):
    key = (name or "").strip().lower()
    return not key or key in OPEN_VENUE_PLACEHOLDERS or key.startswith("open / any")


def is_scottsdale(name):
    text = (name or "").lower().replace("’", "'")
    return any(k in text for k in SCOTTSDALE_VENUE_KEYWORDS)


def is_known_vegas_venue(name):
    return (name in ALL_AUTHORIZED_VENUES or is_drais(name) or is_door_venue(name) or is_manual_venue(name)
            or is_urvenue(name) or is_speakeasy_liv(name))


def is_urvenue(name):
    """XS, Encore Beach Club (+ At Night): booked on urvenue.me.
    LIV and LIV Beach are Speakeasy (is_speakeasy_liv), not urvenue."""
    key = (name or "").strip()
    return VENUE_ALIASES.get(key.lower(), key) in URVENUE_VENUES


def is_speakeasy_liv(name):
    """LIV Nightclub and LIV Beach / LIV Dayclub: Speakeasy Manager, FOOTFALL LLC."""
    key = (name or "").strip()
    return VENUE_ALIASES.get(key.lower(), key) in SPEAKEASY_LIV_VENUES


def is_nightclub(name):
    """TAO nightclubs plus XS and LIV Nightclub (closed lists fall back)."""
    return name in NIGHTCLUBS or name in URVENUE_NIGHTCLUBS or name in SPEAKEASY_LIV_NIGHTCLUBS


def is_manual_venue(name):
    """Venues that stay manual (never auto-booked). None since Nov 21 2026."""
    key = (name or "").strip()
    canonical = VENUE_ALIASES.get(key.lower(), key)
    return canonical in MANUAL_VENUES


def jewel_allowed_on(date_obj):
    """JEWEL may be booked on this date; after JEWEL_LAST_NIGHT, route to fallback."""
    day = date_obj.isoformat() if hasattr(date_obj, "isoformat") else str(date_obj)
    return day <= JEWEL_LAST_NIGHT


# Days and door/close times used by routing. status "verified" means the days
# were taken from an official source cited in the comment; "tbd" is an empty
# schedule Thomas will fill in. A tbd venue is never treated as closed.
#
# Closing times marked typical are the official "around 4AM / late" figures
# (management may change them night to night).
VENUE_SCHEDULE = {
    # Official FAQ: "open Tuesday, and Thursday through Sunday from 10:30PM-close.
    # Typically closing time is around 4AM."
    # https://taogroup.com/venues/omnia-nightclub-las-vegas/faqs/
    # Confirmed by tickets.taogroup.com guest lists and the worker ledger
    # (Tue/Thu/Fri/Sat/Sun, 10:30 PM). One-off Wed 2026-12-30 (Deorro) omitted.
    "OMNIA Nightclub": {
        "status": "verified",
        "days": ["Tuesday", "Thursday", "Friday", "Saturday", "Sunday"],
        "doors": "10:30 PM",
        "closes": "4:00 AM",
    },
    # Official FAQ: "open Wednesday through Saturday from 10:30PM-close.
    # Typically closing time is around 4AM."
    # https://taogroup.com/venues/hakkasan-nightclub-las-vegas/faqs/
    # Confirmed by tickets.taogroup.com and the worker ledger (Wed-Sat, 10:30 PM).
    "Hakkasan Nightclub": {
        "status": "verified",
        "days": ["Wednesday", "Thursday", "Friday", "Saturday"],
        "doors": "10:30 PM",
        "closes": "4:00 AM",
    },
    # Owner (Nov 12, 2026): JEWEL is open Friday and Saturday only.
    # (Official FAQ still lists Monday; owner overrides.)
    # https://taogroup.com/venues/jewel-nightclub-las-vegas/faqs/
    # Last night Saturday Nov 21, 2026 (owner). tickets.taogroup.com lists
    # JEWEL only through that date. Ledger confirms Fri/Sat 10:30 PM.
    "JEWEL Nightclub": {
        "status": "verified",
        "days": ["Friday", "Saturday"],
        "doors": "10:30 PM",
        "closes": "4:00 AM",
        "until": JEWEL_LAST_NIGHT,
    },
    # Official contact Hours of Operation: "Monday, Wednesday, Friday – Saturday
    # | 10:30pm – Close." https://taogroup.com/venues/marquee-nightclub-las-vegas/contact/
    # tickets.taogroup.com listings (e.g. Sat Nov 14 2026 10:30 PM–4:00 AM) and
    # the worker ledger match Mon/Wed/Fri/Sat. The FAQ also mentions Sunday
    # "Drenched"; no Sunday night is on the live TAO calendar, so Sunday is not
    # recorded until verified.
    "Marquee Nightclub": {
        "status": "verified",
        "days": ["Monday", "Wednesday", "Friday", "Saturday"],
        "open_dates": ["2026-12-31"],  # NYE Thursday (DJ Pauly D, Tom Dec 30 2026)
        "doors": "10:30 PM",
        "closes": "4:00 AM",
    },
    # Official venue Hours of Operation: "Thursday – Sunday 10:30PM-Late."
    # https://taogroup.com/venues/tao-nightclub-las-vegas/
    # Also on the TAO Beach contact page. Confirmed by tickets.taogroup.com
    # (Thu-Sun, 10:30 PM) and Ritual Sundays on the official site.
    "TAO Nightclub": {
        "status": "verified",
        "days": ["Thursday", "Friday", "Saturday", "Sunday"],
        "doors": "10:30 PM",
        "closes": "4:00 AM",
    },
    # Official contact: "Monday – Sunday | 11am – Close" and FAQ
    # "Monday – Sunday 11:00AM-6:00PM."
    # https://taogroup.com/venues/marquee-nightclub-las-vegas/contact/
    # tickets.taogroup.com and the worker ledger show 11:00 AM (Thu-Sun posted
    # at the time of writing; official hours still include Mon-Wed).
    # Thomas (Dec 24 2026, 2:39 PM Vegas): Marquee Dayclub days are pending
    # until he updates them later (11 AM-6 PM). tbd: never treated as closed.
    "Marquee Dayclub": {
        "status": "tbd",
        "days": [],
        "doors": "11:00 AM",
        "closes": "6:00 PM",
    },
    # Official Party Brunch page: "Every Saturday, 12PM – 4PM" from October
    # through March. 12PM terrace / 1PM main room.
    # https://taogroup.com/venues/lavo-italian-restaurant-las-vegas/party-brunch/
    # tickets.taogroup.com lists Saturday 12:00 PM events through mid-March 2027.
    "LAVO Party Brunch": {
        "status": "verified",
        "days": ["Saturday"],
        "doors": "12:00 PM",
        "closes": "4:00 PM",
        "season": {"start_month": 10, "end_month": 3},
    },
    # Official After Hours FAQ: "typically open Thursday - Sunday starting at
    # 1:00AM" and "typically closes at 6:00AM."
    # https://www.draisgroup.com/faq
    # Matches the worker's confirmation wording (doors at 1 AM).
    "Drai's After Hours": {
        "status": "verified",
        "days": ["Thursday", "Friday", "Saturday", "Sunday"],
        "doors": "1:00 AM",
        "closes": "6:00 AM",
    },
    # Official contact pages only say "Closed for the Season" and do not list
    # in-season days. Thomas will supply these (t922u).
    "TAO Beach Dayclub": {"status": "tbd", "days": [], "doors": None, "closes": None},
    "OMNIA Dayclub": {"status": "tbd", "days": [], "doors": None, "closes": None},
    "Palm Tree Beach Club": {"status": "tbd", "days": [], "doors": None, "closes": None},
    # Official FAQ lists Wed-Sun 11:00AM-close (typically 5PM) but the contact
    # page currently says "Closed for the Season" with no published season
    # window, so Liquid stays tbd for routing until Thomas confirms dates.
    # https://taogroup.com/venues/liquid-pool-lounge-las-vegas/faqs/
    "Liquid Pool Lounge": {"status": "tbd", "days": [], "doors": None, "closes": None},
    # Thomas will supply days and times (t922u). Never treat other days as closed.
    # Thomas (Dec 1 2026): XS has no Sundays; Sunday requests fall through
    # DEFAULT_ROUTING (OMNIA first, then TAO).
    # Thomas (Dec 24 2026, 2:39 PM Vegas): normal week XS is open Friday and
    # Saturday. Sunday stays in closed_days (Thomas, Dec 1 2026).
    "XS Nightclub": {"status": "verified", "days": ["Friday", "Saturday"],
                     "doors": None, "closes": None, "closed_days": ["Sunday"]},
    # Thomas (Dec 24 2026, 2:39 PM Vegas): normal week LIV is open Friday,
    # Saturday and Sunday.
    "LIV Nightclub": {"status": "verified", "days": ["Friday", "Saturday", "Sunday"],
                      "open_dates": ["2026-12-31"],  # NYE Thursday guest list open, ladies only (Tom, Dec 31 2026)
                      "doors": None, "closes": None},
    # Thomas (Dec 24 2026, 2:39 PM Vegas): normal week ZOUK is open Friday and
    # Saturday. A closed / no-list night in zouk-night-rules.json still wins.
    "ZOUK Nightclub": {"status": "verified", "days": ["Friday", "Saturday"],
                       "doors": None, "closes": None},
    "LIV Beach": {"status": "tbd", "days": [], "doors": None, "closes": None},
    "Encore Beach Club": {"status": "tbd", "days": [], "doors": None, "closes": None},
    "Encore Beach Club At Night": {"status": "tbd", "days": [], "doors": None, "closes": None},
}


def _schedule_key(name):
    canonical = normalize_venue_name(name or "")
    if is_drais(canonical):
        return "Drai's After Hours"
    return canonical


def venue_schedule(name):
    return VENUE_SCHEDULE.get(_schedule_key(name))


def _in_season(date_obj, season):
    if not season:
        return True
    month = date_obj.month
    start, end = season["start_month"], season["end_month"]
    if start <= end:
        return start <= month <= end
    return month >= start or month <= end


def night_rules_closed(venue, date_obj):
    """True when a weekly *-night-rules.json entry marks this venue+date
    no_list or closed. Missing or unreadable files (or any error) are
    fail-safe: treat as not closed, so the schedule result stands."""
    try:
        import liv_rules
        day = date_obj.isoformat() if hasattr(date_obj, "isoformat") else str(date_obj)
        return liv_rules.is_no_list(liv_rules.for_night(venue, day))
    except Exception:
        return False


def _scheduled_open(venue, date_obj):
    """True or False from the weekday/season schedule only; None when tbd
    or unknown. Does not consult weekly night-rules files.

    closed_days apply even when the rest of the entry is still tbd, so a
    venue can be dark on a known weekday without inventing its other hours.
    """
    entry = venue_schedule(venue)
    if not entry:
        return None
    weekday = date_obj.strftime("%A") if hasattr(date_obj, "strftime") else None
    if weekday and weekday in (entry.get("closed_days") or ()):
        return False
    if entry.get("status") != "verified" or not entry.get("days"):
        return None
    day = date_obj.isoformat() if hasattr(date_obj, "isoformat") else str(date_obj)
    if day in (entry.get("open_dates") or ()):
        return True
    until = entry.get("until")
    if until and day > until:
        return False
    if entry.get("season") and not _in_season(date_obj, entry["season"]):
        return False
    return weekday in entry["days"]


def venue_open_on(venue, date_obj):
    """True or False when the venue has a verified schedule or a closed_days
    weekday; None when tbd or unknown. None must never be treated as closed.

    A weekly night-rules entry marked no_list or closed for this venue+date
    returns False (dark that night). Missing or unreadable files leave the
    schedule result unchanged.
    """
    scheduled = _scheduled_open(venue, date_obj)
    if scheduled is not False and night_rules_closed(venue, date_obj):
        return False
    return scheduled


def normalize_venue_name(name):
    key = name.strip().lower()
    return VENUE_ALIASES.get(key, name.strip())


# Fallback values used when a guest gave no phone / billing ZIP (website
# form, Posh webhook, assisted sign-up jobs). Override in Railway with
# DEFAULT_GUEST_PHONE / DEFAULT_BILLING_ZIP.
FALLBACK_PHONE = "4802649387"
FALLBACK_BILLING_ZIP = "85281"


def keep_requested_night(venue, date_obj):
    """True when this requested venue/night stays in the booking set.
    Nightclubs and urvenue nightclubs remain even when dark or no-list so
    DEFAULT_ROUTING can cover them. Drai's stays only on a weekly
    no_list/closed night (also so fallback can run); off-schedule Drai's
    dates (Mon-Wed) are still dropped. Verified-dark daylife is dropped.
    """
    if is_nightclub(venue) or is_door_venue(venue):
        return True  # ZOUK / Ghostbar: open nights are email-only; closed nights fall back
    if is_drais(venue):
        return night_rules_closed(venue, date_obj) or _scheduled_open(venue, date_obj) is not False
    return venue_open_on(venue, date_obj) is not False


def fallback_phone():
    import os
    return os.environ.get("DEFAULT_GUEST_PHONE", "").strip() or FALLBACK_PHONE


def fallback_billing_zip():
    import os
    return os.environ.get("DEFAULT_BILLING_ZIP", "").strip() or FALLBACK_BILLING_ZIP


def phone_or_default(value):
    return str(value or "").strip() or fallback_phone()


def zip_or_default(value):
    return str(value or "").strip() or fallback_billing_zip()

# --- Default nightclub routing (used only when no specific venue tied to
# a date, or requested venue is unavailable) ------------------------------

# Thomas (Dec 24 2026, 2:49 PM Vegas) approved fallback order:
#   Mon: Marquee
#   Tue: OMNIA (only open club; closed list -> existing OMNIA tickets rule)
#   Wed: Hakkasan -> Marquee
#   Thu: OMNIA -> Hakkasan -> TAO
#   Fri: OMNIA (advance) -> Hakkasan -> Marquee -> TAO -> XS -> LIV
#   Sat: OMNIA (advance) -> Marquee -> Hakkasan -> TAO -> LIV -> XS
#   Sun: OMNIA -> TAO -> LIV
# XS / LIV are appended by rules_engine.fallback_venues_for (FALLBACK_TAIL).
DEFAULT_ROUTING = {
    "Monday":    {"primary": "Marquee Nightclub", "fallback": "best_available"},
    "Tuesday":   {"primary": "OMNIA Nightclub", "fallback": "best_available"},
    "Wednesday": {"primary": "Hakkasan Nightclub", "fallback": "Marquee Nightclub"},
    "Thursday":  {"primary": "OMNIA Nightclub", "fallback": ["Hakkasan Nightclub", "TAO Nightclub"]},
    "Friday":    {"primary": "OMNIA Nightclub", "fallback": ["Hakkasan Nightclub", "Marquee Nightclub", "TAO Nightclub"]},
    "Saturday":  {"primary": "OMNIA Nightclub", "fallback": ["Marquee Nightclub", "Hakkasan Nightclub", "TAO Nightclub"]},
    "Sunday":    {"primary": "OMNIA Nightclub", "fallback": ["TAO Nightclub", "best_available"]},  # owner rule 2026-10-14: Sundays OMNIA first, then TAO
}

# Non-TAO nightclubs tried at the end of the fallback order (Tom, Dec 24 2026).
FALLBACK_TAIL = {
    "Friday":   ["XS Nightclub", "LIV Nightclub"],
    "Saturday": ["LIV Nightclub", "XS Nightclub"],
    "Sunday":   ["LIV Nightclub"],
}

# JEWEL and Liquid are Playmaker's main clubs — always lead with them when
# they're live (owner rule 2026-10-10). JEWEL leads the nightclub order every
# day it's open; Liquid leads the dayclub order.
MAIN_NIGHTCLUB = "JEWEL Nightclub"
MAIN_DAYCLUB = "Liquid Pool Lounge"

# On any date with a live, free dayclub Pass, Amy books one dayclub IN
# ADDITION to the nightclub (different time slot — 11:30a–6p vs 10:30p–4a, so
# this is not "doubling" a night): a requested dayclub first, then Liquid (the
# main dayclub), then this priority. Live TAO availability decides the season.
# Owner rule 2026-10-25: from now through March 31, 2027, push Marquee Dayclub
# whenever it is open, so Marquee Dayclub leads DAYCLUB_PRIORITY during the
# Dome / winter-spring push window (through 2027-03-31).
MARQUEE_DAYCLUB_PUSH_END = "2027-03-31"

DAYCLUB_PRIORITY = [
    "Marquee Dayclub",
    "Liquid Pool Lounge",
    "TAO Beach Dayclub",
    "OMNIA Dayclub",
    "Palm Tree Beach Club",
]

# Tried after the weekday route, on every night except Tuesday, before giving
# up on a night (owner decision 2026-09-27).
EXTRA_BACKUP_NIGHTCLUBS = ["JEWEL Nightclub", "Hakkasan Nightclub", "Marquee Nightclub"]
NO_EXTRA_BACKUP_DAYS = {"Tuesday"}

# Never repeat the same nightclub on back-to-back nights: candidate_venues moves
# last night's club to the end so a stay varies clubs and JEWEL gets pushed as
# the next night's lead (e.g. Hakkasan Fri -> JEWEL Sat).

# --- Per-venue qualification notes (reference values; the LIVE Passes/
# Guest List listing on tickets.taogroup.com always overrides these) ------

VENUE_RULES = {
    "OMNIA Nightclub": {
        "default_female_cutoff": "1:00 AM",
        "default_male_cutoff": "12:00 AM",
        "notes": "Verify every live listing; cutoffs have varied by event.",
    },
    "Hakkasan Nightclub": {
        "default_female_cutoff": "1:00 AM",
        "default_male_cutoff": "12:00 AM",
        "notes": "Some events cap complimentary male entry at first 300 arrivals.",
    },
    "JEWEL Nightclub": {
        "default_female_cutoff": "1:00 AM",
        "default_male_cutoff": "12:00 AM",
        "notes": "Some events use 1:30 AM instead — always confirm live.",
    },
    "Marquee Nightclub": {
        "default_female_cutoff": "1:00 AM",
        "default_male_cutoff": "12:00 AM",
        "notes": "Verify male eligibility and live cutoff each event.",
    },
    "TAO Nightclub": {
        "default_female_cutoff": "1:00 AM",
        "default_male_cutoff": "12:00 AM",
        "notes": "Ritual Sundays has used 1:30 AM — verify live.",
    },
    "TAO Beach Dayclub": {"default_arrival_cutoff": "3:00 PM", "notes": "Dayclub times change; verify live."},
    "Marquee Dayclub": {"notes": "No permanent cutoff; read live Passes listing."},
    "Liquid Pool Lounge": {"notes": "No permanent cutoff; read live Passes listing."},
    "Palm Tree Beach Club": {"notes": "No permanent cutoff; read live Passes listing."},
    "LAVO Party Brunch": {"notes": "No permanent cutoff; read live Passes listing."},
}

# Outdoor dayclubs stop being auto-scheduled from October 1 onward unless
# explicitly reactivated.
DAYCLUB_SEASON_END_MONTH = 10  # October
# Marquee Dayclub (Dome) runs through fall/winter/spring and is pushed through
# March 31, 2027 (owner rule 2026-10-25), so it is not paused in offseason.
DAYLIFE_AUTO_VENUES_PAUSED_IN_OFFSEASON = {
    "TAO Beach Dayclub", "Liquid Pool Lounge", "Palm Tree Beach Club"
}

# TAO Group Hospitality guest-list ("Passes") promoter master link
# (Tom, Dec 22 2026). Every sign-up source books guest lists through this
# account: playmakerentertainment.com, Posh, guestlistgo.me, and any other path.
TAO_PROMOTER_URL = (
    "https://tickets.taogroup.com/promoter/6590a01b-47ac-48eb-9781-53230ad120d9"
    "?utm_source=promoter&utm_id=6590a01b23484488917953230ad120d9"
)
TAO_PROMOTER_UTM_ID = "6590a01b23484488917953230ad120d9"
# Paid ticket links keep the previous source split. Playmaker website
# submissions use 68d79ff5; Posh and guestlistgo.me use 659390be.
GUESTLISTGO_TAO_TICKET_URL = (
    "https://tickets.taogroup.com/promoter/659390be-4fe8-4e07-8eb6-367c0ad120d9"
)
PLAYMAKER_TAO_PROMOTER_URL = (
    "https://tickets.taogroup.com/promoter/68d79ff5-3d04-4198-83d7-00330a1e6107"
    "?utm_source=promoter&utm_id=68d79ff587c84397b19f00330a1e6107"
)
PLAYMAKER_TAO_PROMOTER_UTM_ID = "68d79ff587c84397b19f00330a1e6107"

# Written provider authorization for automated $0 Guest List registrations.
# Signed copy: PME_POA.pdf (kept outside this repository). Scope: $0 Guest
# List/Pass options only, through the promoter link above; automated browser
# submission allowed; a Playmaker representative may accept the TicketDriver
# terms for a customer using the intake form's documented consent. TAO may
# revoke it with written notice to team@playmakerentertainment.com.
TAO_AUTOMATION_AUTHORIZATION = (
    "TAO Group Hospitality / TicketDriver authorization for automated $0 Guest "
    "List registrations, signed 2026-09-28 by Jonathan Sidara (Las Vegas "
    "Promotions Director, TAO Group Hospitality); acknowledged by Thomas Vale"
)


# Posh recurring series: child events can be RENAMED ("R&BAE | Hakkasan"),
# but their slugs keep the series' original name. Known series, keyed by the
# first 18 hex chars of the child event ids (ids in one series share them),
# with their slug base, UTC end-time slug parts and (optional) the weekday(s)
# of the slug's UTC end date (Mon=0). Amy also learns new ones
# from every Posh page she reads. Extra entries: env POSH_SERIES_SEEDS as
# "prefix=base:8-30/9-30;prefix2=base2:11-30".
POSH_SERIES_SEEDS = {
    "6a682ff9374ee034d5": ("guest-list-hakkasan", ("11-30", "12-30")),
    "6a80e79648e2b4a133": ("guestlist-tao-nc", ("8-30", "9-30")),
    "6acab072b53cd5b9c2": ("guestlist-omnia", ("8-0", "9-0")),
    # Same OMNIA series: ObjectId timestamp ticked 1s while minting later children.
    "6acab073b53cd5b9c2": ("guestlist-omnia", ("8-0", "9-0")),
    # DESEO (Sundays 10:30 PM-4 AM): slug ends Monday 12-0 UTC (PST) / 11-0 (PDT).
    "6aae53d9c6a734a4ef": ("deseo-omnia", ("12-0", "11-0", "8-30", "9-30", "11-30", "12-30"), (0,)),
    "6a68319ec56e69cb61": ("guest-list-marquee-night-club", ("8-30", "9-30")),
    "6acab3e683cace41fb": ("guestlist-jewel-night-club", ("8-0", "9-0")),
    # LAVO brunch (Saturdays noon-6 PM): slug ends Sunday 2-0 UTC (PST) / 1-0 (PDT).
    "69733fedd067ffc440": ("lavo-brunch-party-guest-list", ("2-0", "1-0"), (6,)),
    "6a4050b0457303250e": ("guest-list-riot-house", ("9-0",)),
    "6acbefeaa241f32320": ("almost-famous", ("6-0",)),
    "6a6be293c3e496d3a4": ("guestlist-drias-after-hours", ("11-0-1", "12-0-1", "11-0", "12-0")),
    "6a3b6d417796d0f726": ("guestlist-drias-after-hours", ("11-0", "12-0", "11-0-1", "12-0-1")),
}

# Scottsdale venues (handled via custom confirmations / table partner routing,
# not the Vegas TAO portal). Used so 7-day follow-ups send Scottsdale copy
# ("Hope you had fun at <Venue> <Name>") instead of Vegas copy.
SCOTTSDALE_VENUES = [
    "Almost Famous",
    "Riot House",
    "Cake Nightclub",
    "El Hefe",
    "Maya Dayclub",
]

# Scottsdale venues added automatically to MrBlack (themrblack.com) by the PC
# other-venues worker (Tom, Dec 31 2026).
MRBLACK_VENUES = frozenset({"Riot House", "El Hefe"})


def is_mrblack_venue(name):
    """True when `name` is a Scottsdale venue managed on MrBlack (Riot House, El Hefe)."""
    return scottsdale_venue([name]) in MRBLACK_VENUES


def scottsdale_venue(venues):
    """Return the canonical Scottsdale venue name if any venue in `venues` is a
    Scottsdale venue, else None."""
    for v in venues or ():
        vl = (v or "").lower()
        for sv in SCOTTSDALE_VENUES:
            if (sv.lower() in vl
                    or (sv == "Riot House" and "riothouse" in vl)
                    or (sv == "El Hefe" and "elhefe" in vl)
                    or (sv == "Cake Nightclub" and "cake" in vl)
                    or (sv == "Maya Dayclub" and "maya" in vl)):
                return sv
        if "scottsdale" in vl:
            return "Almost Famous"
    return None


def only_scottsdale(venue):
    """True when every named venue is a Scottsdale door-list club.

    Accepts a canonical name, a comma-separated ledger string, or a list.
    Empty is false: an unnamed row is not a door-list signup. Any known Vegas
    venue (including Drai's, ZOUK, and Ghostbar) makes this false, so a mixed
    request is never treated as email-only.
    """
    if isinstance(venue, (list, tuple, set)):
        parts = [str(v).strip() for v in venue if str(v).strip()]
    else:
        parts = [p.strip() for p in str(venue or "").split(",") if p.strip()]
    if not parts or any(is_known_vegas_venue(normalize_venue_name(p)) for p in parts):
        return False
    return all(scottsdale_venue([p]) for p in parts)


# Date-specific venue remaps (Thomas, Nov 27 2026): any Vegas sign-up on
# these nights is booked at the named club instead, recorded as a venue
# change like a fallback. Scottsdale venues are never moved.
def date_venue_overrides():
    """{YYYY-MM-DD: canonical venue} from data/date_venue_overrides.json."""
    from pathlib import Path
    import json
    path = Path(__file__).resolve().parent.parent / "data" / "date_venue_overrides.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for day, venue in data.items():
        try:
            from datetime import date as _date
            _date.fromisoformat(str(day)[:10])
        except ValueError:
            continue
        name = normalize_venue_name(venue) if venue else ""
        if name:
            out[str(day)[:10]] = name
    return out


def date_venue_override(date_obj, requested_venue=None):
    """Override club for this Vegas night, or None.

    Returns None when there is no remap, the request is already that club
    (book it normally), or the requested venue is Scottsdale / not Vegas.
    """
    key = date_obj.isoformat() if hasattr(date_obj, "isoformat") else str(date_obj)[:10]
    dest = date_venue_overrides().get(key)
    if not dest:
        return None
    if requested_venue:
        if is_scottsdale(requested_venue):
            return None
        canon = normalize_venue_name(requested_venue)
        if not (is_known_vegas_venue(canon) or is_open_venue_placeholder(requested_venue)):
            return None
        if canon == dest:
            return None
    return dest


# Date-specific tickets-only nights (Thomas, Nov 27 2026): Vegas sign-ups
# on these dates get a tickets email instead of a guest-list booking.
# Scottsdale venues are never included.
def date_tickets_only_map():
    """{YYYY-MM-DD: {url, venue?} or {tickets: [{url, label, venue?}]}} from
    data/date_tickets_only.json.

    A single venue+url night (e.g. Dec 25 -> Marquee) keeps that shape.
    A tickets list (e.g. New Year's Eve) holds every event Tom is selling,
    each with a display label and URL. Scottsdale venues are never included.

    Optional requested_venues: the policy applies only when the guest asked
    for one of those clubs (e.g. OMNIA Dec 26 is tickets-only; other clubs
    on that date still take a guest list). Omit it for a date-wide night
    such as Dec 25 or NYE.
    """
    from pathlib import Path
    import json
    path = Path(__file__).resolve().parent.parent / "data" / "date_tickets_only.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for day, spec in data.items():
        try:
            from datetime import date as _date
            _date.fromisoformat(str(day)[:10])
        except ValueError:
            continue
        if not isinstance(spec, dict):
            continue
        parsed = []
        raw_tickets = spec.get("tickets")
        if isinstance(raw_tickets, list):
            for t in raw_tickets:
                if not isinstance(t, dict):
                    continue
                t_url = str(t.get("url") or "").strip()
                if not t_url.startswith("https://"):
                    continue
                t_url = t_url
                venue_raw = str(t.get("venue") or "").strip()
                venue = normalize_venue_name(venue_raw) if venue_raw else ""
                label = str(t.get("label") or "").strip() or venue or venue_raw
                item = {"url": t_url, "label": label}
                if venue:
                    item["venue"] = venue
                parsed.append(item)
        name = normalize_venue_name(spec.get("venue")) if spec.get("venue") else ""
        url = str(spec.get("url") or "").strip()
        if url:
            url = url
        key = str(day)[:10]
        applies = []
        for v in (spec.get("requested_venues") or []):
            if not isinstance(v, str) or not v.strip():
                continue
            applies.append(normalize_venue_name(v) or v.strip())
        excluded = []
        for v in (spec.get("excluded_venues") or []):
            if not isinstance(v, str) or not v.strip():
                continue
            excluded.append(normalize_venue_name(v) or v.strip())
        if parsed:
            entry = {"tickets": parsed}
            if applies:
                entry["requested_venues"] = applies
            if excluded:
                entry["excluded_venues"] = excluded
            out[key] = entry
            continue
        if not url.startswith("https://"):
            continue
        entry = {"url": url}
        if name:
            entry["venue"] = name
        if applies:
            entry["requested_venues"] = applies
        if excluded:
            entry["excluded_venues"] = excluded
        out[key] = entry
    return out


def date_tickets_only(date_obj, requested_venue=None):
    """Tickets-only policy for this Vegas night, or None.

    Returns None when there is no policy or the requested venue is
    Scottsdale / not a Vegas club. A policy with requested_venues applies
    only to those clubs; with no requested_venue (e.g. the Marquee Dayclub
    add-on check) a scoped policy returns None so other clubs that night
    can still be booked. Date-wide nights (Dec 25, NYE) still match with
    or without a requested venue.
    """
    key = date_obj.isoformat() if hasattr(date_obj, "isoformat") else str(date_obj)[:10]
    policy = date_tickets_only_map().get(key)
    if not policy:
        return None
    applies = policy.get("requested_venues") or []
    excluded = policy.get("excluded_venues") or []
    if requested_venue:
        if is_scottsdale(requested_venue):
            return None
        canon = normalize_venue_name(requested_venue)
        if not (is_known_vegas_venue(canon) or is_open_venue_placeholder(requested_venue)):
            return None
        if applies and canon not in applies:
            return None
        if excluded and (canon in excluded or (is_drais(canon) and any(is_drais(v) for v in excluded))):
            return None
    elif applies:
        # Venue-scoped night: do not treat the whole date as tickets-only
        # (Marquee Dayclub add-on and other clubs stay bookable).
        return None
    return policy
