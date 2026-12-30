"""Multi-club website requests (Dec 30 2026): nights [{date, venue}] -> one
booking per date+club in one job; split per-club copies deduped; ZOUK /
Ghostbar / Drai's split into their own request."""
from datetime import datetime, timedelta
import socket
import threading
from unittest import mock
from unittest.mock import Mock

import pytest

import gmail_client
import posh_webhook as pw
import queue_service as q
import request_plan


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('AMY_QUEUE_ENABLED', 'true')
    monkeypatch.setenv('AMY_QUEUE_API_TOKEN', 't' * 32)
    monkeypatch.setenv('AMY_QUEUE_DIR', str(tmp_path / 'queue'))
    monkeypatch.setenv('AMY_JOBS_FILE', str(tmp_path / 'jobs.json'))
    monkeypatch.setenv('AMY_PENDING_DIR', str(tmp_path / 'pending'))
    monkeypatch.setattr(socket, 'create_connection', Mock(side_effect=AssertionError('No network')))


def _days(n):
    return (datetime.now(pw.VEGAS).date() + timedelta(days=n)).isoformat()


def guest(**kw):
    p = {"source": "playmaker", "first_name": "Multi", "last_name": "Guest", "email": "multi@example.com",
         "phone": "7025550100", "city": "Las Vegas", "women": 2, "men": 1, "age_21_confirmed": True,
         "ref": "pm-multi"}
    p.update(kw)
    return p


def parsed(clean):
    return gmail_client.parse_request("m", pw.to_website_text(clean))


def pairs(clean):
    return request_plan.requested_pairs(parsed(clean))


def deliver(payloads):
    svc = mock.MagicMock()
    intake = mock.MagicMock(intake_email="intake@example.com")
    intake.dry_run = False
    intake._lock = threading.Lock()
    intake._seen = set()
    intake.service.return_value = svc
    results = []
    with mock.patch.object(gmail_client, "send_once", return_value=True), \
            mock.patch.object(pw, "notify_team_website", return_value=None), \
            mock.patch.object(q, "enabled", return_value=False):
        for p in payloads:
            results.append(pw.accept_website(intake, p, _sleep=lambda s: None))
    import base64
    from email import message_from_bytes
    texts = []
    for call in svc.users().messages().insert.call_args_list:
        raw = call.kwargs["body"]["raw"]
        texts.append(message_from_bytes(base64.urlsafe_b64decode(raw)).get_payload(decode=True).decode())
    return results, texts


def test_playmaker_multi_club_multi_night_one_job_per_pair():
    d1, d2, d3 = _days(9), _days(10), _days(11)
    p = guest(venue="XS", venues=["XS Nightclub", "Omnia Nightclub"], allVenues="XS Nightclub, Omnia Nightclub",
              date=d1, end_date=d3, notes=f"Nights: {d1}, {d2}, {d3} | Clubs: XS Nightclub, Omnia Nightclub",
              nights=[{"date": d, "venue": v} for d in (d1, d2, d3) for v in ("XS", "OMNIA")])
    clean, err = pw.validate_website(p)
    assert err is None
    raw = parsed(clean)
    assert pairs(clean) == [(v, d) for d in (d1, d2, d3) for v in ("XS Nightclub", "OMNIA Nightclub")]
    assert q.source_policy("m", raw, datetime.now(pw.VEGAS).date()) == ""
    assert pw._split_website_groups(clean) == [clean]


def test_guestlistgo_multi_club_and_sparse_pairs():
    d1, d2 = _days(5), _days(7)
    p = guest(source="guestlistgo", promoter="GuestlistGo", venue="XS", date=d1, end_date=d2,
              venues=["XS", "LIV"], nights=[{"date": d1, "venue": "XS"}, {"date": d2, "venue": "LIV"}])
    clean, err = pw.validate_website(p)
    assert err is None
    assert pairs(clean) == [("XS Nightclub", d1), ("LIV Nightclub", d2)]


def test_single_night_with_nights_and_missing_nights_unchanged():
    d = _days(4)
    clean, err = pw.validate_website(guest(venue="XS", date=d, end_date=d, nights=[{"date": d, "venue": "XS"}]))
    assert err is None and pairs(clean) == [("XS Nightclub", d)]
    old, err = pw.validate_website(guest(venue="XS", date=d, end_date=_days(5)))
    assert err is None and not old["plan"]
    assert pairs(old) == [("XS Nightclub", d), ("XS Nightclub", _days(5))]


def test_fee_flow_split_copies_make_one_request():
    d1, d2 = _days(9), _days(10)
    nights = [{"date": d, "venue": v} for d in (d1, d2) for v in ("XS Nightclub", "Omnia Nightclub")]
    copies = [guest(venue=v, date=d1, end_date=d2, nights=nights, ref=f"pm-fee-{i}")
              for i, v in enumerate(("XS Nightclub", "Omnia Nightclub"))]
    results, texts = deliver(copies)
    assert results[0] == (200, "queued")
    assert results[1] == (200, "duplicate (multi-club copy)")
    assert len(texts) == 1
    raw = gmail_client.parse_request("m", texts[0])
    assert len(request_plan.requested_pairs(raw)) == 4
    # Same ref again is still a plain duplicate; a different guest is not blocked.
    results, texts = deliver([copies[0], guest(email="other@example.com", venue="XS", date=d1, end_date=d2,
                                               nights=nights, ref="pm-fee2-0")])
    assert results[0][1].startswith("duplicate") and results[1] == (200, "queued") and len(texts) == 1


def test_split_copy_dedupe_only_for_multi_club_split_refs():
    d = _days(6)
    a = guest(venue="XS", date=d, ref="pm-abc-0", nights=[{"date": d, "venue": "XS"}])
    b = guest(venue="XS", date=d, ref="pm-abc-1", nights=[{"date": d, "venue": "XS"}])
    results, texts = deliver([a, b])
    assert len(texts) == 2  # single-club copies are separate requests, as before


def test_mixed_door_and_drais_split_into_own_requests():
    d1, d2 = _days(8), _days(9)
    p = guest(venue="XS", date=d1, end_date=d2, nights=[
        {"date": d1, "venue": "XS"}, {"date": d1, "venue": "ZOUK"},
        {"date": d2, "venue": "Drai's After Hours"}, {"date": d2, "venue": "Ghostbar"},
        {"date": d2, "venue": "OMNIA"}])
    clean, err = pw.validate_website(p)
    assert err is None
    parts = pw._split_website_groups(clean)
    assert [c["venues"] for c in parts] == [["XS", "OMNIA"], ["Drai's After Hours"], ["ZOUK"], ["Ghostbar"]]
    assert pairs(parts[0]) == [("XS Nightclub", d1), ("OMNIA Nightclub", d2)]
    today = datetime.now(pw.VEGAS).date()
    for c in parts:
        assert q.source_policy("m", parsed(c), today) in ("", q.SCOTTSDALE_REASON) or "Drai" in q.source_policy("m", parsed(c), today)
    results, texts = deliver([p])
    assert results == [(200, "queued")] and len(texts) == 4


def test_worker_books_second_planned_nightclub_same_night():
    import booking_worker as bw
    d = "2027-01-08"
    raw = {"venues": ["XS Nightclub", "OMNIA Nightclub"], "start_date": d, "end_date": d,
           "itinerary": {d: ["XS Nightclub", "OMNIA Nightclub"]}}
    xs = {"record": {"venue": "XS Nightclub", "date": d, "verified": True, "order_id": "1"}, "meta": {}}
    assert bw.Worker._planned_other_nightclub(raw, "OMNIA Nightclub", d, xs) is True
    assert bw.Worker._planned_other_nightclub(raw, "XS Nightclub", d, xs) is False
    fb = {"record": {"venue": "OMNIA Nightclub", "date": d, "verified": True, "order_id": "2"},
          "meta": {"fallback": True, "fallback_from": "XS Nightclub"}}
    assert bw.Worker._planned_other_nightclub(raw, "XS Nightclub", d, fb) is False
    no_plan = {"venues": ["XS Nightclub"], "start_date": d, "end_date": d}
    assert bw.Worker._planned_other_nightclub(no_plan, "OMNIA Nightclub", d, xs) is False
