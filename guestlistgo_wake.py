"""Best-effort wake ping when a GuestlistGo job is queued.

Set GUESTLISTGO_WAKE_WEBHOOK_URL and GUESTLISTGO_WAKE_WEBHOOK_AUTH (full
Authorization header value, e.g. ``Bearer <secret>``). Unset URL = no-op.
Runs on a daemon thread; never raises into the caller. Playmaker's
AMYI_WEBHOOK_URL path is separate and unchanged.

The payload is minimal (ref, brand, venue, source). The URL and auth value
are never logged.
"""
import json
import logging
import os
import threading
import urllib.error
import urllib.request

log = logging.getLogger("amy.guestlistgo_wake")

WAKE_STATES = frozenset({"queued", "retry"})


def _auth_header(auth=None):
    auth = ((os.environ.get("GUESTLISTGO_WAKE_WEBHOOK_AUTH") or "") if auth is None else (auth or "")).strip()
    if auth.lower().startswith("authorization:"):
        auth = auth.split(":", 1)[1].strip()
    return auth


def _venue(raw):
    venues = (raw or {}).get("venues") or (raw or {}).get("venue") or ""
    if isinstance(venues, (list, tuple)):
        return ", ".join(str(v) for v in venues if v)
    return str(venues or "")


def build_payload(ref, raw):
    raw = raw or {}
    return {
        "type": "guestlistgo_wake",
        "ref": str(ref or ""),
        "brand": "guestlistgo",
        "venue": _venue(raw),
        "source": str(raw.get("source") or ""),
    }


def _post_once(payload, opener=None, url=None, auth=None):
    """One HTTP attempt. Returns (status or None, body text). Never logs secrets."""
    url = url or os.environ.get("GUESTLISTGO_WAKE_WEBHOOK_URL")
    if not url:
        return None, "GUESTLISTGO_WAKE_WEBHOOK_URL unset"
    headers = {"Content-Type": "application/json"}
    auth = _auth_header(auth)
    if auth:
        headers["Authorization"] = auth
    req = urllib.request.Request(url, data=json.dumps(payload, default=str).encode(),
                                 headers=headers, method="POST")
    try:
        with (opener or urllib.request.urlopen)(req, timeout=10) as resp:
            return resp.status, resp.read(2000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read(2000).decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body
    except Exception as e:
        return None, type(e).__name__


def deliver(payload, opener=None):
    """POST once. Returns True on 2xx. Never raises. Never logs the URL or auth."""
    try:
        status, _body = _post_once(payload, opener=opener)
        ok = status is not None and 200 <= status < 300
        if ok:
            log.info("GuestlistGo wake ref=%s -> HTTP %s", payload.get("ref"), status)
        else:
            log.warning("GuestlistGo wake ref=%s failed (HTTP %s)", payload.get("ref"), status)
        return ok
    except Exception as e:
        log.warning("GuestlistGo wake ref=%s failed: %s", (payload or {}).get("ref"), type(e).__name__)
        return False


def _run(payload, opener=None):
    try:
        return deliver(payload, opener=opener)
    except Exception:
        return False


def notify_queued(ref, raw, *, state="queued", wait=False, opener=None):
    """Fire a wake ping for a newly queued GuestlistGo job.

    Returns True if a ping was dispatched. Unset URL, a non-GuestlistGo job,
    or a non-runnable state is a no-op. Never raises.
    """
    try:
        if state not in WAKE_STATES:
            return False
        from worker_brand import job_brand
        if job_brand(raw) != "guestlistgo":
            return False
        if not (os.environ.get("GUESTLISTGO_WAKE_WEBHOOK_URL") or "").strip():
            return False
        payload = build_payload(ref, raw)
        if wait:
            return _run(payload, opener=opener)
        threading.Thread(target=_run, args=(payload,), kwargs={"opener": opener},
                         daemon=True, name="glg-wake").start()
        return True
    except Exception:
        return False
