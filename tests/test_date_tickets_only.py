"""Tickets-only Vegas nights (e.g. 2026-12-25 -> Marquee Nightclub tickets)."""
from datetime import date
import socket
from unittest.mock import Mock

import pytest

from config import rules
import queue_service as q
import worker_emails
from tests.test_booking_worker import TOKEN, FakeTao, make, raw
from tests.test_hold_email import TEAM

DEC25_URL = (
    "https://tickets.taogroup.com/e/marquee-nightclub-las-vegas-12-25-2026/tickets"
)
PLAYMAKER_UTM = "utm_source=promoter&utm_id=68d79ff587c84397b19f00330a1e6107"
DEC25_PLAYMAKER_URL = DEC25_URL + "?" + PLAYMAKER_UTM

DEC31_TICKETS = [
    ("OMNIA Nightclub",
     "https://tickets.taogroup.com/e/omnia-las-vegas-12-31-2026/tickets"),
    ("Hakkasan Nightclub",
     "https://tickets.taogroup.com/e/hakkasan-nightclub-las-vegas-12-31-2026/tickets"),
    ("Marquee Nightclub",
     "https://tickets.taogroup.com/e/marquee-nightclub-las-vegas-12-31-2026/tickets"),
    ("TAO Nightclub",
     "https://tickets.taogroup.com/e/tao-nightclub-las-vegas-12-31-2026/tickets"),
    ("OMNIA Dayclub",
     "https://tickets.taogroup.com/e/omnia-dayclub-las-vegas-12-31-2026/tickets"),
    ("Calvin Harris at XS Nightclub",
     "https://booketing.com/microsite/playmaker/event/719/1115/calvin-harris"
     "?eventcode=EVE111500020261231"),
    ("Tiësto at LIV Las Vegas",
     "https://grootnightlife.com/microsite/playmaker/event/2268/1121561/ti-sto-nye"
     "?eventcode=EVE112156100020261231"),
]
DEC31_URLS = [u for _label, u in DEC31_TICKETS]
NYE_SUBJECT = "New Year's Eve tickets - all venues"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("AMY_QUEUE_ENABLED", "true")
    monkeypatch.setenv("AMY_QUEUE_API_TOKEN", TOKEN)
    monkeypatch.setenv("AMY_QUEUE_DIR", str(tmp_path / "queue"))
    monkeypatch.setenv("AMY_JOBS_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("AMY_QUEUE_WORKER_CLAIMS", "true")
    monkeypatch.setattr(socket, "create_connection", Mock(side_effect=AssertionError("No network")))


def test_dec25_vegas_is_tickets_only_not_scottsdale():
    d = date(2026, 12, 25)
    for venue in ("OMNIA Nightclub", "Hakkasan Nightclub", "Marquee Nightclub",
                  "JEWEL Nightclub", "LIV Nightclub", "XS Nightclub",
                  "TAO Nightclub", "Drai's After Hours", "Marquee Dayclub"):
        policy = rules.date_tickets_only(d, venue)
        assert policy is not None
        assert policy["venue"] == "Marquee Nightclub"
        assert policy["url"] == DEC25_URL
    assert rules.date_tickets_only(d, "Riot House") is None
    assert rules.date_tickets_only(d, "El Hefe") is None
    assert rules.date_tickets_only(date(2026, 12, 24), "OMNIA Nightclub") is None


def test_tickets_only_email_is_warm_and_branded():
    req = {"first_name": "Ali", "email": "guest@example.invalid",
           "start_date": "2026-12-25", "end_date": "2026-12-25",
           "female_count": 2, "male_count": 2}
    items = [{"date": "2026-12-25", "ticket_venue": "Marquee Nightclub", "url": DEC25_URL}]
    p = worker_emails.tickets_only_email({}, req, items)
    assert p["to"] == "guest@example.invalid"
    assert p["bcc"] == TEAM
    assert p["subject"] == "Your December 25 guest list request - tickets at Marquee Nightclub"
    assert "guest list isn't available" in p["text"]
    assert "Marquee Nightclub has tickets for sale" in p["text"]
    assert DEC25_PLAYMAKER_URL in p["text"]
    assert DEC25_PLAYMAKER_URL in p["html"] or DEC25_PLAYMAKER_URL.replace("&", "&amp;") in p["html"]
    assert "68d79ff5" in p["text"] and "68d79ff5" in p["html"]
    assert "6590a01b" not in p["text"] and "6590a01b" not in p["html"]
    assert "Playmaker Entertainment" in p["text"]
    assert "skip" not in p["text"].lower() and "skip" not in p["html"].lower()
    assert "702" not in p["text"] and "$" not in p["text"]
    q = worker_emails.tickets_only_email({"source": "guestlistgo"}, req, items)
    assert q["from"] == "confirmations@guestlistgo.me" and "bcc" not in q and "cc" not in q
    assert "playmaker" not in (q["text"] + q["html"]).lower()
    assert "GuestlistGo" in q["text"]
    assert DEC25_URL in q["text"]
    assert "68d79ff5" not in q["text"] and "68d79ff5" not in q["html"]
    assert "6590a01b" not in q["text"] and "6590a01b" not in q["html"]
    assert q["subject"] == p["subject"]  # stable dedupe key, independent of brand
    posh = worker_emails.tickets_only_email(
        {"source": "Posh", "posh": {"order_number": "77"}}, req, items)
    assert DEC25_URL in posh["text"]
    assert "68d79ff5" not in posh["text"]
    assert "6590a01b" not in posh["text"]


def test_completion_accepts_dec25_tickets_only_without_bookings():
    raw_job = dict(name="Mock Guest", email="guest@example.invalid",
                   venues=["OMNIA Nightclub"], start_date="2026-12-25", end_date="2026-12-25",
                   male_count=1, female_count=2, authorization="YES",
                   submitted_at="2026-11-10T12:00:00-07:00")
    evidence = {"evidence": {"verified": True, "tickets_only": [
        {"requested_venue": "OMNIA Nightclub", "date": "2026-12-25",
         "ticket_venue": "Marquee Nightclub", "url": DEC25_URL}],
        "bookings": [],
        "email_receipts": [{"kind": "guest", "id": "G"}]}}
    out = q.validate_completion(raw_job, evidence)
    assert out["venue_changes"] == []


def test_completion_still_requires_other_nights():
    raw_job = dict(name="Mock Guest", email="guest@example.invalid",
                   venues=["OMNIA Nightclub"], start_date="2026-12-25", end_date="2026-12-27",
                   male_count=1, female_count=2, authorization="YES",
                   submitted_at="2026-11-10T12:00:00-07:00")
    evidence = {"evidence": {"verified": True, "bookings": [],
                             "email_receipts": [{"kind": "guest", "id": "G"}]}}
    with pytest.raises(q.Conflict, match="booking/order records"):
        q.validate_completion(raw_job, evidence)


def test_worker_sends_tickets_email_and_completes_dec25_only(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(posted=True, dayclubs=True))
    s.enqueue("a", raw(start_date="2026-12-25", end_date="2026-12-25",
                       venues=["OMNIA Nightclub"]), 1)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert s.get("a")["state"] == "done"
    assert "tickets-only email sent" in (s.get("a")["reason"] or "")
    assert worker.tao.submits == []
    assert len(api.sent) == 1
    mail = api.sent[0]
    assert mail["to"] == "guest@example.invalid"
    assert "Marquee Nightclub has tickets for sale" in mail["text"]
    assert DEC25_URL in mail["text"]
    ev = s.get("a")["metadata"]["evidence"]
    assert ev["bookings"] == []
    assert ev["email_receipts"][0]["kind"] == "guest"


def test_worker_skips_dec25_retries_other_nights_and_skips_mdc_on_the_25th(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(posted=False, dayclubs=True))
    s.enqueue("a", raw(start_date="2026-12-25", end_date="2026-12-27",
                       venues=["OMNIA Nightclub"]), 1)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert s.get("a")["state"] == "retry"
    reason = s.get("a")["reason"] or ""
    assert "OMNIA Nightclub 2026-12-27" in reason
    assert "2026-12-25" not in reason
    # MDC on Dec 26/27 is booked (dayclubs posted); Dec 25 is tickets-only so no MDC that day.
    bookings = ((s.get("a")["metadata"].get("progress") or {}).get("bookings") or {})
    assert "Marquee Dayclub|2026-12-25" not in bookings
    assert bookings.get("Marquee Dayclub|2026-12-26", {}).get("verified") is True
    assert bookings.get("Marquee Dayclub|2026-12-27", {}).get("verified") is True
    ticket_mails = [m for m in api.sent if DEC25_URL in (m.get("text") or "")]
    assert len(ticket_mails) == 1
    assert DEC26_OMNIA_URL in ticket_mails[0]["text"]


def test_second_pickup_does_not_resend_tickets_email(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(posted=False, dayclubs=False))
    s.enqueue("a", raw(start_date="2026-12-25", end_date="2026-12-27",
                       venues=["OMNIA Nightclub"]), 1)
    assert worker.run_once()["status"] == "retry"
    first = [m for m in api.sent if DEC25_URL in (m.get("text") or "")]
    assert len(first) == 1
    # Job is due in the future after a retry; bump due so the worker can reclaim.
    row = s.get("a")
    s._due = getattr(s, "_due", None)
    # Use stall-requeue / owner path: update due via SQLite store helpers if present.
    import time
    now = worker.now()
    # Directly set due if the store exposes it through enqueue/update
    with s.connect() as db:
        db.execute("UPDATE queue_jobs SET state='queued', due=?, claim_token=NULL, lease_until=NULL WHERE ref=?",
                   (now, "a"))
    assert worker.run_once()["status"] == "retry"
    again = [m for m in api.sent if DEC25_URL in (m.get("text") or "")]
    assert len(again) == 1


DEC26_OMNIA_URL = (
    "https://tickets.taogroup.com/e/omnia-las-vegas-12-26-2026/tickets"
)


def test_dec26_omnia_is_venue_scoped_tickets_only():
    d = date(2026, 12, 26)
    policy = rules.date_tickets_only(d, "OMNIA Nightclub")
    assert policy is not None
    assert policy["venue"] == "OMNIA Nightclub"
    assert policy["url"] == DEC26_OMNIA_URL
    assert policy["requested_venues"] == ["OMNIA Nightclub"]
    # Other clubs, and the MDC add-on check (no requested venue), stay bookable.
    for venue in ("Hakkasan Nightclub", "Marquee Nightclub", "JEWEL Nightclub",
                  "LIV Nightclub", "XS Nightclub", "TAO Nightclub",
                  "Drai's After Hours", "Marquee Dayclub"):
        assert rules.date_tickets_only(d, venue) is None
    assert rules.date_tickets_only(d) is None
    assert rules.date_tickets_only(d, "Riot House") is None
    # Date-wide nights are unchanged.
    assert rules.date_tickets_only(date(2026, 12, 25), "OMNIA Nightclub")["venue"] == "Marquee Nightclub"
    assert rules.date_tickets_only(date(2026, 12, 25), "Hakkasan Nightclub") is not None


def test_worker_sends_omnia_dec26_tickets_email_and_still_books_mdc(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(posted=True, dayclubs=True))
    s.enqueue("a", raw(start_date="2026-12-26", end_date="2026-12-26",
                       venues=["OMNIA Nightclub"]), 1)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert worker.tao.submits == [("Guest List - Marquee Dayclub", False)]
    ticket_mails = [m for m in api.sent if "tickets at OMNIA Nightclub" in m.get("subject", "")]
    assert len(ticket_mails) == 1
    assert DEC26_OMNIA_URL in ticket_mails[0]["text"]
    assert "OMNIA Nightclub has tickets for sale" in ticket_mails[0]["text"]
    bookings = ((s.get("a")["metadata"].get("evidence") or {}).get("bookings") or [])
    assert bookings and bookings[0]["venue"] == "Marquee Dayclub"
    assert bookings[0]["date"] == "2026-12-26"


def test_later_omnia_dec26_tickets_email_does_not_resend_dec25(tmp_path):
    """A job that already got the Dec 25 tickets email still gets a new
    Dec 26 OMNIA tickets email, and the Dec 25 one is not sent again."""
    s, api, worker = make(tmp_path, tao=FakeTao(posted=False, dayclubs=False))
    s.enqueue("a", raw(start_date="2026-12-25", end_date="2026-12-26",
                       venues=["OMNIA Nightclub"]), 1)
    worker.ledger.put("a|tickets_only_notified", {
        "via": "tickets_only_email",
        "message_id": "gmail:prior-dec25",
        "subject": "Your December 25 guest list request - tickets at Marquee Nightclub",
        "dates": ["2026-12-25"],
        "sends": 1,
    })
    result = worker.run_once()
    # Both nights are tickets-only and dayclubs are closed, so this completes
    # with the new Dec 26 tickets email only.
    assert result["status"] == "done", result
    dec25 = [m for m in api.sent if DEC25_URL in (m.get("text") or "")]
    dec26 = [m for m in api.sent if DEC26_OMNIA_URL in (m.get("text") or "")]
    assert dec25 == []
    assert len(dec26) == 1
    assert "tickets at OMNIA Nightclub" in dec26[0]["subject"]
    assert DEC25_URL not in dec26[0]["text"]
    ev = s.get("a")["metadata"]["evidence"]
    assert ev["bookings"] == []
    assert ev["email_receipts"][0]["kind"] == "guest"
    assert ev["email_receipts"][0]["id"]


def test_dec31_vegas_is_tickets_only_with_every_event_tom_is_selling():
    d = date(2026, 12, 31)
    # Tom (Dec 30 2026): Hakkasan, Marquee Nightclub, and TAO Nightclub NYE
    # guest lists are open; OMNIA and every other Vegas club stay tickets-only.
    for open_venue in ("Hakkasan Nightclub", "Marquee Nightclub", "TAO Nightclub",
                       "Drai's After Hours", "Drai's", "drais", "Dria's After Hours",
                       "LIV Nightclub", "LIV", "LIV Las Vegas"):
        assert rules.date_tickets_only(d, open_venue) is None
    for venue in ("OMNIA Nightclub", "OMNIA Dayclub",
                  "JEWEL Nightclub", "XS Nightclub",
                  "ZOUK Nightclub", "Marquee Dayclub"):
        policy = rules.date_tickets_only(d, venue)
        assert policy is not None
        assert not policy.get("url")
        tickets = policy["tickets"]
        assert [(t["label"], t["url"]) for t in tickets] == DEC31_TICKETS
    # Date-wide check (no requested_venue) still returns policy so Marquee
    # Dayclub add-on is not auto-booked on NYE.
    assert rules.date_tickets_only(d) is not None
    assert rules.date_tickets_only(d, "Riot House") is None
    assert rules.date_tickets_only(d, "El Hefe") is None
    # Neighboring nights are unchanged (Dec 25 stays Marquee tickets).
    assert rules.date_tickets_only(date(2026, 12, 30), "OMNIA Nightclub") is None
    dec25 = rules.date_tickets_only(date(2026, 12, 25), "OMNIA Nightclub")
    assert dec25["venue"] == "Marquee Nightclub" and dec25["url"] == DEC25_URL


def _nye_items():
    return [{"date": "2026-12-31", "ticket_venue": "", "url": "",
             "tickets": [{"label": label, "url": url} for label, url in DEC31_TICKETS]}]


def test_nye_tickets_only_email_lists_every_venue_link():
    req = {"first_name": "Will", "email": "guest@example.invalid",
           "start_date": "2026-12-31", "end_date": "2026-12-31",
           "female_count": 0, "male_count": 1}
    p = worker_emails.tickets_only_email({}, req, _nye_items())
    assert p["to"] == "guest@example.invalid"
    assert p["bcc"] == TEAM
    assert p["subject"] == NYE_SUBJECT
    assert "guest list isn't available for New Year's Eve" in p["text"]
    assert "book your spot" in p["text"]
    assert "use one of these links to get your tickets" in p["text"]
    for label, url in DEC31_TICKETS:
        tagged = url + ("&" if "?" in url else "?") + PLAYMAKER_UTM if "tickets.taogroup.com" in url else url
        assert label in p["text"] and tagged in p["text"]
        assert label in p["html"]
        assert tagged in p["html"] or tagged.replace("&", "&amp;") in p["html"]
    assert "6590a01b" not in p["text"] and "6590a01b" not in p["html"]
    assert "Calvin Harris at XS Nightclub" in p["text"]
    assert "tickets at" not in p["subject"].lower()
    assert "Playmaker Entertainment" in p["text"]
    assert "skip" not in p["text"].lower() and "skip" not in p["html"].lower()
    assert "702" not in p["text"] and "$" not in p["text"]
    q = worker_emails.tickets_only_email({"source": "guestlistgo"}, req, _nye_items())
    assert q["from"] == "confirmations@guestlistgo.me" and "bcc" not in q and "cc" not in q
    # One official ticket URL path contains "playmaker"; branding in the
    # rest of the email must not.
    scrubbed = q["text"] + q["html"]
    for url in DEC31_URLS:
        assert url in q["text"]
        scrubbed = scrubbed.replace(url, "").replace(url.replace("&", "&amp;"), "")
    assert "playmaker" not in scrubbed.lower()
    assert "GuestlistGo" in q["text"]
    assert q["subject"] == p["subject"]
    assert "68d79ff5" not in q["text"] and "68d79ff5" not in q["html"]
    assert "6590a01b" not in q["text"] and "6590a01b" not in q["html"]


def test_mixed_dec25_and_nye_email_includes_both_links():
    req = {"first_name": "Alex", "email": "guest@example.invalid",
           "start_date": "2026-12-25", "end_date": "2026-12-31"}
    items = [
        {"date": "2026-12-25", "ticket_venue": "Marquee Nightclub", "url": DEC25_URL},
        _nye_items()[0],
    ]
    p = worker_emails.tickets_only_email({}, req, items)
    assert p["subject"] == "Your guest list request - tickets"
    assert DEC25_PLAYMAKER_URL in p["text"]
    for _label, url in DEC31_TICKETS:
        tagged = url + ("&" if "?" in url else "?") + PLAYMAKER_UTM if "tickets.taogroup.com" in url else url
        assert tagged in p["text"]
    assert "6590a01b" not in p["text"]
    assert "Marquee Nightclub has tickets for sale" in p["text"]
    assert "guest list isn't available" in p["text"]
    assert "book your spot" in p["text"]
    assert "skip" not in p["text"].lower()


def test_worker_sends_tickets_email_and_completes_dec31_only(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(posted=True, dayclubs=True))
    s.enqueue("a", raw(start_date="2026-12-31", end_date="2026-12-31",
                       venues=["OMNIA Nightclub"]), 1)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert s.get("a")["state"] == "done"
    assert "tickets-only email sent" in (s.get("a")["reason"] or "")
    assert worker.tao.submits == []
    assert len(api.sent) == 1
    mail = api.sent[0]
    assert mail["to"] == "guest@example.invalid"
    assert mail["subject"] == NYE_SUBJECT
    assert "guest list isn't available for New Year's Eve" in mail["text"]
    for label, url in DEC31_TICKETS:
        assert label in mail["text"] and url in mail["text"]
    ev = s.get("a")["metadata"]["evidence"]
    assert ev["bookings"] == []
    assert ev["email_receipts"][0]["kind"] == "guest"


def test_worker_skips_dec31_and_retries_other_nights(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(posted=False, dayclubs=True))
    s.enqueue("a", raw(start_date="2026-12-31", end_date="2027-01-02",
                       venues=["OMNIA Nightclub"]), 1)
    result = worker.run_once()
    assert result["status"] == "retry", result
    reason = s.get("a")["reason"] or ""
    assert "OMNIA Nightclub 2027-01-01" in reason or "OMNIA Nightclub 2027-01-02" in reason
    assert "2026-12-31" not in reason
    bookings = ((s.get("a")["metadata"].get("progress") or {}).get("bookings") or {})
    assert "Marquee Dayclub|2026-12-31" not in bookings
    ticket_mails = [m for m in api.sent if m.get("subject") == NYE_SUBJECT]
    assert len(ticket_mails) == 1
    for _label, url in DEC31_TICKETS:
        assert url in ticket_mails[0]["text"]
    assert "tickets at" not in ticket_mails[0]["subject"].lower()


@pytest.mark.parametrize("venue", ["Hakkasan Nightclub", "Marquee Nightclub", "TAO Nightclub"])
def test_worker_books_dec31_open_guest_lists_without_mdc(tmp_path, venue):
    s, api, worker = make(tmp_path, tao=FakeTao(posted=True, dayclubs=True))
    s.enqueue("a", raw(start_date="2026-12-31", end_date="2026-12-31",
                       venues=[venue]), 1)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert s.get("a")["state"] == "done"
    assert list(worker.tao.submits) == [(f"Guest List - {venue}", False)]
    ev = s.get("a")["metadata"]["evidence"]
    assert len(ev["bookings"]) == 1
    assert ev["bookings"][0]["venue"] == venue
    assert not ev.get("tickets_only")


def test_drais_nye_confirmation_uses_10pm_to_12am_window():
    req = {
        "first_name": "Donell",
        "last_name": "Leonce",
        "email": "guest@example.invalid",
        "start_date": "2026-12-31",
        "end_date": "2026-12-31",
        "female_count": 3,
        "male_count": 6,
    }
    bookings = [{"venue": "Drai's After Hours", "date": "2026-12-31"}]
    pm = worker_emails.drais_guest_email(req, bookings, raw={"brand": "playmaker"})
    assert "10 PM" in pm["text"] and "12 AM" in pm["text"]
    assert "10 PM" in pm["html"] and "12 AM" in pm["html"]
    assert "FREE until 3 AM" not in pm["text"] and "FREE until 3 AM" not in pm["html"]
    assert "Doors open at 1 AM" not in pm["html"] and "doors open at 1 AM" not in pm["text"]
    assert "Arrive before 3 AM" not in pm["html"]
    assert "Champagne for ladies, 1-2 AM" in pm["text"]
    assert "1&ndash;2 AM" in pm["html"]

    # Updated confirmation for guests who previously got tickets-only email
    pm_upd = worker_emails.drais_guest_email(req, bookings, raw={"brand": "playmaker"}, update=True)
    assert pm_upd["subject"].startswith("Updated: You're on the list: Drai's After Hours")
    assert "guest list is now open" in pm_upd["text"]
    assert "guest list is now open" in pm_upd["html"]

    # GuestlistGo brand also shows 10 PM-12 AM and keeps brand separation
    gg = worker_emails.drais_guest_email(req, bookings, raw={"source": "guestlistgo"}, update=True)
    assert gg["from"] == "confirmations@guestlistgo.me"
    assert "10 PM" in gg["text"] and "12 AM" in gg["text"]
    assert "FREE until 3 AM" not in gg["html"]
    assert "playmaker" not in (gg["text"] + gg["html"]).lower()

    # Non-NYE night still uses regular 1 AM / 3 AM hours
    req_jan1 = dict(req, start_date="2027-01-01", end_date="2027-01-01")
    reg = worker_emails.drais_guest_email(req_jan1, [{"venue": "Drai's After Hours", "date": "2027-01-01"}])
    assert "no cover until 3 AM" in reg["text"] and "No cover until 3 AM" in reg["html"]
    assert "Arrive before 3 AM." in reg["html"]


@pytest.mark.parametrize("venue", ["Drai's After Hours", "Drai's"])
def test_worker_books_dec31_drais_as_guest_list_not_tickets_only(tmp_path, venue):
    s, api, worker = make(tmp_path, tao=FakeTao(posted=True, dayclubs=True))
    s.enqueue("drais-nye", raw(start_date="2026-12-31", end_date="2026-12-31",
                               venues=[venue]), 1)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert s.get("drais-nye")["state"] == "done"
    assert worker.tao.submits == []
    ev = s.get("drais-nye")["metadata"]["evidence"]
    assert not ev.get("tickets_only")
    assert len(ev["bookings"]) == 1
    assert ev["bookings"][0]["system"] == "email_only"
    assert len(api.sent) == 2
    guest_mail = next(e for e in api.sent if e["to"] == "guest@example.invalid")
    team_mail = next(e for e in api.sent if e["to"] == TEAM)
    assert "Drai's After Hours" in guest_mail["subject"]
    assert "10 PM" in guest_mail["html"] and "12 AM" in guest_mail["html"]
    assert "FREE until 3 AM" not in guest_mail["html"]
    assert "Drai's AH" in team_mail["subject"]
