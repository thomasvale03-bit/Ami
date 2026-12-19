import pytest


@pytest.fixture(autouse=True)
def _pending_dir(tmp_path, monkeypatch):
    """Keep website-form pending/delivered files out of the repo."""
    monkeypatch.setenv("AMY_PENDING_DIR", str(tmp_path / "pending"))


@pytest.fixture(autouse=True)
def _cache_dir(tmp_path, monkeypatch):
    import gmail_client
    monkeypatch.setenv("AMY_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(gmail_client, "_CONFIRMATION_CACHE", None)


@pytest.fixture(autouse=True)
def _no_flag_alert_threads(monkeypatch):
    """Queue flag alerts would send via Gmail/Zoho in a thread; tests that
    need them call queue_service.send_flag_alert / queue_flags directly."""
    import queue_service
    sent = []
    monkeypatch.setattr(queue_service, "_dispatch_alert", lambda s, ref, now: sent.append(ref))
    return sent


@pytest.fixture(autouse=True)
def _no_live_wake_webhooks(monkeypatch):
    """Tests never ping Playmaker or GuestlistGo wake webhooks unless a test
    sets a fake URL and mocks the HTTP client."""
    monkeypatch.delenv("AMYI_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("AMYI_WEBHOOK_AUTH", raising=False)
    monkeypatch.delenv("GUESTLISTGO_WAKE_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("GUESTLISTGO_WAKE_WEBHOOK_AUTH", raising=False)
    monkeypatch.delenv("AMY_WORKER_DISABLE_QUIET_WINDOW", raising=False)


@pytest.fixture(autouse=True)
def _no_real_night_rules(tmp_path, monkeypatch):
    """Never read Tom's real weekly night-rules files in tests."""
    monkeypatch.setenv("LIV_NIGHT_RULES", str(tmp_path / "no-liv-rules.json"))
    monkeypatch.setenv("XS_NIGHT_RULES", str(tmp_path / "no-xs-rules.json"))
    monkeypatch.setenv("NIGHT_RULES_DIR", str(tmp_path))
