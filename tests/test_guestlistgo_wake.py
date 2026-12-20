"""GuestlistGo wake webhook: fire on queued guestlistgo jobs, never block intake."""
import json
import threading
import urllib.error
from datetime import datetime, timedelta
from io import BytesIO

import pytest

import gmail_client
import guestlistgo_wake as wake
import posh_webhook as pw
import queue_service as q
from tests.test_posh_guestlistgo_routing import signup_raw
from tests.test_website_form import payload as website_payload

TOKEN = "t" * 32
WAKE_URL = "https://guestlistgo-wake.example/hook"
WAKE_AUTH = "Bearer test-wake-secret"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("AMY_QUEUE_ENABLED", "true")
    monkeypatch.setenv("AMY_QUEUE_API_TOKEN", TOKEN)
    monkeypatch.setenv("AMY_QUEUE_DIR", str(tmp_path / "queue"))
    monkeypatch.setenv("AMY_JOBS_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.delenv("AMYI_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("AMYI_WEBHOOK_AUTH", raising=False)
    monkeypatch.delenv("GUESTLISTGO_WAKE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("GUESTLISTGO_WAKE_WEBHOOK_AUTH", raising=False)


class FakeResp:
    def __init__(self, status=200, body=b"ok"):
        self.status = status
        self._body = body

    def read(self, _n=None):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _future_night(days=8):
    return (datetime.now(pw.VEGAS).date() + timedelta(days=days)).isoformat()


def _consent(raw):
    raw = dict(raw)
    raw.setdefault("authorization", "YES")
    raw.setdefault("submitted_at", datetime.now(pw.VEGAS).isoformat())
    raw.setdefault("male_count", raw.get("male_count") or "1")
    raw.setdefault("female_count", raw.get("female_count") or "2")
    return raw


def _posh_raw(brand="guestlistgo", order="901"):
    night = _future_night()
    raw = signup_raw("Guestlist | Marquee Night Club", night, brand=brand, order=order,
                     email="guest@example.invalid")
    return _consent(raw)


def _website_raw(source="guestlistgo", ref="gg-wake-1"):
    night = _future_night()
    clean, err = pw.validate_website(website_payload(
        source=source, date=night, email="guest@example.invalid",
        first_name="Real", last_name="Guest", ref=ref))
    assert err is None
    raw = gmail_client.parse_request("web-" + ref, pw.to_website_text(clean))
    return _consent(raw)


def _playmaker_raw():
    night = _future_night()
    return _consent(dict(
        name="Playmaker Guest", first_name="Playmaker", last_name="Guest",
        email="guest@example.invalid", start_date=night, end_date=night,
        venues=["Marquee Nightclub"], male_count="1", female_count="2",
        source="Posh", source_message_id="pm-1", authorization="YES",
        submitted_at=datetime.now(pw.VEGAS).isoformat(), brand="playmaker"))


def _capture_posts(monkeypatch, status=200, error=None):
    calls = []

    def opener(req, timeout=10):
        calls.append({
            "url": req.full_url,
            "method": req.get_method(),
            "headers": {k.lower(): v for k, v in req.header_items()},
            "body": json.loads(req.data.decode()),
            "timeout": timeout,
        })
        if error:
            raise error
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "err", hdrs=None, fp=BytesIO(b"no"))
        return FakeResp(status)

    monkeypatch.setattr(wake.urllib.request, "urlopen", opener)
    # Run the daemon thread inline so tests can assert the POST happened.
    real_thread = threading.Thread

    class Inline(real_thread):
        def start(self):
            self.run()

    monkeypatch.setattr(wake.threading, "Thread", Inline)
    return calls


def test_wake_fires_on_guestlistgo_posh_job(monkeypatch):
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_URL", WAKE_URL)
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_AUTH", WAKE_AUTH)
    calls = _capture_posts(monkeypatch)
    raw = _posh_raw()
    assert raw["brand"] == "guestlistgo"
    row = q.enqueue("posh-gg-1", raw)
    assert row["state"] == "queued"
    assert len(calls) == 1
    assert calls[0]["method"] == "POST"
    assert calls[0]["headers"]["authorization"] == WAKE_AUTH
    body = calls[0]["body"]
    assert body["ref"] == "posh-gg-1"
    assert body["brand"] == "guestlistgo"
    assert "Marquee" in body["venue"]
    assert body["source"] == "guestlistgo"
    assert "email" not in body and "name" not in body


def test_wake_fires_on_guestlistgo_website_job(monkeypatch):
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_URL", WAKE_URL)
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_AUTH", WAKE_AUTH)
    calls = _capture_posts(monkeypatch)
    raw = _website_raw()
    assert raw["source"] == "guestlistgo"
    row = q.enqueue("web-gg-1", raw)
    assert row["state"] == "queued"
    assert len(calls) == 1
    assert calls[0]["body"]["ref"] == "web-gg-1"
    assert calls[0]["body"]["brand"] == "guestlistgo"
    assert calls[0]["body"]["source"] == "guestlistgo"


def test_wake_does_not_fire_for_playmaker_posh_or_website(monkeypatch):
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_URL", WAKE_URL)
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_AUTH", WAKE_AUTH)
    calls = _capture_posts(monkeypatch)
    posh_row = q.enqueue("posh-pm-1", _posh_raw(brand="playmaker", order="902"))
    web_row = q.enqueue("web-pm-1", _website_raw(source="playmaker", ref="pm-wake-1"))
    plain = q.enqueue("plain-pm-1", _playmaker_raw())
    assert posh_row["state"] == "queued"
    assert web_row["state"] in ("queued", "manual")
    assert plain["state"] == "queued"
    assert calls == []


def test_wake_fires_for_tao_posh_and_skips_drais_xs_liv(monkeypatch):
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_URL", WAKE_URL)
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_AUTH", WAKE_AUTH)
    calls = _capture_posts(monkeypatch)
    night = _future_night()
    tao = _consent(signup_raw("Guestlist | TAO NC", night, order="910"))
    beach = _consent(signup_raw("TAO Beach", night, order="911", email="beach@example.invalid"))
    dayclub = _consent(signup_raw("Marquee Dayclub", night, order="912", email="day@example.invalid"))
    omnia = _consent(signup_raw("OMNIA Nightclub", night, order="913", email="om@example.invalid"))
    hak = _consent(signup_raw("Hakkasan Fridays", night, order="914", email="hak@example.invalid"))
    drais = _consent(signup_raw("Drai's After Hours", night, order="915", email="drais@example.invalid"))
    xs = _consent(signup_raw("XS Nightclub", night, order="916", email="xs@example.invalid"))
    liv = _consent(signup_raw("Guestlist | LIV Night Club", night, order="917", email="liv@example.invalid"))
    unknown = _consent(signup_raw("Unknown Club Night", night, order="918", email="unk@example.invalid"))
    for ref, raw in (("tao", tao), ("beach", beach), ("day", dayclub), ("omnia", omnia), ("hak", hak)):
        assert raw["brand"] == "guestlistgo", ref
        assert q.enqueue("wake-" + ref, raw)["state"] == "queued"
    for ref, raw in (("drais", drais), ("xs", xs), ("liv", liv), ("unk", unknown)):
        assert raw["brand"] == "playmaker", ref
        assert q.enqueue("wake-" + ref, raw)["state"] in ("queued", "manual")
    assert [c["body"]["ref"] for c in calls] == ["wake-tao", "wake-beach", "wake-day", "wake-omnia", "wake-hak"]
    assert all(c["body"]["brand"] == "guestlistgo" for c in calls)


def test_wake_unset_url_is_noop_and_enqueue_succeeds(monkeypatch):
    calls = _capture_posts(monkeypatch)
    row = q.enqueue("posh-gg-unset", _posh_raw(order="903"))
    assert row["state"] == "queued"
    assert calls == []
    assert wake.notify_queued("x", {"source": "guestlistgo"}, wait=True) is False


def test_wake_remote_error_does_not_fail_enqueue(monkeypatch):
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_URL", WAKE_URL)
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_AUTH", WAKE_AUTH)
    calls = _capture_posts(monkeypatch, error=TimeoutError("slow"))
    row = q.enqueue("posh-gg-err", _posh_raw(order="904"))
    assert row["state"] == "queued"
    assert q.store().get("posh-gg-err")["state"] == "queued"
    assert len(calls) == 1


def test_wake_http_error_does_not_fail_enqueue(monkeypatch):
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_URL", WAKE_URL)
    calls = _capture_posts(monkeypatch, status=503)
    row = q.enqueue("web-gg-err", _website_raw(ref="gg-wake-err"))
    assert row["state"] == "queued"
    assert len(calls) == 1


def test_wake_auth_header_accepts_full_authorization_line(monkeypatch):
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_URL", WAKE_URL)
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_AUTH", "Authorization: Bearer test-wake-secret")
    calls = _capture_posts(monkeypatch)
    assert wake.notify_queued("r1", {"source": "guestlistgo", "venues": ["OMNIA Nightclub"]},
                              wait=True) is True
    assert calls[0]["headers"]["authorization"] == "Bearer test-wake-secret"


def test_duplicate_enqueue_does_not_wake_again(monkeypatch):
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_URL", WAKE_URL)
    calls = _capture_posts(monkeypatch)
    raw = _posh_raw(order="905")
    q.enqueue("posh-gg-dup", raw)
    q.enqueue("posh-gg-dup", raw)
    assert len(calls) == 1


def test_notify_never_logs_url_or_auth(monkeypatch, caplog):
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_URL", WAKE_URL)
    monkeypatch.setenv("GUESTLISTGO_WAKE_WEBHOOK_AUTH", WAKE_AUTH)
    _capture_posts(monkeypatch, error=RuntimeError("boom"))
    with caplog.at_level("INFO"):
        wake.notify_queued("r2", {"source": "guestlistgo"}, wait=True)
    text = caplog.text
    assert WAKE_URL not in text
    assert WAKE_AUTH not in text
    assert "test-wake-secret" not in text
