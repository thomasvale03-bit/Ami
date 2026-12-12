"""Riot House and Almost Famous door lists: name, email, and F/M only.

Thomas Vale, Dec 11 2026: the team email must not carry Posh order numbers,
promoter/source tags, or confirmation/transfer notes. Each guest is its own
line in text and its own paragraph in HTML.
"""
import re
from datetime import datetime
from unittest import mock

import gmail_client
import main

SAT = datetime(2026, 11, 14, 19, 43, tzinfo=main.PHOENIX)
CUTOFF_MS = int(SAT.timestamp() * 1000)
WHEN = "2026-11-15T05:00:00.000Z"
TEAM = "team@playmakerentertainment.com"

FORBIDDEN = (
    "posh", "via ", "order number", "40722378", "posh-carousel-for-you",
    "confirmation", "transfer", "promo", "playmaker entertainment",
)


def _signup(name, email, tickets, order="", source="SOURCE: POSH WEBHOOK", extra=""):
    return (
        "NEW POSH CLIENT\nCLIENT INFORMATION\n"
        f"Name: {name}\nEmail: {email}\n"
        "EVENT INFORMATION\nEvent: Riot House | Guest List\n"
        f"Event Date: {WHEN}\nTicket: {tickets}\n"
        "ORDER INFORMATION\n"
        f"Order Number: {order}\n"
        "Tracking Link: posh-carousel-for-you\n"
        "Promo Code: carousel\n"
        f"{source}\n"
        "Confirmation note: this pass can't be transferred.\n"
        f"{extra}"
    )


class OnePageGmail:
    def __init__(self, messages):
        self.mail = messages  # [(id, subject, body, internal_ms)]
        self.list_calls = []

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, userId, q, maxResults=100, pageToken=None, includeSpamTrash=False):
        self.list_calls.append((q, maxResults, pageToken, includeSpamTrash))
        venue_hit = "Riot House" in q
        page = self.mail if venue_hit else []
        return mock.Mock(execute=mock.Mock(return_value={"messages": [{"id": m[0]} for m in page]}))


def _collect(messages):
    svc = OnePageGmail(messages)
    by_id = {m[0]: m for m in messages}

    def body(service, mid):
        return {"internalDate": str(by_id[mid][3]), "id": mid}, by_id[mid][2]

    with mock.patch.object(gmail_client, "get_plain_text_body", side_effect=body), \
         mock.patch.object(gmail_client, "get_subject", side_effect=lambda msg: by_id[msg["id"]][1]):
        orders = main.collect_scottsdale_door_orders(svc, "Riot House", SAT.date(), cutoff=SAT)
    return orders


def test_format_is_name_email_fm_and_totals_only():
    orders = [
        {"name": "Saidy Espinoza", "email": "espinoza.saidy@yahoo.com", "women": 3, "men": 1,
         "order_number": "40722378", "promoter": "posh-carousel-for-you",
         "ticket": "Female Admission", "note": "confirmation can't be transferred"},
        {"name": "Alex Kim", "email": "alex.kim@example.com", "women": 2, "men": 1,
         "promoter": "Playmaker", "order_number": ""},
        {"name": "No Mail", "email": "", "women": 0, "men": 1, "order_number": "999"},
    ]
    text, html = main.format_scottsdale_door_list(orders)
    assert text == (
        "Saidy Espinoza \u2014 espinoza.saidy@yahoo.com \u2014 3F / 1M\n"
        "Alex Kim \u2014 alex.kim@example.com \u2014 2F / 1M\n"
        "No Mail \u2014 0F / 1M\n"
        "Totals: 3 parties, 8 guests (5F / 3M)"
    )
    assert "\\n" not in text and "<p" not in text and "<br" not in text.lower()
    assert text.count("\n") == 3
    low = (text + "\n" + html).lower()
    for word in FORBIDDEN:
        assert word not in low
    paras = re.findall(r"<p\b[^>]*>.*?</p>", html, flags=re.I | re.S)
    assert len(paras) == 4
    assert "Saidy Espinoza" in paras[0] and "espinoza.saidy@yahoo.com" in paras[0]
    assert "Alex Kim" in paras[1] and paras[1].count("@") == 1
    assert "No Mail" in paras[2] and "@" not in paras[2]
    assert "Totals: 3 parties, 8 guests (5F / 3M)" in paras[3]
    assert all("\n" not in p for p in paras)
    assert "<pre" not in html.lower()


def test_zero_orders_is_a_single_totals_line():
    text, html = main.format_scottsdale_door_list([])
    assert text == "Totals: 0 parties, 0 guests (0F / 0M)"
    assert html.count("<p") == 1
    assert "Totals: 0 parties, 0 guests (0F / 0M)" in html
    assert "<pre" not in html.lower()


def test_html_escapes_names_so_paragraphs_stay_separate():
    text, html = main.format_scottsdale_door_list(
        [{"name": "A & B <tag>", "email": "ab@example.com", "women": 1, "men": 0}]
    )
    assert "A & B <tag> \u2014 ab@example.com \u2014 1F / 0M" in text
    assert "A &amp; B &lt;tag&gt;" in html
    assert "<tag>" not in html
    assert html.count("<p") == 2


def test_missing_email_omits_the_field_instead_of_a_blank():
    text, _html = main.format_scottsdale_door_list(
        [{"name": "Casey", "email": "   ", "women": 1, "men": 2}]
    )
    assert text == "Casey \u2014 1F / 2M\nTotals: 1 party, 3 guests (1F / 2M)"
    assert "\u2014 \u2014" not in text and "None" not in text


def test_identity_keeps_webhook_email_and_falls_back_when_missing():
    name, email = main._door_guest_identity({
        "name": "Nested",
        "posh": {"email": "Nested.Guest@Yahoo.com"},
    })
    assert (name, email) == ("Nested", "nested.guest@yahoo.com")
    name, email = main._door_guest_identity({
        "first_name": "Pat", "last_name": "Lee",
        "email": "mailto:pat.lee@yahoo.com extra",
    })
    assert (name, email) == ("Pat Lee", "pat.lee@yahoo.com")
    name, email = main._door_guest_identity({"name": "No Email", "email": "not-an-address"})
    assert (name, email) == ("No Email", "")
    name, email = main._door_guest_identity({})
    assert (name, email) == ("", "")


def test_collect_preserves_email_from_webhook_and_direct_confirmation():
    tickets = "Female Admission,Female Admission,Female Admission,Male Admission"
    messages = [
        ("wh", "NEW POSH SIGNUP (webhook) #40722378 Riot House",
         _signup("Saidy Espinoza", "espinoza.saidy@yahoo.com", tickets, order="40722378"),
         CUTOFF_MS - 60_000),
        ("direct", "NEW POSH SIGNUP #5001 Riot House",
         _signup("Casey Direct", "casey.direct@example.com", "Male Admission",
                 order="5001", source="SOURCE: POSH"),
         CUTOFF_MS - 120_000),
        ("blank", "NEW POSH SIGNUP (webhook) #5002 Riot House",
         _signup("Blank Email", "", "Female Admission", order="5002"),
         CUTOFF_MS - 180_000),
    ]
    orders = _collect(messages)
    by_name = {o["name"]: o for o in orders}
    assert set(by_name) == {"Saidy Espinoza", "Casey Direct", "Blank Email"}
    assert by_name["Saidy Espinoza"]["email"] == "espinoza.saidy@yahoo.com"
    assert by_name["Saidy Espinoza"]["women"] == 3 and by_name["Saidy Espinoza"]["men"] == 1
    assert by_name["Casey Direct"]["email"] == "casey.direct@example.com"
    assert by_name["Blank Email"]["email"] == ""
    assert by_name["Blank Email"]["women"] == 1 and by_name["Blank Email"]["men"] == 0
    text, html = main.format_scottsdale_door_list(orders)
    assert "Saidy Espinoza \u2014 espinoza.saidy@yahoo.com \u2014 3F / 1M" in text
    assert "Casey Direct \u2014 casey.direct@example.com \u2014 0F / 1M" in text
    assert "Blank Email \u2014 1F / 0M" in text
    assert "posh" not in text.lower() and "40722378" not in text
    assert "carousel" not in text.lower() and "transfer" not in text.lower()
    assert html.count("<p") == 4  # 3 guests + totals


def test_send_uses_team_only_and_keeps_schedule_subject_and_dedupe():
    messages = [
        ("wh", "NEW POSH SIGNUP (webhook) #40722378 Riot House",
         _signup("Saidy Espinoza", "espinoza.saidy@yahoo.com",
                 "Female Admission,Female Admission,Female Admission,Male Admission",
                 order="40722378"),
         CUTOFF_MS - 60_000),
    ]
    svc = OnePageGmail(messages)
    by_id = {m[0]: m for m in messages}
    sent = []

    def send(s, mid, to, subj, txt, html, **kw):
        sent.append((to, subj, txt, html, kw.get("dedupe_query")))
        return True

    with mock.patch.object(gmail_client, "get_plain_text_body",
                           side_effect=lambda s, mid: ({"internalDate": str(by_id[mid][3]), "id": mid}, by_id[mid][2])), \
         mock.patch.object(gmail_client, "get_subject", side_effect=lambda msg: by_id[msg["id"]][1]), \
         mock.patch.object(gmail_client, "already_sent", return_value=False), \
         mock.patch.object(main, "_send_branded_or_gmail", side_effect=send):
        assert main.send_scottsdale_door_lists(svc, "live", now=SAT) == 2
    riot = sent[0]
    assert riot[0] == TEAM and "jarvis" not in riot[0].lower()
    assert riot[1] == "Riot House Guest List — Sat Nov 14"
    assert riot[2] == (
        "Saidy Espinoza \u2014 espinoza.saidy@yahoo.com \u2014 3F / 1M\n"
        "Totals: 1 party, 4 guests (3F / 1M)"
    )
    assert 'to:team@playmakerentertainment.com subject:"Riot House Guest List' in riot[4]
    assert sent[1][1] == "Almost Famous Guest List — Sat Nov 14"
    assert sent[1][2] == "Totals: 0 parties, 0 guests (0F / 0M)"
    assert sent[1][0] == TEAM
    thursday = datetime(2026, 11, 12, 20, 0, tzinfo=main.PHOENIX)
    early = datetime(2026, 11, 13, 19, 42, tzinfo=main.PHOENIX)
    with mock.patch.object(main, "_send_branded_or_gmail", side_effect=AssertionError("must not send")):
        assert main.send_scottsdale_door_lists(svc, "live", now=thursday) == 0
        assert main.send_scottsdale_door_lists(svc, "live", now=early) == 0
