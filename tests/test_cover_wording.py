"""Tom, Dec 31 2026 11:01/11:03 AM Arizona: no "free", "comp" or "complimentary" in guest emails
(Playmaker and GuestlistGo), including venue terms read from the night-rules files."""
import re

import worker_emails as we
from templates import cover_wording, html_emails

BANNED = re.compile(r"(?i)\bfree\b|\bcomps?\b|\bcomplimentary\b")


def _req(**kw):
    r = dict(first_name="Jordan", last_name="Miller", email="jordan.miller@example.com",
             start_date="2027-01-01", end_date="2027-01-01", female_count=3, male_count=2)
    r.update(kw)
    return r


def _bodies(p):
    return [p.get(k) or "" for k in ("subject", "text", "html")]


def test_reword_map():
    cases = {
        "Ladies: FREE until 3 AM": "Ladies: no cover until 3 AM",
        "Free champagne for ladies, 1-2 AM": "Champagne for ladies, 1-2 AM",
        "M - Comp": "M - no cover",
        "F - Comp open bar": "F - no cover + open bar",
        "F - ladies free until 1am / reduced after": "F - ladies: no cover until 1am / reduced after",
        "Comp until 1:30am": "No cover until 1:30am",
        "Ladies: 1 free drink ticket before 1am": "Ladies: 1 drink ticket before 1am",
        "Please show this email at the door for free entry before midnight.":
            "Please show this email at the door for entry with no cover before midnight.",
        "Ladies Free: before 12am": "Ladies: no cover before 12am",
        "we'll get them on the list for free, just like you.": "we'll get them on the list, just like you.",
    }
    for src, want in cases.items():
        assert cover_wording.reword(src) == want, src
    # URLs are left alone
    assert cover_wording.reword("https://example.com/free") == "https://example.com/free"
    # CSS descendant selectors keep their spaces
    css = "[data-ogsc] .bg-page,u + .body .bg-card{}"
    assert cover_wording.reword(css + " free") == css + " no cover"


def test_liv_rules_comp_reworded_for_both_brands():
    rules = {"LIV Nightclub|2027-01-01": {"event": "Dom Dolla", "men": "Reduce $75", "women": "Comp",
                                          "cutoff": "1:00 AM"}}
    b = dict(venue="LIV Nightclub", date="2027-01-01", event="", system="speakeasy")
    lines = we.liv_nights([b], rules)[0][1][0]
    assert "F - Comp" in lines  # rules data itself is untouched
    for raw in ({"source": "website"}, {"source": "guestlistgo"}):
        p = we.guest_email(_req(), [b], raw=raw)
        for body in _bodies(p):
            assert not BANNED.search(body), body[:200]


def test_scottsdale_has_no_banned_wording():
    for venue in ("El Hefe", "Riot House", "Almost Famous", "Cake Nightclub"):
        subj, text, html = html_emails.scottsdale_confirmation_email("Jordan", venue, ["2027-01-09"])
        for body in (subj, text, html):
            assert not BANNED.search(body), (venue, body[:200])
def test_drais_door_block_visible_and_no_markup_leak():
    for raw in ({"source": "website"}, {"source": "guestlistgo"}):
        for d in ("2027-01-08", "2026-12-31"):
            html = we.drais_guest_email(_req(start_date=d, end_date=d),
                                        [dict(venue="Drai's After Hours", date=d, event="")], raw=raw)["html"]
            assert "<tr><td<tr>" not in html
            assert "<!--<tr>" not in html
            assert "SHOW THIS AT THE DOOR" in html
        nye = we.drais_guest_email(_req(start_date="2026-12-31", end_date="2026-12-31"),
                                   [dict(venue="Drai's After Hours", date="2026-12-31", event="")], raw=raw)["html"]
        assert "10 PM&ndash;12 AM" in nye


def test_drais_keeps_pre_change_wording_in_both_brands():
    """Tom, Dec 31 2026 11:27 AM Arizona: "Drias should not change."""
    for raw in ({"source": "website"}, {"source": "guestlistgo"}):
        reg = we.drais_guest_email(_req(start_date="2027-01-08", end_date="2027-01-08"),
                                   [dict(venue="Drai's After Hours", date="2027-01-08", event="")], raw=raw)
        assert "Ladies: FREE until 3 AM" in reg["text"]
        assert "FREE until 3 AM" in reg["html"]
        assert "Free champagne for ladies, 1-2 AM" in reg["text"]
        assert "no cover" not in reg["text"].lower()
        nye = we.drais_guest_email(_req(start_date="2026-12-31", end_date="2026-12-31"),
                                   [dict(venue="Drai's After Hours", date="2026-12-31", event="")], raw=raw)
        assert "FREE 10 PM-12 AM" in nye["text"]
        assert "FREE 10 PM&ndash;12 AM" in nye["html"]
        assert "SHOW THIS AT THE DOOR" in nye["html"] and "<!--<tr>" not in nye["html"]
        assert "<tr><td<tr>" not in reg["html"]
    from templates import emails as em
    block = em.drais_guestlist({"name": "Jordan Miller", "female_count": 3, "male_count": 2,
                                "nights": ["2027-01-08"]})
    assert "Ladies free until 3 AM" in block and "Free champagne for ladies 1–2 AM" in block


def test_legacy_drais_block_kept_while_other_wording_is_reworded():
    """Tom, Dec 31 2026 11:27 AM Arizona: "Drias should not change."""
    from templates import emails as em
    dr = {"name": "Jordan Miller", "female_count": 3, "male_count": 2, "nights": ["2027-01-08"]}
    block = em.drais_guestlist(dr)
    assert "Ladies free until 3 AM" in block
    _, body = em.guest_signup_links_email(
        "Jordan", [{"date": "2027-01-08", "venue": "Hakkasan", "url": "https://example.com/x"}],
        "https://example.com/p", drais=dr)
    assert block in body
    assert "it's free" not in body and "it’s free" not in body
    _, body = em.guest_confirmation("Jordan", [{"date": "2027-01-08", "venue": "Hakkasan"}], drais=dr)
    assert block in body
    _, plain = em.guest_signup_links_email(
        "Jordan", [{"date": "2027-01-08", "venue": "Hakkasan", "url": "https://example.com/x"}],
        "https://example.com/p")
    assert not BANNED.search(plain)
