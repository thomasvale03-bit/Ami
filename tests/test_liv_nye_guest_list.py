"""LIV Nightclub NYE Dec 31 2026 guest list is open, ladies only; guys get
reduced cover (Tom, Dec 31 2026 9:22 AM PT)."""
import re
from datetime import date

from config import rules
import worker_emails

REQ = {"first_name": "Karen", "last_name": "Casadiegos", "email": "guest@example.invalid",
       "start_date": "2026-12-31", "end_date": "2026-12-31", "female_count": 1, "male_count": 1}
NYE = [{"venue": "LIV Nightclub", "date": "2026-12-31", "system": "speakeasy", "order_id": "SPK-TESTNYE"}]
BANNED = re.compile(r"\b(free|comp|complimentary)\b", re.I)


def test_liv_nye_is_not_tickets_only_and_omnia_still_is():
    d = date(2026, 12, 31)
    for v in ("LIV Nightclub", "LIV", "LIV Las Vegas"):
        assert rules.date_tickets_only(d, v) is None
    for v in ("OMNIA Nightclub", "XS Nightclub"):
        assert rules.date_tickets_only(d, v) is not None


def _check(p):
    for body in (p["text"], p["html"]):
        assert "ladies only" in body
        assert "reduced cover" in body
        assert "Save or Screenshot This EMAIL to get in" in body
        assert "Comp to start" not in body
        assert not BANNED.search(body), BANNED.search(body)


def test_liv_nye_updated_confirmation_playmaker():
    p = worker_emails.guest_email(REQ, NYE, update=True, raw={})
    assert p["subject"].startswith("Updated: You're on the Playmaker Entertainment guest list")
    assert "guest list is now open" in p["text"] and "guest list is now open" in p["html"]
    assert "disregard our earlier tickets-only email" in p["html"]
    _check(p)


def test_liv_nye_confirmation_guestlistgo_brand():
    p = worker_emails.guest_email(REQ, NYE, update=True, raw={"source": "guestlistgo"})
    assert p["from"] == "confirmations@guestlistgo.me"
    assert "playmaker" not in (p["text"] + p["html"]).lower()
    _check(p)


def test_other_liv_nights_keep_rules_file_terms():
    b = [{"venue": "LIV Nightclub", "date": "2027-01-02", "system": "speakeasy", "order_id": "SPK-X"}]
    p = worker_emails.guest_email(dict(REQ, start_date="2027-01-02", end_date="2027-01-02"), b, raw={})
    assert "ladies only" not in p["text"]


def test_liv_nye_thursday_counts_as_an_open_night():
    # Without this the worker treats Thursday LIV as dark and falls back to a TAO club.
    assert rules.venue_open_on("LIV Nightclub", date(2026, 12, 31)) is True
    assert rules.venue_open_on("LIV Nightclub", date(2027, 1, 7)) is False
