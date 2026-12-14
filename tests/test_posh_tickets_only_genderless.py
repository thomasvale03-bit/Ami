"""Genderless Posh tickets on a tickets-only night are already purchased.

A ticket whose name does not say female or male (party 0F/0M) used to be
parked as manual at intake, before the booking step applied
data/date_tickets_only.json. On a night that rule covers, the guest already
holds a ticket: close the job, do not book, do not email, and do not put it
on the owner review list. Every other venue and date stays on review.
"""
import importlib.util
import socket
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

import job_tracker
import main
import posh
import queue_service as q
from tests.test_booking_worker import TOKEN, FakeTao, make, raw as booked_raw

REVIEW = "Source request requires review; do not guess"

spec = importlib.util.spec_from_file_location(
    "exec_summary", Path(__file__).resolve().parents[1] / "tools" / "exec_summary.py")
exec_summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exec_summary)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.delenv("AMYI_WEBHOOK_URL", raising=False)
    assert not __import__("os").environ.get("AMYI_WEBHOOK_URL")
    monkeypatch.setenv("AMY_QUEUE_ENABLED", "true")
    monkeypatch.setenv("AMY_QUEUE_API_TOKEN", TOKEN)
    monkeypatch.setenv("AMY_QUEUE_DIR", str(tmp_path / "queue"))
    monkeypatch.setenv("AMY_JOBS_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("AMY_QUEUE_WORKER_CLAIMS", "true")
    monkeypatch.setenv("POSH_CONSENT_ON_FILE", "true")
    monkeypatch.setattr(socket, "create_connection", Mock(side_effect=AssertionError("No network")))


def signup(event, when, ticket="Link 🔗 For Ticket", email="dalen@example.invalid"):
    """The Zapier body posh.parse_signup reads. when is the Posh wall-clock start."""
    body = (
        "NEW POSH CLIENT\n"
        "CLIENT INFORMATION\n"
        "Name: Dalen Ha\n"
        f"Email: {email}\n"
        "Phone: +17025550199\n"
        "EVENT INFORMATION\n"
        f"Event: {event}\n"
        f"Event Date: {when}\n"
        f"Ticket: {ticket}\n"
        "ORDER INFORMATION\n"
        "Order Number: 1a27282f\n"
        "Promo Code: \n"
        "Tracking Link: \n"
        "Date Purchased: 2026-12-14T18:00:00.000Z\n"
        "SOURCE: POSH\n"
    )
    return posh.parse_signup("1a27282f92e18a74", body)


def _refs(summary):
    return {job["ref"] for job in summary["jobs"]}


def test_genderless_ticket_on_tickets_only_venue_date_closes_without_booking_or_email(tmp_path, monkeypatch):
    """OMNIA Dec 26 (venue-scoped) and Hakkasan Dec 25 (date-wide)."""
    s, api, worker = make(tmp_path, tao=FakeTao(posted=True, dayclubs=True))
    omnia = signup("OMNIA Nightclub", "2026-12-26T22:30:00.000Z")
    assert (omnia["female_count"], omnia["male_count"]) == ("0", "0")
    assert "doesn't say female or male" in omnia["_action_needed"][0]
    assert omnia["venues"] == ["OMNIA Nightclub"]
    assert omnia["start_date"] == "2026-12-26"

    row = q.enqueue("1a27282f92e18a74", omnia)
    assert row["state"] == "closed"
    assert row["reason"] == q.TICKETS_ALREADY_PURCHASED
    assert "1a27282f92e18a74" not in _refs(q.exceptions_summary(s))
    assert exec_summary.build([s.get("1a27282f92e18a74")], now=row["created"])["actionable"] == []
    sent = []
    monkeypatch.setattr(main, "_send_branded_or_gmail", lambda *a, **k: sent.append(a) or True)
    assert main.held_signup_alert(None, "1a27282f92e18a74", omnia, row, since=row["created"] - 1) is False
    assert sent == []
    ledger = job_tracker.get("1a27282f92e18a74")
    assert ledger["status"] == "closed" and ledger["done_at"] and ledger["queue_owned"] is True
    assert job_tracker.has_open() is False

    # Date-wide night (Dec 25 -> Marquee tickets) covers a different requested club.
    dec25 = signup("Hakkasan Nightclub", "2026-12-25T22:30:00.000Z", email="nye@example.invalid")
    wide = q.enqueue("dec25", dec25)
    assert wide["state"] == "closed" and wide["reason"] == q.TICKETS_ALREADY_PURCHASED
    assert dec25["venues"] == ["Hakkasan Nightclub"]

    # A full range of tickets-only nights closes too. Dec 27 would not.
    both = signup("OMNIA Nightclub", "2026-12-25T22:30:00.000Z", email="both@example.invalid")
    both["end_date"] = "2026-12-26"
    assert q.enqueue("both-nights", both)["state"] == "closed"

    # Even if intake had queued it, the worker closes it before any submit or email.
    queued = signup("OMNIA Nightclub", "2026-12-26T22:30:00.000Z", email="queued@example.invalid")
    s.enqueue("queued-genderless", queued, 1)
    assert s.get("queued-genderless")["state"] == "queued"
    assert worker.run_once()["status"] == "idle"
    closed = s.get("queued-genderless")
    assert closed["state"] == "closed"
    assert closed["reason"] == q.TICKETS_ALREADY_PURCHASED
    assert worker.tao.submits == []
    assert api.sent == []
    assert "1a27282f92e18a74" not in _refs(q.exceptions_summary(s))
    assert "queued-genderless" not in _refs(q.exceptions_summary(s))

    # A real guest-list ticket (gender known) on the same night is still queued
    # for the existing tickets-only email. This path does not swallow it.
    gendered = signup("OMNIA Nightclub", "2026-12-26T22:30:00.000Z",
                      ticket="Guest List - Female", email="listed@example.invalid")
    assert gendered["female_count"] == "1"
    assert "_action_needed" not in gendered
    assert q.source_policy("listed", gendered, date(2026, 12, 14)) == ""
    assert q.enqueue("listed", gendered)["state"] == "queued"


def test_genderless_ticket_on_a_normal_night_stays_manual(tmp_path, monkeypatch):
    omnia = signup("OMNIA Nightclub", "2026-12-24T22:30:00.000Z")
    assert omnia["start_date"] == "2026-12-24"
    from config import rules
    assert rules.date_tickets_only(date(2026, 12, 24), "OMNIA Nightclub") is None

    row = q.enqueue("normal-night", omnia)
    assert row["state"] == "manual"
    assert row["reason"] == REVIEW
    s = q.store()
    assert "normal-night" in _refs(q.exceptions_summary(s))
    summary = exec_summary.build([s.get("normal-night")], now=row["created"])
    assert [item["refs"] for item in summary["actionable"]] == [["normal-night"]]
    assert "do not guess" in summary["actionable"][0]["reason"]

    sent = []

    def fake_send(*args, **kwargs):
        sent.append({"to": args[2], "text": args[4]})
        return True

    monkeypatch.setattr(main, "_send_branded_or_gmail", fake_send)
    assert main.held_signup_alert(None, "normal-night", omnia, row, since=row["created"] - 1) is True
    assert len(sent) == 1
    assert sent[0]["to"] == "team@playmakerentertainment.com"
    assert "NEEDS ATTENTION" in sent[0]["text"]
    assert "5550199" not in sent[0]["text"]


def test_tickets_only_rule_scoped_to_requested_venues_does_not_affect_other_venues(tmp_path):
    """Dec 26 is tickets-only for OMNIA only. Hakkasan, Marquee Dayclub, a later
    night, a website request, a mixed party, and a guessed date stay manual."""
    from config import rules
    assert rules.date_tickets_only(date(2026, 12, 26), "OMNIA Nightclub") is not None
    assert rules.date_tickets_only(date(2026, 12, 26), "Hakkasan Nightclub") is None
    assert rules.date_tickets_only(date(2026, 12, 26), "Marquee Dayclub") is None

    hakkasan = signup("Hakkasan Nightclub", "2026-12-26T22:30:00.000Z", email="hak@example.invalid")
    assert hakkasan["venues"] == ["Hakkasan Nightclub"]
    hak = q.enqueue("hak-dec26", hakkasan)
    assert hak["state"] == "manual" and hak["reason"] == REVIEW

    dayclub = signup("Marquee Dayclub", "2026-12-26T14:00:00.000Z", email="mdc@example.invalid")
    assert dayclub["venues"] == ["Marquee Dayclub"]
    assert dayclub["start_date"] == "2026-12-26"
    mdc = q.enqueue("mdc-dec26", dayclub)
    assert mdc["state"] == "manual" and mdc["reason"] == REVIEW

    later = signup("OMNIA Nightclub", "2026-12-26T22:30:00.000Z", email="span@example.invalid")
    later["end_date"] = "2026-12-27"
    span = q.enqueue("omnia-dec26-27", later)
    assert span["state"] == "manual" and span["reason"] == REVIEW

    website = dict(
        name="Web Guest", email="web@example.invalid", source="website",
        venues=["OMNIA Nightclub"], start_date="2026-12-26", end_date="2026-12-26",
        female_count="0", male_count="0", authorization="YES",
        submitted_at="2026-12-14T18:00:00-08:00")
    web = q.enqueue("web-dec26", website)
    assert web["state"] == "manual"
    assert web["reason"] == "Party size missing; manual review required"

    mixed = signup("OMNIA Nightclub", "2026-12-26T22:30:00.000Z",
                   ticket="Guest List - Female,Link 🔗 For Ticket", email="mix@example.invalid")
    assert mixed["female_count"] == "1"
    mixed_row = q.enqueue("mixed-dec26", mixed)
    assert mixed_row["state"] == "manual" and mixed_row["reason"] == REVIEW

    guessed = signup("OMNIA Nightclub", "2026-12-26T22:30:00.000Z", email="guess@example.invalid")
    guessed["posh"]["night_rule"] = "recurring_guess_needs_review"
    guess = q.enqueue("guess-dec26", guessed)
    assert guess["state"] == "manual" and guess["reason"] == REVIEW

    s = q.store()
    flagged = _refs(q.exceptions_summary(s))
    for ref in ("hak-dec26", "mdc-dec26", "omnia-dec26-27", "web-dec26", "mixed-dec26", "guess-dec26"):
        assert ref in flagged
    summary = exec_summary.build(
        [s.get(ref) for ref in ("hak-dec26", "mdc-dec26")], now=hak["created"])
    assert {item["refs"][0] for item in summary["actionable"]} == {"hak-dec26", "mdc-dec26"}


def test_assigned_purchased_ticket_closes_without_email(tmp_path):
    """If a job is already claimed, the worker closes it instead of booking or mailing."""
    s, api, worker = make(tmp_path, tao=FakeTao(posted=True, dayclubs=True))
    s.enqueue("a", booked_raw(), 1)
    code, body = api.claim()
    assert code == 200 and body["jobs"]
    token = body["jobs"][0]["claim_token"]
    refused = api.update("a", token, "close", {}, reason="Source request requires review; do not guess")
    assert refused[0] == 409
    assert s.get("a")["state"] == "assigned"
    code, row = api.update("a", token, "close", {}, reason=q.TICKETS_ALREADY_PURCHASED)
    assert code == 200
    assert row["state"] == "closed"
    assert row["reason"] == q.TICKETS_ALREADY_PURCHASED
    assert api.sent == []
    assert worker.tao.submits == []
    assert "a" not in _refs(q.exceptions_summary(s))


def test_guessed_recurring_night_stays_manual_on_a_tickets_only_date(monkeypatch):
    """A webhook whose real date could not be looked up stays on review, even
    when the guessed night is tickets-only and the ticket has no gender."""
    import posh_webhook as pw
    night = date(2026, 12, 26)
    payload = dict(
        type="new_order", account_first_name="Dalen", account_last_name="Ha",
        account_email="guess@example.invalid", account_phone="",
        event_name="OMNIA Nightclub", event_id="600000000000000000000099",
        event_start="2026-11-01T22:30:00.000Z", event_end="",
        items=[{"name": "Link 🔗 For Ticket"}],
        date_purchased="2026-12-14T18:00:00.000Z", promo_code="", order_number="88",
        tracking_link="", custom_fields=[])
    body = pw.to_signup_text(payload, night, pw.REVIEW_RULE)
    assert pw.needs_review(body)
    monkeypatch.setattr("gmail_client.get_plain_text_body", lambda *a, **k: ({}, body))
    monkeypatch.setattr(main, "_send_branded_or_gmail", lambda *a, **k: True)
    import gmail_client
    out = main.handle_message(Mock(), "guess-msg", dry_run=False, labels={})
    assert out == gmail_client.PROCESSED_LABEL
    row = q.store().get("guess-msg")
    assert row["state"] == "manual"
    assert row["reason"] == REVIEW
    assert row["raw"]["posh"]["night_rule"] == pw.REVIEW_RULE
    assert "guess-msg" in _refs(q.exceptions_summary(q.store()))


def test_queue_off_does_not_email_a_purchased_ticket(monkeypatch):
    monkeypatch.setenv("AMY_QUEUE_ENABLED", "")
    body = (
        "NEW POSH CLIENT\nCLIENT INFORMATION\nName: Dalen Ha\n"
        "Email: dalen@example.invalid\nPhone: +17025550199\nEVENT INFORMATION\n"
        "Event: OMNIA Nightclub\nEvent Date: 2026-12-26T22:30:00.000Z\n"
        "Ticket: Link 🔗 For Ticket\nORDER INFORMATION\nOrder Number: 1a27282f\n"
        "Date Purchased: 2026-12-14T18:00:00.000Z\nSOURCE: POSH\n"
    )
    sent = []
    monkeypatch.setattr("gmail_client.get_plain_text_body", lambda service, message_id: ({}, body))
    monkeypatch.setattr("gmail_client.send_once", lambda *a, **k: sent.append(a) or True)
    monkeypatch.setattr(main, "_send_branded_or_gmail", lambda *a, **k: sent.append(a) or True)
    import gmail_client
    out = main.handle_message(None, "msg-purchased", dry_run=False, labels={})
    assert out == gmail_client.PROCESSED_LABEL
    assert sent == []
