"""GuestlistGo confirmations use the @guestlistgo lockup and never Playmaker.

Sender is confirmations@guestlistgo.me. Playmaker guest mail and Playmaker
follow-ups stay on the Playmaker brand.
"""
from datetime import date
from unittest import mock

import email_suppression
import gmail_client
import main
import worker_emails as we
from templates import html_emails

LOGO = "https://guestlistgo.me/assets/gg-logo-512.png"
FROM = "confirmations@guestlistgo.me"
PURPLE = "#6B2EFF"


def _req(**kw):
    base = {
        "first_name": "Ava",
        "last_name": "Guest",
        "email": "ava@example.invalid",
        "start_date": "2026-11-27",
        "end_date": "2026-11-27",
        "female_count": 2,
        "male_count": 1,
    }
    base.update(kw)
    return base


def _tao():
    return [{"venue": "TAO Nightclub", "date": "2026-11-27", "event": "Friday Night", "order_id": "abc12345"}]


def _assert_lockup(html):
    assert LOGO in html
    assert "gg-logo-512.png" in html
    assert 'color:#FFFFFF;font-weight:800;">GUESTLIST</span>' in html
    assert 'color:#6B2EFF;font-weight:800;">GO</span>' in html
    assert 'color:#FFFFFF;font-weight:800;">.ME</span>' in html
    assert "Your night. Your list." in html
    assert "info@guestlistgo.me" in html
    assert "guestlistgo.me" in html
    assert "@guestlistgo" in html
    assert "https://instagram.com/guestlistgo" in html
    assert 'bgcolor="#000000"' in html
    assert 'name="color-scheme" content="dark"' in html
    assert PURPLE in html
    assert "#D4AF37" not in html
    assert "#C9A84C" not in html
    assert "playmaker-lettering" not in html.lower()


def _assert_no_leak(subject, text, html):
    visible = we._guestlistgo_visible(subject, text, html).lower()
    for bad in ("playmaker", "thomas vale", "tom vale", "virtual promoter", "see you in vegas"):
        assert bad not in visible, bad
    assert we._GUESTLISTGO_LEAK_RE.search(visible) is None
    assert "SPK-" not in visible.upper()
    assert "UV-" not in visible.upper()
    assert "team@" not in f"{subject}\n{text}\n{html}".lower()
    assert "subject to capacity" in f"{text}\n{html}".lower()


def test_vegas_confirmation_is_guestlistgo_when_source_says_so():
    mail = we.guest_email(_req(), _tao(), raw={"source": "guestlistgo"})
    assert mail["from"] == FROM
    assert "bcc" not in mail and "cc" not in mail
    assert mail["subject"] == "You're on the GuestlistGo guest list for November 27"
    assert "You're on the GuestlistGo guest list" in mail["text"]
    assert mail["text"].rstrip().endswith("GuestlistGo")
    _assert_lockup(mail["html"])
    _assert_no_leak(mail["subject"], mail["text"], mail["html"])


def test_internal_refs_stay_off_the_guestlistgo_confirmation():
    rows = [{
        "venue": "XS Nightclub", "date": "2026-11-27", "event": "Night",
        "order_id": "UV-34CE9F75", "system": "urvenue",
    }, {
        "venue": "LIV Nightclub", "date": "2026-11-27", "event": "Dom Dolla",
        "order_id": "SPK-ABCDEF12", "system": "speakeasy",
    }]
    mail = we.guest_email(_req(), rows, raw={"source": "guestlistgo", "brand": "GuestlistGo"})
    blob = mail["subject"] + mail["text"] + mail["html"]
    assert "UV-34CE9F75" not in blob and "SPK-ABCDEF12" not in blob
    assert "SPK-" not in blob and "UV-" not in blob
    assert "Footfall promoter" not in blob and "TOM Vale" not in blob
    _assert_lockup(mail["html"])


def test_playmaker_vegas_confirmation_is_unchanged():
    mail = we.guest_email(_req(), _tao())
    assert "from" not in mail and "bcc" not in mail
    assert mail["subject"] == "You're on the Playmaker Entertainment guest list for November 27"
    assert "You're on the Playmaker Entertainment guest list" in mail["text"]
    assert "info@playmakerentertainment.com" in mail["text"]
    assert mail["text"].rstrip().endswith("Playmaker Entertainment")
    assert "playmaker-lettering.png" in mail["html"]
    assert "#D40A2C" in mail["html"]  # 2027 rebrand: crimson accents
    assert "gg-logo-512.png" not in mail["html"]
    assert "GUESTLIST" not in mail["html"]
    assert "@guestlistgo" not in mail["html"]


def test_drais_guestlistgo_drops_playmaker_and_playmaker_keeps_it():
    rows = [{"date": "2026-11-28", "venue": "Drai's After Hours"}]
    gg = we.drais_guest_email(_req(start_date="2026-11-28", end_date="2026-11-28"), rows,
                              raw={"source": "guestlistgo"})
    assert gg["from"] == FROM and "bcc" not in gg
    assert "GuestlistGo" in gg["subject"] and "Playmaker" not in gg["subject"]
    assert "speakeasygo.com/ms/playmaker" not in gg["text"] + gg["html"]
    assert "@playmaker.entertainment" not in (gg["text"] + gg["html"]).lower()
    _assert_lockup(gg["html"])
    _assert_no_leak(gg["subject"], gg["text"], gg["html"])

    pm = we.drais_guest_email(_req(start_date="2026-11-28", end_date="2026-11-28"), rows)
    assert "from" not in pm
    assert "Playmaker Entertainment" in pm["subject"]
    assert "PLAYMAKER ENTERTAINMENT" in pm["html"]
    assert "https://speakeasygo.com/ms/playmaker" in pm["text"]
    assert "#D40A2C" in pm["html"]  # 2027 rebrand: crimson accents
    assert "gg-logo-512.png" not in pm["html"]


def test_hold_and_tickets_use_the_lockup_without_a_team_copy():
    hold = we.hold_email("ref-gg", {"source": "guestlistgo"}, _req(),
                         [("TAO Nightclub", "2026-11-27", "unposted")])
    assert hold["from"] == FROM and "bcc" not in hold and "cc" not in hold
    _assert_lockup(hold["html"])
    assert "playmaker" not in (hold["text"] + hold["html"]).lower()

    tickets = we.tickets_only_email(
        {"source": "guestlistgo"}, _req(start_date="2026-12-25", end_date="2026-12-25"),
        [{"date": "2026-12-25", "ticket_venue": "Marquee Nightclub",
          "url": "https://tickets.taogroup.com/e/marquee?utm_source=promoter&utm_id=abc"}])
    assert tickets["from"] == FROM and "bcc" not in tickets
    _assert_lockup(tickets["html"])
    visible = we._guestlistgo_visible(tickets["subject"], tickets["text"], tickets["html"]).lower()
    assert "playmaker" not in visible and "promoter" not in visible


def test_scottsdale_rebrand_strips_playmaker_names():
    subject, text, html = html_emails.scottsdale_confirmation_email("Ayla", "Almost Famous", ["2026-11-28"])
    assert "Playmaker Entertainment" in subject and "Playmaker Entertainment" in text
    branded_subject, branded_text, branded_html = we.rebrand_guestlistgo_message(subject, text, html)
    assert branded_subject.endswith("GuestlistGo")
    _assert_lockup(branded_html)
    _assert_no_leak(branded_subject, branded_text, branded_html)
    assert "THOMAS VALE" not in branded_text.upper()
    assert "@playmaker" not in branded_text.lower()


def test_follow_ups_skip_guestlistgo_and_still_send_playmaker():
    night = date(2026, 10, 1)
    confs = [
        {"id": "gg", "to": "Gia <gia@example.invalid>", "first_name": "Gia",
         "venues": ["TAO Nightclub"], "last_night": night, "source": "guestlistgo",
         "subject": "You're on the GuestlistGo guest list for October 1"},
        {"id": "pm", "to": "Mia <mia@example.invalid>", "first_name": "Mia",
         "venues": ["TAO Nightclub"], "last_night": night, "source": "website",
         "subject": "You're on the Playmaker Entertainment guest list for October 1"},
    ]
    sent = []
    with mock.patch.dict(__import__("os").environ, {"NEWSLETTER_LINK_SECRET": "s"}), \
         mock.patch.object(main, "marketing_blocked", return_value=False), \
         mock.patch.object(gmail_client, "recent_confirmations", return_value=confs), \
         mock.patch.object(gmail_client, "has_opted_out", return_value=False), \
         mock.patch.object(gmail_client, "send_once",
                           side_effect=lambda s, mid, to, *a, **k: sent.append((to, k.get("html"))) or True), \
         mock.patch.object(email_suppression, "ingest_bounces", return_value=0):
        main.send_follow_ups(None, "live", None, today=date(2026, 10, 8))
    assert [row[0] for row in sent] == ["mia@example.invalid"]
    assert "Playmaker Entertainment" in sent[0][1]
    assert "gg-logo-512.png" not in sent[0][1]
    assert main._is_guestlistgo_followup(
        {"subject": "You're on the list: ZOUK Nightclub — GuestlistGo (November 27)"})
    assert not main._is_guestlistgo_followup({"source": "website", "subject": "You're on the list"})
