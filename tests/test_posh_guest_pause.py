"""PAUSE_POSH_GUEST_EMAILS pauses Posh guest confirmations and follow-ups only.

Bookings, team@ mail, and website/direct guests stay on. A confirmation
skipped while the switch is on is not sent after it is turned off.
"""
import os
from datetime import date, datetime
from unittest import mock

import pytest

import booking_worker as bw
import gmail_client
import main
import posh_guest_pause as pause
import queue_service as q
import tao_portal
from tests.test_booking_worker import NOW, FakeTao, isolated, make, raw  # noqa: F401

TEAM = "team@playmakerentertainment.com"
GUEST = "guest@example.invalid"
POSH_TEXT = (os.path.dirname(__file__) + "/fixtures/posh_signup.txt")


def _advance(api, worker, hours=1):
    api.now += 3600 * hours
    worker.now = lambda: api.now


def _tos(api):
    return [p["to"] for p in api.sent]


def test_switch_is_off_unless_truthy(monkeypatch):
    monkeypatch.delenv(pause.ENV, raising=False)
    assert pause.enabled() is False
    for value in ("", "0", "false", "no", "off", "FALSE", "maybe"):
        monkeypatch.setenv(pause.ENV, value)
        assert pause.enabled() is False
    for value in ("1", "true", "yes", "on", "TRUE", "Yes", "ON"):
        monkeypatch.setenv(pause.ENV, value)
        assert pause.enabled() is True


def test_is_posh_matches_source_or_order_number_only():
    assert pause.is_posh({"source": "Posh"})
    assert pause.is_posh({"source": "posh", "email": "a@b.com"})
    assert pause.is_posh({"posh": {"order_number": "1001"}})
    assert not pause.is_posh({"source": "website"})
    assert not pause.is_posh({"source": "playmaker", "form_ref": "pm-1"})
    assert not pause.is_posh({"source": "direct"})
    assert not pause.is_posh({"posh": {}})
    assert not pause.is_posh(None)
    assert pause.source_for({"source": "Posh"}) == "posh"
    assert pause.source_for({"source": "website"}) == "website"
    assert pause.source_for({"form_ref": "pm-9"}) == "direct"


def test_paused_posh_books_and_emails_team_only(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    s, api, worker = make(tmp_path)
    s.enqueue("a", raw(), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert worker.tao.submits  # the guest list is still submitted
    assert _tos(api) == [TEAM]
    assert api.sent[0]["source"] == "posh"
    assert "Signed up:" in api.sent[0]["subject"]
    evidence = s.get("a")["metadata"]["evidence"]
    assert evidence.get("posh_guest_email_paused") is True
    assert {r["kind"] for r in evidence["email_receipts"]} == {"team"}
    assert evidence["bookings"][0]["order_id"]


def test_paused_website_guest_still_gets_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "on")
    s, api, worker = make(tmp_path)
    s.enqueue("w", raw(source="website"), NOW)
    assert worker.run_once()["status"] == "done"
    assert _tos(api) == [GUEST, TEAM]
    assert {p["source"] for p in api.sent} == {"website"}
    evidence = s.get("w")["metadata"]["evidence"]
    assert "posh_guest_email_paused" not in evidence
    assert {r["kind"] for r in evidence["email_receipts"]} == {"guest", "team"}


def test_unpaused_posh_guest_confirmation_returns_and_is_tagged(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "false")
    s, api, worker = make(tmp_path)
    s.enqueue("a", raw(), NOW)
    assert worker.run_once()["status"] == "done"
    assert _tos(api) == [GUEST, TEAM]
    assert {p["source"] for p in api.sent} == {"posh"}
    assert "posh_guest_email_paused" not in s.get("a")["metadata"]["evidence"]


def test_skipped_posh_confirmation_is_not_back_sent(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "1")
    s, api, worker = make(tmp_path)
    s.enqueue("a", raw(), NOW)
    assert worker.run_once()["status"] == "done"
    assert _tos(api) == [TEAM]
    monkeypatch.setenv(pause.ENV, "false")
    job = s.get("a")
    bookings = [{"record": b, "meta": {}} for b in job["metadata"]["evidence"]["bookings"]]
    receipts = worker._send_emails(job, "a", "token", job["raw"], bookings)
    assert [r["kind"] for r in receipts] == ["team"]
    assert _tos(api) == [TEAM]


def test_paused_drais_zouk_and_ghostbar_keep_team_email(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "yes")
    cases = [
        ("d", {"venues": ["Drai's"], "start_date": "2026-11-26", "end_date": "2026-11-26"}),
        ("z", {"venues": ["ZOUK Nightclub"], "start_date": "2026-11-27", "end_date": "2026-11-27"}),
        ("g", {"venues": ["Ghostbar"], "start_date": "2026-11-27", "end_date": "2026-11-27"}),
    ]
    for ref, fields in cases:
        s, api, worker = make(tmp_path)
        s.enqueue(ref, raw(**fields), NOW)
        result = worker.run_once()
        assert result["status"] == "done", (ref, result)
        assert _tos(api) == [TEAM], ref
        assert api.sent[0]["source"] == "posh"
        evidence = s.get(ref)["metadata"]["evidence"]
        assert evidence.get("posh_guest_email_paused") is True
        assert {r["kind"] for r in evidence["email_receipts"]} == {"team"}
        assert evidence["bookings"][0]["system"] == "email_only"


def test_paused_tickets_only_completes_with_team_notice(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    s, api, worker = make(tmp_path, tao=FakeTao(posted=True))
    s.enqueue("t", raw(start_date="2026-12-25", end_date="2026-12-25", venues=["OMNIA Nightclub"]), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert worker.tao.submits == []
    assert _tos(api) == [TEAM]
    assert api.sent[0]["source"] == "posh"
    evidence = s.get("t")["metadata"]["evidence"]
    assert evidence.get("posh_guest_email_paused") is True
    assert evidence["bookings"] == []
    assert {r["kind"] for r in evidence["email_receipts"]} == {"team"}


def test_paused_website_tickets_only_still_emails_the_guest(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    s, api, worker = make(tmp_path, tao=FakeTao(posted=True))
    s.enqueue("t", raw(source="website", start_date="2026-12-25", end_date="2026-12-25",
                       venues=["OMNIA Nightclub"]), NOW)
    assert worker.run_once()["status"] == "done"
    assert _tos(api) == [GUEST]
    assert api.sent[0]["source"] == "website"


def test_paused_posh_hold_is_not_sent_and_stays_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    tao = FakeTao(posted=False)
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("h", raw(venues=["Hakkasan Nightclub"]), NOW)
    assert worker.run_once()["status"] == "retry"
    assert api.sent == []
    assert worker.tao.submits == []
    marker = s.get("h")["metadata"]["progress"]["hold_notified"]
    assert marker["via"] == "paused" and marker.get("skipped") is True
    monkeypatch.setenv(pause.ENV, "false")
    _advance(api, worker)
    assert worker.run_once()["status"] == "retry"
    assert api.sent == []  # the hold notice skipped during the pause stays skipped
    tao.posted_value = True
    _advance(api, worker)
    assert worker.run_once()["status"] == "done"
    assert GUEST in _tos(api) and TEAM in _tos(api)


def test_paused_website_hold_still_sends(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    s, api, worker = make(tmp_path, tao=FakeTao(posted=False))
    s.enqueue("h", raw(source="website", venues=["Hakkasan Nightclub"]), NOW)
    assert worker.run_once()["status"] == "retry"
    assert _tos(api) == [GUEST]
    assert "on hold" in api.sent[0]["subject"]
    assert api.sent[0]["source"] == "website"


def test_paused_posh_correction_email_is_not_sent(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "on")
    s, api, worker = make(tmp_path)
    s.enqueue("c", raw(name="🔥", first_name="🔥", last_name=""), NOW)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert api.sent == []
    assert worker.tao.submits == []
    assert "paused" in (s.get("c")["reason"] or "")
    monkeypatch.delenv(pause.ENV, raising=False)
    _advance(api, worker, hours=7)  # awaiting-customer recheck is 6 hours
    assert worker.run_once()["status"] == "retry"
    assert api.sent == []  # skipped correction is not back-sent


def test_paused_website_correction_email_still_sends(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "on")
    s, api, worker = make(tmp_path)
    s.enqueue("c", raw(source="website", name="🔥", first_name="🔥", last_name=""), NOW)
    assert worker.run_once()["status"] == "retry"
    assert _tos(api) == [GUEST]
    assert api.sent[0]["source"] == "website"
    assert worker.tao.submits == []


def _posh_job(**kw):
    base = dict(name="Mock Guest", email=GUEST, venues=["Marquee Nightclub"],
                start_date="2026-11-25", end_date="2026-11-25", male_count=1, female_count=2,
                authorization="YES", submitted_at="2026-11-10T12:00:00-07:00", source="Posh",
                posh={"order_number": "1001"})
    base.update(kw)
    return base


def _booked(venue="Marquee Nightclub", night="2026-11-25", order="ORDER-1", system=None):
    rec = {"verified": True, "venue": venue, "date": night, "order_id": order,
           "party": {"male_count": 1, "female_count": 2}}
    if system:
        rec["system"] = system
        if system == "email_only":
            rec.pop("order_id")
    return rec


def _evidence(*records, receipts, tickets_only=False, paused=False):
    evidence = {"verified": True, "bookings": list(records), "email_receipts": receipts}
    if tickets_only:
        evidence["tickets_only"] = [{"date": "2026-12-25", "requested_venue": "OMNIA Nightclub"}]
    if paused:
        evidence["posh_guest_email_paused"] = True
    return {"evidence": evidence}


def test_completion_accepts_paused_posh_without_a_guest_receipt(monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    team = [{"kind": "team", "id": "T"}]
    guest = [{"kind": "guest", "id": "G"}, {"kind": "team", "id": "T"}]
    q.validate_completion(_posh_job(), _evidence(_booked(), receipts=team, paused=True))
    q.validate_completion(_posh_job(), _evidence(_booked(), receipts=team))  # env alone is enough
    q.validate_completion(
        _posh_job(venues=["Drai's"], start_date="2026-11-26", end_date="2026-11-26"),
        _evidence(_booked("Drai's", "2026-11-26", system="email_only"), receipts=team, paused=True))
    q.validate_completion(
        _posh_job(venues=["ZOUK Nightclub"], start_date="2026-11-27", end_date="2026-11-27"),
        _evidence(_booked("ZOUK Nightclub", "2026-11-27", system="email_only"), receipts=team, paused=True))
    q.validate_completion(
        _posh_job(venues=["Ghostbar"], start_date="2026-11-27", end_date="2026-11-27"),
        _evidence(_booked("Ghostbar", "2026-11-27", system="email_only"), receipts=team, paused=True))
    q.validate_completion(
        _posh_job(venues=["OMNIA Nightclub"], start_date="2026-12-25", end_date="2026-12-25"),
        _evidence(receipts=team, tickets_only=True, paused=True))
    q.validate_completion(
        _posh_job(venues=["OMNIA Nightclub"], start_date="2026-12-25", end_date="2026-12-25"),
        _evidence(receipts=[], tickets_only=True, paused=True))
    # Turning the switch off does not reject a job that already skipped the guest email.
    monkeypatch.setenv(pause.ENV, "false")
    q.validate_completion(_posh_job(), _evidence(_booked(), receipts=team, paused=True))
    # A normal Posh completion still needs both receipts when nothing was paused.
    with pytest.raises(q.Conflict, match="guest and team"):
        q.validate_completion(_posh_job(), _evidence(_booked(), receipts=team))
    # Website guests are unchanged, even while the Posh pause is on.
    monkeypatch.setenv(pause.ENV, "true")
    website = _posh_job(source="website", posh={})
    with pytest.raises(q.Conflict, match="guest and team"):
        q.validate_completion(website, _evidence(_booked(), receipts=team, paused=True))
    q.validate_completion(website, _evidence(_booked(), receipts=guest))


def _capture_scottsdale(raw_job):
    sent = []

    def send(service, message_id, to, subject, text, html, dedupe_query=None, source=None):
        sent.append({"to": to, "subject": subject, "text": text, "source": source})
        return True

    with mock.patch.object(main, "_posh_order_already_confirmed", return_value=False), \
         mock.patch.object(main, "_send_branded_or_gmail", side_effect=send):
        label = main.handle_scottsdale_request(mock.MagicMock(), "m1", raw_job, dry_run=False)
    return label, sent


def test_scottsdale_posh_pause_sends_team_only_and_website_still_sends_both(monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    posh_raw = {"source": "Posh", "email": "jane.sample@example.com", "name": "Jane Sample",
                "first_name": "Jane", "last_name": "Sample", "venues": ["Almost Famous"],
                "start_date": "2026-10-16", "end_date": "2026-10-16", "female_count": 1, "male_count": 0,
                "posh": {"order_number": "1001", "event_name": "Almost Famous Guestlist"}}
    label, sent = _capture_scottsdale(posh_raw)
    assert label == gmail_client.PROCESSED_LABEL
    assert [m["to"] for m in sent] == [TEAM]
    assert sent[0]["subject"].startswith("Signed up:")
    assert "No guest email was sent" in sent[0]["text"]
    assert "SEND FAILED" not in sent[0]["subject"]
    assert sent[0]["source"] == "posh"
    site = dict(posh_raw, source="website", posh={})
    label, sent = _capture_scottsdale(site)
    assert label == gmail_client.PROCESSED_LABEL
    assert [m["to"] for m in sent] == ["jane.sample@example.com", TEAM]
    assert sent[0]["source"] == "website"
    assert sent[1]["subject"].startswith("Signed up:")


def test_concierge_and_legacy_posh_confirmations_pause(monkeypatch):
    monkeypatch.setenv(pause.ENV, "yes")
    monkeypatch.setenv("AMY_QUEUE_ENABLED", "")
    monkeypatch.setenv("AMY_CONCIERGE", "true")
    monkeypatch.setenv("AMY_GUEST_CONFIRMATION", "true")
    monkeypatch.setenv("POSH_CONSENT_ON_FILE", "true")
    monkeypatch.setenv("AMY_SEND_LINKS", "")
    monkeypatch.setenv("AMY_MANUAL_BOOKING", "")
    body = open(POSH_TEXT).read()
    sent = []
    with mock.patch.object(gmail_client, "get_plain_text_body", return_value=({}, body)), \
         mock.patch.object(gmail_client, "posh_order_already_handled", return_value=False), \
         mock.patch.object(gmail_client, "send_once", side_effect=lambda *a, **k: sent.append(a) or True), \
         mock.patch.object(tao_portal, "catalog_snapshot", return_value={}), \
         mock.patch.object(main, "datetime") as dt:
        dt.now.return_value = datetime(2026, 10, 1, 12, 0)
        label = main.handle_message(mock.MagicMock(), "m1", dry_run=False, labels={})
    assert label == gmail_client.PROCESSED_LABEL
    assert sent
    assert all(call[2] != "jane.sample@example.com" for call in sent)
    assert any(call[2] == TEAM for call in sent)

    sent.clear()
    monkeypatch.setenv("AMY_CONCIERGE", "")
    confirmation = {"subject": "You're on the list", "body": "Hi Jane"}
    request = {"email": "jane.sample@example.com", "first_name": "Jane", "last_name": "Sample"}
    labels = {gmail_client.PROCESSING_LABEL: "Lab"}
    with mock.patch.object(gmail_client, "get_plain_text_body", return_value=({}, body)), \
         mock.patch.object(gmail_client, "posh_order_already_handled", return_value=False), \
         mock.patch.object(gmail_client, "set_labels", return_value=None), \
         mock.patch.object(gmail_client, "send_once", side_effect=lambda *a, **k: sent.append(a) or True), \
         mock.patch.object(main, "process_one_request", return_value={
             "status": "booked", "request": request, "confirmation_email": confirmation}):
        label = main.handle_message(mock.MagicMock(), "m2", dry_run=False, labels=labels)
    assert label == gmail_client.PROCESSED_LABEL
    assert sent == []

    monkeypatch.setenv(pause.ENV, "false")
    with mock.patch.object(gmail_client, "get_plain_text_body", return_value=({}, body)), \
         mock.patch.object(gmail_client, "posh_order_already_handled", return_value=False), \
         mock.patch.object(gmail_client, "set_labels", return_value=None), \
         mock.patch.object(gmail_client, "send_once", side_effect=lambda *a, **k: sent.append(a) or True), \
         mock.patch.object(main, "process_one_request", return_value={
             "status": "booked", "request": request, "confirmation_email": confirmation}):
        main.handle_message(mock.MagicMock(), "m3", dry_run=False, labels=labels)
    assert any(call[2] == "jane.sample@example.com" for call in sent)


def test_signup_links_pause_keeps_the_team_copy(monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    sent = []
    job = raw()
    with mock.patch.object(gmail_client, "send_once", side_effect=lambda *a, **k: sent.append(a) or True), \
         mock.patch.object(tao_portal, "catalog_snapshot", return_value={}), \
         mock.patch.object(main, "datetime") as dt:
        dt.now.return_value = datetime(2026, 11, 1, 12, 0)
        label = main.send_signup_links(mock.MagicMock(), "m-links", job, dry_run=False)
    assert label == gmail_client.PROCESSED_LABEL
    assert sent and all(call[2] != GUEST for call in sent)
    assert any(call[2] == TEAM for call in sent)
    sent.clear()
    job = raw(source="website")
    with mock.patch.object(gmail_client, "send_once", side_effect=lambda *a, **k: sent.append(a) or True), \
         mock.patch.object(tao_portal, "catalog_snapshot", return_value={}), \
         mock.patch.object(main, "datetime") as dt:
        dt.now.return_value = datetime(2026, 11, 1, 12, 0)
        main.send_signup_links(mock.MagicMock(), "m-links-web", job, dry_run=False)
    assert any(call[2] == GUEST for call in sent)


def _follow(confs, today):
    sent = []
    with mock.patch.object(gmail_client, "recent_confirmations", return_value=confs), \
         mock.patch.object(gmail_client, "has_opted_out", return_value=False), \
         mock.patch.object(gmail_client, "send_once",
                           side_effect=lambda s, mid, to, *a, **k: sent.append(to) or True):
        main.send_follow_ups(None, "live", None, today=today)
    return sent


def test_followups_skip_posh_including_already_sent_and_keep_website(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    store = q.store()
    store.enqueue("p", raw(email="mia@example.com", start_date="2026-10-01", end_date="2026-10-01"), NOW)
    store.enqueue("w", raw(source="website", email="sam@example.com",
                           start_date="2026-10-01", end_date="2026-10-01"), NOW)
    store.enqueue("both-p", raw(email="both@example.com", start_date="2026-10-01", end_date="2026-10-01"), NOW)
    store.enqueue("both-w", raw(source="website", email="both@example.com",
                                start_date="2026-10-01", end_date="2026-10-01"), NOW)
    night = date(2026, 10, 1)
    confs = [
        {"id": "1", "to": "Mia <mia@example.com>", "first_name": "Mia",
         "venues": ["Marquee Nightclub"], "last_night": night},
        {"id": "2", "to": "Sam <sam@example.com>", "first_name": "Sam",
         "venues": ["Marquee Nightclub"], "last_night": night},
        {"id": "3", "to": "Pat <pat@example.com>", "first_name": "Pat",
         "venues": [], "last_night": night, "source": "website"},
        {"id": "4", "to": "Tagged <tagged@example.com>", "first_name": "T",
         "venues": [], "last_night": date(2026, 10, 2), "source": "posh"},
        {"id": "5", "to": "Both <both@example.com>", "first_name": "B",
         "venues": [], "last_night": night, "source": "website"},
    ]
    sent = _follow(confs, date(2026, 10, 9))
    assert sent == ["sam@example.com", "pat@example.com", "both@example.com"]
    monkeypatch.setenv(pause.ENV, "false")
    sent = _follow(confs, date(2026, 10, 9))
    assert sent == ["mia@example.com", "sam@example.com", "pat@example.com",
                    "tagged@example.com", "both@example.com"]


def test_branded_log_records_source_for_later_followups(monkeypatch):
    monkeypatch.setenv(pause.ENV, "true")
    gmail_client.record_branded_sent(
        "logged-posh@example.com",
        "You're on the Playmaker Entertainment guest list for November 25",
        "Hi Pat,\n\nWednesday, November 25 - Marquee Nightclub\n",
        message_id="m-posh", source="posh")
    gmail_client.record_branded_sent(
        "logged-web@example.com",
        "You're on the Playmaker Entertainment guest list for November 25",
        "Hi Ada,\n\nWednesday, November 25 - Marquee Nightclub\n",
        message_id="m-web", source="website")
    svc = mock.MagicMock()
    svc.users().messages().list().execute.return_value = {"messages": []}
    found = {pause.address_of(item["to"]): item
             for item in gmail_client.recent_confirmations(svc)
             if pause.address_of(item["to"]) in {"logged-posh@example.com", "logged-web@example.com"}}
    assert found["logged-posh@example.com"]["source"] == "posh"
    assert found["logged-web@example.com"]["source"] == "website"
    kept = pause.without_posh_followups(list(found.values()), coverage={})
    assert [pause.address_of(item["to"]) for item in kept] == ["logged-web@example.com"]


def test_gmail_confirmation_body_marks_posh_order():
    body = "Hi Mia,\n\nSaturday, October 10 — Almost Famous\n\nPosh order: 1001\n"
    with mock.patch.object(gmail_client, "get_plain_text_body", return_value=({}, body)):
        svc = mock.MagicMock()
        svc.users().messages().list().execute.return_value = {"messages": [{"id": "a"}]}
        svc.users().messages().get().execute.return_value = {
            "internalDate": "1791500000000",
            "payload": {"headers": [{"name": "To", "value": "Mia <mia@example.com>"},
                                    {"name": "Subject", "value": "You're on the list: Almost Famous"}]}}
        item = gmail_client.recent_confirmations(svc)[0]
    assert item["source"] == "posh" and item["posh"] is True


def test_send_branded_gmail_records_explicit_source(monkeypatch):
    import posh_webhook as pw
    pw._branded_times.clear()
    recorded = []
    real = gmail_client.record_branded_sent

    def spy(*args, **kwargs):
        recorded.append(kwargs.get("source"))
        return real(*args, **kwargs)

    g = mock.MagicMock()
    g.users().messages().list().execute.return_value = {}
    g.users().messages().send().execute.return_value = {"id": "gm1"}
    payload = {"to": "guest@example.com", "subject": "You're on the list",
               "html": "<p>Hi</p>", "text": "Hi Pat", "source": "posh"}
    with mock.patch.object(pw, "zoho_configured", return_value=False), \
         mock.patch.object(gmail_client, "record_branded_sent", side_effect=spy):
        code, res = pw.send_branded(g, payload)
    assert code == 200 and res["via"] == "gmail"
    assert recorded == ["posh"]
