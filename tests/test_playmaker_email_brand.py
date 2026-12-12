"""Playmaker guest emails: jet-black page, cursive lettering logo (Dec 12 2026).

GuestlistGo stays GuestlistGo. LIV keeps its ticket banner. Drai's keeps the
door guestlist block. Nothing says "See you in Vegas".
"""
import struct
import urllib.request

import posh_webhook as pw
import worker_emails
from templates import html_emails

LOGO = html_emails.PLAYMAKER_LOGO_URL
MARQUEE = (
    "https://tickets.taogroup.com/e/marquee-nightclub-las-vegas-12-25-2026/tickets"
    "?utm_source=promoter&utm_id=68d79ff587c84397b19f00330a1e6107"
)


def _req(**kw):
    base = {
        "first_name": "Rasiq",
        "last_name": "Guest",
        "email": "guest@example.invalid",
        "start_date": "2026-11-27",
        "end_date": "2026-11-27",
        "female_count": 1,
        "male_count": 1,
    }
    base.update(kw)
    return base


def _assert_jet_black(html):
    assert 'name="color-scheme" content="dark"' in html
    assert 'name="supported-color-schemes" content="dark"' in html
    assert 'bgcolor="#000000"' in html
    assert "background-color:#000000" in html
    assert "background-image:linear-gradient(#000000,#000000)" in html
    # Outer page and the card, not a single stray swatch.
    assert html.count('bgcolor="#000000"') >= 4
    assert "See you in Vegas" not in html
    assert "logo-email.jpg" not in html
    assert "data:image" not in html


def _assert_playmaker(html):
    _assert_jet_black(html)
    assert LOGO in html
    assert "playmaker-lettering.png" in html
    assert "<!-- Logo -->" in html


def _assert_guestlistgo(html, text=""):
    blob = (html or "") + (text or "")
    low = blob.lower()
    assert "playmaker" not in low
    assert "thomas vale" not in low
    assert "logo-email.jpg" not in low
    assert "playmaker-lettering" not in low
    assert "GuestlistGo" in html
    assert "guestlistgo.me" in html
    _assert_jet_black(html)
    assert "<!-- Logo -->" in html


def test_confirmation_fallback_liv_drais_and_follow_up_use_the_lettering_logo():
    confirm = worker_emails.guest_email(_req(), [{
        "venue": "TAO Nightclub", "date": "2026-11-27", "event": "Friday",
        "order_id": "abc12345",
    }])
    _assert_playmaker(confirm["html"])
    assert "You're on the list" in confirm["html"]

    fallback = html_emails.render_confirmation(
        "Rasiq", [("Fri, Nov 27", "OMNIA Nightclub", "Night")],
        fallback_nights=["Fri, Nov 27"])
    _assert_playmaker(fallback)
    assert "Oh No, You Did Not Meet" in fallback

    reroute = worker_emails.guest_email(_req(), [{
        "venue": "OMNIA Nightclub", "date": "2026-11-27", "event": "Night",
        "order_id": "abc12345", "fallback": True, "fallback_from": "JEWEL Nightclub",
    }])
    _assert_playmaker(reroute["html"])
    assert "Oh no, we couldn't get you on JEWEL Nightclub" in reroute["text"]
    assert "JEWEL Nightclub" in reroute["html"] and "already closed" in reroute["html"]

    liv = worker_emails.guest_email(
        _req(start_date="2026-11-28", end_date="2026-11-28"), [{
            "venue": "LIV Nightclub", "date": "2026-11-28", "event": "Dom Dolla",
            "order_id": "UV-1", "system": "speakeasy",
        }])
    _assert_playmaker(liv["html"])
    banner = "Save or Screenshot This EMAIL to get in"
    assert banner in liv["html"]
    assert liv["html"].index(banner) < liv["html"].index("<!-- Nights -->")
    assert 'bgcolor="#1a1508"' in liv["html"]

    drais = worker_emails.drais_guest_email(
        _req(start_date="2026-11-28", end_date="2026-11-28"),
        [{"date": "2026-11-28", "venue": "Drai's After Hours"}])
    _assert_playmaker(drais["html"])
    assert "PLAYMAKER ENTERTAINMENT" in drais["html"]
    assert "GUESTLIST" in drais["html"]
    assert "Playmaker Entertainment" in drais["html"] and "guestlist" in drais["html"]
    assert 'bgcolor="#111111"' in drais["html"]
    assert "3px solid #D4AF37" in drais["html"]

    follow = html_emails.render_follow_up("Mia")
    _assert_playmaker(follow)
    assert "Mia" in follow


def test_marquee_tickets_and_hold_are_black_with_the_lettering_logo():
    tickets = worker_emails.tickets_only_email({}, _req(
        start_date="2026-12-25", end_date="2026-12-25", female_count=2, male_count=2,
    ), [{"date": "2026-12-25", "ticket_venue": "Marquee Nightclub", "url": MARQUEE}])
    _assert_playmaker(tickets["html"])
    assert tickets["subject"] == "Your December 25 guest list request - tickets at Marquee Nightclub"
    assert "Tickets at Marquee Nightclub" in tickets["html"]
    assert "Marquee Nightclub" in tickets["html"]

    hold = worker_emails.hold_email(
        "ref-1", {}, _req(), [("TAO Nightclub", "2026-11-27", "unposted")])
    _assert_playmaker(hold["html"])
    assert "on hold" in hold["html"].lower()


def test_scottsdale_confirmations_match_the_playmaker_mark():
    for venue in ("Almost Famous", "Riot House", "El Hefe", "Cake Nightclub"):
        _subj, text, html = html_emails.scottsdale_confirmation_email(
            "Ayla", venue, ["2026-11-28"])
        _assert_playmaker(html)
        assert "See you in Vegas" not in text
        assert venue.split()[0] in html


def test_guestlistgo_keeps_its_own_brand_on_the_black_page():
    req = _req(start_date="2026-12-25", end_date="2026-12-25", female_count=2, male_count=2)
    tickets = worker_emails.tickets_only_email(
        {"source": "guestlistgo"}, req,
        [{"date": "2026-12-25", "ticket_venue": "Marquee Nightclub", "url": MARQUEE}])
    _assert_guestlistgo(tickets["html"], tickets["text"])
    assert tickets["from"] == "confirmations@guestlistgo.me"

    hold = worker_emails.hold_email(
        "ref-gg", {"source": "guestlistgo", "brand": "GuestlistGo"},
        _req(), [("TAO Nightclub", "2026-11-27", "unposted")])
    _assert_guestlistgo(hold["html"], hold["text"])
    assert hold["from"] == "confirmations@guestlistgo.me"

    page = html_emails.render_confirmation(
        "Sam", [("Fri, Nov 27", "ZOUK Nightclub", "James Hype")])
    swapped = worker_emails._zouk_brand_html(page, "guestlistgo", "ZOUK Nightclub")
    _assert_guestlistgo(swapped)
    assert "Save or Screenshot This EMAIL to get in" not in swapped


def test_lettering_asset_is_a_wide_png_served_by_the_app():
    assert pw.PLAYMAKER_LETTERING_PATH == html_emails.PLAYMAKER_LOGO_PATH
    assert html_emails.PLAYMAKER_LOGO_URL.endswith(pw.PLAYMAKER_LETTERING_PATH)
    data = open(pw.PLAYMAKER_LETTERING_FILE, "rb").read()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack(">II", data[16:24])
    assert width >= 1400 and height >= 400
    assert 2.8 < (width / height) < 3.6  # script wordmark, not the square marble tile

    server = pw.serve(pw.Intake(lambda: None, "i@x.com", lookup=lambda *a, **k: None),
                      port=0, host="127.0.0.1")
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}{pw.PLAYMAKER_LETTERING_PATH}"
        with urllib.request.urlopen(url, timeout=5) as resp:
            body = resp.read()
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "image/png"
            assert "public" in (resp.headers.get("Cache-Control") or "")
            assert body == data
    finally:
        server.shutdown()
        server.server_close()
