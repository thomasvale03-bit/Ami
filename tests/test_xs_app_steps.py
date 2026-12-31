"""XS 'Accessing Your Reservation' block (Tom, Dec 31 2026 2:58 PM Arizona).

urvenue's 3-step Wynn app block replaces the old 5 written steps on every XS
confirmation: Playmaker, GuestlistGo, updated / multi-night. Encore Beach Club
shares the same Wynn block, so it changes too. LIV never gets it.
"""
import re

import worker_emails as we

LINK = "https://link.wynnresorts.com/dynamicLink?feature=nightlife&flow=guestList&siteId=1"
GG = {"hold_brand": "guestlistgo", "source": "guestlistgo"}
REQ = {"first_name": "Sample", "last_name": "Guest", "email": "guest@example.invalid",
       "start_date": "2027-01-02", "end_date": "2027-01-02", "female_count": 2, "male_count": 1}
XS = {"venue": "XS Nightclub", "date": "2027-01-02", "order_id": "UV-1234ABCD", "system": "urvenue",
      "event": "Headliner", "event_time": "10:30pm", "party": {"female_count": 2, "male_count": 1}}
HK = {"venue": "Hakkasan Nightclub", "date": "2027-01-01", "order_id": "abc123", "event": "DJ",
      "party": {"female_count": 2, "male_count": 1}}
STEPS_TEXT = (
    "Accessing Your Reservation",
    "1. Open the Wynn App",
    "Don't have the app? Download here. " + LINK,
    "2. Navigate to the purchased ticket within the 'My Reservation' section on the home screen.",
    "3. Present your QR code at the door",
    "Trouble accessing your tickets? Contact support@urvenue.com.",
)
OLD = ("My Itinerary", "Wynn Rewards", "Check your email.", "Your Wynn Resorts app reservation",
       "lives in the Wynn Resorts app", "can't be transferred")
BANNED = re.compile(r"(?i)\bfree\b|\bcomps?\b|\bcomplimentary\b")


def _check(p, button):
    text, html = p["text"], p["html"]
    for bit in STEPS_TEXT:
        assert bit in text, bit
    assert html.count("Accessing Your Reservation") == 1
    assert ">DOWNLOAD</a>" in html
    assert f'href="{LINK.replace("&", "&amp;")}"' in html
    assert "Don&#x27;t have the app? Download here." in html
    assert "My Reservation" in html and "Present your QR code at the door" in html
    assert "support@urvenue.com" in html and "No stress" not in html
    assert f"background-color:{button}" in html
    for old in OLD:
        assert old not in text and old not in html, old
    assert "mandrillapp" not in html and "itemCode" not in html
    assert "{{" not in html
    assert not BANNED.search(text + " " + html)


def test_link_is_generic_wynn_app_link():
    assert we.WYNN_APP_LINK == LINK


def test_playmaker_xs_confirmation():
    p = we.guest_email(REQ, [XS])
    _check(p, "#A50019")
    assert "#D40A2C" in p["html"]
    assert "#6B2EFF" not in p["html"]


def test_guestlistgo_xs_confirmation_keeps_its_purple_branding():
    p = we.guest_email(REQ, [XS], raw=GG)
    _check(p, "#6B2EFF")
    assert "#A50019" not in p["html"] and "#D40A2C" not in p["html"]


def test_updated_and_multi_night_xs_confirmations():
    req = {**REQ, "start_date": "2027-01-01"}
    for raw in (None, GG):
        p = we.guest_email(req, [HK, XS], update=True, raw=raw)
        assert p["subject"].startswith("Updated: ")
        _check(p, "#6B2EFF" if raw else "#A50019")
        two = {**XS, "date": "2027-01-01"}
        _check(we.guest_email(req, [two, XS], raw=raw), "#6B2EFF" if raw else "#A50019")


def test_encore_shares_the_block_and_liv_does_not():
    for venue in ("Encore Beach Club", "Encore Beach Club At Night"):
        _check(we.guest_email(REQ, [{**XS, "venue": venue}]), "#A50019")
    liv = {"venue": "LIV Nightclub", "date": "2027-01-02", "order_id": "UV-1", "system": "urvenue",
           "event": "DJ", "party": {"female_count": 2, "male_count": 1}}
    p = we.guest_email(REQ, [liv])
    assert "Accessing Your Reservation" not in p["html"] + p["text"]
    assert LINK not in p["html"] + p["text"]
