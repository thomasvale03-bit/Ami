"""AMY Railway booking worker: books queued guest-list jobs with no desktop.

Runs as its own Railway service (same image, start command
`python booking_worker.py --loop`) and talks to the AMY service only over its
authenticated HTTPS API (/queue/* and /send-branded), so the queue database
never leaves the AMY volume.

Per job: claim one -> re-check source rules -> for each exact source
venue/night: skip if already booked (worker ledger or saved progress), read the
live TAO listing, fill the form through Playmaker's promoter link, submit once,
read the order ID + screenshot -> save progress -> send guest + team emails via
/send-branded -> mark complete with evidence. Drai's skips Speakeasy entirely
and goes straight to the existing guest confirmation + team summary emails.

Anything unclear stops the job as manual/uncertain with a reason. Nothing is
retried in a loop and nothing is ever submitted twice:
  * a local ledger (AMY_WORKER_DIR, put it on a volume) records "submitting"
    BEFORE the final click and the order ID right after; a "submitting" entry
    with no order means the outcome is unknown -> uncertain, never resubmitted;
  * progress (order IDs, email receipt IDs) is also saved on the server job.

Modes (AMY_WORKER_MODE):
  dry-run  (default) read the soonest queued job WITHOUT claiming it, open the
           TAO form, fill it and stop before "Submit Order". No queue writes,
           no emails.
  live     claim, book, email, complete.
"""
import argparse
import stall_watchdog
import hashlib
import json
import re
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

log = logging.getLogger("amy.worker")

PHOENIX = ZoneInfo("America/Phoenix")
VEGAS = ZoneInfo("America/Los_Angeles")
DEFAULT_BASE_URL = "https://amy-production-1616.up.railway.app"
# One slow TAO page must not stall a whole pickup (the 4 PM Nov 12 hang
# sat in page.goto for 74 minutes). About six minutes is enough for a
# normal booking plus a couple of 60s page-load retries.
JOB_TIME_CAP_SECONDS = 360
# Crash recovery (Dec 5 2026 spec sec 2): tries in total per pickup, the
# sleep before each in-place retry, and the queue backoff afterwards.
UNEXPECTED_TRIES = 3
UNEXPECTED_BACKOFF = (10, 30)
UNEXPECTED_REQUEUE_SECONDS = 300


# Pre-submit TAO stop reasons that mean the list has no inventory for this
# party (closed / sold out), so the night falls back like a closed list.
INVENTORY_GONE = re.compile(
    r"(guest list quantity \d+ is not available|quantity \d+ is not offered|option is not shown as free)", re.I)
# Pre-submit TAO stop reasons where the list IS open but the form did not
# take (Submit stayed disabled / the click never registered). Not a closed
# list: retry and keep trying other open lists; never a hold email.
FORM_ERROR = re.compile(
    r"submit order stayed disabled|submit order click did not register"
    r"|pass link is no longer on the playmaker promoter page", re.I)
LISTING_READ_ATTEMPTS = int(os.environ.get("AMY_LISTING_READ_ATTEMPTS", "2") or 2)
UNPOSTED_CLOSED_DAYS = int(os.environ.get("AMY_UNPOSTED_CLOSED_DAYS", "7") or 7)


class Stop(Exception):
    """End this job now with `action` (manual|uncertain|retry|close) and a reason."""

    def __init__(self, action, reason, **extra):
        super().__init__(reason)
        self.action, self.reason, self.extra = action, reason, extra


# --- HTTP client ------------------------------------------------------------

class Api:
    """Minimal client for the AMY service. Tokens come from env, never logged."""

    def __init__(self, base_url, queue_token, send_token, timeout=90):
        if not base_url.startswith("https://") and not base_url.startswith("http://127.0.0.1"):
            raise ValueError("AMY_BASE_URL must be https")
        self.base, self.queue_token, self.send_token, self.timeout = base_url.rstrip("/"), queue_token, send_token, timeout

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("AMY_BASE_URL", DEFAULT_BASE_URL),
                   os.environ.get("AMY_QUEUE_API_TOKEN", ""), os.environ.get("BRANDED_SEND_TOKEN", ""))

    def _call(self, method, path, body=None, token=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read().decode() or "null")
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode() or "null")
            except ValueError:
                payload = None
            return exc.code, payload

    def claim(self, *, active_only=False, limit=1):
        from worker_brand import claim_payload
        return self._call("POST", "/queue/claim", claim_payload(limit=limit, active_only=active_only), self.queue_token)

    def jobs(self, state="queued", limit=100):
        return self._call("GET", f"/queue/jobs?state={quote(state)}&limit={limit}", None, self.queue_token)

    def update(self, ref, token, action, metadata=None, reason=""):
        return self._call("POST", "/queue/jobs/" + quote(ref, safe=""), {
            "claim_token": token, "action": action, "metadata": metadata or {}, "reason": reason[:1000]},
            self.queue_token)

    def send_branded(self, payload):
        return self._call("POST", "/send-branded", payload, self.send_token)

    def stall_requeue(self, ref, reason=""):
        return self._call("POST", "/queue/stall-requeue/" + quote(ref, safe=""),
                          {"reason": reason}, self.queue_token)


# --- Local no-double-book ledger ---------------------------------------------

class Ledger:
    """JSON file keyed "ref|venue|date". Written atomically before the final
    click ("submitting") and right after ("booked")."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self):
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}

    def get(self, key):
        return self._load().get(key)

    def put(self, key, value):
        data = self._load()
        data[key] = {**data.get(key, {}), **value, "at": time.time()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def pop(self, key):
        """Drop a night that was marked submitting but never actually submitted."""
        data = self._load()
        data.pop(key, None)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)


def night_key(ref, venue, night):
    return f"{ref}|{venue}|{night}"


# --- Vendors (thin wrappers so tests can swap them) ---------------------------

class TaoBooker:
    def __init__(self):
        import tao_portal
        self.tao = tao_portal

    def reset(self):
        self.tao.reset_catalog()

    def posted(self, venue, night):
        """True/False when the live feed is readable; None when unknown."""
        snap = self.tao.catalog_snapshot()
        if not snap:
            return None
        return (venue, night) in snap

    def listing(self, venue, night):
        return self.tao.check_availability(venue, night)

    def submit(self, listing, guest, *, rehearse, screenshot_path, before_submit):
        return self.tao.submit_registration(listing, guest, rehearse=rehearse,
                                            screenshot_path=screenshot_path, before_submit=before_submit)


class DraisBooker:
    """SpeakeasyGo manager: add name + party to the listing date, verify the
    row appears. Unused in live (Drai's is email-only)."""

    LIST_URL = "https://manager.spkeasy.com/guest-details?date={d}"

    def add(self, listing_date, first, last, male, female, *, rehearse, screenshot_path, before_submit):
        import speakeasy
        from playwright.sync_api import sync_playwright
        name = f"{first} {last}".strip()
        url = self.LIST_URL.format(d=listing_date)
        import tao_portal
        with sync_playwright() as p:
            browser, page = tao_portal._browser_page(p)
            page.set_default_timeout(20000)
            try:
                speakeasy._login(page)
                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_timeout(8000)
                page.locator("body").inner_text()
                if rehearse:
                    return {"rehearsal": True, "screenshot": _shot(page, screenshot_path)}
                speakeasy.MANAGER_URL = url
                original_goto = speakeasy._goto_date
                speakeasy._goto_date = lambda _page, _target: True  # the URL already selects the date
                try:
                    before_submit()
                    speakeasy._add_one(page, listing_date, first, last, male, female)
                finally:
                    speakeasy._goto_date = original_goto
                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_timeout(8000)
                after = page.locator("body").inner_text()
                shot = _shot(page, screenshot_path)
                if name.lower() not in after.lower():
                    raise Stop("uncertain", f"Saved {name} on Speakeasy {listing_date} but the row is not visible")
                row = next((ln.strip() for ln in after.splitlines() if name.lower() in ln.lower()), name)
                return {"verified": True, "row": row[:200], "screenshot": shot}
            finally:
                browser.close()


class UrvenueBooker:
    """urvenue.me (UrGuestlist): XS, Encore Beach Club (+ At Night).
    LIV is SpeakeasyBooker. See urvenue.py."""

    def add(self, venue, night, guest, *, ref, rehearse, screenshot_path, before_submit):
        import urvenue
        from config import rules
        if rules.is_speakeasy_liv(venue):
            raise urvenue.UrvenueError(
                f"{venue} guest list is on Speakeasy Manager (FOOTFALL LLC), not urvenue")
        return urvenue.add_guest(venue, night, guest, ref=ref, rehearse=rehearse,
                                 screenshot_path=screenshot_path, before_submit=before_submit)


class SpeakeasyBooker:
    """Speakeasy Manager (manager.spkeasy.com), FOOTFALL LLC: LIV Nightclub
    and LIV Beach. See speakeasy.add_liv_guest."""

    def add(self, venue, night, guest, *, ref, rehearse, screenshot_path, before_submit):
        import speakeasy
        return speakeasy.add_liv_guest(venue, night, guest, ref=ref, rehearse=rehearse,
                                       screenshot_path=screenshot_path, before_submit=before_submit)


class MrBlackBooker:
    """MrBlack (themrblack.com): Riot House & El Hefe (Scottsdale). See mrblack.add_guest."""

    def book(self, venue, night, guest, *, ref, rehearse=False):
        import mrblack
        return mrblack.add_guest(venue, night, guest, ref=ref, rehearse=rehearse)


def _shot(page, path):
    if not path:
        return None
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=path, full_page=True)
        return path
    except Exception:  # noqa: BLE001
        return None


def _sha256(path):
    if not path or not os.path.exists(path):
        return None
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# --- Job processing -----------------------------------------------------------

def source_nights(raw):
    from config import rules
    from rules_engine import date_range
    import request_plan
    # Every requested venue on every night, or exactly the request's nightly
    # plan (one job for a whole date-range trip, Thomas Nov 19 2026).
    pairs = request_plan.requested_pairs(raw)
    # Nightclubs, Drai's, and urvenue nightclubs still appear on dark /
    # no-list nights so DEFAULT_ROUTING can cover them. Verified-dark
    # daylife dates are dropped (no lookup, no retry).
    return [(v, n) for v, n in pairs
            if rules.keep_requested_night(v, date.fromisoformat(n))]


def drais_offset():
    """Days between the guest's night and SpeakeasyGo's listing date.
    Default 0: Speakeasy entry goes on the SAME night as the Posh/request date
    (Thomas's decision, Nov 9 2026). DRAIS_SPEAKEASY_DAY_OFFSET overrides;
    an unparseable value => None => Drai's goes manual."""
    value = os.environ.get("DRAIS_SPEAKEASY_DAY_OFFSET", "").strip()
    if not value:
        return 0
    try:
        return int(value)
    except ValueError:
        return None


# --- Pickup schedule (Thomas, Dec 5 2026; America/Phoenix) ---------------------
# Instant pickup: the in-worker monitor polls the queue every SWEEP_SECONDS
# (~75 s, worker_monitor.py) and starts a pickup as soon as a due queued/retry
# job exists, any day, any hour, EXCEPT the quiet window Thu-Sun from 1:00 AM
# Pacific until 10:00 AM Phoenix (lists are dead then; nothing is polled or
# started). 1:00 AM America/Los_Angeles is converted via zoneinfo, so the
# window opens at 2:00 AM Phoenix in winter (PST) and 1:00 AM Phoenix in
# summer (PDT). Mon-Wed has no quiet window. Jobs that arrive in the quiet
# window start at 10:00 AM Phoenix. A pickup claims ONE job at a time back to
# back until the queue is empty (at most RUN_MAX_JOBS), so every job keeps its
# own one-hour lease. This replaces the Nov 9 slot schedule and the 15-minute
# sweep. The night-ends-1-AM-Pacific rule (PR #130) lives in the booking
# rules, not here, and is unchanged: the quiet window starts at the same 1 AM
# Pacific cutoff so a still-current night is never treated as over.
QUIET_DAYS = frozenset({3, 4, 5, 6})          # Thu, Fri, Sat, Sun (Phoenix weekday)
QUIET_START_PACIFIC_HOUR = 1                  # 1:00 AM America/Los_Angeles
QUIET_END_HOUR = 10                           # 10:00 AM Phoenix (exclusive end is 10:00)
RUN_MAX_JOBS = 25


def quiet_bounds(ts):
    """Start (1:00 AM Pacific) and end (10:00 AM Phoenix) of the quiet window
    on the Phoenix civil date of ts, as POSIX timestamps. 1 AM Pacific is
    built with ZoneInfo('America/Los_Angeles') so DST is applied correctly
    (2:00 AM Phoenix in PST, 1:00 AM Phoenix in PDT)."""
    local = datetime.fromtimestamp(ts, PHOENIX)
    start = datetime(local.year, local.month, local.day, QUIET_START_PACIFIC_HOUR, 0, tzinfo=VEGAS)
    end = local.replace(hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0)
    return start.timestamp(), end.timestamp()


def quiet_window_disabled():
    """AMY_WORKER_DISABLE_QUIET_WINDOW=true/1: poll and kick 24/7.

    Default false so AMYI's Playmaker worker keeps the Thu-Sun quiet window.
    """
    return os.environ.get("AMY_WORKER_DISABLE_QUIET_WINDOW", "").strip().lower() in (
        "1", "true", "yes")


def pickup_allowed(ts):
    """True when a pickup may start at ts. Quiet on Thu-Sun from 1:00 AM
    Pacific until 10:00 AM Phoenix (2-10 AM Phoenix in PST, 1-10 AM in PDT).
    AMY_WORKER_DISABLE_QUIET_WINDOW bypasses the window."""
    if quiet_window_disabled():
        return True
    local = datetime.fromtimestamp(ts, PHOENIX)
    if local.weekday() not in QUIET_DAYS:
        return True
    start, end = quiet_bounds(ts)
    return not (start <= ts < end)


def next_pickup_label(ts):
    """Human label of when pickups are next allowed (now if allowed)."""
    t = int(ts // 60) * 60
    for _ in range(24 * 60):
        if pickup_allowed(t):
            break
        t += 60
    else:
        return "unknown"
    if t <= ts + 60:
        return "now"
    return datetime.fromtimestamp(t, PHOENIX).strftime("%a %b %d %I:%M %p MST")


class SlotState:
    """Persists the last pickup slot run (survives restarts) so a kick or a
    restart never runs the same hour twice."""

    def __init__(self, work_dir):
        self.dir = Path(work_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.last_file, self.kick_file = self.dir / "last_slot", self.dir / "kick"
        self.run_now_file = self.dir / "run_now"

    def last(self):
        try:
            return self.last_file.read_text().strip() or None
        except FileNotFoundError:
            return None

    def mark(self, slot):
        tmp = self.last_file.with_suffix(".tmp")
        tmp.write_text(slot)
        os.replace(tmp, self.last_file)

    def take_run_now(self):
        try:
            self.run_now_file.unlink()
            return True
        except FileNotFoundError:
            return False

    def take_kick(self):
        try:
            self.kick_file.unlink()
            return True
        except FileNotFoundError:
            return False


def pickup_step(worker, state, now, kicked=False):
    """Kick-file pickup. Scheduled pickups no longer exist (the monitor's ~75 s
    queue poll starts them); a kick runs one pickup now unless it is the quiet
    window. Returns (label, result) or (None, None)."""
    if not kicked:
        return None, None
    if not pickup_allowed(now):
        log.info("kick ignored: %s is in the quiet window (Thu-Sun 1 AM Pacific-10 AM Phoenix); pickups resume %s",
                 datetime.fromtimestamp(now, PHOENIX).strftime("%a %I:%M %p"), next_pickup_label(now))
        return None, None
    slot = datetime.fromtimestamp(now, PHOENIX).strftime("%Y-%m-%dT%H:%M")
    log.info("Pickup run %s starting (kick)", slot)
    stall_watchdog.start_run(state.dir, slot)
    _mark_pickup(state.dir, now)
    try:
        try:
            result = worker.run_pickup()
        except Exception:  # noqa: BLE001
            log.exception("Pickup run failed")
            result = {"status": "error"}
        log.info("run %s: %s", slot, json.dumps(result, default=str)[:4000])
        return slot, result
    finally:
        stall_watchdog.end_run(state.dir)


def run_now(worker, max_batches=8, work_dir=None):
    """Owner-requested pickup (even in the quiet window): work through the whole
    queue, one guest at a time, in batches of RUN_MAX_JOBS until a batch stops
    early (queue empty, claim refused or error). Does not touch last_slot."""
    directory = Path(work_dir or os.environ.get("AMY_WORKER_DIR", "/data/worker"))
    log.info("Off-schedule pickup (run_now) starting")
    stall_watchdog.start_run(directory, "run_now")
    _mark_pickup(directory)
    try:
        batches = []
        for _ in range(max_batches):
            try:
                result = worker.run_pickup()
            except Exception:  # noqa: BLE001
                log.exception("run_now batch failed")
                result = {"status": "error", "handled": 0, "results": [{"status": "error"}]}
            batches.append(result)
            log.info("run_now batch %d: %s", len(batches), json.dumps(result, default=str)[:4000])
            last = (result.get("results") or [{}])[-1].get("status")
            if result.get("handled", 0) < RUN_MAX_JOBS or last in ("idle", "claim_refused", "error"):
                break
        total = sum(b.get("handled", 0) for b in batches)
        log.info("Off-schedule pickup done: %d batch(es), %d job(s) handled", len(batches), total)
        return {"status": "run_now_done", "batches": len(batches), "handled": total}
    finally:
        stall_watchdog.end_run(directory)


def _mark_pickup(directory, now=None):
    """Record when a pickup started (the in-worker audit compares job creation
    times against it)."""
    try:
        import worker_monitor
        worker_monitor.mark_pickup(directory, now)
    except Exception:  # noqa: BLE001
        log.warning("could not record pickup start")


def sweep_pickup(worker, work_dir):
    """The queue poll found due jobs: one normal pickup now. Same claim path,
    rules and per-job box lock as every pickup; does not touch last_slot."""
    directory = Path(work_dir)
    log.info("Sweep pickup starting")
    stall_watchdog.start_run(directory, "sweep")
    _mark_pickup(directory)
    try:
        try:
            result = worker.run_pickup()
        except Exception:  # noqa: BLE001
            log.exception("Sweep pickup failed")
            result = {"status": "error"}
        log.info("sweep run: %s", json.dumps(result, default=str)[:4000])
        return result
    finally:
        stall_watchdog.end_run(directory)


def build_monitor(worker, work_dir):
    """In-worker sweep/health/audit (worker_monitor.py). AMY_WORKER_MONITOR=false
    turns it off."""
    if os.environ.get("AMY_WORKER_MONITOR", "true").lower() in ("0", "false", "no", "off"):
        log.warning("In-worker monitor OFF (AMY_WORKER_MONITOR)")
        return None
    import worker_monitor
    return worker_monitor.Monitor(worker.api, work_dir, pickup_allowed=pickup_allowed)


def live_loop(worker, work_dir, loop=True, step=5, heartbeat=600, clock=time.time, sleep=time.sleep,
              monitor=None):
    """Short sleeps, recomputed from wall-clock time every step (the box VM can
    be paused mid-sleep), a kick file for an immediate pickup, a heartbeat.
    `monitor` (worker_monitor.Monitor) polls the queue every ~75 s and starts a
    pickup the moment a job is due (never in the quiet window); it also runs
    self-health and the stuck-sign-up audit (~30 min), between pickups only."""
    state = SlotState(work_dir)
    if monitor is not None:
        log.info("Monitor on: queue poll every %ss (instant pickup), audit every %ss (alerts via AMYI webhook)",
                 monitor.sweep_every, monitor.audit_every)
    else:
        log.warning("In-worker monitor off: no instant pickup; only kick / run_now start pickups")
    log.info("Pickup schedule (Phoenix): instant, queue polled every %ss, one job at a time; "
             "quiet window Thu-Sun 1:00 AM Pacific-10:00 AM Phoenix (no pickups); next pickup %s",
             getattr(monitor, "sweep_every", "-"), next_pickup_label(clock()))
    last_beat = 0.0
    while True:
        now = clock()
        if state.take_run_now():
            run_now(worker, work_dir=state.dir)
            now = clock()
        slot, result = pickup_step(worker, state, now, kicked=state.take_kick())
        if slot is not None and monitor is not None:
            monitor.last_sweep = clock()  # the poll just ran a full pickup
        if monitor is not None:
            try:
                monitor.tick(lambda reason: sweep_pickup(worker, state.dir), now=clock())
            except Exception:  # noqa: BLE001
                log.exception("Monitor tick failed")
        if not loop:
            return result or {"status": "not_scheduled", "next": next_pickup_label(now)}
        if now - last_beat >= heartbeat:
            last_beat = now
            ensure_browser()
            stats = monitor.poll_stats() if monitor is not None and hasattr(monitor, "poll_stats") else ""
            log.info("heartbeat %s; %s; last pickup %s",
                     datetime.fromtimestamp(now, PHOENIX).strftime("%a %b %d %I:%M %p MST"),
                     ("quiet window, next pickup " + next_pickup_label(now)) if not pickup_allowed(now)
                     else "polling" + (" (" + stats + ")" if stats else ""),
                     last_pickup_label(state.dir))
        sleep(step)


def last_pickup_label(directory):
    try:
        import worker_monitor
        t = worker_monitor.read_last_pickup(directory)
    except Exception:  # noqa: BLE001
        t = None
    return datetime.fromtimestamp(t, PHOENIX).strftime("%a %b %d %I:%M %p MST") if t else "none"


def box_lock(ref):
    """AMY_WORKER_BOX_LOCK=true (running on the Grok Bot box): hold the same
    /workspace/.tao_browser.lock that AMYI's computerUse TAO runs use, so the
    worker and AMYI never sign up guests at the same moment. No-op otherwise."""
    import contextlib
    if os.environ.get("AMY_WORKER_BOX_LOCK", "").lower() != "true":
        return contextlib.nullcontext()
    from tools import browser_lock
    return browser_lock.held(f"worker:{ref}")


def rules_is_nightclub(venue):
    from config import rules
    return rules.is_nightclub(venue)


def _party_sum(parts):
    return {"female_count": sum(int(p.get("female_count") or 0) for p in parts),
            "male_count": sum(int(p.get("male_count") or 0) for p in parts)}


def _split_party(party, capacity, max_parts=8):
    """Chunks of the party that each fit the list's per-gender max (TAO: 10 women /
    10 men per submission). One chunk when capacity is unknown, nothing needs
    splitting, or a gender that is needed has no room at all (the normal
    unavailable path handles that)."""
    female, male = int(party.get("female_count") or 0), int(party.get("male_count") or 0)
    whole = [{"female_count": female, "male_count": male}]
    if not isinstance(capacity, dict):
        return whole
    try:
        cap_f, cap_m = int(capacity.get("female") or 0), int(capacity.get("male") or 0)
    except (TypeError, ValueError):
        return whole
    if (female and cap_f < 1) or (male and cap_m < 1) or (female <= cap_f and male <= cap_m):
        return whole
    chunks = []
    while (female > 0 or male > 0) and len(chunks) < max_parts:
        f, m = min(female, cap_f) if female else 0, min(male, cap_m) if male else 0
        chunks.append({"female_count": f, "male_count": m})
        female, male = female - f, male - m
    if female > 0 or male > 0:
        return whole  # would need more submissions than we allow: leave to the normal path
    return chunks


class Worker:
    def __init__(self, api, ledger, tao=None, drais=None, *, mode="dry-run", evidence_dir=None,
                 now=None, sleep=time.sleep, email_wait_seconds=None, alerts=None,
                 job_time_cap=None, hold_emails=None, urvenue=None, speakeasy=None, mrblack=None):
        self.api, self.ledger, self.mode = api, ledger, mode
        self.tao, self.drais = tao or TaoBooker(), drais or DraisBooker()
        self.urvenue = urvenue or UrvenueBooker()
        self.speakeasy = speakeasy or SpeakeasyBooker()
        self.mrblack = mrblack or MrBlackBooker()
        self.evidence_dir = Path(evidence_dir or os.environ.get("AMY_WORKER_DIR", "/data/worker")) / "evidence"
        self.now, self.sleep = now or time.time, sleep
        self.email_wait = (int(os.environ.get("AMY_WORKER_EMAIL_WAIT_SECONDS", "900"))
                           if email_wait_seconds is None else email_wait_seconds)
        self.job_time_cap = (int(os.environ.get("AMY_WORKER_JOB_SECONDS", str(JOB_TIME_CAP_SECONDS)))
                             if job_time_cap is None else job_time_cap)
        # Thomas, Nov 23 2026: the worker never considers duplicates. Each
        # sign-up is booked. The per-job ledger still skips a night already
        # submitted for this job, and SubmissionUncertain is never retried.
        self.alerts = (os.environ.get("AMY_WORKER_ALERTS", "").lower() == "true" if alerts is None else alerts)
        # Thomas, Nov 21 2026: email the guest (team@ on BCC) once when their
        # request goes on hold (list not open yet / access code / closed with
        # no open fallback), and again only when the hold materially changes.
        self.hold_emails = (os.environ.get("AMY_WORKER_HOLD_EMAIL", "true").lower() not in ("0", "false", "no", "off")
                            if hold_emails is None else hold_emails)
        from worker_brand import scope_from_env
        self.brand, self.exclude_brands = scope_from_env()

    def _in_brand_scope(self, raw):
        from worker_brand import in_scope
        return in_scope(raw, self.brand, self.exclude_brands)

    # -- one cycle --
    def run_once(self):
        if self.mode == "live":
            return self._live_once()
        return self._dry_run_once()

    def _dry_run_once(self):
        """Read-only: rehearse the soonest future queued job, stop before submit."""
        import queue_service
        code, body = self.api.jobs("queued", 100)
        if code != 200:
            return {"status": "error", "reason": f"queue read HTTP {code}"}
        today = queue_service.booking_today(self.now())
        jobs = sorted(body.get("jobs") or [], key=lambda j: ((j.get("raw") or {}).get("start_date") or "9999", j.get("created") or 0))
        for job in jobs:
            raw = job.get("raw") or {}
            if not self._in_brand_scope(raw):
                continue
            if queue_service.source_policy(job["ref"], raw, today):
                continue
            try:
                result = self._book_all(job, raw, rehearse=True)
            except Stop as stop:
                return {"status": "rehearsal_stopped", "ref": job["ref"], "action": stop.action, "reason": stop.reason}
            return {"status": "rehearsed", "ref": job["ref"], "nights": result}
        return {"status": "idle"}

    def run_pickup(self, max_jobs=RUN_MAX_JOBS):
        """One scheduled run: claim and finish one job at a time until the
        queue is empty, a claim is refused, or max_jobs were handled."""
        ensure_browser()
        results = []
        for _ in range(max_jobs):
            result = self._live_once()
            results.append(result)
            if result.get("status") in ("idle", "claim_refused", "not_assigned", "error"):
                break
        handled = [r for r in results if r.get("ref") and r.get("status") not in ("not_assigned",)]
        return {"status": "run_done", "handled": len(handled), "results": results}

    def _live_once(self):
        code, body = self.api.claim()
        if code != 200:
            return {"status": "claim_refused", "http": code, "reason": (body or {}).get("error") if isinstance(body, dict) else body}
        jobs = body.get("jobs") or []
        if not jobs:
            return {"status": "idle"}
        job = jobs[0]
        if job.get("state") != "assigned" or not job.get("claim_token"):
            return {"status": "not_assigned", "ref": job.get("ref"), "state": job.get("state")}
        return self.process(job)

    # -- one job --
    def process(self, job):
        ref, token, raw = job["ref"], job["claim_token"], job.get("raw") or {}
        try:
            try:
                lock = box_lock(ref)
                lock.__enter__()
            except Exception as exc:  # noqa: BLE001 - lock timeout: nothing was touched yet
                raise Stop("retry", f"Box browser busy (AMYI computerUse holds the TAO lock): {exc}")
            try:
                stall_watchdog.mark_progress(self.evidence_dir.parent, ref)
                return self._run_job(job, ref, token, raw)
            finally:
                lock.__exit__(None, None, None)
        except Stop as stop:
            return self._finish_stop(ref, token, raw, stop)
        except Exception as exc:  # noqa: BLE001 - never loop on an unknown failure
            return self._handle_unexpected(job, ref, token, raw, exc)

    def _run_job(self, job, ref, token, raw):
        """Run one job under the hard time cap so a hung page cannot stall the pickup."""
        return run_with_deadline(
            lambda: self._process(job, ref, token, raw),
            self.job_time_cap,
            on_expire=lambda: self._unstick_browser(ref),
            clock=self.now,
        )

    def _unstick_browser(self, ref):
        log.warning("Job %s hit the %ss time cap; unsticking the booking browser",
                    ref, self.job_time_cap)
        try:
            import browser_host
            browser_host.restart()
        except Exception:  # noqa: BLE001
            log.exception("Could not unstick the booking browser after the job time cap")

    def _finish_stop(self, ref, token, raw, stop):
        meta = {"worker": "railway", **stop.extra}
        if stop.action == "retry":
            meta["submission_attempted"] = False
        if stop.action == "confirm_retry":
            # Booked; only the confirmation failed. The queue retries the
            # confirmation alone with backoff (no rebook). An older queue
            # without this action, or a job with no saved booking, refuses
            # (409): fall back to manual exactly as before.
            code, body = self.api.update(ref, token, "confirm_retry", meta, stop.reason)
            if code == 200:
                log.warning("Job %s -> confirmation retry scheduled: %s", ref, stop.reason)
                return {"status": "confirm_retry", "ref": ref, "reason": stop.reason, "http": code,
                        "state": (body or {}).get("state") if isinstance(body, dict) else None}
            stop = Stop("manual", stop.reason, **stop.extra)
            meta = {"worker": "railway", **stop.extra}
        code, body = self.api.update(ref, token, stop.action, meta, stop.reason)
        log.warning("Job %s -> %s: %s (HTTP %s)", ref, stop.action, stop.reason, code)
        if stop.action in ("manual", "uncertain"):
            self._alert(ref, stop.action, stop.reason, raw)
        return {"status": stop.action, "ref": ref, "reason": stop.reason, "http": code}

    def _unresolved_submits(self, job, ref, raw):
        """Reconcile before any retry: venue|night submits that started with no
        verified result, from the local ledger (incl. fallback venues and
        split parts) and the queue's saved progress. Booked nights are safe."""
        out = []
        prefix = f"{ref}|"
        for key, entry in (self.ledger._load() or {}).items():
            if key.startswith(prefix) and not key.endswith("|emails") and (entry or {}).get("state") == "submitting" \
                    and not ((entry or {}).get("record") or {}).get("verified"):
                out.append(key[len(prefix):])
        try:
            import worker_store
            progress = ((job.get("metadata") or {}).get("progress") or {})
            for night in worker_store.unresolved_submits(progress):
                local = self.ledger.get(f"{ref}|{night}") or {}
                if not ((local.get("record") or {}).get("verified")):
                    out.append(night)
        except Exception:  # noqa: BLE001
            pass
        return sorted(set(out))

    def _handle_unexpected(self, job, ref, token, raw, exc):
        """Recover a crashed job (TargetClosedError, Chrome crash, CDP drop,
        network/session timeout). Reconcile first: a submit with no verified
        result is escalated as uncertain and NEVER retried. Otherwise restart
        the browser and retry in place with backoff, up to UNEXPECTED_TRIES
        tries in total (verified nights are reused, never resubmitted), then
        hand the job back to the queue with a short backoff."""
        log.exception("Job %s failed unexpectedly", ref)
        tries = 1
        while True:
            pending = self._unresolved_submits(job, ref, raw)
            if pending:
                reason = (f"Worker error ({type(exc).__name__}: {str(exc)[:300]}) after a submit started on "
                          f"{', '.join(pending)} with no confirmed result; reconcile before any retry. Not resubmitted")
                self.api.update(ref, token, "uncertain", {"worker": "railway", "unresolved": pending}, reason)
                self._alert(ref, "uncertain", reason, raw)
                return {"status": "uncertain", "ref": ref, "reason": reason}
            if not retryable_browser_error(exc) or tries >= UNEXPECTED_TRIES:
                break
            delay = UNEXPECTED_BACKOFF[min(tries - 1, len(UNEXPECTED_BACKOFF) - 1)]
            log.warning("Job %s: recoverable error (%s); restarting the browser and retrying in %ss (try %d/%d)",
                        ref, type(exc).__name__, delay, tries + 1, UNEXPECTED_TRIES)
            try:
                import browser_host
                browser_host.restart()
            except Exception:  # noqa: BLE001
                log.exception("Browser restart failed before retry")
            self.sleep(delay)
            tries += 1
            try:
                return self._run_job(job, ref, token, raw)
            except Stop as stop:
                return self._finish_stop(ref, token, raw, stop)
            except Exception as retry_exc:  # noqa: BLE001
                log.exception("Job %s retry %d failed", ref, tries)
                exc = retry_exc
        # Nothing is mid-submit: hand back to the queue with a backoff. The
        # queue's own attempt limit (3 claims) moves it to manual after that.
        kind = "recoverable" if retryable_browser_error(exc) else "unexpected"
        return self._finish_stop(ref, token, raw, Stop(
            "retry",
            f"Worker error ({type(exc).__name__}: {str(exc)[:300]}); nothing mid-submit, "
            f"auto-retry after {tries} tr{'y' if tries == 1 else 'ies'}",
            kind=kind, retry_in=UNEXPECTED_REQUEUE_SECONDS if kind == "recoverable" else 900,
        ))

    def _check_guest_details(self, job, ref, token, raw):
        """Tom's Dec 5 2026 spec sec 7: never book on an emoji-only/invalid name or
        a malformed ZIP and never invent details. Ask the guest ONCE (PME
        branded, Tom's LAVO wording), then keep the job pending until the
        corrected details arrive (owner-correct requeues it). Nothing submitted."""
        import guest_validation as gv
        codes = gv.problems(raw)
        if not codes:
            return
        if "email" in codes:
            raise Stop("manual", "Guest email is missing or invalid, so the guest cannot be asked for a correction; "
                       "nothing submitted", kind="invalid_details")
        base = ref.split(":")[0]
        key = f"{ref}|correction"
        sent = (self.ledger.get(key) or {}).get("message_id") or \
            (((job.get("metadata") or {}).get("progress") or {}).get("correction") or {}).get("message_id")
        if base in gv.NO_CORRECTION_EMAIL_REFS:
            sent = sent or "asked-by-hand"
        if not sent and self._posh_guest_suppressed(job, ref, raw, "correction"):
            sent = "paused"
            entry = {"message_id": sent, "codes": codes, "sent_at": self.now(), "paused": True}
            self.ledger.put(key, entry)
            self._mark_posh_guest_skip(ref, token, "correction")
            if token:
                self.api.update(ref, token, "progress", {"progress": {"correction": entry}})
            log.info("Job %s: Posh guest correction email paused; nothing submitted", ref)
        if not sent:
            from config import venues as venue_cfg
            provider = venue_cfg.provider_label((raw.get("venues") or [""])[0])
            payload = self._stamp_source(gv.correction_email(raw, codes, provider=provider), raw)
            try:
                code, body = self.api.send_branded(payload)
            except (OSError, ValueError) as exc:
                code, body = None, {"result": type(exc).__name__}
            result = (body or {}).get("result") if isinstance(body, dict) else None
            if code == 200 and isinstance(result, dict) and result.get("sent") and result.get("id"):
                sent = str(result["id"])
            elif code == 200 and (isinstance(result, dict) and result.get("duplicate")):
                sent = str((result.get("prior") or {}).get("id") or "duplicate")
            else:
                raise Stop("retry", f"Guest details need a correction ({', '.join(codes)}) but the correction email "
                           f"did not send (HTTP {code}); will retry, nothing submitted", kind="form_error",
                           retry_in=900)
            entry = {"message_id": sent, "codes": codes, "sent_at": self.now()}
            self.ledger.put(key, entry)
            if token:
                self.api.update(ref, token, "progress", {"progress": {"correction": entry}})
            log.info("Job %s: correction email sent to the guest (%s)", ref, ", ".join(codes))
        note = "paused, not sent" if sent == "paused" else "sent once"
        raise Stop("retry", f"Waiting for the guest to send valid details ({', '.join(codes)}); correction email "
                   f"{note}, nothing submitted", kind="awaiting_customer")

    @staticmethod
    def _safe_nights(raw):
        try:
            return source_nights(raw)
        except Exception:  # noqa: BLE001
            return []

    @staticmethod
    def _is_mrblack_job(raw):
        from config import rules
        venues = [v for v in ((raw or {}).get("venues") or []) if v]
        return bool(venues) and all(rules.is_mrblack_venue(v) for v in venues)

    @staticmethod
    def _is_drais_email_job(raw, bookings):
        """True only when confirmations should use the Drai's email-only
        template. A closed / no-list Drai's night that fell back to a TAO
        club uses the normal nightclub confirmation (and fallback notice)."""
        from config import rules
        if not any(rules.is_drais(v) for v in raw.get("venues") or []):
            return False
        rows = [b.get("record") or b for b in (bookings or ())]
        return bool(rows) and all(rules.is_drais(r.get("venue")) for r in rows)

    def _process(self, job, ref, token, raw):
        import queue_service
        self._job_raw = raw
        today = queue_service.booking_today(self.now())
        reason = queue_service.source_policy(ref, raw, today)
        if reason == queue_service.TICKETS_ALREADY_PURCHASED:
            # Genderless Posh ticket on a tickets-only night. Do not book,
            # do not send the buy-tickets email, and do not alert the owner.
            raise Stop("close", reason)
        if reason:
            raise Stop("manual", reason)
        from config import rules
        if not self._is_mrblack_job(raw):
            self._check_guest_details(job, ref, token, raw)
        waiting = []
        self._booked_so_far = []
        try:
            bookings = self._book_all(job, raw, rehearse=False, token=token, waiting=waiting)
        except Stop as stop:
            # A closed / access-code night with no open fallback stops the job
            # before the end; the guest still hears (once) what is on hold.
            tickets_only = list(getattr(self, "_tickets_only", []) or [])
            if tickets_only:
                self._notify_tickets_only(job, ref, token, raw, tickets_only)
            drais = self._is_drais_email_job(raw, self._booked_so_far)
            if (not drais and stop.action == "retry" and stop.extra.get("hold_kind")
                    and stop.extra.get("venue") and stop.extra.get("night")):
                held = [(v, n, "unposted") for v, n, _ in waiting]
                held.append((stop.extra["venue"], stop.extra["night"], stop.extra["hold_kind"]))
                self._notify_hold(job, ref, token, raw, held, booked=bool(self._booked_so_far))
            raise
        tickets_only = list(getattr(self, "_tickets_only", []) or [])
        tickets_marker = self._notify_tickets_only(job, ref, token, raw, tickets_only) if tickets_only else None
        drais = self._is_drais_email_job(raw, bookings)
        if waiting:
            # Some nights of this request are only waiting for their guest list
            # to be posted. Confirm everything booked so far in ONE guest and
            # ONE team email now; the nights booked later go out together in
            # one "Updated:" email (Thomas, Nov 19 2026: one email per request,
            # never one per venue/night). Nothing is submitted for the
            # waiting nights, so this stays a pre-submit retry.
            already = (self.ledger.get(f"{ref}|emails") or {}).get("receipts") or \
                ((job.get("metadata") or {}).get("progress") or {}).get("emails")
            # Only the first partial confirmation goes out early; nights booked
            # later wait until the whole request is done (one Updated email).
            confirmation = None
            if bookings and not drais and not already and not (
                    (job.get("metadata") or {}).get("skip_emails") or self._add_night_meta(job)):
                receipts = self._send_emails(job, ref, token, raw, bookings, drais=False,
                                             pending=[(v, n) for v, n, _ in waiting])
                confirmation = next((r["id"] for r in receipts if r["kind"] == "guest"), None)
            elif already and not drais:
                confirmation = (already or {}).get("guest")
            if not drais:
                # The partial confirmation above already names the waiting
                # nights ("Still to come"), so it counts as the hold notice;
                # otherwise one hold-status email goes out (deduped).
                self._notify_hold(job, ref, token, raw, [(v, n, "unposted") for v, n, _ in waiting],
                                  booked=bool(bookings), confirmation_id=confirmation)
            first = waiting[0][2]
            reason = first.reason if len(waiting) == 1 else (
                f"{len(waiting)} night(s) waiting for their guest list to be posted ("
                + "; ".join(f"{v} {n}" for v, n, _ in waiting) + "); nothing submitted for them")
            raise Stop("retry", reason, kind="unposted")
        if not bookings and tickets_only:
            if (tickets_marker or {}).get("paused"):
                team_id = (tickets_marker or {}).get("team_id")
                evidence = {"verified": True, "worker": "railway", "tickets_only": tickets_only,
                            "bookings": [], "posh_guest_email_paused": True,
                            "email_receipts": ([{"kind": "team", "id": str(team_id)}] if team_id else [])}
                reason = "Tickets-only guest email paused; team summary sent"
                self._clear_exemption(ref, token)
                code, body = self.api.update(ref, token, "complete", {"evidence": evidence}, reason)
                if code != 200:
                    raise Stop("manual", f"Tickets-only team email sent but completion refused (HTTP {code}: "
                               f"{(body or {}).get('error') if isinstance(body, dict) else body}); DO NOT rebook",
                               evidence=evidence)
                log.info("Job %s complete (tickets-only, Posh guest email paused): %s",
                         ref, [i.get("date") for i in tickets_only])
                return {"status": "done", "ref": ref, "evidence": evidence}
            mid = (tickets_marker or {}).get("message_id")
            if not mid or mid == "duplicate":
                raise Stop("retry", "Tickets-only email not sent yet; will try at the next pickup")
            evidence = {"verified": True, "worker": "railway", "tickets_only": tickets_only,
                        "bookings": [], "email_receipts": [{"kind": "guest", "id": str(mid)}]}
            reason = "Dec 25 tickets-only email sent per Tom Nov 27"
            if not any(i.get("date") == "2026-12-25" for i in tickets_only):
                nights = ", ".join(sorted({i["date"] for i in tickets_only}))
                reason = f"{nights} tickets-only email sent; guest list is not available"
            self._clear_exemption(ref, token)
            code, body = self.api.update(ref, token, "complete", {"evidence": evidence}, reason)
            if code != 200:
                raise Stop("manual", f"Tickets-only email sent but completion refused (HTTP {code}: "
                           f"{(body or {}).get('error') if isinstance(body, dict) else body}); DO NOT rebook",
                           evidence=evidence)
            log.info("Job %s complete (tickets-only): %s", ref, [i.get("date") for i in tickets_only])
            return {"status": "done", "ref": ref, "evidence": evidence}
        evidence = {"verified": True, "worker": "railway", "bookings": [b["record"] for b in bookings]}
        if tickets_only:
            evidence["tickets_only"] = tickets_only
        skip_emails = bool((job.get("metadata") or {}).get("skip_emails") or self._add_night_meta(job))
        mrblack_job = self._is_mrblack_job(raw)
        if mrblack_job:
            # Branded Scottsdale confirmation + team summary were already sent at intake (main.py).
            reason = "Added to MrBlack by worker"
        elif skip_emails:
            evidence["confirmation_deferred"] = True
            reason = "Added night; confirmation deferred"
        else:
            self._apply_email_receipts(evidence, job, ref, self._send_emails(
                job, ref, token, raw, bookings, drais=drais))
            reason = "Booked by Railway worker"
        self._clear_exemption(ref, token)
        code, body = self.api.update(ref, token, "complete", {"evidence": evidence}, reason)
        if code != 200:
            raise Stop("manual", f"Booked and emailed but completion refused (HTTP {code}: "
                       f"{(body or {}).get('error') if isinstance(body, dict) else body}); DO NOT rebook",
                       evidence=evidence)
        log.info("Job %s complete: %s", ref, [b["record"].get("order_id") or b["record"].get("entry_id") or b["record"].get("system") for b in bookings])
        return {"status": "done", "ref": ref, "evidence": evidence}

    def _book_all(self, job, raw, *, rehearse, token=None, waiting=None):
        """Book every requested venue/night. With `waiting` (a list), a night
        whose list is simply not posted yet is recorded there and the other
        nights still book; without it the first such night stops the job."""
        import tao_portal
        with tao_portal.using_signup(raw):
            return self._book_all_with_promoter(job, raw, rehearse=rehearse, token=token, waiting=waiting)

    def _book_all_with_promoter(self, job, raw, *, rehearse, token=None, waiting=None):
        from config import rules
        from rules_engine import ActionNeeded, normalize_guest_request
        if self._is_mrblack_job(raw):
            request = {
                "name": (raw.get("name") or "").strip(),
                "first_name": (raw.get("first_name") or "").strip(),
                "last_name": (raw.get("last_name") or "").strip(),
                "email": (raw.get("email") or "").strip(),
                "phone": (raw.get("phone") or "").strip(),
                "female_count": int(raw.get("female_count") or 0),
                "male_count": int(raw.get("male_count") or 0),
                "venues": [rules.scottsdale_venue([v]) or v for v in (raw.get("venues") or []) if v],
                "start_date": raw.get("start_date"),
                "end_date": raw.get("end_date") or raw.get("start_date"),
            }
        else:
            try:
                request = normalize_guest_request(raw)
            except ActionNeeded as exc:
                raise Stop("manual", exc.issue)
            except (KeyError, ValueError, TypeError) as exc:
                raise Stop("manual", f"Source request malformed ({exc})")
        self._job_raw = raw
        progress = ((job.get("metadata") or {}).get("progress") or {}).get("bookings") or {}
        self._progress_bookings = progress if isinstance(progress, dict) else {}
        out = []
        self._booked_so_far = out
        self._tickets_only = []
        self.tao.reset()
        nights = source_nights(raw)
        add = self._add_night_meta(job)
        parent_ref = (job.get("metadata") or {}).get("parent_ref") or job["ref"]
        if add and add.get("venue") and add.get("date"):
            nights = [(add["venue"], add["date"])]
        for venue, night in nights:
            key = night_key(job["ref"], venue, night)
            parent_key = night_key(parent_ref, venue, night)
            saved = progress.get(f"{venue}|{night}") or (self.ledger.get(key) or {}).get("record")
            if not (saved and saved.get("verified")) and parent_ref != job["ref"]:
                saved = (self.ledger.get(parent_key) or {}).get("record")
                if saved and saved.get("verified"):
                    key = parent_key
            if saved and saved.get("verified"):
                out.append({"record": saved, "meta": (self.ledger.get(key) or {}).get("meta", {})})
                continue
            submitting = (self.ledger.get(key) or {}).get("state") == "submitting"
            if not submitting and parent_ref != job["ref"]:
                submitting = (self.ledger.get(parent_key) or {}).get("state") == "submitting"
            if not rehearse and submitting:
                raise Stop("uncertain", f"{venue} {night}: a submit started earlier with no confirmed result; "
                           "check TAO/Speakeasy before any resubmit")
            # A nightclub already booked this date (requested or fallback)
            # fills that nightclub slot; a dayclub on the same date is separate.
            # Owner add-night jobs may book an additional venue on a night that
            # already has a different club, and only skip the exact venue+date.
            if rules.is_nightclub(venue):
                if add:
                    existing = self._existing_venue_booking(
                        [job["ref"], parent_ref], venue, night, out)
                else:
                    existing = self._existing_night_booking(job["ref"], night, out)
                    if existing and self._planned_other_nightclub(raw, venue, night, existing):
                        # Multi-club nightly plan (Dec 30 2026): the guest asked for
                        # this club AND another nightclub on the same date, so a
                        # different club already booked that night does not fill it.
                        existing = None
                if existing and rules.is_nightclub((existing.get("record") or {}).get("venue")):
                    if add:
                        ev = (existing.get("record") or {}).get("venue")
                        if ev == venue:
                            out.append(existing)
                            continue
                    else:
                        out.append(existing)
                        continue
            policy = rules.date_tickets_only(date.fromisoformat(night), venue)
            if policy:
                tickets = list(policy.get("tickets") or [])
                url = policy.get("url") or (tickets[0]["url"] if tickets else "")
                self._tickets_only.append({
                    "requested_venue": venue,
                    "date": night,
                    "ticket_venue": policy.get("venue") or "",
                    "url": url,
                    "tickets": tickets,
                })
                continue
            if any(rules.is_manual_venue(v) for v in (raw.get("venues") or [])):
                raise Stop("manual", "Requested venue stays manual")
            override = rules.date_venue_override(date.fromisoformat(night), venue)
            if override:
                if add:
                    existing = self._existing_venue_booking(
                        [job["ref"], parent_ref], venue, night, out)
                else:
                    existing = self._existing_night_booking(job["ref"], night, out)
                if existing and rules.is_nightclub((existing.get("record") or {}).get("venue")):
                    if not add or (existing.get("record") or {}).get("venue") == venue:
                        out.append(existing)
                        continue
                try:
                    item = self._book_tao(job["ref"], override, night, request, rehearse, token, partial=False)
                except Stop as stop:
                    if (waiting is None or stop.action != "retry"
                            or stop.extra.get("kind") != "unposted"):
                        raise
                    waiting.append((venue, night, stop))
                    continue
                item.setdefault("meta", {})["fallback"] = True
                item["meta"]["fallback_from"] = venue
                if item.get("record"):
                    item["record"]["fallback"] = True
                if item:
                    out.append(item)
                continue
            if rules.is_mrblack_venue(venue):
                item = self._book_mrblack(job["ref"], venue, night, request, rehearse, token)
            elif rules.is_door_venue(venue):
                night_date = date.fromisoformat(night)
                short = "ZOUK" if rules.is_zouk(venue) else "Ghostbar"
                if rules.venue_open_on(venue, night_date) is False:
                    # Closed / no-list ZOUK or Ghostbar night (<venue>-night-rules.json):
                    # the same DEFAULT_ROUTING fallback (OMNIA first) as Drai's.
                    try:
                        item = self._fallback_nightclub(
                            job["ref"], venue, night, night_date, request, rehearse, token, out,
                            Stop("retry", f"{venue} {night}: closed that night per Tom's {short} rules; nothing submitted",
                                 kind="unavailable"))
                    except Stop as stop:
                        if (waiting is None or stop.action != "retry"
                                or stop.extra.get("kind") != "unposted"):
                            raise
                        waiting.append((venue, night, stop))
                        continue
                else:
                    item = self._book_door_venue(job["ref"], venue, night, request, rehearse, token)
            elif rules.is_drais(venue):
                night_date = date.fromisoformat(night)
                if rules.venue_open_on(venue, night_date) is False:
                    # Closed / no-list Drai's night: same DEFAULT_ROUTING
                    # fallback as a dark TAO or closed LIV/XS night.
                    try:
                        item = self._fallback_nightclub(
                            job["ref"], venue, night, night_date, request, rehearse, token, out,
                            Stop("retry", f"{venue} {night}: does not operate that night; nothing submitted",
                                 kind="unavailable"))
                    except Stop as stop:
                        if (waiting is None or stop.action != "retry"
                                or stop.extra.get("kind") != "unposted"):
                            raise
                        waiting.append((venue, night, stop))
                        continue
                else:
                    item = self._book_drais(job["ref"], venue, night, request, rehearse, token)
            else:
                try:
                    item = self._book_requested_or_fallback(
                        job["ref"], venue, night, request, rehearse, token, partial=bool(out), booked=out)
                except Stop as stop:
                    if (waiting is None or stop.action != "retry"
                            or stop.extra.get("kind") != "unposted"):
                        raise
                    waiting.append((venue, night, stop))
                    continue
            if item:
                out.append(item)
        self._complete_remainders(job, request, rehearse, token, out)
        if not (add or (job.get("metadata") or {}).get("skip_marquee")
                or self._ref_skips_marquee(job.get("ref"))):
            self._add_marquee_dayclub(job["ref"], nights, request, rehearse, token, out)
        return out

    def _ref_skips_marquee(self, ref):
        """Optional per-ref skip list in AMY_WORKER_DIR/skip_marquee_refs (one ref per line).
        Used when a job must retry a nightclub without booking another Marquee
        Dayclub add-on, and the queue job does not carry skip_marquee metadata.
        """
        if not ref or not getattr(self, "ledger", None):
            return False
        path = Path(self.ledger.path).resolve().parent / "skip_marquee_refs"
        try:
            names = {line.strip() for line in path.read_text().splitlines()
                     if line.strip() and not line.strip().startswith("#")}
        except OSError:
            return False
        return ref in names

    def _add_marquee_dayclub(self, ref, nights, request, rehearse, token, out):
        """Add Marquee Dayclub on each itinerary date it is open, through 2027-03-31."""
        from config import rules
        if nights and all(rules.is_drais(v) or rules.is_door_venue(v) or rules.is_mrblack_venue(v) for v, _ in nights):
            return
        dates = []
        for _, night in nights:
            if night not in dates:
                dates.append(night)
        for night in dates:
            if night > rules.MARQUEE_DAYCLUB_PUSH_END:
                continue
            if rules.date_venue_override(date.fromisoformat(night)):
                continue  # night remapped to a specific club; don't also add MDC
            if rules.date_tickets_only(date.fromisoformat(night)):
                continue  # tickets-only night; no guest list, including MDC
            key = night_key(ref, "Marquee Dayclub", night)
            saved = (self.ledger.get(key) or {}).get("record") or {}
            if saved.get("verified") and saved.get("order_id"):
                if not any((i.get("record") or {}).get("venue") == "Marquee Dayclub"
                           and (i.get("record") or {}).get("date") == night for i in out):
                    out.append({"record": saved, "meta": (self.ledger.get(key) or {}).get("meta") or {}})
                continue
            if any((i.get("record") or {}).get("venue") == "Marquee Dayclub"
                   and (i.get("record") or {}).get("date") == night for i in out):
                continue
            try:
                item = self._book_tao(ref, "Marquee Dayclub", night, request, rehearse, token, partial=False)
            except Stop as stop:
                if stop.extra.get("kind") in ("unposted", "unavailable", "access_code", "form_error"):
                    continue  # not open / not bookable that day; skip
                raise
            out.append(item)

    @staticmethod
    def _planned_other_nightclub(raw, venue, night, existing):
        """True when the job's nightly plan asks for `venue` on `night` and the
        existing nightclub booking that night is a different club that the plan
        also asks for on that same night (guest picked several clubs)."""
        from config import rules
        import request_plan
        if not (raw or {}).get("itinerary"):
            return False
        try:
            pairs = set(request_plan.requested_pairs(raw))
        except (KeyError, TypeError, ValueError):
            return False
        venue = rules.normalize_venue_name(venue)
        if (venue, night) not in pairs:
            return False
        ev = rules.normalize_venue_name((existing.get("record") or {}).get("venue"))
        if not ev or ev == venue:
            return False
        origin = (existing.get("meta") or {}).get("fallback_from") or (existing.get("record") or {}).get("fallback_from")
        if origin and rules.normalize_venue_name(origin) == venue:
            return False  # this club already fell back to that other club
        same_night = {v for v, n in pairs if n == night and rules.is_nightclub(v)}
        return ev in same_night and len(same_night) > 1

    def _existing_night_booking(self, ref, night, booked):
        """Reuse a verified nightclub booking already made for this job on this
        date (requested venue or a fallback), so a later pass does not resubmit."""
        from config import rules
        for item in booked:
            rec = item.get("record") or {}
            if rec.get("verified") and rec.get("date") == night and rules.is_nightclub(rec.get("venue")) and (
                    rec.get("order_id") or rec.get("system")):
                return item
        for key, rec in (getattr(self, "_progress_bookings", None) or {}).items():
            # Saved on the queue by whichever worker booked it (resume after a
            # crash or on another box without this ledger).
            if isinstance(rec, dict) and str(key).endswith(f"|{night}") and rec.get("verified") and \
                    rec.get("date") == night and rules.is_nightclub(rec.get("venue")) and (
                    rec.get("order_id") or rec.get("system")):
                return {"record": rec, "meta": {}}
        prefix, suffix = f"{ref}|", f"|{night}"
        for key, entry in (self.ledger._load() or {}).items():
            rec = (entry or {}).get("record") or {}
            if key.startswith(prefix) and key.endswith(suffix) and rules.is_nightclub(rec.get("venue")) and rec.get("verified") and (
                    rec.get("order_id") or rec.get("system")):
                return {"record": rec, "meta": (entry or {}).get("meta") or {}}
        return None


    def _existing_venue_booking(self, refs, venue, night, booked=None):
        """Reuse a verified booking of this exact venue and date across refs."""
        for item in booked or []:
            rec = item.get("record") or {}
            if rec.get("verified") and rec.get("date") == night and rec.get("venue") == venue and (
                    rec.get("order_id") or rec.get("system")):
                return item
        for ref in dict.fromkeys(r for r in (refs or []) if r):
            entry = self.ledger.get(night_key(ref, venue, night)) or {}
            rec = entry.get("record") or {}
            if rec.get("verified") and rec.get("venue") == venue and rec.get("date") == night and (
                    rec.get("order_id") or rec.get("system")):
                return {"record": rec, "meta": entry.get("meta") or {}}
        return None

    def _add_night_meta(self, job):
        meta = job.get("metadata") or {}
        add = meta.get("add_night")
        return add if isinstance(add, dict) else None

    def _previous_nightclub(self, night, booked):
        prev = (date.fromisoformat(night) - timedelta(days=1)).isoformat()
        from config import rules
        for item in booked:
            rec = item.get("record") or {}
            if rec.get("date") == prev and rules.is_nightclub(rec.get("venue")):
                return rec["venue"]
        return None

    def _book_requested_or_fallback(self, ref, venue, night, request, rehearse, token, partial, booked):
        """Book the requested venue first. If it is closed, needs a code, or
        is not operating that night, fall through DEFAULT_ROUTING (OMNIA first)
        rather than parking the night as manual. A verified-dark night skips
        the TAO lookup and does not retry the requested venue. Lists not yet
        posted on a night the venue does operate still retry."""
        FALLBACK_KINDS = ("unposted", "unavailable", "access_code")
        from config import rules
        from rules_engine import fallback_venues_for, venue_operates_that_night
        night_date = date.fromisoformat(night)
        if rules.is_speakeasy_liv(venue) or rules.is_urvenue(venue):
            # Known-dark night (e.g. XS on Sunday): skip the list add and
            # fall through DEFAULT_ROUTING (OMNIA first, then TAO).
            # LIV Nightclub and XS are nightclubs (closed -> fallback).
            # LIV Beach and Encore are dayclubs (closed -> hold).
            nightclub = venue in rules.URVENUE_NIGHTCLUBS or venue in rules.SPEAKEASY_LIV_NIGHTCLUBS
            book = self._book_speakeasy_liv if rules.is_speakeasy_liv(venue) else self._book_urvenue
            if nightclub and rules.venue_open_on(venue, night_date) is False:
                return self._fallback_nightclub(
                    ref, venue, night, night_date, request, rehearse, token, booked,
                    Stop("retry", f"{venue} {night}: does not operate that night; nothing submitted",
                         kind="unavailable"))
            try:
                return book(ref, venue, night, request, rehearse, token)
            except Stop as raised:
                kind = raised.extra.get("kind")
                if kind == "unposted":
                    raise Stop("retry", raised.reason, kind="unposted")
                if kind != "closed":
                    raise
                if not nightclub:
                    # LIV Beach / Encore: hold (one hold email) and re-check hourly.
                    raise Stop("retry", raised.reason, kind="closed", venue=venue, night=night,
                               hold_kind="closed")
                # LIV / XS closed: DEFAULT_ROUTING fallback (OMNIA first).
                return self._fallback_nightclub(ref, venue, night, night_date, request, rehearse, token,
                                                booked, Stop("retry", raised.reason, kind="unavailable"))
        from rules_engine import omnia_closed_for_same_day
        if rules.venue_open_on(venue, night_date) is False:
            if venue not in rules.NIGHTCLUBS:
                return None
            stop = Stop("retry", f"{venue} {night}: does not operate that night; nothing submitted",
                        kind="unavailable")
        elif venue == "OMNIA Nightclub" and omnia_closed_for_same_day(night_date, self._today()):
            # Owner rule: OMNIA's Fri/Sat list is closed for same-day sign-ups.
            stop = Stop("retry", f"{venue} {night}: same-day Friday/Saturday list is closed; nothing submitted",
                        kind="unavailable")
        else:
            try:
                return self._book_tao(ref, venue, night, request, rehearse, token, partial)
            except Stop as raised:
                stop = raised
        if stop.extra.get("kind") not in FALLBACK_KINDS:
            raise stop
        # Non-nightclubs (e.g. LAVO): keep retry for an unposted list.
        if venue not in rules.NIGHTCLUBS:
            if stop.extra.get("kind") == "unposted":
                raise Stop("retry", stop.reason, kind="unposted")
            if stop.action == "retry" and stop.extra.get("kind") == "access_code":
                raise Stop("retry", stop.reason, kind="access_code", venue=venue, night=night,
                           hold_kind="access_code")
            raise stop
        if (stop.extra.get("kind") == "unposted" and venue_operates_that_night(venue, night_date)
                and not self._unposted_means_closed(venue, night_date)):
            raise Stop("retry", f"{venue} {night}: guest list not posted on TAO yet; nothing submitted",
                       kind="unposted")
        return self._fallback_nightclub(ref, venue, night, night_date, request, rehearse, token, booked, stop)

    def _book_fallback_alt(self, ref, alt, night, request, rehearse, token):
        """Book one fallback club on its own platform: XS on urvenue, LIV
        Nightclub on Speakeasy, TAO Group clubs on tickets.taogroup.com.
        XS / LIV are never sent to the TAO portal (Tom, Dec 24 2026)."""
        if alt == "XS Nightclub":
            return self._book_urvenue(ref, alt, night, request, rehearse, token)
        if alt == "LIV Nightclub":
            return self._book_speakeasy_liv(ref, alt, night, request, rehearse, token)
        return self._book_tao(ref, alt, night, request, rehearse, token, partial=False)

    def _fallback_nightclub(self, ref, venue, night, night_date, request, rehearse, token, booked, stop):
        """DEFAULT_ROUTING fallbacks (OMNIA first) for a requested nightclub
        that is closed, needs a code, or is not operating that night."""
        FALLBACK_KINDS = ("unposted", "unavailable", "access_code")
        from rules_engine import fallback_venues_for
        prev = self._previous_nightclub(night, booked)
        last_stop = stop
        open_but_failed = []
        for alt in fallback_venues_for(night_date, prev, skip={venue}, today=self._today()):
            alt_key = night_key(ref, alt, night)
            alt_entry = self.ledger.get(alt_key) or {}
            saved = alt_entry.get("record") or {}
            if saved.get("verified") and saved.get("order_id"):
                return {"record": saved, "meta": alt_entry.get("meta") or {}}
            if not rehearse and alt_entry.get("state") == "submitting":
                raise Stop("uncertain", f"{alt} {night}: a submit started earlier with no confirmed result; "
                           "check TAO/Speakeasy before any resubmit")
            try:
                item = self._book_fallback_alt(ref, alt, night, request, rehearse, token)
            except Stop as alt_stop:
                last_stop = alt_stop
                if alt_stop.extra.get("kind") in FALLBACK_KINDS:
                    continue
                if alt in ("XS Nightclub", "LIV Nightclub") and alt_stop.extra.get("kind") in ("closed", "login"):
                    # XS / LIV fallback (Tom, Dec 24 2026): closed on its own
                    # site or night rules, or its login is not configured ->
                    # try the next club in the order.
                    continue
                if alt_stop.extra.get("kind") == "form_error":
                    # Open list, form did not take: try the next open list.
                    open_but_failed.append(alt)
                    continue
                raise
            item.setdefault("meta", {})["fallback"] = True
            item["meta"]["fallback_from"] = venue
            if item.get("record"):
                item["record"]["fallback"] = True
            if not rehearse and item.get("record"):
                self._checkpoint(ref, token, alt_key,
                                 {"state": "booked", "record": item["record"], "meta": item["meta"]})
            return item
        if last_stop.action == "uncertain":
            raise last_stop
        if open_but_failed:
            # Another list is open: retry the booking, never a hold email.
            raise Stop("retry", f"{venue} {night}: closed; open fallback list(s) "
                       f"{', '.join(open_but_failed)} did not take the form; will retry, nothing submitted",
                       kind="form_error")
        raise Stop("retry", f"{venue} {night}: closed, access-code or not operating; "
                   "DEFAULT_ROUTING fallbacks also not bookable yet; nothing submitted",
                   venue=venue, night=night,
                   hold_kind="access_code" if stop.extra.get("kind") == "access_code" else "closed")

    def _today(self):
        import queue_service
        return queue_service.booking_today(self.now())

    def _unposted_means_closed(self, venue, night_date):
        """A requested TAO nightclub whose list is missing counts as CLOSED
        (fall back) when the night is close: tonight, or within
        UNPOSTED_CLOSED_DAYS while other TAO nightclubs already have that
        night's list up (TAO posts nights weeks ahead; a gap that late means
        the venue is dark, e.g. OMNIA Thanksgiving 2026). Far-future nights
        stay a hold until their list is posted."""
        from config import rules
        days_out = (night_date - self._today()).days
        if days_out < 0:
            return False
        if days_out == 0:
            return True
        if days_out > UNPOSTED_CLOSED_DAYS:
            return False
        for other in rules.NIGHTCLUBS:
            if other == venue or other in rules.PAUSED_VENUES:
                continue
            try:
                if self.tao.posted(other, night_date) is True:
                    return True
            except Exception:  # noqa: BLE001
                log.warning("posted() lookup failed for %s %s", other, night_date)
        return False

    def _shot_path(self, ref, venue, night, suffix):
        safe = "".join(c if c.isalnum() else "-" for c in venue)
        return str(self.evidence_dir / ref / f"{night}-{safe}-{suffix}.png")

    def _checkpoint(self, ref, token, key, entry):
        self.ledger.put(key, entry)
        stall_watchdog.mark_progress(self.evidence_dir.parent, ref)
        if token:
            night = key.split("|", 1)[1]
            if entry.get("record"):
                # Booked: save the record AND clear this night's submit flag, so
                # a lost claim later is recoverable (a stale flag on a booked
                # night made Chris Melendez's Dec 5 job look mid-submit).
                body = {"progress": {"bookings": {night: entry.get("record")}, "submitting": {night: False}}}
            else:
                body = {"progress": {"submitting": {night: True}}}
            self.api.update(ref, token, "progress", body)

    def _clear_unsubmitted(self, ref, token, key):
        """The click never registered: drop the submitting flag so the worker can retry."""
        entry = self.ledger.get(key) or {}
        if entry.get("record") or entry.get("state") not in (None, "", "submitting"):
            return
        if entry.get("state") == "submitting":
            self.ledger.pop(key)
        if token:
            night = key.split("|", 1)[1] if "|" in key else key
            self.api.update(ref, token, "progress", {"progress": {"submitting": {night: False}}})

    def _night_party(self, request, night):
        """Women/men for this night (request-level default unless notes/plan override)."""
        override = (getattr(self, "_party_override", None) or {}).get(night)
        if override:
            return {"male_count": int(override["male_count"]), "female_count": int(override["female_count"])}
        import request_plan
        female, male = request_plan.party_for_night(
            getattr(self, "_job_raw", None) or {}, night,
            request["female_count"], request["male_count"])
        return {"male_count": int(male), "female_count": int(female)}

    def _complete_remainders(self, job, request, rehearse, token, out):
        """A list that caps each submission may leave part of the party unbooked
        (its own extra submission was not taken). Place it: same list first
        (unless it just refused), then any other open nightclub list as its own
        booking tied to the first (split_of). Never a hold email; never drops guests."""
        if rehearse:
            return
        from config import rules
        from rules_engine import fallback_venues_for
        ref = job["ref"]
        index = 0
        while index < len(out):
            item = out[index]
            index += 1
            rec = item.get("record") or {}
            rem = rec.get("remainder")
            if not rem or not rec.get("verified"):
                continue
            venue, night = rec["venue"], rec["date"]
            night_date = date.fromisoformat(night)
            key = night_key(ref, venue, night)
            meta = item.setdefault("meta", {})
            prefix, suffix = f"{ref}|", f"|{night}"
            placed = next((e for k, e in (self.ledger._load() or {}).items()
                           if k.startswith(prefix) and k.endswith(suffix)
                           and ((e or {}).get("record") or {}).get("split_of") == venue
                           and ((e or {}).get("record") or {}).get("verified")), None)
            if placed:
                if not any((i.get("record") or {}).get("order_id") == placed["record"].get("order_id") for i in out):
                    out.append({"record": placed["record"], "meta": placed.get("meta") or {}})
                rec.pop("remainder", None)
                continue
            if not rec.get("remainder_same_list_failed"):
                try:
                    listing = self.tao.listing(venue, night_date)
                except Exception:  # noqa: BLE001 - unreadable now; try another list below
                    listing = None
                if (listing and listing.get("listing_type") == "Passes" and not listing.get("access_code_required")
                        and listing.get("price", 0) == 0):
                    for chunk in _split_party(rem, listing.get("capacity")):
                        n = len(rec.get("splits") or []) + 1
                        self._extra_submission(ref, venue, night, listing, request, chunk, token, key, n, n, rec, meta)
                        if rec.get("remainder_same_list_failed") or not rec.get("remainder"):
                            break
                if not rec.get("remainder"):
                    continue
                rem = rec["remainder"]
            booked_venues = {(i.get("record") or {}).get("venue") for i in out
                             if (i.get("record") or {}).get("date") == night}
            prev = self._previous_nightclub(night, out)
            alts = [v for v in fallback_venues_for(night_date, prev, skip=booked_venues | {venue}, today=self._today())
                    if rules.is_nightclub(v)]
            self._party_override = {**(getattr(self, "_party_override", None) or {}), night: rem}
            try:
                for alt in alts:
                    alt_key = night_key(ref, alt, night)
                    alt_entry = self.ledger.get(alt_key) or {}
                    if alt_entry.get("state") == "submitting":
                        raise Stop("uncertain", f"{alt} {night}: a submit started earlier with no confirmed result; "
                                   "check TAO before any resubmit")
                    try:
                        got = self._book_fallback_alt(ref, alt, night, request, rehearse, token)
                    except Stop as stop:
                        if stop.action != "uncertain" and stop.extra.get("kind") in (
                                "unposted", "unavailable", "access_code", "form_error"):
                            continue
                        if (alt in ("XS Nightclub", "LIV Nightclub") and stop.action != "uncertain"
                                and stop.extra.get("kind") in ("closed", "login")):
                            continue
                        raise
                    got["record"]["split_of"] = venue
                    got.setdefault("meta", {})["split_of"] = venue
                    self._checkpoint(ref, token, alt_key, {"state": "booked", "record": got["record"],
                                                           "meta": got["meta"]})
                    rec.pop("remainder", None)
                    self._checkpoint(ref, token, key, {"state": "booked", "record": rec, "meta": meta})
                    out.append(got)
                    break
                else:
                    raise Stop("retry", f"{venue} {night}: booked {rec.get('party')}; the rest of the party {rem} "
                               "is not placed on any open list yet; will retry, no hold, DO NOT rebook the booked part",
                               kind="form_error")
            finally:
                self._party_override.pop(night, None)
        for item in out:
            rec = item.get("record") or {}
            if not rec.get("remainder"):
                rec.pop("remainder", None)
                rec.pop("remainder_same_list_failed", None)

    def _worker_dir(self):
        """AMY_WORKER_DIR (ledger + exemptions + skip_marquee_refs)."""
        return Path(self.ledger.path).resolve().parent

    def _flag_page_load_exemption(self, ref, token, request, venue, night, detail):
        """Flag a load failure for the 8:30 PM GUESTLIST EXEMPTIONS - PME email
        and stamp the job. Does not email the guest or change the retry."""
        import exemptions
        guest = (request or {}).get("name") or " ".join(
            x for x in ((request or {}).get("first_name"), (request or {}).get("last_name")) if x)
        rec = exemptions.flag(
            self._worker_dir(),
            ref=ref,
            guest=guest,
            email=(request or {}).get("email") or "",
            venue=venue,
            night=night,
            reason=exemptions.REASON_PAGE_LOAD,
            suggested_fix=exemptions.SUGGESTED_FIX_PAGE_LOAD,
            party={"female_count": (request or {}).get("female_count"),
                   "male_count": (request or {}).get("male_count")},
            detail=str(detail),
            now=self.now(),
        )
        if token:
            try:
                self.api.update(ref, token, "progress", {"progress": {"exemption": rec}})
            except Exception:  # noqa: BLE001 - a stamp failure must not block the retry
                log.warning("Could not stamp exemption on job %s", ref)

    def _clear_exemption(self, ref, token):
        import exemptions
        exemptions.clear(self._worker_dir(), ref, now=self.now())
        if token:
            try:
                self.api.update(ref, token, "progress", {"progress": {"exemption": None}})
            except Exception:  # noqa: BLE001
                pass

    def _book_tao(self, ref, venue, night, request, rehearse, token, partial):
        import tao_portal
        from config import venues as venue_cfg
        if venue_cfg.never_tao(venue):
            # Central venue config: Scottsdale / urvenue / door venues never go to TAO.
            raise Stop("manual", f"{venue} is not a TAO venue ({venue_cfg.provider_for(venue) or 'unknown'}); "
                       "nothing submitted to TAO")
        key = night_key(ref, venue, night)
        night_date = date.fromisoformat(night)
        posted = self.tao.posted(venue, night_date)
        if posted is False:
            raise Stop("retry", f"{venue} {night}: guest list not posted on TAO yet; nothing submitted", kind="unposted")
        listing, unreadable = None, None
        for attempt in range(LISTING_READ_ATTEMPTS):
            try:
                listing = self.tao.listing(venue, night_date)
                unreadable = None
                break
            except tao_portal.TaoBlocked as exc:
                raise Stop("manual", f"{venue} {night}: {exc}; nothing submitted (waited for Cloudflare to clear)")
            except tao_portal.ListingUnreadable as exc:
                unreadable = exc
                log.warning("%s %s: listing unreadable (%s); attempt %d/%d",
                            venue, night, exc, attempt + 1, LISTING_READ_ATTEMPTS)
                self.tao.reset()
        if unreadable is not None:
            # The feed says this list is posted and on sale. We just could not
            # read its page (refresh + new tab already tried). Never "closed",
            # never a hold email, never a reroute: flag the evening exemptions
            # email and retry soon (Tom, Dec 1 2026).
            self._flag_page_load_exemption(ref, token, request, venue, night, unreadable)
            raise Stop("retry", f"{venue} {night}: list is posted but its page could not be read "
                       f"({unreadable}); nothing submitted, will retry", kind="form_error")
        if listing and listing.get("access_code_required"):
            raise Stop("retry", f"{venue} {night}: listing requires an access code; nothing submitted",
                       kind="access_code")
        if not listing:
            raise Stop("manual", f"{venue} {night}: no live free guest list (closed, sold out or not free); nothing submitted",
                       kind="unavailable")
        if listing.get("listing_type") != "Passes" or listing.get("price", 0) != 0:
            raise Stop("manual", f"{venue} {night}: listing is not a free guest-list pass", kind="unavailable")
        party = self._night_party(request, night)
        chunks = _split_party(party, listing.get("capacity")) if rules_is_nightclub(venue) else [party]
        total_parts = len(chunks)
        first = self._submit_tao_once(ref, venue, night, listing, request, chunks[0], rehearse, token, key,
                                      key, total_parts)
        if rehearse:
            return first
        record, meta = first["record"], first["meta"]
        if total_parts > 1:
            record["party"] = dict(chunks[0])
            record["order_ids"] = [record["order_id"]]
            record["splits"] = [{"order_id": record["order_id"], "party": dict(chunks[0])}]
            record["remainder"] = _party_sum(chunks[1:])
            self._checkpoint(ref, token, key, {"state": "booked", "record": record, "meta": meta})
        # Tom, Dec 3 2026: the list caps each submission (TAO: 10 women / 10 men), so
        # make as many submissions on this list as the full party needs.
        for n, chunk in enumerate(chunks[1:], start=2):
            self._extra_submission(ref, venue, night, listing, request, chunk, token, key, n, total_parts,
                                   record, meta)
            if record.get("remainder_same_list_failed"):
                break
        return {"record": record, "meta": meta}

    def _extra_submission(self, ref, venue, night, listing, request, chunk, token, key, n, total_parts, record, meta):
        """One more submission on the same list. Own ledger key, so an unconfirmed
        click is never resubmitted. A closed/form-error stop leaves the rest as
        record['remainder'] for another list; anything else stops the job."""
        split_key = f"{key}#split{n}"
        prior = self.ledger.get(split_key) or {}
        done = prior.get("record") or {}
        if done.get("verified") and done.get("order_id"):
            part = {"record": done, "meta": prior.get("meta") or {}}
        else:
            if prior.get("state") == "submitting":
                raise Stop("uncertain", f"{venue} {night}: split submission {n} started earlier with no confirmed "
                           "result; check the TAO dashboard before any resubmit")
            try:
                part = self._submit_tao_once(ref, venue, night, listing, request, chunk, False, token, split_key,
                                             key, total_parts, part_no=n)
            except Stop as stop:
                if stop.extra.get("kind") in ("unavailable", "access_code", "form_error") and stop.action != "uncertain":
                    record["remainder_same_list_failed"] = True
                    self._checkpoint(ref, token, key, {"state": "booked", "record": record, "meta": meta})
                    log.warning("%s %s: split submission %d not taken (%s); remainder %s goes to another list",
                                venue, night, n, stop.reason, record.get("remainder"))
                    return
                raise
        got = part["record"]
        record["order_ids"].append(got["order_id"])
        record["splits"].append({"order_id": got["order_id"], "party": dict(chunk)})
        record["party"] = _party_sum([record["party"], chunk])
        rest = _party_sum([record["remainder"], {"female_count": -chunk["female_count"],
                                                 "male_count": -chunk["male_count"]}])
        if rest["female_count"] <= 0 and rest["male_count"] <= 0:
            record.pop("remainder", None)
        else:
            record["remainder"] = rest
        self._checkpoint(ref, token, key, {"state": "booked", "record": record, "meta": meta})

    def _submit_tao_once(self, ref, venue, night, listing, request, party, rehearse, token, ledger_key, key,
                         total_parts=1, part_no=1):
        import tao_portal
        import ticketsauce
        guest = ticketsauce.with_signup_source(
            {**request, "female_count": party["female_count"], "male_count": party["male_count"]},
            getattr(self, "_job_raw", None))
        shot = self._shot_path(ref, venue, night, "rehearsal" if rehearse else "confirmation")
        if part_no > 1:
            shot = shot.replace(".png", f"-split{part_no}.png")

        submitted = {"started": False}

        def before_submit():
            if not rehearse:
                submitted["started"] = True
                self._checkpoint(ref, token, ledger_key, {"state": "submitting"}) if part_no == 1 else \
                    self.ledger.put(ledger_key, {"state": "submitting"})

        try:
            result = self.tao.submit(listing, guest, rehearse=rehearse, screenshot_path=shot, before_submit=before_submit)
        except tao_portal.TaoBlocked as exc:
            raise Stop("manual", f"{venue} {night}: {exc}; nothing submitted")
        except tao_portal.SubmissionUncertain as exc:
            raise Stop("uncertain", f"{venue} {night}: submitted once but no confirmation ({exc}); check TAO, do not resubmit")
        if rehearse:
            if not result.get("rehearsal"):
                raise Stop("manual", f"{venue} {night}: rehearsal stopped: {result.get('reason')}")
            return {"venue": venue, "date": night, "rehearsal": True, "form_filled": True,
                    "event": listing.get("event"), "screenshot": result.get("screenshot"),
                    "submit_button": result.get("submit_button"), "page_url": result.get("page_url")}
        if result.get("assisted_job"):
            raise Stop("manual", f"{venue} {night}: assisted mode is on; worker never hands off. Nothing submitted")
        if not result.get("verified") or not result.get("confirmation_id"):
            if submitted["started"]:
                # Click never registered (disabled button, no POST/navigation).
                # Not a real submit; clear the flag so a later pass can retry.
                self._clear_unsubmitted(ref, token, ledger_key) if part_no == 1 else self.ledger.pop(ledger_key)
            reason = result.get("reason", "could not be verified")
            low = reason.lower()
            kind = "access_code" if "access code" in low else None
            if kind is None and (INVENTORY_GONE.search(reason)):
                # Pre-submit: the list has no room / no free option for this
                # party (sold out). Same as a closed list -> fallback chain.
                kind = "unavailable"
            if kind is None and FORM_ERROR.search(reason):
                # The list IS open; only the form did not take (reloads already
                # exhausted inside submit_registration). Never treat this as a
                # closed list: the fallback chain keeps trying the other open
                # lists, and no hold email goes out (Tom, Nov 28 2026).
                raise Stop("retry", f"{venue} {night}: not submitted — {reason}; list is open, will retry",
                           kind="form_error")
            raise Stop("manual", f"{venue} {night}: not submitted — {reason}", **({"kind": kind} if kind else {}))
        record = {"verified": True, "venue": venue, "date": night, "order_id": result["confirmation_id"], "party": party}
        if result.get("no_order_id"):
            record["no_order_id"] = True
        meta = {"event": result.get("event") or listing.get("event"), "event_time": listing.get("event_time"),
                "confirmation_url": result.get("confirmation_url"), "screenshot": result.get("screenshot"),
                "screenshot_sha256": _sha256(result.get("screenshot"))}
        if part_no == 1:
            self._checkpoint(ref, token, ledger_key, {"state": "booked", "record": record, "meta": meta})
        else:
            self.ledger.put(ledger_key, {"state": "booked", "record": record, "meta": meta})
        return {"record": record, "meta": meta}

    def _book_urvenue(self, ref, venue, night, request, rehearse, token):
        """LIV / LIV Beach / XS / Encore on urvenue.me: add the party to the
        night's General List (owner Thomas Vale), verify the row, record it.
        Pre-submit problems never touch the ledger's "submitting" state."""
        import tao_portal
        import urvenue
        key = night_key(ref, venue, night)
        night_date = date.fromisoformat(night)
        party = self._night_party(request, night)
        guest = {**request, "female_count": party["female_count"], "male_count": party["male_count"]}
        shot = self._shot_path(ref, venue, night, "rehearsal" if rehearse else "confirmation")
        import liv_rules
        if liv_rules.is_no_list(liv_rules.for_night(venue, night), party["female_count"], party["male_count"]):
            # Tom's night rules say "no list" (e.g. XS Calvin Harris): closed night,
            # same as urvenue's "no items available" popup.
            raise Stop("retry", f"{venue} {night}: no guest list that night per Tom's night rules; nothing submitted",
                       kind="closed")
        if not urvenue.has_password() and os.environ.get("URVENUE_ALLOW_SESSION_ONLY", "").lower() != "true":
            raise Stop("retry", f"{venue} {night}: urvenue login not configured (URVENUE_PASSWORD missing "
                       "in the worker env); nothing submitted", kind="login")

        def before_submit():
            if not rehearse:
                self._checkpoint(ref, token, key, {"state": "submitting"})

        try:
            result = self.urvenue.add(venue, night_date, guest, ref=ref, rehearse=rehearse,
                                      screenshot_path=shot, before_submit=before_submit)
        except tao_portal.ListingUnreadable as exc:
            self._flag_page_load_exemption(ref, token, guest, venue, night, exc)
            raise Stop("retry", f"{venue} {night}: urvenue page could not be read ({exc}); "
                       "nothing submitted, will retry", kind="form_error")
        except urvenue.NotPosted:
            raise Stop("retry", f"{venue} {night}: guest list not posted on urvenue yet; nothing submitted",
                       kind="unposted")
        except urvenue.NotOpen as exc:
            raise Stop("retry", f"{venue} {night}: urvenue list is {exc.status} ({exc.event}); nothing submitted",
                       kind="closed")
        except urvenue.LoginUnavailable as exc:
            raise Stop("retry", f"{venue} {night}: {exc}; nothing submitted", kind="login")
        except urvenue.UrvenueError as exc:
            if "page wouldn't load after refresh + new tab" in str(exc).lower() or "would not load" in str(exc).lower():
                self._flag_page_load_exemption(ref, token, guest, venue, night, exc)
                raise Stop("retry", f"{venue} {night}: urvenue page could not be read ({exc}); "
                           "nothing submitted, will retry", kind="form_error")
            raise Stop("manual", f"{venue} {night}: urvenue: {exc}; nothing submitted")
        except urvenue.SubmissionUncertain as exc:
            raise Stop("uncertain", f"{venue} {night}: {exc}; check the urvenue list, do not resubmit")
        if rehearse:
            if not result.get("rehearsal"):
                raise Stop("manual", f"{venue} {night}: urvenue rehearsal stopped")
            return {"venue": venue, "date": night, "rehearsal": True, "form_filled": True, "system": "urvenue",
                    "event": result.get("event"), "screenshot": result.get("screenshot"),
                    "page_url": result.get("page_url")}
        if not result.get("verified") or not result.get("confirmation_id"):
            raise Stop("uncertain", f"{venue} {night}: urvenue add not verified; check the list, do not resubmit")
        record = {"verified": True, "venue": venue, "date": night, "order_id": result["confirmation_id"],
                  "system": "urvenue", "party": party}
        meta = {"event": result.get("event"), "event_time": result.get("event_time"),
                "urvenue_row": result.get("row"), "list_item": result.get("list_item"),
                "page_url": result.get("page_url"), "screenshot": result.get("screenshot"),
                "screenshot_sha256": _sha256(result.get("screenshot"))}
        self._checkpoint(ref, token, key, {"state": "booked", "record": record, "meta": meta})
        return {"record": record, "meta": meta}

    def _book_mrblack(self, ref, venue, night, request, rehearse, token):
        import mrblack
        key = night_key(ref, venue, night)
        guest = {
            "name": request.get("name") or "",
            "first_name": request.get("first_name") or "",
            "last_name": request.get("last_name") or "",
            "email": request.get("email") or "",
            "phone": request.get("phone") or "",
            "female_count": int(request.get("female_count") or 0),
            "male_count": int(request.get("male_count") or 0),
        }
        try:
            rec = self.mrblack.book(venue, night, guest, ref=ref, rehearse=rehearse)
        except mrblack.MrBlackError as exc:
            raise Stop("manual", f"{venue} {night}: {exc}", kind="mrblack") from exc
        if rehearse:
            return {"record": rec, "meta": {"dry_run": True}}
        if not rec or not rec.get("verified") or not rec.get("order_id"):
            raise Stop("manual", f"{venue} {night}: MrBlack add did not return a verified reservation ID",
                       kind="mrblack")
        self.ledger.put(key, {"state": "verified", "record": rec, "meta": {}})
        if token:
            try:
                self.api.update(ref, token, "progress", {"progress": {"bookings": {f"{venue}|{night}": rec}}})
            except Exception:
                log.warning("Could not save MrBlack progress for %s %s %s", ref, venue, night)
        return {"record": rec, "meta": {}}

    def _book_speakeasy_liv(self, ref, venue, night, request, rehearse, token):
        """LIV Nightclub / LIV Beach on Speakeasy Manager (FOOTFALL LLC).

        Same stop kinds as urvenue: not posted retries, a closed nightclub
        falls back, a closed dayclub holds, and SubmissionUncertain is never
        resubmitted. liv_rules no-list still closes the night before any click.
        """
        import speakeasy
        import tao_portal
        key = night_key(ref, venue, night)
        night_date = date.fromisoformat(night)
        party = self._night_party(request, night)
        guest = {**request, "female_count": party["female_count"], "male_count": party["male_count"]}
        shot = self._shot_path(ref, venue, night, "rehearsal" if rehearse else "confirmation")
        import liv_rules
        if liv_rules.is_no_list(liv_rules.for_night(venue, night), party["female_count"], party["male_count"]):
            raise Stop("retry", f"{venue} {night}: no guest list that night per Tom's night rules; nothing submitted",
                       kind="closed")
        if not speakeasy.has_credentials() and os.environ.get("SPEAKEASY_ALLOW_SESSION_ONLY", "").lower() != "true":
            raise Stop("retry", f"{venue} {night}: Speakeasy login not configured "
                       "(SPEAKEASY_EMAIL/SPEAKEASY_PASSWORD missing in the worker env); nothing submitted",
                       kind="login")

        def before_submit():
            if not rehearse:
                self._checkpoint(ref, token, key, {"state": "submitting"})

        try:
            result = self.speakeasy.add(venue, night_date, guest, ref=ref, rehearse=rehearse,
                                        screenshot_path=shot, before_submit=before_submit)
        except tao_portal.ListingUnreadable as exc:
            self._flag_page_load_exemption(ref, token, guest, venue, night, exc)
            raise Stop("retry", f"{venue} {night}: Speakeasy page could not be read ({exc}); "
                       "nothing submitted, will retry", kind="form_error")
        except speakeasy.NotPosted:
            raise Stop("retry", f"{venue} {night}: guest list not posted on Speakeasy yet; nothing submitted",
                       kind="unposted")
        except speakeasy.NotOpen as exc:
            raise Stop("retry", f"{venue} {night}: Speakeasy list is {exc.status} ({exc.event}); nothing submitted",
                       kind="closed")
        except speakeasy.LoginUnavailable as exc:
            raise Stop("retry", f"{venue} {night}: {exc}; nothing submitted", kind="login")
        except speakeasy.SpeakeasyError as exc:
            if "would not load" in str(exc).lower() or "wouldn't load" in str(exc).lower():
                self._flag_page_load_exemption(ref, token, guest, venue, night, exc)
                raise Stop("retry", f"{venue} {night}: Speakeasy page could not be read ({exc}); "
                           "nothing submitted, will retry", kind="form_error")
            raise Stop("manual", f"{venue} {night}: Speakeasy: {exc}; nothing submitted")
        except speakeasy.SubmissionUncertain as exc:
            raise Stop("uncertain", f"{venue} {night}: {exc}; check the Speakeasy list, do not resubmit")
        if rehearse:
            if not result.get("rehearsal"):
                raise Stop("manual", f"{venue} {night}: Speakeasy rehearsal stopped")
            return {"venue": venue, "date": night, "rehearsal": True, "form_filled": True, "system": "speakeasy",
                    "event": result.get("event"), "screenshot": result.get("screenshot"),
                    "page_url": result.get("page_url"), "org": result.get("org")}
        if not result.get("verified") or not result.get("confirmation_id"):
            raise Stop("uncertain", f"{venue} {night}: Speakeasy add not verified; check the list, do not resubmit")
        record = {"verified": True, "venue": venue, "date": night, "order_id": result["confirmation_id"],
                  "system": "speakeasy", "party": party}
        meta = {"event": result.get("event"), "event_time": result.get("event_time"),
                "speakeasy_row": result.get("row"), "org": result.get("org") or "FOOTFALL LLC",
                "page_url": result.get("page_url"), "screenshot": result.get("screenshot"),
                "screenshot_sha256": _sha256(result.get("screenshot"))}
        self._checkpoint(ref, token, key, {"state": "booked", "record": record, "meta": meta})
        return {"record": record, "meta": meta}

    def _book_drais(self, ref, venue, night, request, rehearse, token):
        """Email-only (Thomas, Nov 10 2026): never open Speakeasy, never write
        before_submit/submitting ledger state. Confirmation emails are sent by
        _send_emails after every night is recorded."""
        key = night_key(ref, venue, night)
        party = self._night_party(request, night)
        male, female = party["male_count"], party["female_count"]
        if rehearse:
            return {"venue": venue, "date": night, "rehearsal": True, "email_only": True}
        record = {"verified": True, "venue": venue, "date": night, "system": "email_only",
                  "party": {"male_count": male, "female_count": female}}
        self._checkpoint(ref, token, key, {"state": "email_only", "record": record, "meta": {}})
        return {"record": record, "meta": {}}

    def _book_zouk(self, ref, venue, night, request, rehearse, token):
        return self._book_door_venue(ref, venue, night, request, rehearse, token)

    def _book_door_venue(self, ref, venue, night, request, rehearse, token):
        """ZOUK / Ghostbar (Thomas, Nov 24 2026): no booking platform. Record the
        night as email-only; _send_emails sends the guest's door confirmation
        and the team@ "add to the <venue> list" email. Nothing is submitted."""
        from config import rules
        venue = rules.ZOUK_VENUE if rules.is_zouk(venue) else rules.GHOSTBAR_VENUE
        key = night_key(ref, venue, night)
        party = self._night_party(request, night)
        male, female = party["male_count"], party["female_count"]
        if rehearse:
            return {"venue": venue, "date": night, "rehearsal": True, "email_only": True}
        record = {"verified": True, "venue": venue, "date": night, "system": "email_only",
                  "party": {"male_count": male, "female_count": female}}
        self._checkpoint(ref, token, key, {"state": "email_only", "record": record, "meta": {}})
        return {"record": record, "meta": {}}

    def _stamp_source(self, payload, raw=None):
        """Tag a /send-branded payload with posh vs website/direct."""
        import posh_guest_pause
        if not isinstance(payload, dict) or payload.get("source"):
            return payload
        raw = self._job_raw if raw is None else raw
        if not isinstance(raw, dict):
            return payload
        return {**payload, "source": posh_guest_pause.source_for(raw)}

    def _posh_guest_skips(self, job, ref):
        local = self.ledger.get(f"{ref}|posh_guest_skips") or {}
        server = (((job or {}).get("metadata") or {}).get("progress") or {}).get("posh_guest_skips") or {}
        if not isinstance(local, dict):
            local = {}
        if not isinstance(server, dict):
            server = {}
        return {**server, **local}

    def _posh_guest_suppressed(self, job, ref, raw, kind, clubs=None):
        """True when this guest email must not go out.

        The pause switch suppresses it now. ``clubs`` is the target of this
        email (booked venue, held venue, or tickets venue). A skip already
        recorded for this job stays suppressed after the switch is turned
        off, so it is not back-sent.
        """
        import posh_guest_pause
        if not posh_guest_pause.is_posh(raw):
            return False
        if self._posh_guest_skips(job, ref).get(kind):
            return True
        return posh_guest_pause.guest_suppressed(raw, clubs=clubs)

    def _mark_posh_guest_skip(self, ref, token, kind):
        prior = self.ledger.get(f"{ref}|posh_guest_skips") or {}
        if not isinstance(prior, dict):
            prior = {}
        if prior.get(kind):
            return prior
        prior = {**prior, kind: True}
        self.ledger.put(f"{ref}|posh_guest_skips", prior)
        if token:
            try:
                self.api.update(ref, token, "progress", {"progress": {"posh_guest_skips": prior}})
            except Exception:  # noqa: BLE001
                log.exception("Could not save Posh guest-email skip on %s", ref)
        return prior

    def _apply_email_receipts(self, evidence, job, ref, receipts):
        """Attach send receipts. A skipped Posh guest email is not a receipt."""
        evidence["email_receipts"] = list(receipts or [])
        if self._posh_guest_skips(job, ref).get("confirmation") and not any(
                r.get("kind") == "guest" for r in evidence["email_receipts"]):
            evidence["posh_guest_email_paused"] = True
        return evidence

    def _send_emails(self, job, ref, token, raw, bookings, drais=False, pending=None):
        import worker_emails
        from rules_engine import normalize_guest_request
        request = normalize_guest_request(raw)
        rows = [{**b["record"], **(b.get("meta") or {})} for b in bookings]
        pending = list(pending or [])
        door = None if drais else worker_emails.door_rows_key(rows)  # 'zouk' / 'ghostbar'
        email_only = drais or bool(door)

        def build(update=False):
            if door:
                return (("guest", worker_emails.door_guest_email(door, request, rows, raw=raw, pending=pending)),
                        ("team", worker_emails.door_team_email(door, ref, raw, request, rows)))
            if drais:
                return (("guest", worker_emails.drais_guest_email(request, rows, raw=raw)),
                        ("team", worker_emails.drais_team_email(ref, raw, request, rows)))
            return (("guest", worker_emails.guest_email(request, rows, update=update, pending=pending, raw=raw)),
                    ("team", worker_emails.team_email(ref, raw, request, rows, update=update, pending=pending)))

        order_ids = sorted({str(i) for r in rows for i in (r.get("order_ids") or [r.get("order_id")]) if i})
        entry = self.ledger.get(f"{ref}|emails") or {}
        saved = dict(((job.get("metadata") or {}).get("progress") or {}).get("emails") or {})
        saved.update(entry.get("receipts") or {})
        update = False
        if saved and order_ids and not email_only:
            # Saved receipts only count when they already covered every order.
            # A venue added later (e.g. Marquee Dayclub after the night was
            # confirmed) gets an "Updated:" guest confirmation and team notice
            # instead of silently reusing the old receipts (Thomas, Nov 16 2026).
            covered = entry.get("orders")
            if covered is None and not entry.get("at"):
                covered = order_ids  # receipts from elsewhere (no local record): keep old behavior
            if covered is None:
                sent_at = entry.get("at") or 0
                covered = [str(r["order_id"]) for r in rows if r.get("order_id")
                           and (self.ledger.get(night_key(ref, r["venue"], r["date"])) or {}).get("at", 0) <= sent_at]
            if set(order_ids) - set(covered):
                saved, update = {}, True
        payloads = dict(build(update))
        if not update and not email_only and not saved.get("guest") and (self._hold_marker(job, ref) or {}).get("via") == "hold_email":
            # The guest already got a hold-status email for this request: the
            # confirmation for the night(s) that booked is an "Updated:" one.
            payloads["guest"] = dict(build(True))["guest"]
        # The email names the booked club (and any night still waiting), not
        # the club the guest originally asked for when a fallback moved them.
        clubs = [r.get("venue") for r in rows if r.get("venue")]
        for item in pending or []:
            venue = item[0] if isinstance(item, (list, tuple)) and item else item
            if venue:
                clubs.append(venue)
        suppress_guest = self._posh_guest_suppressed(
            job, ref, raw, "confirmation", clubs=clubs or None)
        receipts = []
        for kind in ("guest", "team"):
            payload = self._stamp_source(payloads[kind], raw)
            if kind == "guest" and suppress_guest and not saved.get("guest"):
                # Already-sent guest mail (saved id) is kept. A confirmation
                # skipped while paused stays skipped after the switch is turned off.
                self._mark_posh_guest_skip(ref, token, "confirmation")
                log.info("Job %s: Posh guest confirmation paused; team email still sent", ref)
                continue
            if saved.get(kind):
                receipts.append({"kind": kind, "id": saved[kind]})
                continue
            if not worker_emails.allowed_recipient(payload["to"]):
                raise Stop("manual", f"{kind} email recipient blocked; bookings done, DO NOT rebook")
            updated = None if email_only else (lambda k=kind: dict(build(True))[k])
            message_id = self._send_one(kind, payload, order_ids=order_ids, updated=updated)
            saved[kind] = message_id
            self.ledger.put(f"{ref}|emails", {"receipts": dict(saved), "orders": order_ids})
            self.api.update(ref, token, "progress", {"progress": {"emails": {kind: message_id}}})
            receipts.append({"kind": kind, "id": message_id})
            if kind == "guest" and not email_only:
                self._note_liv_rules_missing(ref, raw, rows, message_id)
        return receipts

    def _note_liv_rules_missing(self, ref, raw, rows, message_id):
        """A LIV / LIV Beach confirmation went out with no night terms on file:
        leave a note in alerts.jsonl so Thomas can be told (never blocks)."""
        try:
            import worker_emails
            missing = worker_emails.liv_missing(rows)
            if not missing:
                return
            item = {"problem": "liv_rules_missing", "ref": ref, "guest": raw.get("name") or raw.get("email") or "",
                    "venue": ", ".join(sorted({v for v, _ in missing})),
                    "dates": ", ".join(n for _, n in missing), "state": "note",
                    "reason": "LIV confirmation sent without night terms (M/F/guestlist cutoff); add them to the "
                              "LIV rules file: " + "; ".join(f"{v} {n}" for v, n in missing),
                    "message_id": message_id}
            path = self.evidence_dir.parent / "alerts.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as fh:
                fh.write(json.dumps({"kind": "liv_rules_missing", "at": self.now(), "items": [item],
                                     "delivered": False, "why": "note for Thomas"}) + "\n")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            log.warning("LIV confirmation for %s sent without night terms: %s", ref, missing)
        except Exception:  # noqa: BLE001 - a note must never break the job
            log.exception("could not write LIV rules note for %s", ref)

    # -- guest hold-status email --
    def _hold_marker(self, job, ref):
        local = (self.ledger.get(f"{ref}|hold_notified") or {})
        server = (((job or {}).get("metadata") or {}).get("progress") or {}).get("hold_notified") or {}
        if not local and not server:
            return {}
        merged = {**server, **local}
        merged["signature"] = sorted(set(server.get("signature") or []) | set(local.get("signature") or []))
        merged["rejected"] = bool(server.get("rejected") or local.get("rejected"))
        return merged

    def _save_hold_marker(self, ref, token, marker):
        marker = {**marker, "at": self.now()}
        self.ledger.put(f"{ref}|hold_notified", marker)
        if token:
            try:
                self.api.update(ref, token, "progress", {"progress": {"hold_notified": marker}})
            except Exception:  # noqa: BLE001
                log.exception("Could not save hold_notified marker on the server for %s", ref)
        return marker

    def _tickets_only_marker(self, job, ref):
        local = (self.ledger.get(f"{ref}|tickets_only_notified") or {})
        server = (((job or {}).get("metadata") or {}).get("progress") or {}).get("tickets_only_notified") or {}
        if not local and not server:
            return {}
        return {**server, **local}

    def _save_tickets_only_marker(self, ref, token, marker):
        marker = {**marker, "at": self.now()}
        self.ledger.put(f"{ref}|tickets_only_notified", marker)
        if token:
            try:
                self.api.update(ref, token, "progress", {"progress": {"tickets_only_notified": marker}})
            except Exception:  # noqa: BLE001
                log.exception("Could not save tickets_only_notified marker on the server for %s", ref)
        return marker

    def _pause_tickets_only(self, job, ref, token, raw, prior, payload, notified, send_items):
        """Skip the guest tickets email and send the same notice to team@."""
        import worker_emails
        self._mark_posh_guest_skip(ref, token, "confirmation")
        team_payload = {k: v for k, v in payload.items() if k != "bcc"}
        team_payload["to"] = worker_emails.TEAM_TO
        team_payload["dedupe_query"] = f'to:{worker_emails.TEAM_TO} subject:"{payload.get("subject")}"'
        team_payload = self._stamp_source(team_payload, raw)
        team_id = None
        rejected = False
        if worker_emails.allowed_recipient(team_payload["to"]):
            try:
                code, body = self.api.send_branded({**team_payload, "report_prior": True})
            except (OSError, ValueError):
                log.warning("Tickets-only team email for %s failed; will try at the next pickup", ref)
                return None
            result = (body or {}).get("result") if isinstance(body, dict) else None
            if not isinstance(result, dict) and isinstance(body, dict) and ("sent" in body or "rejected" in body):
                result = body
            if code == 200 and isinstance(result, dict) and result.get("sent") and result.get("id"):
                team_id = str(result["id"])
            elif code == 200 and isinstance(result, dict) and result.get("duplicate"):
                team_id = str((result.get("prior") or {}).get("id") or "duplicate")
            elif code == 422 or (isinstance(result, dict) and result.get("rejected")):
                rejected = True
                log.warning("Tickets-only team email for %s rejected/suppressed; never retried", ref)
            else:
                log.warning("Tickets-only team email for %s not sent (HTTP %s); will try at the next pickup", ref, code)
                return None
        marker = self._save_tickets_only_marker(ref, token, {
            **prior, "via": "paused", "paused": True, "skipped": True,
            "team_id": team_id, "rejected": rejected,
            "message_id": team_id or "paused",
            "subject": payload.get("subject"),
            "dates": sorted(set(notified) | {i["date"] for i in send_items if i.get("date")}),
            "sends": int(prior.get("sends") or 0) + (1 if team_id else 0)})
        log.info("Tickets-only guest email for %s paused; team receipt %s", ref, team_id or "none")
        return marker

    def _notify_tickets_only(self, job, ref, token, raw, items):
        """ONE tickets-only guest email per request (deduped by subject +
        recipient in /send-branded, and by a per-job marker). Never books.
        A failed send is retried at the next pickup and does not raise."""
        if not items:
            return None
        try:
            import worker_emails
            from rules_engine import normalize_guest_request
            prior = self._tickets_only_marker(job, ref)
            if prior.get("rejected"):
                return prior
            notified = set(prior.get("dates") or [])
            new_items = [i for i in items if (i.get("date") or "") not in notified]
            if prior.get("message_id") and not new_items:
                return prior
            send_items = new_items or list(items)
            request = normalize_guest_request(raw)
            payload = self._stamp_source(worker_emails.tickets_only_email(raw, request, send_items), raw)
            if not worker_emails.allowed_recipient(payload["to"]):
                return None
            ticket_clubs = []
            for item in send_items:
                if not isinstance(item, dict):
                    continue
                for key in ("requested_venue", "ticket_venue"):
                    if item.get(key):
                        ticket_clubs.append(item[key])
            if self._posh_guest_suppressed(job, ref, raw, "confirmation", clubs=ticket_clubs or None):
                return self._pause_tickets_only(job, ref, token, raw, prior, payload, notified, send_items)
            code, body = self.api.send_branded({**payload, "report_prior": True})
            result = (body or {}).get("result") if isinstance(body, dict) else None
            if not isinstance(result, dict) and isinstance(body, dict) and ("sent" in body or "rejected" in body):
                result = body
            mid = None
            if code == 200 and isinstance(result, dict) and result.get("sent") and result.get("id"):
                mid = result["id"]
            elif code == 200 and isinstance(result, dict) and result.get("duplicate"):
                mid = (result.get("prior") or {}).get("id") or "duplicate"
            elif code == 422 or (isinstance(result, dict) and result.get("rejected")):
                log.warning("Tickets-only email for %s rejected/suppressed; never retried", ref)
                return self._save_tickets_only_marker(ref, token, {**prior, "rejected": True})
            else:
                log.warning("Tickets-only email for %s not sent (HTTP %s); will try at the next pickup", ref, code)
                return None
            marker = self._save_tickets_only_marker(ref, token, {
                "via": "tickets_only_email", "message_id": str(mid),
                "subject": payload["subject"],
                "dates": sorted(notified | {i["date"] for i in send_items if i.get("date")}),
                "sends": int(prior.get("sends") or 0) + 1})
            log.info("Tickets-only email for %s sent (%s)", ref, mid)
            return marker
        except Exception:  # noqa: BLE001 - a tickets notice must never break the job
            log.exception("Tickets-only email for %s failed", ref)
            return None

    def _notify_hold(self, job, ref, token, raw, held, booked=False, confirmation_id=None):
        """ONE hold-status email per trip: sent when the hold first appears or
        gains a night/venue/status, never on a plain hourly retry. Respects
        suppression: any rejection stops hold emails for this ref for good.
        Never raises; a failed send is retried at the next pickup."""
        if not self.hold_emails or not held:
            return None
        try:
            import worker_emails
            import posh_guest_pause
            from rules_engine import normalize_guest_request
            sig = worker_emails.hold_signature(held)
            # The hold email is about the venue that is actually on hold
            # (the target), which can differ from the club first requested.
            held_clubs = [venue for venue, _night, _kind in held if venue]
            if posh_guest_pause.guest_suppressed(raw, clubs=held_clubs or None):
                prior = self._hold_marker(job, ref)
                if prior.get("rejected"):
                    return None
                notified = set(prior.get("signature") or [])
                if not set(sig) - notified:
                    return prior
                log.info("Hold email for %s paused (Posh guest emails)", ref)
                return self._save_hold_marker(ref, token, {
                    "signature": sorted(notified | set(sig)), "via": "paused", "skipped": True})
            prior = self._hold_marker(job, ref)
            if prior.get("rejected"):
                return None
            notified = set(prior.get("signature") or [])
            if not set(sig) - notified:
                return prior
            if confirmation_id and not prior:
                # The guest confirmation (with "Still to come") already told them.
                return self._save_hold_marker(ref, token, {"signature": sorted(notified | set(sig)),
                                                           "via": "confirmation", "message_id": confirmation_id})
            request = normalize_guest_request(raw)
            payload = self._stamp_source(
                worker_emails.hold_email(ref, raw, request, held, update=bool(prior), booked=booked), raw)
            if not worker_emails.allowed_recipient(payload["to"]):
                return None
            code, body = self.api.send_branded({**payload, "report_prior": True})
            result = (body or {}).get("result") if isinstance(body, dict) else None
            if not isinstance(result, dict) and isinstance(body, dict) and ("sent" in body or "rejected" in body):
                result = body
            mid = None
            if code == 200 and isinstance(result, dict) and result.get("sent") and result.get("id"):
                mid = result["id"]
            elif code == 200 and isinstance(result, dict) and result.get("duplicate"):
                mid = (result.get("prior") or {}).get("id") or "duplicate"
            elif code == 422 or (isinstance(result, dict) and result.get("rejected")):
                log.warning("Hold email for %s rejected/suppressed; never retried", ref)
                return self._save_hold_marker(ref, token, {**prior, "signature": sorted(notified | set(sig)),
                                                           "rejected": True})
            else:
                log.warning("Hold email for %s not sent (HTTP %s); will try at the next pickup", ref, code)
                return None
            marker = self._save_hold_marker(ref, token, {"signature": sorted(notified | set(sig)),
                                                         "via": "hold_email", "message_id": str(mid),
                                                         "subject": payload["subject"],
                                                         "sends": int(prior.get("sends") or 0) + 1})
            log.info("Hold email for %s sent (%s)", ref, mid)
            return marker
        except Exception:  # noqa: BLE001 - a hold notice must never break the job
            log.exception("Hold email for %s failed", ref)
            return None

    def _send_one(self, kind, payload, order_ids=(), updated=None):
        deadline = self.now() + self.email_wait
        while True:
            payload = self._stamp_source(payload)
            # report_prior: on a duplicate, the server says which earlier email
            # matched and which order IDs it listed. If it already covered
            # every order of this job, that receipt is used (never email twice).
            # If not (a second order for the same night, or a newly added
            # venue), the "Updated:" version is sent once instead, so the guest
            # and team still hear about the new order (Thomas, Nov 16 2026).
            try:
                code, body = self.api.send_branded({**payload, "report_prior": True})
            except (OSError, ValueError) as exc:  # network drop / bad gateway body
                raise Stop("confirm_retry", f"{kind} email not sent ({type(exc).__name__}: {str(exc)[:150]}); "
                           "bookings done, DO NOT rebook", kind="confirmation")
            result = (body or {}).get("result") if isinstance(body, dict) else None
            if code == 200 and isinstance(result, dict) and result.get("sent") and result.get("id"):
                return result["id"]
            if code == 200 and isinstance(result, dict) and result.get("duplicate"):
                prior = result.get("prior") or {}
                covered = prior.get("order_ids")
                covers = not order_ids or (covered is not None and set(order_ids) <= set(covered))
                if prior.get("id") and covers:
                    log.info("%s email already sent earlier with these orders (%s); using that receipt",
                             kind, prior.get("source"))
                    return str(prior["id"])
                if updated is not None:
                    log.info("%s email for these orders not sent yet; sending the Updated confirmation", kind)
                    payload, updated = updated(), None
                    continue
                if prior.get("id"):
                    # The Updated version itself was already sent (retry): reuse it.
                    return str(prior["id"])
                raise Stop("manual", f"{kind} email: /send-branded reports it was already sent but could not find "
                           "the prior message ID. Bookings done, DO NOT rebook")
            if code == 200 and isinstance(result, str) and "duplicate" in result.lower():
                raise Stop("manual", f"{kind} email: /send-branded reports it was already sent; find the prior "
                           "message ID before completing. Bookings done, DO NOT rebook")
            if code == 429 and self.now() + 120 <= deadline:
                log.info("send-branded hourly cap reached; waiting 2 min before sending the %s email", kind)
                self.sleep(120)
                continue
            # Booked, confirmation not delivered (429 send cap, 5xx, ...): the
            # queue retries the confirmation only, with backoff (10 min -> 8 h),
            # instead of parking a booked guest in manual (116 such alerts by
            # Dec 5 2026). Never rebooks: saved bookings are reused.
            raise Stop("confirm_retry", f"{kind} email not sent (HTTP {code}: {str(result or body)[:200]}); "
                       "bookings done, DO NOT rebook", kind="confirmation")

    def _alert(self, ref, state, reason, raw):
        if not self.alerts:
            return
        import worker_emails
        payload = self._stamp_source(worker_emails.alert_email(ref, state, reason, raw), raw)
        if worker_emails.allowed_recipient(payload["to"]):
            try:
                self.api.send_branded(payload)
            except Exception:  # noqa: BLE001
                log.exception("Exception alert email failed for %s", ref)


# --- Connectivity probe (no secrets, no guest data, no submit) ---------------

def probe():
    """Open Playmaker's TAO promoter page from this host, report whether the
    Cloudflare check showed/cleared, then open one live guest-list form and
    list the fields found. Fills nothing and never clicks submit."""
    import re
    import tao_portal
    from config.rules import TAO_PROMOTER_URL
    from playwright.sync_api import sync_playwright
    report = {"outbound_proxy": bool(tao_portal.browser_proxy()),
              "promoter_url": TAO_PROMOTER_URL}
    started = time.time()
    with sync_playwright() as p:
        closable, page = tao_portal._browser_page(p)
        try:
            page.goto(TAO_PROMOTER_URL, wait_until="domcontentloaded")
            tao_portal._settle(page)
            report["challenge_on_first_load"] = tao_portal.is_security_check(page.title(), page.locator("body").inner_text())
            try:
                tao_portal._open_promoter_page(page)
                report["promoter_page"] = "loaded"
            except tao_portal.TaoBlocked as exc:
                report["promoter_page"] = f"blocked: {exc}"
                report["seconds"] = round(time.time() - started)
                return report
            links = page.locator("a").evaluate_all(
                "els => els.map(a => ({text: (a.textContent || '').trim(), href: a.href}))")
            passes = [l["href"] for l in links if re.fullmatch(r"passes?", l["text"], re.I) and tao_portal.is_safe_pass_url(l["href"])]
            report["pass_links"] = len(passes)
            if passes:
                url = passes[0]
                report["form_url"] = url
                tao_portal._open_via_promoter(page, url)
                body = page.locator("body").inner_text()
                report["form_challenge"] = tao_portal.is_security_check(page.title(), body)
                report["gender_selects"] = sorted(tao_portal._selects_by_gender(page))
                report["fields_present"] = [sel for sel in ("#OrderEmail", "#OrderFirstName", "#OrderLastName",
                                                            "#OrderPhone", "#OrderPostalCode")
                                            if page.locator(sel).count()]
                report["submit_button_present"] = bool(page.locator('button[type="submit"], input[type="submit"]').count())
        finally:
            closable.close()
    report["seconds"] = round(time.time() - started)
    return report


def probe_speakeasy(listing_date=None, venue=None):
    """Log into Speakeasy Manager and open one date. Read-only: adds nothing.

    Pass a LIV venue ("LIV Nightclub", "LIV Beach", "LIV Dayclub") to switch
    to FOOTFALL LLC and look up that night. Omitting the venue keeps the
    legacy guest-details check for the date.
    """
    import speakeasy
    return speakeasy.probe(listing_date, venue)



class JobTimeExpired(Exception):
    """The job's hard time cap elapsed; the page or browser was unstuck."""


class JobDeadline:
    """Wall-clock cap that interrupts a hung Playwright call by running on_expire.

    Playwright's own timeouts sometimes never fire (the 4 PM Nov 12 goto hang).
    Closing or restarting Chrome from this timer unblocks the main thread."""

    def __init__(self, seconds, *, on_expire=None, clock=time.time):
        self.seconds = seconds
        self.deadline_at = clock() + seconds
        self.clock = clock
        self.on_expire = on_expire
        self._timer = None
        self._lock = threading.Lock()
        self._cancelled = False
        self._fired = False

    def start(self):
        remaining = self.deadline_at - self.clock()
        if remaining <= 0:
            self._fire()
            return self
        self._timer = threading.Timer(remaining, self._fire)
        self._timer.daemon = True
        self._timer.start()
        return self

    def _fire(self):
        with self._lock:
            if self._cancelled or self._fired:
                return
            self._fired = True
        log.warning("Job time cap (%ss) elapsed", self.seconds)
        if self.on_expire:
            try:
                self.on_expire()
            except Exception:  # noqa: BLE001
                log.exception("job time cap unstick failed")

    def expired(self):
        return self._fired or self.clock() >= self.deadline_at

    def check(self):
        if self.expired():
            raise JobTimeExpired(f"Job exceeded the {self.seconds:.0f}s time cap")

    def cancel(self):
        with self._lock:
            self._cancelled = True
        if self._timer is not None:
            self._timer.cancel()


def run_with_deadline(fn, seconds, *, on_expire=None, clock=time.time):
    """Run fn; if it overruns `seconds`, call on_expire to unstick the browser."""
    if seconds is None or seconds <= 0:
        return fn()
    deadline = JobDeadline(seconds, on_expire=on_expire, clock=clock).start()
    try:
        deadline.check()
        return fn()
    finally:
        deadline.cancel()


def browser_lost(exc):
    """True when the failure is a dead/unreachable booking Chrome, not a booking rule."""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(s in text for s in (
        "econnrefused",
        "connect_over_cdp",
        "retrieving websocket url",
        "browser has been closed",
        "browser closed",
        "target page, context or browser has been closed",
        "connection refused",
    ))


def retryable_browser_error(exc):
    """True for a pre-submit Playwright timeout, navigation failure, or dead Chrome.

    These are safe to retry only when nothing has been submitted yet. The
    caller must still check the ledger before retrying."""
    if isinstance(exc, JobTimeExpired) or browser_lost(exc):
        return True
    name = type(exc).__name__.lower()
    text = f"{name}: {exc}".lower()
    if "timeouterror" in name:
        return True
    return any(s in text for s in (
        "ms exceeded",
        "page.goto",
        "page.reload",
        "wait_for_load_state",
        "navigation failed",
        "navigation timeout",
        "net::err_",
        "err_connection",
        "err_aborted",
        "err_timed_out",
        "frame was detached",
        "execution context was destroyed",
        "target closed",
        "connection closed",
        "job exceeded the",
        "urlopen error",
        "connection reset",
        "remote end closed connection",
        "temporary failure in name resolution",
    ))


def ensure_browser():
    """Bring the plain Chrome back if it died between pickups. No-op when
    the worker is not using AMY_BROWSER_LAUNCH=plain."""
    try:
        import browser_host
        browser_host.ensure()
    except Exception:  # noqa: BLE001
        log.exception("Could not ensure the booking browser is running")


# --- Entry point -------------------------------------------------------------

def check_config(mode):
    problems = []
    if not os.environ.get("AMY_QUEUE_API_TOKEN"):
        problems.append("AMY_QUEUE_API_TOKEN is required")
    if mode == "live" and not os.environ.get("BRANDED_SEND_TOKEN"):
        problems.append("BRANDED_SEND_TOKEN is required in live mode")
    if os.environ.get("AMY_SIGNUP_MODE", "").strip().lower() == "assisted":
        problems.append("AMY_SIGNUP_MODE=assisted must be unset for the worker")
    if mode == "live" and os.environ.get("AMY_WORKER_LIVE_CONFIRM", "") != "yes":
        problems.append("live mode also needs AMY_WORKER_LIVE_CONFIRM=yes (explicit go-live switch)")
    return problems


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--loop", action="store_true", help="keep running")
    parser.add_argument("--worker-dir", default=None,
                        help="state dir for this worker (sets AMY_WORKER_DIR); isolates pid and brand scope")
    parser.add_argument("--mode", choices=("dry-run", "live"), default=None)
    parser.add_argument("--probe", action="store_true",
                        help="only check TAO reachability/Cloudflare from this host, then idle")
    parser.add_argument("--probe-urvenue", nargs="+", metavar="VENUE_OR_DATE",
                        help="read-only urvenue check: sign in, open VENUE's calendar and the DATE event "
                             "(never adds a guest)")
    parser.add_argument("--probe-speakeasy", nargs="*", default=None, metavar="DATE_OR_VENUE",
                        help="read-only Speakeasy login. Optional YYYY-MM-DD and/or a LIV venue "
                             "('LIV Nightclub' or 'LIV Beach'). LIV switches to FOOTFALL LLC and "
                             "never adds a guest.")
    args = parser.parse_args(argv)
    if args.worker_dir:
        os.environ["AMY_WORKER_DIR"] = args.worker_dir
    import browser_host
    browser_host.start()  # no-op unless AMY_BROWSER_LAUNCH=plain
    if args.probe_urvenue:
        import urvenue
        venue = args.probe_urvenue[0]
        night = date.fromisoformat(args.probe_urvenue[1]) if len(args.probe_urvenue) > 1 else None
        result = urvenue.probe(venue, night)
        log.info("URVENUE PROBE %s", json.dumps(result, default=str))
        print(json.dumps(result, default=str))
        return result
    if args.probe_speakeasy is not None:
        import speakeasy
        night, venue = speakeasy.parse_probe_args(args.probe_speakeasy)
        try:
            result = probe_speakeasy(night, venue)
        except Exception as exc:  # noqa: BLE001
            result = {"error": f"{type(exc).__name__}: {str(exc)[:500]}"}
        log.info("SPEAKEASY PROBE RESULT %s", json.dumps(result, default=str))
        print(json.dumps(result, default=str))
        return result
    if args.probe:
        os.environ.setdefault("TAO_CHALLENGE_RETRIES", "15")
        os.environ.setdefault("TAO_CHALLENGE_WAIT_SECONDS", "20")
        try:
            result = probe()
        except Exception as exc:  # noqa: BLE001
            result = {"error": f"{type(exc).__name__}: {str(exc)[:500]}"}
        log.info("PROBE RESULT %s", json.dumps(result, default=str))
        if args.loop:  # keep the container up so the log can be read; no further work
            while True:
                time.sleep(3600)
        return result
    mode = args.mode or os.environ.get("AMY_WORKER_MODE", "dry-run")
    if mode not in ("dry-run", "live"):
        sys.exit("AMY_WORKER_MODE must be dry-run or live")
    # Cloudflare: wait it out (default ~5 min), never click or bypass it.
    os.environ.setdefault("TAO_CHALLENGE_RETRIES", "15")
    os.environ.setdefault("TAO_CHALLENGE_WAIT_SECONDS", "20")
    problems = check_config(mode)
    if problems:
        sys.exit("; ".join(problems))
    work_dir = Path(os.environ.get("AMY_WORKER_DIR", "/data/worker"))
    worker = Worker(Api.from_env(), Ledger(work_dir / "ledger.json"), mode=mode, evidence_dir=work_dir)
    idle = max(int(os.environ.get("AMY_WORKER_IDLE_SECONDS", "120")), 30)
    log.info("AMY booking worker started in %s mode brand=%s exclude=%s",
             mode, worker.brand or "", ",".join(sorted(worker.exclude_brands)))
    if mode == "live":
        return live_loop(worker, work_dir, loop=args.loop,
                         monitor=build_monitor(worker, work_dir) if args.loop else None)
    while True:
        try:
            result = worker.run_once()
        except Exception:  # noqa: BLE001
            log.exception("Worker cycle failed")
            result = {"status": "error"}
        log.info("cycle: %s", json.dumps(result, default=str)[:2000])
        if not args.loop:
            return result
        time.sleep(max(idle, 1800))


if __name__ == "__main__":
    main()
