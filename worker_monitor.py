"""In-worker monitoring for the box booking worker (Thomas, Nov 16 2026).

Replaces the billable assistant routines ("Wake booking worker",
"Unbooked sign-up audit"). Everything here runs inside the worker loop at no
usage cost; the assistant is woken (one batched AMYI webhook) only when a real
problem is found.

  * instant queue poll (every ~75 s, Dec 5 2026; replaces the 15-min sweep and
    the slot schedule): queued jobs and retry jobs whose due time has passed ->
    run a normal pickup right away. Two cheap GETs when idle, no browser, no
    log line (idle shows only in the 10-min heartbeat). Paused during the quiet
    window Thu-Sun 1 AM Pacific-10 AM Phoenix (no API calls at all). A pickup
    that handled nothing backs the poll off for 10 min so a refused claim cannot spin.
  * self-health (with the sweep): CDP port down and no run in progress ->
    relaunch Chrome; flag a browser that will not come back.
  * stuck-sign-up audit (~30 min): one GET of the whole queue, then flags
      - queued jobs still unbooked after a pickup/sweep started after their
        creation, or older than 45 minutes;
      - manual "Worker error" (browser/connection/timeout/crash) jobs: requeued
        once automatically, flagged only when that fails or they fail again;
      - new (26h) manual / submission_uncertain / needs_review jobs whose night
        is today or later, minus expected holds;
      - claimed jobs whose lease expired or that have not updated in 30 min;
      - unrecovered stalls and a browser that will not restart.
    Double bookings and venue changes are never flagged.
  * alerting: one batched webhook per audit through amyi.post_alert, each
    ref+problem at most once per 6 hours (data/alert_dedupe.json). Without a
    webhook the batch goes to data/alerts.jsonl with a WARNING. Never email.

Dry run (no requeue, no webhook, no pickup, no state writes):
    python3 worker_monitor.py --dry-run
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import stall_watchdog

log = logging.getLogger("amy.monitor")
PHOENIX = ZoneInfo("America/Phoenix")

SWEEP_SECONDS = int(os.environ.get("AMY_WORKER_SWEEP_SECONDS", "75"))
EMPTY_PICKUP_BACKOFF_SECONDS = 600
WARN_THROTTLE_SECONDS = 600
AUDIT_SECONDS = int(os.environ.get("AMY_WORKER_AUDIT_SECONDS", "600"))
# Progress health (Tom, Dec 5 2026): a job due and not picked up within 10
# minutes (outside the quiet window) means the pipeline stopped moving.
STUCK_QUEUED_SECONDS = 10 * 60
QUEUE_ERROR_SECONDS = 10 * 60          # sweep reads failing this long -> alert
CONFIRM_FAIL_ALERT_AT = 3              # confirmation-only retries before a person looks
POSH_SILENCE_SECONDS = 3 * 3600        # Fri/Sat evening with no Posh sign-up this long
POSH_WATCH_HOURS = (18, 24)            # Phoenix hours on Fri/Sat when sign-ups are expected
LEASE_STALE_SECONDS = 30 * 60
NEW_EXCEPTION_SECONDS = 26 * 3600
DEDUPE_SECONDS = 6 * 3600
SWEEP_STATES = ("queued", "pending", "retry")      # 'pending' kept for API compatibility
# Sentinel so Monitor(brand=None) can mean "no brand" without reading the env.
_UNSET = object()
RUNNABLE_STATES = ("queued", "pending")
EXCEPTION_STATES = ("manual", "submission_uncertain", "needs_review")
CLAIMED_STATES = ("assigned", "claimed", "running", "awaiting_human_verification")
DEFAULT_ALERT_ENV = "/workspace/amy-worker/alert.env"

# ZOUK and Ghostbar left notify-only on Nov 24 2026 (the worker sends their
# confirmations), so a held ZOUK / Ghostbar job is a real exception. No venue
# is notify-only today: this pattern never matches.
NOTIFY_ONLY_RE = re.compile(r"(?!)")
SCOTTSDALE_RE = re.compile(r"\b(riot house|almost famous|el hefe|cake)\b", re.I)
NON_MRBLACK_SCOTTSDALE_RE = re.compile(r"\b(almost famous|cake)\b", re.I)
NOT_POSTED_RE = re.compile(r"guest list not posted|no guest list posted", re.I)
WORKER_ERROR_RE = re.compile(r"^\s*worker error\b", re.I)
IGNORED_REASON_RE = re.compile(
    r"past or invalid source date|owner stop|held shanequa/ashley|"
    r"duplicate|double[- ]book|already booked|venue change", re.I)
COMPLETION_REFUSED_RE = re.compile(r"booked and emailed but completion refused", re.I)


# --- small helpers ------------------------------------------------------------

def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return default


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def guest_name(raw):
    return (raw.get("name") or " ".join(x for x in (raw.get("first_name"), raw.get("last_name")) if x)
            or raw.get("email") or "?").strip()


def venues_of(raw):
    v = raw.get("venues") or []
    if isinstance(v, str):
        v = [v]
    return [str(x) for x in v if x]


def last_night(raw):
    for key in ("end_date", "start_date"):
        try:
            return date.fromisoformat(str(raw.get(key))[:10])
        except (TypeError, ValueError):
            continue
    return None


def has_verified_bookings(meta):
    meta = meta or {}
    for ev in (meta.get("evidence"), (meta.get("resolution") or {}).get("evidence")):
        if any((b or {}).get("verified") for b in (ev or {}).get("bookings") or []):
            return True
    bookings = (meta.get("progress") or {}).get("bookings") or {}
    return any((b or {}).get("verified") or (b or {}).get("order_id") for b in bookings.values()
               if isinstance(b, dict))


def expected_hold(job):
    """True for manual/uncertain jobs that are known, expected holds."""
    raw, reason = job.get("raw") or {}, job.get("reason") or ""
    if NOT_POSTED_RE.search(reason) or IGNORED_REASON_RE.search(reason):
        return True
    venues = venues_of(raw)
    if reason.startswith(("Scottsdale door-list venue", "Unspecified/unsupported venue")):
        return True
    if venues and all(NOTIFY_ONLY_RE.search(v) or NON_MRBLACK_SCOTTSDALE_RE.search(v) for v in venues):
        return True
    if COMPLETION_REFUSED_RE.search(reason) and has_verified_bookings(job.get("metadata")):
        return True
    return False


def item(job, problem, reason, now, tried="", since=None):
    raw = job.get("raw") or {}
    start, end = raw.get("start_date"), raw.get("end_date")
    dates = start if not end or end == start else f"{start} to {end}"
    since = since if since is not None else job.get("created") or now
    return {
        "problem": problem,
        "ref": job.get("ref") or "",
        "guest": guest_name(raw),
        "venue": ", ".join(venues_of(raw)),
        "dates": dates or "",
        "female": raw.get("female_count"),
        "male": raw.get("male_count"),
        "state": job.get("state") or "",
        "reason": (reason or job.get("reason") or "")[:500],
        "minutes_sitting": int(max(0, now - float(since)) // 60),
        "worker_tried": tried,
    }


def system_item(problem, reason, tried="", since=None, now=None):
    now = now or time.time()
    return {"problem": problem, "ref": problem, "guest": "", "venue": "", "dates": "",
            "female": None, "male": None, "state": "worker", "reason": reason[:500],
            "minutes_sitting": int(max(0, now - (since or now)) // 60), "worker_tried": tried}


# --- alert env + delivery -----------------------------------------------------

def alert_env_path(path=None):
    """This worker's alert file, never a sibling worker's.

    AMY_ALERT_ENV wins. Otherwise the alert.env next to AMY_WORKER_DIR
    (/workspace/guestlistgo-worker/data -> .../guestlistgo-worker/alert.env).
    The historical default is only used when neither is set.
    """
    if path:
        return Path(path)
    explicit = os.environ.get("AMY_ALERT_ENV", "").strip()
    if explicit:
        return Path(explicit)
    work = os.environ.get("AMY_WORKER_DIR", "").strip()
    if work:
        return Path(work).parent / "alert.env"
    return Path(DEFAULT_ALERT_ENV)


def _read_alert_file(path):
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return "", ""
    vals = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        v = v.strip()
        try:  # same quoting rules as bash `source` (the writer uses printf %q)
            v = " ".join(shlex.split(v))
        except ValueError:
            pass
        vals[k] = v
    return vals.get("AMYI_WEBHOOK_URL", ""), vals.get("AMYI_WEBHOOK_AUTH", "")


def load_alert_env(path=None):
    """Webhook URL/auth for this worker only.

    An explicit path is read as-is (a missing file is unconfigured, not the
    other worker's env). Otherwise the worker's own alert file wins over
    AMYI_WEBHOOK_URL already exported in the process, so a GuestlistGo worker
    cannot fire AMYI's webhook from a leaked parent environment. The file is
    re-read on every send.
    """
    if path is not None:
        return _read_alert_file(path)
    file_url, file_auth = _read_alert_file(alert_env_path())
    if file_url:
        return file_url, file_auth
    return os.environ.get("AMYI_WEBHOOK_URL", ""), os.environ.get("AMYI_WEBHOOK_AUTH", "")


def default_sender(payload, env_path=None):
    """Returns True (2xx), False (failed) or None (no webhook configured)."""
    url, auth = load_alert_env(env_path)
    if not url:
        return None
    import amyi
    return amyi.post_alert(payload, url=url, auth=auth)


class Dedupe:
    def __init__(self, path, window=DEDUPE_SECONDS):
        self.path, self.window = Path(path), window

    def _load(self, now):
        data = _read_json(self.path, {})
        return {k: float(v) for k, v in data.items() if now - float(v) < self.window}

    def fresh(self, items, now):
        seen = self._load(now)
        return [i for i in items if f"{i['ref']}|{i['problem']}" not in seen]

    def mark(self, items, now):
        seen = self._load(now)
        for i in items:
            seen[f"{i['ref']}|{i['problem']}"] = now
        _write_json(self.path, seen)


# --- monitor ------------------------------------------------------------------

class Monitor:
    def __init__(self, api, work_dir, *, clock=time.time, sender=None, dry_run=False,
                 sweep_every=SWEEP_SECONDS, audit_every=AUDIT_SECONDS, browser=None,
                 browser_plain=None, pickup_allowed=None, brand=_UNSET, exclude_brands=_UNSET,
                 venue_group=_UNSET):
        self.pickup_allowed = pickup_allowed or (lambda ts: True)
        self.polls = self.pickups = 0
        self.backoff_until = 0.0
        self._warned = {}
        if brand is _UNSET and exclude_brands is _UNSET:
            from worker_brand import scope_from_env
            brand, exclude_brands = scope_from_env()
        else:
            if brand is _UNSET:
                brand = None
            if exclude_brands is _UNSET:
                exclude_brands = ()
        self.brand = brand or None
        self.exclude_brands = frozenset(exclude_brands or ())
        self.api, self.dir, self.clock, self.dry_run = api, Path(work_dir), clock, dry_run
        self.sender = sender or default_sender
        self.sweep_every, self.audit_every = sweep_every, audit_every
        self.browser = browser  # object with healthy()/ensure(); default browser_host
        self.browser_plain = (os.environ.get("AMY_BROWSER_LAUNCH", "").lower() == "plain"
                              if browser_plain is None else browser_plain)
        self.last_sweep = self.last_audit = 0.0
        self.dedupe = Dedupe(self.dir / "alert_dedupe.json")
        self.requeue_file = self.dir / "auto_requeue.json"
        self.alerts_file = self.dir / "alerts.jsonl"
        self.health_items = []
        self.queue_error_since = None
        self.queue_error_last = ""
        self.active_file = self.dir / "alert_active.json"

        if venue_group is _UNSET:
            from venue_group import group_from_env
            venue_group = group_from_env()
        self.venue_group = venue_group or None

    def in_scope(self, job):
        """False for the other brand's jobs. No filter means every job."""
        if not self.brand and not self.exclude_brands:
            return True
        from worker_brand import in_scope
        return in_scope((job or {}).get("raw") or {}, self.brand, self.exclude_brands)

    def in_venue_lane(self, job):
        """False for the other venue lane's jobs (TAO lane vs other-venues lane).

        No AMY_WORKER_VENUE_GROUP means the single shared lane: every job.
        Same rule the queue claim uses (venue_group.job_group), so a lane's
        poll never counts a due job that its own claim would not take.
        """
        if not self.venue_group:
            return True
        from venue_group import job_group
        job = job or {}
        try:
            return job_group(job.get("raw") or {}, job.get("metadata") or {}) == self.venue_group
        except Exception:  # noqa: BLE001 - can't tell: count it, as before
            return True

    def _watches_posh(self):
        """Whether this worker should alert that Posh sign-ups went silent.

        Playmaker still receives Drai's, XS, LIV, and other non-TAO Posh
        orders, so a Playmaker worker watches the shared webhook even when
        it excludes GuestlistGo. The silence scan uses every Posh job, not
        only this lane: a TAO / Marquee / OMNIA / Hakkasan order still
        proves the webhook is alive. A GuestlistGo-only worker skips the
        Playmaker-oriented watch.
        """
        if self.brand == "guestlistgo":
            return False
        if "playmaker" in self.exclude_brands:
            return False
        return True

    # -- schedule --
    def tick(self, run_pickup, now=None):
        """Called every worker-loop step. run_pickup(reason) runs a normal pickup."""
        now = self.clock() if now is None else now
        if run_in_progress(self.dir):
            return None
        out = {}
        if now - self.last_sweep >= self.sweep_every and self.pickup_allowed(now):
            self.last_sweep = now
            if now >= self.backoff_until:
                out["sweep"] = self.sweep(run_pickup, now)
        if now - self.last_audit >= self.audit_every:
            self.last_audit = now
            out["audit"] = self.audit(now=self.clock())
        return out or None

    # -- sweep + health --
    def _warn_once(self, key, msg, *args):
        """Warn at most once per WARN_THROTTLE_SECONDS per key (a down API must not
        log every 75 s)."""
        t = self.clock()
        if t - self._warned.get(key, -1e18) >= WARN_THROTTLE_SECONDS:
            self._warned[key] = t
            log.warning(msg, *args)

    def _queue_error(self, now, what):
        if self.queue_error_since is None:
            self.queue_error_since = now
        self.queue_error_last = what

    def system_health(self, jobs, now, webhook_jobs=None):
        """Progress checks that are not about one job: queue API errors that
        persist, and Posh sign-ups going silent on a Fri/Sat evening.

        ``jobs`` is this worker's lane. ``webhook_jobs`` is the full queue
        when the Posh silence check should see the other brand's orders too.
        """
        items = []
        if self.queue_error_since is not None and now - self.queue_error_since >= QUEUE_ERROR_SECONDS:
            items.append(system_item("queue_api_errors",
                                     f"AMY queue API reads failing for {int((now - self.queue_error_since) // 60)} min "
                                     f"({self.queue_error_last}); no jobs can be picked up",
                                     tried="worker keeps polling every 75 s", since=self.queue_error_since, now=now))
        local = datetime.fromtimestamp(now, PHOENIX)
        if self._watches_posh() and local.weekday() in (4, 5) and POSH_WATCH_HOURS[0] <= local.hour < POSH_WATCH_HOURS[1]:
            scan = jobs if webhook_jobs is None else webhook_jobs
            posh = [float(j.get("created") or 0) for j in scan
                    if (j.get("raw") or {}).get("posh") or str((j.get("raw") or {}).get("source", "")).lower() == "posh"]
            last = max(posh, default=0.0)
            if now - last >= POSH_SILENCE_SECONDS:
                hrs = "never" if not last else f"{int((now - last) // 3600)} h ago"
                items.append(system_item("posh_webhook_silent",
                                         f"No Posh sign-up has reached the queue on a {local.strftime('%A')} evening "
                                         f"(last one {hrs}); check the Posh webhook / Amy service",
                                         since=last or now, now=now))
        return items

    def poll_stats(self):
        return "%d polls, %d pickups since start" % (self.polls, self.pickups)

    def effective_start(self, created):
        """When a job created in the quiet window could first be picked up."""
        t = float(created)
        for _ in range(12 * 6):
            if self.pickup_allowed(t):
                break
            t += 600
        return t

    def due_jobs(self, now):
        due = []
        for state in SWEEP_STATES:
            if state == "pending":
                continue  # not a server state today; listed for completeness
            code, body = self.api.jobs(state, 100)
            if code != 200:
                self._warn_once(f"read:{state}:{code}", "SWEEP queue read %s HTTP %s", state, code)
                self._queue_error(now, f"HTTP {code}")
                continue
            self.queue_error_since = None
            for job in (body or {}).get("jobs") or []:
                if not self.in_scope(job):
                    continue
                if not self.in_venue_lane(job):
                    continue
                if float(job.get("due") or 0) <= now:
                    due.append(job)
        return due

    def check_browser(self, now):
        """CDP down and no run -> relaunch. Returns a flag item when it won't come back."""
        if not self.browser_plain:
            return None
        b = self.browser
        if b is None:
            import browser_host as b
        if b.healthy():
            return None
        log.warning("HEALTH booking Chrome not answering on CDP; relaunching")
        if self.dry_run:
            return system_item("browser_down", "Booking Chrome is not answering on CDP (dry run: not relaunched)",
                               now=now)
        try:
            b.ensure()
        except Exception as exc:  # noqa: BLE001
            log.exception("HEALTH Chrome relaunch failed")
            return system_item("browser_down", f"Chrome relaunch failed: {type(exc).__name__}",
                               tried="relaunched Chrome via browser_host.ensure()", now=now)
        if b.healthy():
            log.info("HEALTH booking Chrome relaunched OK")
            return None
        return system_item("browser_down", "Booking Chrome still not answering on CDP after relaunch",
                           tried="relaunched Chrome via browser_host.ensure()", now=now)

    def sweep(self, run_pickup, now):
        bad = self.check_browser(now)
        self.health_items = [bad] if bad else []
        try:
            due = self.due_jobs(now)
        except Exception as exc:  # noqa: BLE001
            self._warn_once("read_failed", "SWEEP queue read failed: %s", type(exc).__name__)
            self._queue_error(now, type(exc).__name__)
            return {"status": "error"}
        self.polls += 1
        refs = [j.get("ref") for j in due]
        if not due:
            return {"status": "idle", "due": 0}  # silent: idle shows in the heartbeat only
        log.info("SWEEP %d due job(s) %s; starting pickup now", len(due), ",".join(refs))
        if self.dry_run:
            return {"status": "would_pickup", "due": len(due), "refs": refs}
        self.pickups += 1
        result = run_pickup("sweep")
        if isinstance(result, dict) and result.get("handled") == 0:
            self.backoff_until = now + EMPTY_PICKUP_BACKOFF_SECONDS
            log.warning("SWEEP pickup handled 0 of %d due job(s) (%s); next poll in %ds",
                        len(due), result.get("status"), EMPTY_PICKUP_BACKOFF_SECONDS)
        return {"status": "pickup", "due": len(due), "refs": refs, "result_status": (result or {}).get("status")}

    # -- audit --
    def list_all(self):
        code, body = self.api._call("GET", "/queue/jobs?limit=1000", None, self.api.queue_token)
        if code != 200:
            raise RuntimeError(f"queue listing HTTP {code}")
        return (body or {}).get("jobs") or []

    def audit(self, jobs=None, now=None):
        now = self.clock() if now is None else now
        try:
            jobs = self.list_all() if jobs is None else jobs
        except Exception as exc:  # noqa: BLE001
            log.warning("AUDIT queue read failed: %s", exc)
            items = [system_item("queue_unreachable", f"Audit could not read the queue: {exc}", now=now)]
            return self._report(items, now)
        items = self.find_problems(jobs, now)
        return self._report(items, now)

    def find_problems(self, jobs, now):
        webhook_jobs = list(jobs)
        jobs = [job for job in jobs if self.in_scope(job)]
        today = datetime.fromtimestamp(now, PHOENIX).date()
        last_pickup = read_last_pickup(self.dir)
        requeued = {k: v for k, v in _read_json(self.requeue_file, {}).items()
                    if now - float(v) < 7 * 86400}
        items = list(self.health_items) + self.system_health(jobs, now, webhook_jobs=webhook_jobs)
        for job in jobs:
            state, raw = job.get("state") or "", job.get("raw") or {}
            created = float(job.get("created") or now)
            updated = float(job.get("updated") or created)
            reason = job.get("reason") or ""
            night = last_night(raw)
            ref = job.get("ref") or ""
            if state in RUNNABLE_STATES:
                if float(job.get("due") or 0) > now:
                    continue
                created = self.effective_start(created)  # a quiet-window job waits until 10 AM
                if created > now:
                    continue
                age = now - created
                after_pickup = last_pickup and last_pickup > created + 60
                if age > STUCK_QUEUED_SECONDS or after_pickup:
                    why = ("still queued after a pickup started" if after_pickup
                           else "due and not picked up in 10+ minutes")
                    items.append(item(job, "unbooked_queued", why, now,
                                      tried="pickup/sweep ran" if after_pickup else "waiting for pickup"))
            elif state == "retry":
                info = (job.get("metadata") or {}).get("confirmation_retry") or {}
                if int(info.get("count") or 0) >= CONFIRM_FAIL_ALERT_AT:
                    items.append(item(job, "confirmation_failing",
                                      f"booked, but the guest confirmation failed {info.get('count')} times "
                                      f"({str(info.get('last_reason') or '')[:160]}); retrying, DO NOT rebook", now,
                                      tried="confirmation-only retries with backoff", since=info.get("at") or updated))
                    continue
                due = float(job.get("due") or 0)
                if due > now or NOT_POSTED_RE.search(reason):
                    continue  # waiting on its backoff, or on a list that is not posted yet
                start = self.effective_start(due)
                if start <= now and now - start > STUCK_QUEUED_SECONDS:
                    items.append(item(job, "retry_not_picked_up", "retry is due but no pickup took it in 10+ minutes",
                                      now, tried="waiting for pickup", since=start))
            elif state in CLAIMED_STATES:
                lease = job.get("lease_until")
                if (lease and float(lease) < now) or now - updated > LEASE_STALE_SECONDS:
                    items.append(item(job, "claim_stale",
                                      "claimed job lease expired or no update in 30+ minutes", now,
                                      since=updated))
            elif state == "manual" and WORKER_ERROR_RE.search(reason):
                if night is None or night < today or now - updated > NEW_EXCEPTION_SECONDS:
                    continue
                items.extend(self._requeue_worker_error(job, requeued, now))
            elif state in EXCEPTION_STATES:
                if now - created > NEW_EXCEPTION_SECONDS or night is None or night < today:
                    continue
                if expected_hold(job):
                    continue
                items.append(item(job, "needs_attention:" + state, reason, now, since=updated))
        for ev in unrecovered_stalls(self.dir, now):
            items.append(ev)
        return items

    def _requeue_worker_error(self, job, requeued, now):
        ref = job.get("ref")
        if ref in requeued:
            return [item(job, "worker_error_again", job.get("reason"), now,
                         tried="auto-requeued once already; failed again", since=job.get("updated"))]
        if self.dry_run:
            return [item(job, "worker_error_would_requeue", job.get("reason"), now,
                         tried="dry run: would auto-requeue once", since=job.get("updated"))]
        try:
            code, body = self.api.stall_requeue(ref, "Auto-requeue (worker monitor): browser/connection failure, never submitted")
        except Exception as exc:  # noqa: BLE001
            code, body = None, {"error": f"{type(exc).__name__}"}
        state = body.get("state") if isinstance(body, dict) else None
        requeued[ref] = now
        _write_json(self.requeue_file, requeued)
        if code == 200 and state == "queued":
            log.info("AUDIT auto-requeued worker-error job %s", ref)
            return []
        err = (body or {}).get("error") if isinstance(body, dict) else body
        return [item(job, "worker_error_requeue_failed", job.get("reason"), now,
                     tried=f"auto-requeue refused (HTTP {code}: {str(err)[:200]})", since=job.get("updated"))]

    def _recovered(self, items, now):
        """System problems alerted earlier that are gone now -> one 'recovered'
        note each (problems tied to a guest clear by being resolved)."""
        active = _read_json(self.active_file, {})
        current = {i["problem"] for i in items if i.get("state") == "worker"}
        gone = [p for p in active if p not in current]
        notes = [system_item("recovered:" + p, f"Recovered: {p.replace('_', ' ')} is OK again "
                             f"(alerted {int((now - float(active[p])) // 60)} min ago)", now=now) for p in gone]
        return notes, {p: v for p, v in active.items() if p in current}

    def _report(self, items, now):
        notes, still = ([], {}) if self.dry_run else self._recovered(items, now)
        if notes:
            items = items + notes
        if not self.dry_run:
            _write_json(self.active_file, still)
        if not items:
            log.info("AUDIT clean: nothing stuck")
            return {"flagged": 0, "items": [], "sent": 0}
        if self.dry_run:
            log.info("AUDIT dry run: %d item(s) would be flagged", len(items))
            return {"flagged": len(items), "items": items, "sent": 0, "dry_run": True}
        fresh = self.dedupe.fresh(items, now)
        log.warning("AUDIT %d flagged item(s), %d new since the 6h dedupe", len(items), len(fresh))
        if not fresh:
            return {"flagged": len(items), "items": items, "sent": 0}
        payload = {
            "type": "worker_alert",
            "source": "amy-box-worker",
            "at": datetime.fromtimestamp(now, PHOENIX).isoformat(),
            "count": len(fresh),
            "items": fresh,
        }
        ok = None
        try:
            ok = self.sender(payload)
        except Exception as exc:  # noqa: BLE001
            log.warning("AUDIT webhook send raised %s", type(exc).__name__)
            ok = False
        if ok is None or ok is False:
            with open(self.alerts_file, "a") as fh:
                fh.write(json.dumps({**payload, "delivered": False,
                                     "why": "webhook not configured" if ok is None else "webhook failed"},
                                    default=str) + "\n")
            try:
                os.chmod(self.alerts_file, 0o600)
            except OSError:
                pass
            log.warning("AUDIT alert NOT delivered (%s); wrote %d item(s) to %s",
                        "AMYI_WEBHOOK_URL not set" if ok is None else "webhook failed",
                        len(fresh), self.alerts_file)
        else:
            log.info("AUDIT alert delivered: %d item(s)", len(fresh))
        if ok is not False:   # failed delivery retries next audit; unconfigured is deduped
            self.dedupe.mark(fresh, now)
            active = _read_json(self.active_file, {})
            for i in fresh:
                if i.get("state") == "worker" and not i["problem"].startswith("recovered:"):
                    active.setdefault(i["problem"], now)
            _write_json(self.active_file, active)
        return {"flagged": len(items), "items": items, "sent": len(fresh), "delivered": bool(ok)}


# --- shared state with the worker loop / stall supervisor ----------------------

def run_in_progress(directory):
    hb = stall_watchdog.read_heartbeat(directory) or {}
    return hb.get("status") == "running"


def mark_pickup(directory, now=None):
    try:
        p = Path(directory) / "last_pickup_at"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(now or time.time()))
    except OSError:
        log.warning("could not record last pickup time")


def read_last_pickup(directory):
    try:
        return float((Path(directory) / "last_pickup_at").read_text().strip())
    except (OSError, ValueError):
        return 0.0


def unrecovered_stalls(directory, now, window=NEW_EXCEPTION_SECONDS):
    out = []
    path = Path(directory) / stall_watchdog.EVENTS_NAME
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            ev = json.loads(line)
            ts = datetime.fromisoformat(ev["ts"]).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        if now - ts > window:
            continue
        left = list(ev.get("left_manual") or []) + list(ev.get("uncertain") or [])
        if left or ev.get("chrome_ok") is False:
            bits = []
            if left:
                bits.append("jobs not recovered: " + ",".join(left))
            if ev.get("chrome_ok") is False:
                bits.append("Chrome did not restart")
            out.append(system_item(f"stall_unrecovered:{ev.get('slot')}:{ev.get('ts')}",
                                   f"Pickup {ev.get('slot')} stalled {ev.get('duration')}s; " + "; ".join(bits),
                                   tried="stall watchdog killed the worker, requeued unsubmitted jobs, "
                                         "restarted Chrome and started a catch-up run",
                                   since=ts, now=now))
    return out


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = list(argv if argv is not None else sys.argv[1:])
    if args != ["--dry-run"]:
        raise SystemExit("usage: worker_monitor.py --dry-run")
    import booking_worker as bw
    work_dir = Path(os.environ.get("AMY_WORKER_DIR", "/workspace/amy-worker/data"))
    mon = Monitor(bw.Api.from_env(), work_dir, dry_run=True, sender=lambda p: None)
    now = time.time()
    due = mon.due_jobs(now)
    result = mon.audit(now=now)
    print(json.dumps({"sweep_due": [j.get("ref") for j in due], **result}, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
