"""Unbranded Posh webhooks split by venue: GuestlistGo only for TAO Group clubs.

/webhooks/posh (no brand on the Posh URL) stamps BRAND / SOURCE from the
matched venue. TAO, Marquee, OMNIA Nightclub, and Hakkasan are GuestlistGo.
Drai's, XS, LIV, and every other or unmatched venue stay Playmaker.
?brand= and /webhooks/posh/<brand> still override. guestlistgo.me website
submissions keep their own source tag.

PAUSE_POSH_GUEST_EMAILS still pauses Playmaker Posh mail for Hakkasan, TAO,
Marquee, and OMNIA. It does not pause GuestlistGo Posh mail for those clubs.
"""
import base64
import json
import urllib.error
import urllib.request
from datetime import date
from email import message_from_bytes
from email.policy import default as email_default
from unittest import mock

import pytest

import booking_worker as bw
import gmail_client
import main
import posh
import posh_guest_pause as pause
import posh_webhook as pw
import queue_service as q
import worker_brand
import worker_emails as we
from tests.test_booking_worker import NOW, TOKEN, FakeTao, make
from tests.test_guestlistgo_confirmations import FROM, _assert_lockup, _assert_no_leak
from tests.test_posh_guest_pause import TEAM, _tos
from tests.test_posh_webhook import FakeGmail

GUEST = "guest@example.invalid"
VENUE_LIST = "hakkasan,tao,marquee,omnia"
CLUBS = (
    ("Hakkasan Nightclub", "Hakkasan Fridays", "2026-11-25", None),
    ("TAO Nightclub", "Guestlist | TAO NC", "2026-11-26", None),
    ("Marquee Nightclub", "Guestlist | Marquee Night Club", "2026-11-25", None),
    ("OMNIA Nightclub", "OMNIA Nightclub", "2026-11-24", None),
)
TAO_EVENTS = (
    ("TAO Nightclub", "TAO Nightclub"),
    ("TAO Nightclub", "Guestlist | TAO NC"),
    ("TAO Beach Dayclub", "TAO Beach"),
    ("TAO Beach Dayclub", "TAO Beach Dayclub"),
    ("Marquee Nightclub", "Marquee Nightclub"),
    ("Marquee Nightclub", "Guestlist | Marquee Night Club"),
    ("Marquee Dayclub", "Marquee Dayclub"),
    ("Marquee Dayclub", "Marquee Dayclub Dome"),
    ("OMNIA Nightclub", "OMNIA Nightclub"),
    ("OMNIA Nightclub", "DESEO: OMNIA"),
    ("Hakkasan Nightclub", "Hakkasan Nightclub"),
    ("Hakkasan Nightclub", "Hakkasan Fridays"),
    ("Hakkasan Nightclub", "R&BAE | Hakkasan"),
)
PLAYMAKER_EVENTS = (
    ("Drai's", "Drai's Nightclub"),
    ("Drai's", "Drai's Beachclub"),
    ("Drai's", "Drai's After Hours"),
    ("Drai's", "Guestlist | Dria's After Hours"),
    ("XS Nightclub", "XS Nightclub"),
    ("XS Nightclub", "Guestlist | XS"),
    ("LIV Nightclub", "LIV Nightclub"),
    ("LIV Nightclub", "Guestlist | LIV Night Club"),
    ("LIV Beach", "LIV Beach"),
    ("JEWEL Nightclub", "JEWEL Nightclub"),
    ("OMNIA Dayclub", "OMNIA Dayclub"),
    ("ZOUK Nightclub", "ZOUK Nightclub"),
    (None, "Unknown Club Night"),
    (None, "Almost Famous Guestlist"),
)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("AMY_QUEUE_ENABLED", "true")
    monkeypatch.setenv("AMY_QUEUE_API_TOKEN", TOKEN)
    monkeypatch.setenv("AMY_QUEUE_DIR", str(tmp_path / "queue"))
    monkeypatch.setenv("AMY_JOBS_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("AMY_QUEUE_WORKER_CLAIMS", "true")
    monkeypatch.delenv("AMYI_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("AMYI_WEBHOOK_AUTH", raising=False)
    monkeypatch.delenv("AMYI_RAW_POSH_PING", raising=False)
    monkeypatch.delenv(pause.ENV, raising=False)
    monkeypatch.delenv(pause.GUESTLISTGO_ENV, raising=False)
    monkeypatch.delenv(pw.DEFAULT_BRAND_ENV, raising=False)
    monkeypatch.delenv("AMY_WORKER_BRAND", raising=False)
    monkeypatch.delenv("AMY_WORKER_EXCLUDE_BRANDS", raising=False)
    monkeypatch.delenv("AMY_WORKER_EXCLUDE_BRAND", raising=False)
    monkeypatch.delenv("POSH_CONSENT_ON_FILE", raising=False)


def _payload(event, night, order="77", email=GUEST):
    return {
        "type": "new_order",
        "account_first_name": "Mock",
        "account_last_name": "Guest",
        "account_email": email,
        "account_phone": "7025550100",
        "event_name": event,
        "event_id": "600000000000000000000000",
        "event_start": f"{night}T22:30:00.000Z",
        "items": [
            {"name": "Guest List - Female"},
            {"name": "Guest List - Female"},
            {"name": "Guest List - Male"},
        ],
        "date_purchased": "2026-11-01T19:00:00.000Z",
        "promo_code": "",
        "order_number": str(order),
        "tracking_link": "",
        "cancelled": False,
        "refunded": False,
        "disputed": False,
        "isInPersonOrder": False,
        "custom_fields": [],
    }


def signup_raw(event, night, brand=None, order="77", email=GUEST):
    """A parsed Posh webhook intake, the same dict the inbox loop queues.

    ``brand`` defaults to the venue split used by unbranded /webhooks/posh.
    """
    if brand is None:
        brand = pw.brand_from_posh_event(event)
    body = pw.to_signup_text(_payload(event, night, order, email), date.fromisoformat(night),
                             "event_start", brand=brand)
    raw = posh.parse_signup(f"m-{order}", body)
    raw["authorization"] = "YES"
    raw["posh"]["via"] = "webhook"
    posh.apply_intake_brand(raw, body)
    return raw


def _plain(inserted):
    msg = message_from_bytes(base64.urlsafe_b64decode(inserted["raw"]), policy=email_default)
    return msg.get_content()


def _guest_mail(api):
    mails = [p for p in api.sent if p.get("to") == GUEST]
    assert mails, [p.get("to") for p in api.sent]
    return mails[0]


def _assert_guestlistgo_mail(payload, *, capacity=True):
    assert payload["from"] == FROM
    assert payload.get("source") == "guestlistgo"
    assert "bcc" not in payload and "cc" not in payload
    _assert_lockup(payload["html"])
    if capacity:
        _assert_no_leak(payload["subject"], payload["text"], payload["html"])
    else:
        visible = we._guestlistgo_visible(payload["subject"], payload["text"], payload["html"]).lower()
        for bad in ("playmaker", "thomas vale", "tom vale", "virtual promoter"):
            assert bad not in visible, bad
        assert "playmaker-lettering" not in payload["html"].lower()


def _run(tmp_path, raw, tao=None, ref="job"):
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue(ref, raw, NOW)
    result = worker.run_once()
    return s, api, worker, result


@pytest.fixture
def posh_server(monkeypatch):
    monkeypatch.setenv("POSH_WEBHOOK_TOKEN", "tok")
    monkeypatch.setenv("POSH_WEBHOOK_SYNC", "true")
    monkeypatch.setenv("AMY_QUEUE_ENABLED", "false")
    gmail = FakeGmail()
    server = pw.serve(pw.Intake(lambda: gmail, "i@x.com", lookup=lambda *a, **k: None),
                      port=0, host="127.0.0.1")
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def post(path, payload, headers=None):
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    try:
        yield post, gmail
    finally:
        server.shutdown()
        server.server_close()


# --- webhook routing ----------------------------------------------------------

def test_unbranded_path_is_auto_and_explicit_overrides_still_parse(monkeypatch):
    assert pw.default_brand() == "playmaker"
    monkeypatch.setenv(pw.DEFAULT_BRAND_ENV, "")
    assert pw.default_brand() == "playmaker"
    monkeypatch.setenv(pw.DEFAULT_BRAND_ENV, "GuestlistGo")
    assert pw.default_brand() == "guestlistgo"
    monkeypatch.setenv(pw.DEFAULT_BRAND_ENV, "not-a-brand")
    assert pw.default_brand() == "playmaker"
    monkeypatch.setenv(pw.DEFAULT_BRAND_ENV, "playmaker")
    assert pw.default_brand() == "playmaker"
    # Venue routing ignores POSH_DEFAULT_BRAND. The bare path stays auto.
    assert pw.posh_webhook_brand("/webhooks/posh?token=tok") == pw.POSH_BRAND_AUTO
    monkeypatch.delenv(pw.DEFAULT_BRAND_ENV, raising=False)
    assert pw.posh_webhook_brand("/webhooks/posh?token=tok") == pw.POSH_BRAND_AUTO
    assert pw.posh_webhook_brand("/webhooks/posh?token=tok&brand=playmaker") == "playmaker"
    assert pw.posh_webhook_brand("/webhooks/posh?brand=GuestlistGo") == "guestlistgo"
    assert pw.posh_webhook_brand("/webhooks/posh/playmaker?token=tok") == "playmaker"
    assert pw.posh_webhook_brand("/webhooks/posh/guestlistgo") == "guestlistgo"
    # Query wins over the path alias.
    assert pw.posh_webhook_brand("/webhooks/posh/playmaker?brand=guestlistgo") == "guestlistgo"
    assert pw.posh_webhook_brand("/webhooks/posh?brand=nope") == ""
    assert pw.posh_webhook_brand("/webhooks/posh/other") == ""
    assert pw.posh_webhook_brand("/webhooks/website") is None
    monkeypatch.setenv("POSH_WEBHOOK_TOKEN", "tok")
    assert pw.token_ok("/webhooks/posh/guestlistgo?token=tok", {})
    assert pw.token_ok("/webhooks/posh?brand=playmaker", {"x-amy-token": "tok"})
    assert pw.token_ok("/webhooks/posh/playmaker", {"authorization": "Bearer tok"})
    assert not pw.token_ok("/webhooks/posh/guestlistgo?token=nope", {})


def test_venue_split_maps_tao_clubs_to_guestlistgo_and_the_rest_to_playmaker():
    for venue, event in TAO_EVENTS:
        assert posh.venue_from_event(event) == venue, event
        assert pw.brand_from_posh_event(event) == "guestlistgo", event
        assert pw.resolve_posh_brand(pw.POSH_BRAND_AUTO, {"event_name": event}) == "guestlistgo"
    for venue, event in PLAYMAKER_EVENTS:
        assert posh.venue_from_event(event) == venue, event
        assert pw.brand_from_posh_event(event) == "playmaker", event
        assert pw.resolve_posh_brand(pw.POSH_BRAND_AUTO, {"event_name": event}) == "playmaker"
    # An explicit URL brand still wins over the venue.
    assert pw.resolve_posh_brand("playmaker", {"event_name": "OMNIA Nightclub"}) == "playmaker"
    assert pw.resolve_posh_brand("guestlistgo", {"event_name": "Drai's After Hours"}) == "guestlistgo"


def test_http_venue_route_stamps_brand_and_explicit_overrides_win(posh_server):
    post, gmail = posh_server
    code, body = post("/webhooks/posh?token=tok", _payload("Guestlist | Marquee Night Club", "2026-12-27", "501"))
    assert (code, body["result"]) == (200, "queued")
    text = _plain(gmail.inserted[0])
    assert "BRAND: guestlistgo" in text
    assert "SOURCE: guestlistgo" in text
    assert pw.WEBHOOK_MARKER in text
    assert pw.is_webhook_signup(text)
    assert posh.is_posh_signup(pw.SUBJECT, text)
    parsed = posh.parse_signup("http-1", text)
    assert parsed["source"] == "guestlistgo"
    assert parsed["brand"] == "guestlistgo"
    assert parsed["hold_brand"] == "guestlistgo"
    assert parsed["venues"] == ["Marquee Nightclub"]
    assert parsed["posh"]["order_number"] == "501"
    assert worker_brand.job_brand(parsed) == "guestlistgo"
    assert we.hold_brand(parsed) == "guestlistgo"

    code, body = post("/webhooks/posh?token=tok",
                      _payload("Drai's After Hours", "2026-12-27", "511"))
    assert (code, body["result"]) == (200, "queued")
    drais = posh.parse_signup("http-drais", _plain(gmail.inserted[1]))
    assert "BRAND: playmaker" in _plain(gmail.inserted[1])
    assert "SOURCE: playmaker" in _plain(gmail.inserted[1])
    assert drais["source"] == "Posh"
    assert drais["brand"] == "playmaker"
    assert worker_brand.job_brand(drais) == "playmaker"

    code, body = post("/webhooks/posh?token=tok&brand=playmaker",
                      _payload("Guestlist | Marquee Night Club", "2026-12-27", "502"))
    assert (code, body["result"]) == (200, "queued")
    play = posh.parse_signup("http-2", _plain(gmail.inserted[2]))
    assert "BRAND: playmaker" in _plain(gmail.inserted[2])
    assert "SOURCE: playmaker" in _plain(gmail.inserted[2])
    assert play["source"] == "Posh"
    assert play["brand"] == "playmaker"
    assert play["hold_brand"] == "playmaker"
    assert worker_brand.job_brand(play) == "playmaker"

    code, body = post("/webhooks/posh/guestlistgo?token=tok",
                      _payload("Hakkasan Fridays", "2026-12-27", "503"))
    assert body["result"] == "queued"
    assert posh.parse_signup("http-3", _plain(gmail.inserted[3]))["brand"] == "guestlistgo"
    code, body = post("/webhooks/posh/playmaker?brand=guestlistgo&token=tok",
                      _payload("TAO NC", "2026-12-27", "504"))
    assert posh.parse_signup("http-4", _plain(gmail.inserted[4]))["source"] == "guestlistgo"
    code, body = post("/webhooks/posh/guestlistgo?token=tok",
                      _payload("XS Nightclub", "2026-12-27", "505"))
    assert posh.parse_signup("http-5", _plain(gmail.inserted[5]))["brand"] == "guestlistgo"
    code, body = post("/webhooks/posh?token=tok&brand=playmaker",
                      _payload("TAO Beach", "2026-12-27", "506"))
    assert posh.parse_signup("http-6", _plain(gmail.inserted[6]))["source"] == "Posh"


def test_http_keeps_token_auth_filters_and_dedupe(posh_server, monkeypatch):
    post, gmail = posh_server
    assert post("/webhooks/posh?token=bad", _payload("Marquee", "2026-12-27", "1"))[0] == 401
    assert post("/webhooks/posh/guestlistgo", _payload("Marquee", "2026-12-27", "1"),
                {"X-Amy-Token": "nope"})[0] == 401
    assert post("/webhooks/posh?token=tok&brand=nope", _payload("Marquee", "2026-12-27", "1"))[0] == 400
    assert post("/webhooks/posh/nope?token=tok", _payload("Marquee", "2026-12-27", "1"))[0] == 400
    assert gmail.inserted == []

    code, body = post("/webhooks/posh?token=tok", _payload("Marquee", "2026-12-27", "88"),
                      {"Authorization": "Bearer tok", "X-Webhook-Token": "tok"})
    assert (code, body["result"]) == (200, "queued")
    again = post("/webhooks/posh?token=tok", _payload("Marquee", "2026-12-27", "88"))
    assert again[1]["result"] == "duplicate (this run)"
    assert len(gmail.inserted) == 1
    dedupe = pw.dedupe_query(_payload("Marquee", "2026-12-27", "88"))
    assert '"Order Number: 88"' in dedupe
    assert '"600000000000000000000000"' in dedupe and GUEST in dedupe
    monkeypatch.setenv("POSH_WEBHOOK_ONLY", "true")
    assert pw.WEBHOOK_MARKER in pw.dedupe_query(_payload("Marquee", "2026-12-27", "88"))

    for flag in ("cancelled", "refunded", "disputed", "isInPersonOrder"):
        payload = _payload("Marquee", "2026-12-27", "90")
        payload[flag] = True
        code, body = post("/webhooks/posh?token=tok", payload)
        assert body["result"].startswith("ignored:"), flag
    assert len(gmail.inserted) == 1

    zap = "NEW POSH CLIENT\nName: A B\nEmail: a@b.com\nSOURCE: POSH\n"
    assert not pw.is_webhook_signup(zap)
    assert posh.parse_signup("zap", zap)["source"] == "Posh"
    assert "brand" not in posh.parse_signup("zap", zap)


def test_default_brand_env_does_not_override_venue_routing(posh_server, monkeypatch):
    post, gmail = posh_server
    monkeypatch.setenv(pw.DEFAULT_BRAND_ENV, "playmaker")
    code, body = post("/webhooks/posh?token=tok", _payload("OMNIA Nightclub", "2026-12-27", "77"))
    assert body["result"] == "queued"
    parsed = posh.parse_signup("m", _plain(gmail.inserted[0]))
    assert parsed["source"] == "guestlistgo" and parsed["brand"] == "guestlistgo"
    post("/webhooks/posh?token=tok", _payload("LIV Nightclub", "2026-12-27", "79"))
    liv = posh.parse_signup("m-liv", _plain(gmail.inserted[1]))
    assert liv["source"] == "Posh" and liv["brand"] == "playmaker"
    # An explicit guestlistgo query still wins for a Playmaker venue.
    post("/webhooks/posh?token=tok&brand=guestlistgo", _payload("LIV Nightclub", "2026-12-27", "78"))
    assert posh.parse_signup("m2", _plain(gmail.inserted[2]))["source"] == "guestlistgo"


def test_http_stamps_every_tao_variant_and_playmaker_club(posh_server):
    post, gmail = posh_server
    order = 800
    for _venue, event in TAO_EVENTS:
        order += 1
        code, body = post("/webhooks/posh?token=tok", _payload(event, "2026-12-27", str(order)))
        assert (code, body["result"]) == (200, "queued"), event
        parsed = posh.parse_signup(f"tao-{order}", _plain(gmail.inserted[-1]))
        assert parsed["brand"] == "guestlistgo", event
        assert parsed["source"] == "guestlistgo", event
        assert worker_brand.job_brand(parsed) == "guestlistgo", event
    for _venue, event in PLAYMAKER_EVENTS:
        order += 1
        code, body = post("/webhooks/posh?token=tok", _payload(event, "2026-12-27", str(order)))
        assert (code, body["result"]) == (200, "queued"), event
        parsed = posh.parse_signup(f"pm-{order}", _plain(gmail.inserted[-1]))
        assert parsed["brand"] == "playmaker", event
        assert parsed["source"] == "Posh", event
        assert worker_brand.job_brand(parsed) == "playmaker", event


# --- parse, inbox, and worker lane -------------------------------------------

def test_parse_signup_and_queue_job_are_guestlistgo(tmp_path):
    raw = signup_raw("Guestlist | Marquee Night Club", "2026-11-25", order="300")
    assert raw["source"] == "guestlistgo"
    assert raw["brand"] == "guestlistgo"
    assert raw["hold_brand"] == "guestlistgo"
    assert posh.is_posh_order(raw)
    assert worker_brand.job_brand(raw) == "guestlistgo"
    assert we.hold_brand(raw) == "guestlistgo"
    play = signup_raw("Guestlist | Marquee Night Club", "2026-11-25", brand="playmaker", order="301")
    assert play["source"] == "Posh" and worker_brand.job_brand(play) == "playmaker"
    # A brand-less webhook body stays a Playmaker Posh order.
    bare = posh.parse_signup("bare", pw.to_signup_text(
        _payload("Marquee Night Club", "2026-11-25", "302"), date(2026, 11, 25), "event_start"))
    assert bare["source"] == "Posh" and "brand" not in bare

    s = q.store()
    s.enqueue("gg", raw, NOW)
    s.enqueue("pm", play, NOW)
    assert s.get("gg")["raw"]["brand"] == "guestlistgo"
    assert s.get("gg")["raw"]["hold_brand"] == "guestlistgo"
    assert s.get("gg")["raw"]["source"] == "guestlistgo"
    code, body = q.handle("POST", "/queue/claim", {"Authorization": "Bearer " + TOKEN},
                          {"limit": 1, "exclude_brand": "guestlistgo"}, s=s, now=NOW)
    assert [j["ref"] for j in body["jobs"]] == ["pm"]
    code, body = q.handle("POST", "/queue/claim", {"Authorization": "Bearer " + TOKEN},
                          {"limit": 1, "brand": "guestlistgo"}, s=s, now=NOW)
    assert code == 200 and [j["ref"] for j in body["jobs"]] == ["gg"]
    assert s.get("pm")["state"] == "assigned" and s.get("gg")["state"] == "assigned"


def test_inbox_loop_queues_guestlistgo_fields(monkeypatch):
    monkeypatch.setenv("POSH_CONSENT_ON_FILE", "true")
    payload = _payload("Guestlist | Marquee Night Club", "2026-12-27", "610")
    body = pw.to_signup_text(payload, date(2026, 12, 27), "event_start", brand="guestlistgo")
    with mock.patch.object(gmail_client, "get_plain_text_body", return_value=({}, body)), \
            mock.patch.object(gmail_client, "get_subject", return_value=pw.SUBJECT):
        label = main.handle_message(mock.MagicMock(), "inbox-gg", dry_run=False, labels={})
    assert label == gmail_client.PROCESSED_LABEL
    row = q.store().get("inbox-gg")
    assert row["state"] == "queued", row.get("reason")
    assert row["raw"]["source"] == "guestlistgo"
    assert row["raw"]["brand"] == "guestlistgo"
    assert row["raw"]["hold_brand"] == "guestlistgo"
    assert row["raw"]["posh"]["via"] == "webhook"
    assert row["raw"]["venues"] == ["Marquee Nightclub"]
    assert worker_brand.job_brand(row["raw"]) == "guestlistgo"


def test_workers_split_posh_jobs_by_brand(tmp_path, monkeypatch):
    monkeypatch.setenv("AMY_WORKER_EXCLUDE_BRANDS", "guestlistgo")
    s, api, playmaker = make(tmp_path)
    s.enqueue("pm", signup_raw("Guestlist | Marquee Night Club", "2026-11-25",
                               brand="playmaker", order="1"), NOW)
    s.enqueue("gg", signup_raw("Guestlist | Marquee Night Club", "2026-11-25",
                               brand="guestlistgo", order="2", email="gia@example.invalid"), NOW)
    assert playmaker.run_once()["status"] == "done"
    assert s.get("pm")["state"] == "done"
    assert s.get("gg")["state"] == "queued"
    assert api.sent[0]["to"] == GUEST
    assert api.sent[0]["subject"].startswith("You're on the Playmaker Entertainment guest list")
    assert "from" not in api.sent[0]
    assert all(p.get("to") != "gia@example.invalid" for p in api.sent)

    monkeypatch.delenv("AMY_WORKER_EXCLUDE_BRANDS", raising=False)
    monkeypatch.setenv("AMY_WORKER_BRAND", "guestlistgo")
    guest_worker = bw.Worker(
        api, bw.Ledger(tmp_path / "ggw" / "ledger.json"), tao=FakeTao(), mode="live",
        evidence_dir=tmp_path / "ggw", now=lambda: NOW, sleep=lambda _s: None,
        email_wait_seconds=0, alerts=False)
    assert guest_worker.run_once()["status"] == "done"
    assert s.get("gg")["state"] == "done"
    mailed = next(p for p in api.sent if p["to"] == "gia@example.invalid")
    _assert_guestlistgo_mail(mailed)


# --- confirmations ------------------------------------------------------------

def test_guestlistgo_posh_confirmations_use_guestlistgo_branding(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, VENUE_LIST)
    cases = [
        ("vegas", "Guestlist | Marquee Night Club", "2026-11-25", None, True),
        ("tao", "Guestlist | TAO NC", "2026-11-26", None, True),
        ("beach", "TAO Beach", "2026-11-26", FakeTao(dayclubs=True), True),
        ("dayclub", "Marquee Dayclub", "2026-11-25", FakeTao(dayclubs=True), True),
        ("omnia", "OMNIA Nightclub", "2026-11-24", None, True),
        ("hak", "Hakkasan Fridays", "2026-11-25", None, True),
        ("tickets", "OMNIA Nightclub", "2026-12-25", FakeTao(posted=True), False),
        ("hold", "Hakkasan Fridays", "2026-11-25", FakeTao(posted=False), False),
    ]
    for name, event, night, tao, capacity in cases:
        raw = signup_raw(event, night, order=name)
        s, api, worker, result = _run(tmp_path, raw, tao=tao, ref=name)
        if name == "hold":
            assert result["status"] == "retry", (name, result)
        else:
            assert result["status"] == "done", (name, result)
        mail = _guest_mail(api)
        _assert_guestlistgo_mail(mail, capacity=capacity)
        assert mail["from"] == "confirmations@guestlistgo.me"
        if name != "hold":
            assert "posh_guest_email_paused" not in (s.get(name)["metadata"].get("evidence") or {})
        else:
            assert "on hold" in mail["subject"].lower()


def test_pause_list_blocks_playmaker_posh_and_still_sends_guestlistgo(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, VENUE_LIST)
    for venue, event, night, _tao in CLUBS:
        gg = signup_raw(event, night, brand="guestlistgo", order=f"g-{venue}")
        pm = signup_raw(event, night, brand="playmaker", order=f"p-{venue}")
        assert not pause.guest_suppressed(gg), venue
        assert pause.guest_suppressed(pm), venue
        assert pause.source_for(gg) == "guestlistgo"
        assert pause.source_for(pm) == "posh"

        s, api, worker, result = _run(tmp_path, gg, ref="gg-" + venue)
        assert result["status"] == "done", (venue, result)
        assert worker.tao.submits, venue
        mail = _guest_mail(api)
        _assert_guestlistgo_mail(mail)
        assert TEAM in _tos(api)
        assert venue.split()[0].lower() in (mail["text"] + mail["html"]).lower()

        s, api, worker, result = _run(tmp_path, pm, ref="pm-" + venue)
        assert result["status"] == "done", (venue, result)
        assert worker.tao.submits, venue
        assert _tos(api) == [TEAM], venue
        assert api.sent[0]["source"] == "posh"
        assert api.sent[0].get("from") != FROM
        evidence = s.get("pm-" + venue)["metadata"]["evidence"]
        assert evidence.get("posh_guest_email_paused") is True
        assert {r["kind"] for r in evidence["email_receipts"]} == {"team"}

    # A club outside the Playmaker list still sends a Playmaker confirmation.
    # LAVO is a TAO guest list (LIV books through Speakeasy, which this fake has no login for).
    lavo = signup_raw("LAVO Party Brunch", "2026-11-21", brand="playmaker", order="lavo")
    assert not pause.guest_suppressed(lavo)
    assert not pause.guest_suppressed(
        signup_raw("Guestlist | LIV Night Club", "2026-11-27", brand="playmaker", order="liv"))
    s, api, _worker, result = _run(tmp_path, lavo, ref="lavo")
    assert result["status"] == "done", result
    assert _tos(api) == [GUEST, TEAM]
    assert "Playmaker Entertainment" in api.sent[0]["subject"]
    assert "from" not in api.sent[0]
    assert "gg-logo-512.png" not in api.sent[0]["html"]


def test_guestlistgo_pause_env_is_separate_and_defaults_empty(tmp_path, monkeypatch):
    assert pause.pause_scope(pause.GUESTLISTGO_ENV) is None
    monkeypatch.setenv(pause.ENV, VENUE_LIST)
    monkeypatch.delenv(pause.GUESTLISTGO_ENV, raising=False)
    hak = signup_raw("Hakkasan Fridays", "2026-11-25", order="h")
    assert not pause.guest_suppressed(hak)
    monkeypatch.setenv(pause.GUESTLISTGO_ENV, "hakkasan")
    assert pause.guest_suppressed(hak)
    tao = signup_raw("Guestlist | TAO NC", "2026-11-26", order="t")
    assert not pause.guest_suppressed(tao)
    # The GuestlistGo list does not pause a Playmaker order, and the Playmaker
    # list does not pause a GuestlistGo order at a club only the other list names.
    play_tao = signup_raw("Guestlist | TAO NC", "2026-11-26", brand="playmaker", order="pt")
    assert pause.guest_suppressed(play_tao)
    play_liv = signup_raw("Guestlist | LIV Night Club", "2026-11-27", brand="playmaker", order="pl")
    assert not pause.guest_suppressed(play_liv)

    s, api, _worker, result = _run(tmp_path, hak, ref="hak-pause")
    assert result["status"] == "done", result
    assert _tos(api) == [TEAM]
    assert s.get("hak-pause")["metadata"]["evidence"].get("posh_guest_email_paused") is True
    s, api, _worker, result = _run(tmp_path, tao, ref="tao-send")
    assert result["status"] == "done", result
    _assert_guestlistgo_mail(_guest_mail(api))


def test_followups_skip_guestlistgo_posh_and_pause_playmaker_clubs(monkeypatch):
    monkeypatch.setenv(pause.ENV, VENUE_LIST)
    monkeypatch.setenv("NEWSLETTER_LINK_SECRET", "secret")
    monkeypatch.setenv("FOLLOW_UP_MAX_PER_CYCLE", "50")
    night = date(2026, 10, 1)

    def conf(addr, name, venues, source, subject, sender=""):
        return {"id": addr, "to": f"{name} <{addr}>", "first_name": name, "venues": venues,
                "last_night": night, "source": source, "subject": subject, "from": sender}

    confs = [
        conf("gia@example.invalid", "Gia", ["Hakkasan Nightclub"], "guestlistgo",
             "You're on the GuestlistGo guest list for October 1", FROM),
        conf("tao@example.invalid", "Tao", ["TAO Nightclub"], "guestlistgo",
             "You're on the GuestlistGo guest list for October 1", FROM),
        conf("mq@example.invalid", "Mo", ["Marquee Nightclub"], "guestlistgo",
             "You're on the GuestlistGo guest list for October 1", FROM),
        conf("om@example.invalid", "Om", ["OMNIA Nightclub"], "guestlistgo",
             "You're on the GuestlistGo guest list for October 1", FROM),
        conf("mia@example.invalid", "Mia", ["Hakkasan Nightclub"], "posh",
             "You're on the Playmaker Entertainment guest list for October 1"),
        conf("liv@example.invalid", "Liv", ["LIV Nightclub"], "posh",
             "You're on the Playmaker Entertainment guest list for October 1"),
        # Logged as posh, but the mail itself is GuestlistGo: still not a Playmaker follow-up.
        conf("old@example.invalid", "Old", ["LIV Nightclub"], "posh",
             "You're on the GuestlistGo guest list for October 1", FROM),
    ]
    sent = []
    with mock.patch.object(gmail_client, "recent_confirmations", return_value=confs), \
            mock.patch.object(gmail_client, "has_opted_out", return_value=False), \
            mock.patch.object(main, "marketing_blocked", return_value=False), \
            mock.patch.object(gmail_client, "send_once",
                              side_effect=lambda s, mid, to, *a, **k: sent.append(to) or True):
        main.send_follow_ups(None, "live", None, today=date(2026, 10, 8))
    assert sent == ["liv@example.invalid"]
    assert main._is_guestlistgo_followup(confs[0])
    assert not pause.followup_paused(confs[0], {})
    assert pause.followup_paused(confs[4], {})


def test_playmaker_worker_confirms_drais_xs_and_liv(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, VENUE_LIST)
    monkeypatch.setenv("AMY_WORKER_EXCLUDE_BRANDS", "guestlistgo")
    monkeypatch.setenv("URVENUE_PASSWORD", "x")
    monkeypatch.setenv("URVENUE_API_DISABLE", "true")
    monkeypatch.setenv("SPEAKEASY_EMAIL", "liv@example.invalid")
    monkeypatch.setenv("SPEAKEASY_PASSWORD", "x")
    from tests.test_speakeasy_liv import FakeSpeakeasy
    from tests.test_urvenue import FakeUrvenue

    drais = signup_raw("Drai's After Hours", "2026-11-26", order="drais")
    xs = signup_raw("XS Nightclub", "2026-11-27", order="xs")
    liv = signup_raw("Guestlist | LIV Night Club", "2026-11-27", order="liv")
    unknown = signup_raw("Unknown Club Night", "2026-11-27", order="unk")
    for raw in (drais, xs, liv, unknown):
        assert raw["source"] == "Posh"
        assert raw["brand"] == "playmaker"
        assert worker_brand.job_brand(raw) == "playmaker"
        assert not pause.guest_suppressed(raw)
        assert pause.source_for(raw) == "posh"

    s, api, worker = make(tmp_path, urvenue=FakeUrvenue(), speakeasy=FakeSpeakeasy())
    s.enqueue("drais", drais, NOW)
    s.enqueue("xs", xs, NOW)
    s.enqueue("liv", liv, NOW)
    s.enqueue("gg-tao", signup_raw("Guestlist | TAO NC", "2026-11-26", order="gg-tao",
                                   email="gia@example.invalid"), NOW)
    claimed = []
    for _ in range(3):
        result = worker.run_once()
        assert result["status"] == "done", result
        claimed.append(result.get("ref") or "")
    assert s.get("drais")["state"] == "done"
    assert s.get("xs")["state"] == "done"
    assert s.get("liv")["state"] == "done"
    assert s.get("gg-tao")["state"] == "queued"
    guest_mails = [p for p in api.sent if p.get("to") == GUEST]
    assert len(guest_mails) == 3
    for mail in guest_mails:
        assert mail["subject"].startswith("You're on the Playmaker Entertainment guest list") or \
            "Drai's After Hours" in mail["subject"]
        assert mail.get("from") != FROM
        assert mail.get("source") == "posh"
        assert "gg-logo-512.png" not in mail["html"]
    assert all(p.get("to") != "gia@example.invalid" for p in api.sent)


def test_guestlistgo_worker_confirms_tao_clubs_and_pause_does_not_block(tmp_path, monkeypatch):
    monkeypatch.setenv(pause.ENV, VENUE_LIST)
    monkeypatch.setenv("AMY_WORKER_BRAND", "guestlistgo")
    cases = (
        ("tao-nc", "Guestlist | TAO NC", "2026-11-26", None),
        ("tao-beach", "TAO Beach", "2026-11-26", FakeTao(dayclubs=True)),
        ("mq-nc", "Guestlist | Marquee Night Club", "2026-11-25", None),
        ("mq-day", "Marquee Dayclub", "2026-11-25", FakeTao(dayclubs=True)),
        ("omnia", "OMNIA Nightclub", "2026-11-24", None),
        ("hak", "Hakkasan Fridays", "2026-11-25", None),
    )
    for ref, event, night, tao in cases:
        raw = signup_raw(event, night, order=ref)
        assert raw["brand"] == "guestlistgo", event
        assert not pause.guest_suppressed(raw), event
        s, api, worker, result = _run(tmp_path / ref, raw, tao=tao, ref=ref)
        assert result["status"] == "done", (event, result)
        mail = _guest_mail(api)
        _assert_guestlistgo_mail(mail)
        assert "posh_guest_email_paused" not in (s.get(ref)["metadata"].get("evidence") or {})


def test_website_guestlistgo_submissions_keep_their_brand():
    from tests.test_website_form import payload as website_payload
    for venue in ("OMNIA", "Drai's After Hours", "LIV", "XS"):
        clean, err = pw.validate_website(website_payload(source="guestlistgo", venue=venue, ref="gg-" + venue))
        assert err is None, (venue, err)
        raw = gmail_client.parse_request("web-" + venue, pw.to_website_text(clean))
        assert raw["source"] == "guestlistgo", venue
        assert worker_brand.job_brand(raw) == "guestlistgo", venue
        assert not posh.is_posh_order(raw), venue


def test_inbox_loop_queues_playmaker_drais_fields(monkeypatch):
    monkeypatch.setenv("POSH_CONSENT_ON_FILE", "true")
    payload = _payload("Drai's After Hours", "2026-12-27", "611")
    body = pw.to_signup_text(payload, date(2026, 12, 27), "event_start",
                             brand=pw.brand_from_posh_event(payload["event_name"]))
    with mock.patch.object(gmail_client, "get_plain_text_body", return_value=({}, body)), \
            mock.patch.object(gmail_client, "get_subject", return_value=pw.SUBJECT):
        label = main.handle_message(mock.MagicMock(), "inbox-pm", dry_run=False, labels={})
    assert label == gmail_client.PROCESSED_LABEL
    row = q.store().get("inbox-pm")
    assert row["state"] == "queued", row.get("reason")
    assert row["raw"]["source"] == "Posh"
    assert row["raw"]["brand"] == "playmaker"
    assert row["raw"]["hold_brand"] == "playmaker"
    assert worker_brand.job_brand(row["raw"]) == "playmaker"
