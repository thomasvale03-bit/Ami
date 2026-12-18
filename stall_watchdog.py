"""Box-worker stall watchdog (Thomas, Nov 11 2026).

If a pickup writes no heartbeat/progress for AMY_WORKER_STALL_SECONDS
(default 30 minutes), the supervisor kills the hung worker, releases the
worker-held TAO lock, requeues every claimed job that was never submitted
(ledger is the source of truth; submitted jobs are never resubmitted and
are finished with emails instead), records the event, and starts a catch-up
run immediately via the existing run_now file.

Log line prefix: STALL_RESTART
Event log: <AMY_WORKER_DIR>/stall_events.jsonl
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

log = logging.getLogger("stall_watchdog")

STALL_PREFIX = "STALL_RESTART"
def stall_limit(env=None):
    """Seconds with no pickup progress before the supervisor restarts the worker.

    AMY_WORKER_STALL_SECONDS overrides the default (1800, 30 minutes). Invalid
    or non-positive values fall back to 1800 so a typo cannot disable the cap.
    """
    raw = (os.environ if env is None else env).get("AMY_WORKER_STALL_SECONDS", "1800")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 1800
    return value if value > 0 else 1800


STALL_SECONDS = stall_limit()
POLL_SECONDS = float(os.environ.get("AMY_WORKER_STALL_POLL", "15"))
HEARTBEAT_NAME = "run_heartbeat.json"
EVENTS_NAME = "stall_events.jsonl"
PHOENIX = timezone(timedelta(hours=-7), "MST")
# Sentinel: release_worker_lock(only_ref omitted) keeps the historical behavior.
_MISSING = object()


def work_dir(path=None):
    return Path(path or os.environ.get("AMY_WORKER_DIR", "/workspace/amy-worker/data"))


def _heartbeat_path(directory):
    return work_dir(directory) / HEARTBEAT_NAME


def _events_path(directory):
    return work_dir(directory) / EVENTS_NAME


def read_heartbeat(directory, *, clock=time.time):
    path = _heartbeat_path(directory)
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_heartbeat(directory, data):
    directory = work_dir(directory)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / HEARTBEAT_NAME
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True))
        os.replace(tmp, path)
    except OSError:
        log.warning("could not write stall heartbeat under %s", directory)


def start_run(directory, slot, *, clock=time.time):
    now = clock()
    _write_heartbeat(directory, {
        "status": "running",
        "slot": slot,
        "started_at": now,
        "last_progress": now,
        "ref": None,
    })


def mark_progress(directory, ref=None, *, clock=time.time):
    data = read_heartbeat(directory) or {}
    if data.get("status") != "running":
        return
    data["last_progress"] = clock()
    if ref:
        data["ref"] = ref
    _write_heartbeat(directory, data)


def end_run(directory):
    path = _heartbeat_path(directory)
    data = read_heartbeat(directory) or {}
    data["status"] = "idle"
    data["ref"] = None
    try:
        _write_heartbeat(directory, data)
    except OSError:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def is_stalled(directory, *, now=None, stall_seconds=None):
    """True only when a run is active and last_progress is older than the limit.

    A long healthy pickup that keeps writing progress is not a stall.
    """
    data = read_heartbeat(directory)
    if not data or data.get("status") != "running":
        return False
    last = data.get("last_progress") or data.get("started_at")
    if last is None:
        return False
    age = (time.time() if now is None else now) - float(last)
    limit = STALL_SECONDS if stall_seconds is None else stall_seconds
    return age >= limit


def ledger_for_ref(ledger, ref):
    """Return (booked_entries, submitting_entries, email_receipts) for one job."""
    booked, submitting = [], []
    emails = {}
    data = ledger._load() if hasattr(ledger, "_load") else {}
    prefix = f"{ref}|"
    for key, value in data.items():
        if not key.startswith(prefix):
            continue
        if key == f"{ref}|emails":
            emails = (value or {}).get("receipts") or {}
            continue
        state = (value or {}).get("state")
        record = (value or {}).get("record") or {}
        if state in ("booked", "email_only") and record.get("verified"):
            booked.append({"key": key, "record": record, "meta": (value or {}).get("meta") or {}})
        elif state == "submitting" and not record.get("verified"):
            submitting.append({"key": key, "value": value})
    return booked, submitting, emails


def _worker_lock_holder(lock_dir):
    try:
        from tools import browser_lock
    except ImportError:
        directory = Path(lock_dir or os.environ.get("TAO_LOCK_DIR", "/workspace/.tao_browser.lock"))
        try:
            return directory, (directory / "owner").read_text().splitlines()[0], False
        except (OSError, IndexError):
            return directory, "", False
    directory = lock_dir or os.environ.get("TAO_LOCK_DIR", browser_lock.LOCK_DIR)
    holder, _ = browser_lock._owner(directory)
    return directory, holder, True


def release_worker_lock(lock_dir=None, *, only_ref=_MISSING):
    """Drop a lock held by this booking worker. Never release someone else's lock.

    `only_ref` is the job this worker was booking (the stall heartbeat ref).
    The shared TAO lock is then released only when its owner is `worker:<that ref>`.
    A sibling brand's worker, or AMYI's computerUse, keeps the lock. Called with
    no `only_ref` (older callers and tests), any `worker:` owner is still released.
    """
    directory, holder, via_module = _worker_lock_holder(lock_dir)
    if not holder.startswith("worker:"):
        return None
    if only_ref is None:
        return None
    if only_ref is not _MISSING and holder != f"worker:{only_ref}":
        return None
    if via_module:
        from tools import browser_lock
        browser_lock.release(holder, lock_dir=directory)
        return holder
    import shutil
    shutil.rmtree(directory, ignore_errors=True)
    return holder


def request_catch_up(directory):
    """The restarted worker picks this up immediately (existing run_now path)."""
    directory = work_dir(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run_now").touch()


def record_stall(directory, *, slot, duration, requeued, clock=time.time, logger=None, recovery=None,
                 chrome_ok=None, stalled_for=None):
    """Write the STALL_RESTART log line and append one JSONL event.

    `duration` is the pickup's total run time (now - started_at). `stalled_for`
    is seconds since last_progress, which is what the 30-minute cap measures.
    """
    logger = logger or log
    ids = list(requeued or [])
    logger.warning(
        "%s slot=%s duration=%ss stalled_for=%ss requeued=%s",
        STALL_PREFIX, slot or "unknown", int(duration),
        int(stalled_for) if stalled_for is not None else int(duration),
        ",".join(ids) or "none",
    )
    directory = work_dir(directory)
    directory.mkdir(parents=True, exist_ok=True)
    now = clock()
    event = {
        "ts": datetime.fromtimestamp(now, PHOENIX).isoformat(),
        "slot": slot,
        "duration": int(duration),
        "requeued": ids,
    }
    if stalled_for is not None:
        event["stalled_for"] = int(stalled_for)
    # Extra detail for the in-worker audit (worker_monitor.unrecovered_stalls).
    for key in ("finished", "uncertain", "left_manual"):
        if (recovery or {}).get(key):
            event[key] = list(recovery[key])
    if chrome_ok is not None:
        event["chrome_ok"] = bool(chrome_ok)
    path = directory / EVENTS_NAME
    with path.open("a") as handle:
        handle.write(json.dumps(event, sort_keys=True) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return event


def _stall_requeue(api, ref, reason):
    if hasattr(api, "stall_requeue"):
        return api.stall_requeue(ref, reason)
    if hasattr(api, "_call"):
        code, body = api._call(
            "POST", "/queue/stall-requeue/" + quote(ref, safe=""),
            {"reason": reason}, getattr(api, "queue_token", None),
        )
        if code == 404 and hasattr(api, "_call"):
            # Live API may already have owner requeue even if stall-requeue is not deployed yet.
            code, body = api._call(
                "POST", "/queue/requeue/" + quote(ref, safe=""),
                {"owner_approval": "pt907u"}, getattr(api, "queue_token", None),
            )
        return code, body
    raise RuntimeError("api cannot stall-requeue")


def _scope(brand, exclude):
    """Explicit scope, or this process's AMY_WORKER_BRAND / EXCLUDE_BRANDS."""
    if brand is _MISSING and exclude is _MISSING:
        from worker_brand import scope_from_env
        return scope_from_env()
    if brand is _MISSING:
        brand = None
    if exclude is _MISSING:
        exclude = ()
    return brand or None, frozenset(exclude or ())


def _in_scope(job, brand, exclude):
    from worker_brand import in_scope
    return in_scope((job or {}).get("raw") or {}, brand, exclude)


def _assigned_with_tokens(api, *, brand=None, exclude=()):
    """Return in-flight assigned jobs in this brand lane, with claim tokens.

    Does not claim a new job. An assigned job of the other brand is ignored,
    so one worker's stall recovery cannot take or requeue the other's booking.
    """
    code, body = api.jobs("assigned", 100)
    if code != 200 or not (body or {}).get("jobs"):
        return []
    assigned = [job for job in (body or {}).get("jobs") or [] if _in_scope(job, brand, exclude)]
    if not assigned:
        return []
    claim = getattr(api, "claim", None)
    if claim is None:
        return []
    kwargs = {"active_only": True}
    if brand:
        kwargs["brand"] = brand
    if exclude:
        kwargs["exclude"] = exclude
    try:
        ccode, cbody = claim(**kwargs)
    except TypeError:
        try:
            ccode, cbody = claim(active_only=True)
        except TypeError:
            ccode, cbody = claim()
    if ccode != 200:
        log.warning("stall recover: claim for assigned jobs HTTP %s", ccode)
        return []
    # Only jobs that were already assigned in this lane. A claim that ignored
    # active_only must not hand a freshly taken job to recovery.
    wanted = {job.get("ref") for job in assigned}
    return [job for job in ((cbody or {}).get("jobs") or [])
            if job.get("ref") in wanted and _in_scope(job, brand, exclude)]


def _finish_submitted(worker, job, booked):
    """Send guest/team emails for already-booked nights and complete if the job is whole."""
    import booking_worker as bw
    ref, token, raw = job["ref"], job.get("claim_token"), job.get("raw") or {}
    bookings = [{"record": item["record"], "meta": item.get("meta") or {}} for item in booked]
    evidence = {"verified": True, "worker": "railway", "bookings": [b["record"] for b in bookings]}
    try:
        # Confirm what is booked now (guest never waits on the other nights);
        # nights booked later go out as one "Updated:" confirmation.
        worker._apply_email_receipts(
            evidence, job, ref, worker._send_emails(job, ref, token, raw, bookings))
    except bw.Stop as stop:
        # e.g. confirm_retry on a 429: the queue retries the confirmation only.
        worker._finish_stop(ref, token, raw, stop)
        return "partial"
    needed = set(bw.source_nights(raw))
    have = {(b["record"].get("venue"), b["record"].get("date")) for b in bookings}
    if needed - have:
        # Dec 5 2026: some nights booked, nothing mid-submit (checked by the
        # caller). Save the bookings and retry the job with a short backoff:
        # the worker reuses every verified night, books only the rest, and
        # sends one confirmation. Never resubmits a booked night.
        worker.api.update(ref, token, "progress", {"progress": {"bookings": {
            f"{r['venue']}|{r['date']}": r for r in evidence["bookings"]}}})
        code, _ = worker.api.update(
            ref, token, "retry", {"worker": "railway", "submission_attempted": False, "retry_in": 300},
            "Stall watchdog: some nights booked; remaining nights retry automatically; booked nights reused")
        if code != 200:
            worker.api.update(ref, token, "manual", {"worker": "railway", "evidence": evidence},
                              "Stall watchdog: some nights booked; remaining nights need review; DO NOT rebook")
        return "partial"
    code, body = worker.api.update(ref, token, "complete", {"evidence": evidence}, "Booked by Railway worker")
    if code != 200:
        worker.api.update(
            ref, token, "manual",
            {"worker": "railway", "evidence": evidence},
            f"Stall watchdog: booked and emailed but completion refused (HTTP {code}); DO NOT rebook",
        )
        return "partial"
    return "finished"


def recover_assigned_jobs(api, ledger, *, worker=None, reason="Stall watchdog: never submitted",
                          brand=_MISSING, exclude=_MISSING):
    """Requeue unsubmitted assigned jobs in this worker's brand lane.

    Finish submitted ones; never resubmit. Jobs outside the lane are left
    alone, including a sibling worker's in-flight booking.
    """
    brand, exclude = _scope(brand, exclude)
    result = {"requeued": [], "finished": [], "uncertain": [], "left_manual": []}
    jobs = _assigned_with_tokens(api, brand=brand, exclude=exclude)
    for job in jobs:
        ref = job.get("ref")
        token = job.get("claim_token")
        if not ref:
            continue
        booked, submitting, _emails = ledger_for_ref(ledger, ref)
        try:
            if submitting and not booked:
                if token:
                    api.update(ref, token, "uncertain", {"worker": "railway"},
                               "Stall watchdog: a submit started with no confirmed result; check TAO, do not resubmit")
                result["uncertain"].append(ref)
                continue
            if booked:
                if worker is None:
                    result["left_manual"].append(ref)
                    continue
                outcome = _finish_submitted(worker, job, booked)
                (result["finished"] if outcome == "finished" else result["left_manual"]).append(ref)
                continue
            # Nothing submitted: put it back on the queue for the catch-up run.
            if token:
                api.update(ref, token, "manual", {"worker": "railway"}, reason)
            code, body = _stall_requeue(api, ref, reason)
            state = (body or {}).get("state") if isinstance(body, dict) else None
            if code == 200 and state == "queued":
                result["requeued"].append(ref)
            else:
                log.warning("stall requeue %s HTTP %s state=%s", ref, code, state)
                result["left_manual"].append(ref)
        except Exception:  # noqa: BLE001
            log.exception("stall recover failed for %s", ref)
            result["left_manual"].append(ref)
    return result


def stop_process(proc, *, wait=10, sleep=time.sleep):
    """Terminate the worker, then kill if it does not exit."""
    if proc is None or proc.poll() is not None:
        return
    pid = getattr(proc, "pid", None) or 0
    def _signal(sig, fallback):
        if pid > 1:
            try:
                os.killpg(os.getpgid(pid), sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        fallback()
    try:
        _signal(signal.SIGTERM, proc.terminate)
    except Exception:  # noqa: BLE001
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    if wait > 0:
        deadline = time.time() + wait
        while proc.poll() is None and time.time() < deadline:
            sleep(0.2)
    if proc.poll() is None:
        try:
            _signal(signal.SIGKILL, proc.kill)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        try:
            proc.wait(timeout=min(wait, 5) if wait else 0)
        except Exception:  # noqa: BLE001
            pass


def restart_chrome_if_needed():
    try:
        import browser_host
        if os.environ.get("AMY_BROWSER_LAUNCH", "").lower() != "plain":
            return None
        if browser_host.healthy():
            return browser_host.restart()  # stuck page after a hang; start clean
        return browser_host.ensure()
    except Exception:  # noqa: BLE001
        log.exception("Chrome restart after stall failed")
        return None


def _chrome_answers():
    """True/False for the plain worker Chrome, None when not applicable."""
    if os.environ.get("AMY_BROWSER_LAUNCH", "").lower() != "plain":
        return None
    try:
        import browser_host
        return bool(browser_host.healthy())
    except Exception:  # noqa: BLE001
        return False


def handle_stall(proc, directory, api, ledger, *, clock=time.time, worker=None, sleep=time.sleep):
    hb = read_heartbeat(directory) or {}
    slot = hb.get("slot")
    started = hb.get("started_at")
    last = hb.get("last_progress") or started
    now = clock()
    duration = (now - started) if started else 0
    stalled_for = (now - float(last)) if last else duration
    stop_process(proc, wait=0 if sleep is not time.sleep else 10, sleep=sleep)
    recovery = {"requeued": [], "finished": [], "uncertain": [], "left_manual": []}
    try:
        recovery = recover_assigned_jobs(api, ledger, worker=worker)
    except Exception:  # noqa: BLE001
        log.exception("stall job recovery failed")
    try:
        # Only the lock this stalled worker took (heartbeat ref). The shared
        # TAO lock stays held when the other brand's worker, or AMYI, owns it.
        release_worker_lock(only_ref=hb.get("ref"))
    except Exception:  # noqa: BLE001
        log.exception("stall lock release failed")
    chrome_ok = None
    try:
        restart_chrome_if_needed()
        chrome_ok = _chrome_answers()
    except Exception:  # noqa: BLE001
        log.exception("stall chrome restart failed")
        chrome_ok = False if os.environ.get("AMY_BROWSER_LAUNCH", "").lower() == "plain" else None
    record_stall(directory, slot=slot, duration=duration, requeued=recovery.get("requeued") or [], clock=clock,
                 recovery=recovery, chrome_ok=chrome_ok, stalled_for=stalled_for)
    request_catch_up(directory)
    end_run(directory)
    return recovery


def _pid_path(directory, name):
    return work_dir(directory).parent / name


def write_pid(directory, name, pid):
    """Record a pid next to this worker's state dir (parent of AMY_WORKER_DIR)."""
    path = _pid_path(directory, name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(int(pid)))
    except (OSError, TypeError, ValueError):
        log.warning("could not write pid file %s", path)


def _start_worker(directory=None):
    cmd = [sys.executable, "booking_worker.py", "--loop"]
    worker_dir = str(work_dir(directory))
    # On the command line so the box launcher can stop this worker only.
    cmd.extend(["--worker-dir", worker_dir])
    return subprocess.Popen(cmd, start_new_session=True)


def supervise(directory=None, *, stall_seconds=None, poll=None, clock=time.time, sleep=time.sleep,
              start_worker=_start_worker, recover=None):
    """Run the booking worker as a child and restart it if a pickup stalls."""
    directory = work_dir(directory)
    limit = STALL_SECONDS if stall_seconds is None else stall_seconds
    interval = POLL_SECONDS if poll is None else poll
    write_pid(directory, "watchdog.pid", os.getpid())
    log.info("Stall watchdog on; will restart after %ss with no pickup progress", limit)
    while True:
        proc = start_worker(directory) if start_worker is _start_worker else start_worker()
        write_pid(directory, "booking.pid", getattr(proc, "pid", "") or "")
        while proc.poll() is None:
            if is_stalled(directory, now=clock(), stall_seconds=limit):
                log.warning("Pickup stalled; supervisor is restarting the worker")
                if recover:
                    recover(proc, directory)
                else:
                    import booking_worker as bw
                    api = bw.Api.from_env()
                    ledger = bw.Ledger(directory / "ledger.json")
                    try:
                        worker = bw.Worker(api, ledger, mode="live", evidence_dir=directory,
                                           email_wait_seconds=120, alerts=False)
                    except Exception:  # noqa: BLE001
                        worker = None
                    handle_stall(proc, directory, api, ledger, clock=clock, worker=worker, sleep=sleep)
                break
            sleep(interval)
        else:
            log.info("booking_worker exited %s", proc.returncode)
            return proc.returncode


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = list(argv if argv is not None else sys.argv[1:])
    directory = None
    if "--worker-dir" in args:
        index = args.index("--worker-dir")
        if index + 1 >= len(args):
            raise SystemExit("usage: stall_watchdog.py --supervise [--worker-dir DIR]")
        directory = args[index + 1]
        del args[index:index + 2]
        os.environ["AMY_WORKER_DIR"] = directory
    if args == ["--supervise"] or not args:
        return supervise(directory)
    raise SystemExit("usage: stall_watchdog.py --supervise [--worker-dir DIR]")


if __name__ == "__main__":
    sys.exit(main() or 0)
