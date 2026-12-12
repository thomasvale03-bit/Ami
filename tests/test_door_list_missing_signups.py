"""Scottsdale door list dropped real sign-ups (Sat Nov 28 2026):

* website-form sign-ups (no Posh order, e.g. a Riot House request): the intake
  inbox's own copy carries the SENT label, so the list's ``-in:sent`` dropped it;
* Posh sign-up mail that Gmail had already moved to Trash (a default search skips
  Trash), so an Almost Famous order placed days earlier vanished.
"""
from datetime import date, datetime
from unittest import mock

import gmail_client
import main

SAT = datetime(2026, 11, 28, 19, 43, tzinfo=main.PHOENIX)
BEFORE = int(SAT.timestamp() * 1000) - 3_600_000
NIGHT = date(2026, 11, 28)


def posh(name, order, event, tickets):
    email = name.lower().replace(" ", ".") + "@example.invalid"
    return (f"NEW POSH CLIENT\nCLIENT INFORMATION\nName: {name}\nEmail: {email}\nPhone: +10000000000\n"
            f"EVENT INFORMATION\nEvent: {event}\nEvent Date: 2026-11-28T21:00:00.000Z\nTicket: {tickets}\n"
            f"ORDER INFORMATION\nOrder Number: {order}\nSOURCE: POSH WEBHOOK\n")


def form(name, venue, women, men, start="2026-11-28", end="2026-11-29"):
    email = name.lower().replace(" ", ".") + "@example.invalid"
    return (f"has received a new message -\n\nMessage: New guest list request submission\n\n"
            f"Full name: {name}\nEmail: {email}\nPhone: +10000000000\nVisit start date: {start}\n"
            f"Visit end date: {end}\nRequested venues: {venue}\nFemale guests: {women}\nMale guests: {men}\n"
            f"Authorization accepted: YES\nSource: playmaker\nRef: pm-test\n")


# (id, subject, body, labels)
MAIL = {
    "Almost Famous": [
        ("af-leo", "NEW POSH SIGNUP (webhook) #41414654 Almost Famous",
         posh("Leo G", 41414654, "Almost Famous", ",".join(["Male - Guest list"] * 6)), ["SENT", "INBOX"]),
        ("af-brit", "NEW POSH SIGNUP (webhook) #41390679 Almost Famous",
         posh("Brittany Butler", 41390679, "Almost Famous", "Female - Guest List,Male - Guest list"), ["SENT", "INBOX"]),
        ("af-sam", "NEW POSH SIGNUP (webhook) #41343401 Almost Famous",
         posh("Sam Haegele", 41343401, "Almost Famous", "Male - Guest list"), ["SENT", "TRASH"]),
    ],
    "Riot House": [
        ("rh-leo", "NEW POSH SIGNUP (webhook) #41412365 Riot House | Guest List",
         posh("Leo G", 41412365, "Riot House | Guest List", ",".join(["Free Entry : Males Before 11P"] * 6)), ["SENT", "INBOX"]),
        ("rh-sel", "New guest list request submission - Playmaker Riot House 2026-11-28",
         form("Selamawit Gebremedhin", "Riot House", 4, 0), ["SENT"]),
        ("rh-sel2", "New guest list request submission - Playmaker Riot House 2026-11-28",
         form("Selamawit Gebremedhin", "Riot House", 4, 0), ["SENT", "INBOX"]),
    ],
}


class GmailLikeSearch:
    """Mimics the Gmail behaviours that bit us: -in:sent drops SENT-labelled mail unless
    a subject clause re-admits it, and Trash is skipped unless includeSpamTrash is set."""

    def __init__(self, mail):
        self.mail = mail
        self.calls = []

    def users(self): return self
    def messages(self): return self

    def list(self, userId, q, maxResults=100, pageToken=None, includeSpamTrash=False):
        self.calls.append((q, includeSpamTrash))
        venue = "Riot House" if "Riot House" in q else "Almost Famous"
        hits = []
        for mid, subj, _b, labels in self.mail.get(venue, []):
            if "TRASH" in labels and not includeSpamTrash:
                continue
            ok = "SENT" not in labels
            if 'subject:"NEW POSH SIGNUP"' in q and "NEW POSH SIGNUP" in subj:
                ok = True
            if 'subject:"New guest list request submission"' in q and "New guest list request submission" in subj:
                ok = True
            if ok:
                hits.append({"id": mid})
        return mock.Mock(execute=mock.Mock(return_value={"messages": hits}))


def collect(svc, venue):
    by_id = {m[0]: m for ms in svc.mail.values() for m in ms}
    with mock.patch.object(gmail_client, "get_plain_text_body",
                           side_effect=lambda s, mid: ({"internalDate": str(BEFORE), "id": mid}, by_id[mid][2])), \
         mock.patch.object(gmail_client, "get_subject", side_effect=lambda msg: by_id[msg["id"]][1]):
        return main.collect_scottsdale_door_orders(svc, venue, NIGHT, cutoff=SAT)


def test_almost_famous_includes_trashed_posh_order():
    orders = collect(GmailLikeSearch(MAIL), "Almost Famous")
    got = sorted((o["name"], o["women"], o["men"]) for o in orders)
    assert got == [("Brittany Butler", 1, 1), ("Leo G", 0, 6), ("Sam Haegele", 0, 1)]


def test_riot_house_includes_website_form_signup_once():
    orders = collect(GmailLikeSearch(MAIL), "Riot House")
    got = sorted((o["name"], o["women"], o["men"]) for o in orders)
    assert got == [("Leo G", 0, 6), ("Selamawit Gebremedhin", 4, 0)]  # two copies of her form -> one party


def test_search_reads_trash_but_not_spam():
    svc = GmailLikeSearch(MAIL)
    collect(svc, "Riot House")
    q, include_trash = svc.calls[0]
    assert include_trash is True and q.rstrip().endswith("-in:spam")
    assert 'subject:"New guest list request submission"' in q and 'subject:"NEW POSH SIGNUP"' in q


def test_website_form_for_same_guest_and_night_as_posh_order_is_one_party():
    mail = {"Riot House": [
        ("p", "NEW POSH SIGNUP (webhook) #41000001 Riot House | Guest List",
         posh("Dana Fox", 41000001, "Riot House | Guest List", "Free Entry : Females"), ["SENT"]),
        ("f", "New guest list request submission - Playmaker Riot House 2026-11-28",
         form("Dana Fox", "Riot House", 1, 0), ["SENT"]),
    ]}
    orders = collect(GmailLikeSearch(mail), "Riot House")
    assert [(o["name"], o["order_number"]) for o in orders] == [("Dana Fox", "41000001")]


def test_form_for_another_night_is_ignored():
    mail = {"Riot House": [("f", "New guest list request submission - Playmaker Riot House 2026-12-05",
                            form("Late Guest", "Riot House", 2, 0, "2026-12-05", "2026-12-06"), ["SENT"])]}
    assert collect(GmailLikeSearch(mail), "Riot House") == []


def test_rendered_bodies_for_saturday_send():
    svc = GmailLikeSearch(MAIL)
    sent = {}
    by_id = {m[0]: m for ms in MAIL.values() for m in ms}
    with mock.patch.object(gmail_client, "get_plain_text_body",
                           side_effect=lambda s, mid: ({"internalDate": str(BEFORE), "id": mid}, by_id[mid][2])), \
         mock.patch.object(gmail_client, "get_subject", side_effect=lambda msg: by_id[msg["id"]][1]), \
         mock.patch.object(gmail_client, "already_sent", return_value=False), \
         mock.patch.object(main, "_send_branded_or_gmail",
                           side_effect=lambda s, mid, to, subj, txt, html, **kw: sent.update({subj: (to, txt, html)}) or True):
        assert main.send_scottsdale_door_lists(svc, "live", now=SAT) == 2
    af_to, af, af_html = sent["Almost Famous Guest List — Sat Nov 28"]
    rh_to, rh, rh_html = sent["Riot House Guest List — Sat Nov 28"]
    assert af_to == rh_to == "team@playmakerentertainment.com"
    assert "jarvis" not in af_to.lower()
    assert af.endswith("Totals: 3 parties, 9 guests (1F / 8M)")
    assert rh.endswith("Totals: 2 parties, 10 guests (4F / 6M)")
    assert "leo.g@example.invalid" in af and "brittany.butler@example.invalid" in af
    assert "selamawit.gebremedhin@example.invalid" in rh
    assert "posh" not in (af + rh).lower() and "41414654" not in af and "41412365" not in rh
    assert af_html.count("<p") == 4 and rh_html.count("<p") == 3
    assert "<pre" not in af_html and "<pre" not in rh_html
