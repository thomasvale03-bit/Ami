"""Tests for Riot House / El Hefe MrBlack queueing and PC worker execution."""
from datetime import timedelta
from unittest.mock import Mock

import pytest

import booking_worker as bw
import main
import mrblack
import queue_service as q
import venue_group
import worker_monitor
from config import rules

AUTH = {"Authorization": "Bearer " + "t" * 32}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.delenv("AMYI_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("AMY_QUEUE_ENABLED", "true")
    monkeypatch.setenv("AMY_QUEUE_API_TOKEN", "t" * 32)
    monkeypatch.setenv("AMY_QUEUE_DIR", str(tmp_path / "queue"))
    monkeypatch.setenv("AMY_JOBS_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("AMY_QUEUE_WORKER_CLAIMS", "true")


def night():
    return (q.booking_today() + timedelta(days=1)).isoformat()


def mrblack_raw(venue="El Hefe", name="Aman Nijjar", email="aman@example.invalid",
                phone="602-555-0199", female=0, male=4):
    d = night()
    first, last = name.split(" ", 1)
    return {
        "name": name,
        "first_name": first,
        "last_name": last,
        "email": email,
        "phone": phone,
        "venues": [venue],
        "start_date": d,
        "end_date": d,
        "female_count": female,
        "male_count": male,
        "authorization": "YES",
        "submitted_at": "2026-12-31T19:10:00-07:00",
        "source": "Posh",
        "posh": {"order_number": "301220310", "event_name": f"{venue} NYE"},
    }


def test_is_mrblack_venue():
    assert rules.is_mrblack_venue("El Hefe")
    assert rules.is_mrblack_venue("Riot House")
    assert rules.is_mrblack_venue("Riot House Scottsdale")
    assert rules.is_mrblack_venue("El Hefe NYE")
    assert not rules.is_mrblack_venue("Almost Famous")
    assert not rules.is_mrblack_venue("Cake Nightclub")
    assert not rules.is_mrblack_venue("Maya Dayclub")
    assert not rules.is_mrblack_venue("OMNIA Nightclub")


def test_queue_accepts_mrblack_venues_in_other_lane():
    raw_hefe = mrblack_raw("El Hefe")
    raw_riot = mrblack_raw("Riot House", name="Camryn Mayhew", female=2, male=0)
    raw_af = mrblack_raw("Almost Famous", name="AF Guest", female=1, male=1)

    row_h = q.enqueue("ref-hefe", raw_hefe)
    row_r = q.enqueue("ref-riot", raw_riot)
    row_af = q.enqueue("ref-af", raw_af)

    assert row_h["state"] == "queued"
    assert row_r["state"] == "queued"
    assert row_af["state"] == "manual"
    assert row_af["reason"] == q.SCOTTSDALE_REASON

    assert venue_group.job_group(raw_hefe) == "other"
    assert venue_group.job_group(raw_riot) == "other"


def test_handle_scottsdale_request_enqueues_mrblack_and_sends_emails(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "_posh_order_already_confirmed", lambda *a, **k: False)
    monkeypatch.setattr(main, "_send_branded_or_gmail", lambda *a, **k: sent.append(a) or "msg-1")

    raw = mrblack_raw("Riot House", name="Sope FA", female=0, male=3)
    label = main.handle_scottsdale_request(Mock(), "ref-riot-1", raw, dry_run=False)
    assert label == main.gmail_client.PROCESSED_LABEL
    assert len(sent) == 2  # guest confirmation + team summary

    row = q.store().get("ref-riot-1")
    assert row is not None
    assert row["state"] == "queued"
    assert row["raw"]["venues"] == ["Riot House"]


def test_handle_scottsdale_request_does_not_enqueue_almost_famous(monkeypatch):
    sent = []
    monkeypatch.setattr(main, "_posh_order_already_confirmed", lambda *a, **k: False)
    monkeypatch.setattr(main, "_send_branded_or_gmail", lambda *a, **k: sent.append(a) or "msg-1")

    raw = mrblack_raw("Almost Famous", name="AF Guest", female=1, male=1)
    main.handle_scottsdale_request(Mock(), "ref-af-1", raw, dry_run=False)
    assert len(sent) == 2
    assert q.store().get("ref-af-1") is None


def test_worker_monitor_does_not_silence_mrblack_manual_failure():
    job = {
        "ref": "ref-hefe-err",
        "state": "manual",
        "reason": "El Hefe 2026-12-31: MrBlack session is signed out on worker browser (port 9225)",
        "raw": mrblack_raw("El Hefe"),
    }
    assert worker_monitor.expected_hold(job) is False

    af_job = {
        "ref": "ref-af-hold",
        "state": "manual",
        "reason": q.SCOTTSDALE_REASON,
        "raw": mrblack_raw("Almost Famous"),
    }
    assert worker_monitor.expected_hold(af_job) is True


def test_mrblack_find_duplicate():
    existing = [
        {"id": 991, "status": "CONFIRMED", "guestFullName": "Aman Nijjar",
         "guestInfo": {"firstName": "Aman", "lastName": "Nijjar", "email": "aman@example.invalid", "phoneNumber": "+1 (602) 555-0199"}},
        {"id": 992, "status": "CANCELLED", "guestFullName": "Canceled Person",
         "guestInfo": {"email": "canceled@example.invalid", "phoneNumber": "4805550000"}},
    ]
    assert mrblack.find_duplicate(existing, {"email": "AMAN@EXAMPLE.INVALID"})["id"] == 991
    assert mrblack.find_duplicate(existing, {"phone": "6025550199"})["id"] == 991
    assert mrblack.find_duplicate(existing, {"name": "  aman   nijjar "})["id"] == 991
    assert mrblack.find_duplicate(existing, {"email": "canceled@example.invalid"}) is None
    assert mrblack.find_duplicate(existing, {"name": "Brand New", "email": "new@example.invalid", "phone": "4805551234"}) is None


class _LocalQueueApi:
    def __init__(self):
        self.store = q.store()
        self.sent_emails = []

    def claim(self, limit=1, venue_group=None, brand=None, exclude_brands=None):
        payload = {"limit": limit}
        if venue_group:
            payload["venue_group"] = venue_group
        return q.handle("POST", "/queue/claim", AUTH, payload, s=self.store)

    def update(self, ref, token, action, metadata=None, reason=""):
        body = {"claim_token": token, "action": action, "reason": reason}
        if metadata is not None:
            body["metadata"] = metadata
        return q.handle("POST", f"/queue/jobs/{ref}", AUTH, body, s=self.store)

    def send_branded(self, payload):
        self.sent_emails.append(payload)
        return 200, {"id": "unexpected-email"}


def test_worker_completes_mrblack_job_without_resending_emails(tmp_path):
    api = _LocalQueueApi()
    raw = mrblack_raw("El Hefe")
    q.enqueue("ref-mb-ok", raw)

    fake_mrb = Mock()
    fake_mrb.book.return_value = {
        "verified": True,
        "venue": "El Hefe",
        "date": raw["start_date"],
        "system": "mrblack",
        "order_id": "mrblack-55512",
        "event_id": 43098,
        "employer_id": 8469,
        "party": {"male_count": 4, "female_count": 0},
        "duplicate": False,
        "sms_sent": True,
    }
    ledger = bw.Ledger(tmp_path / "ledger.json")
    worker = bw.Worker(api, ledger, mode="live", mrblack=fake_mrb, alerts=False)
    res = worker.run_once()
    assert res["status"] == "done", res
    assert api.sent_emails == []  # main.py already sent branded confirmation + team summary
    row = q.store().get("ref-mb-ok")
    assert row["state"] == "done"
    fake_mrb.book.assert_called_once()


def test_worker_moves_mrblack_signed_out_to_manual_and_alerts(tmp_path):
    api = _LocalQueueApi()
    raw = mrblack_raw("Riot House", name="Camryn Mayhew", female=2, male=0)
    q.enqueue("ref-mb-out", raw)

    fake_mrb = Mock()
    fake_mrb.book.side_effect = mrblack.MrBlackError("MrBlack session is signed out", kind="signed_out")
    ledger = bw.Ledger(tmp_path / "ledger.json")
    worker = bw.Worker(api, ledger, mode="live", mrblack=fake_mrb, alerts=False)
    alerts = []
    worker._alert = lambda *a, **k: alerts.append((a, k))

    res = worker.run_once()
    assert res["status"] == "manual", res
    row = q.store().get("ref-mb-out")
    assert row["state"] == "manual"
    assert "signed out" in row["reason"]
    assert len(alerts) == 1
