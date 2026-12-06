"""Worker health derived read-only from queue jobs + /queue/status.

The booking worker's own heartbeat is not exposed over the API, so "last
activity" is the newest update to any job that has left `queued`, and a stall
is due queued/retry work that should already have been picked up (instant
pickup, with a grace period) and no worker activity since.
"""
from datetime import datetime, timedelta
import os
from zoneinfo import ZoneInfo

from .views import IN_FLIGHT, PHOENIX

LOS_ANGELES = ZoneInfo('America/Los_Angeles')
QUIET_DAYS = frozenset({3, 4, 5, 6})   # Thu-Sun (Phoenix weekday)
QUIET_START_PACIFIC_HOUR = 1
QUIET_END_HOUR = 10


def pickup_allowed(ts):
    """Same rule as booking_worker.pickup_allowed (instant pickup; quiet window
    Thu-Sun 1:00 AM Pacific-10:00 AM Phoenix). Duplicated here on purpose: the
    Slack worker image contains only slack_worker/, so it must never import
    booking_worker (that crash-looped both Slack services on Dec 5 2026).
    tests/test_slack_worker_standalone.py checks the two stay identical."""
    local = datetime.fromtimestamp(ts, PHOENIX)
    if local.weekday() not in QUIET_DAYS:
        return True
    start = datetime(local.year, local.month, local.day, QUIET_START_PACIFIC_HOUR, 0, tzinfo=LOS_ANGELES)
    end = local.replace(hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0)
    return not (start.timestamp() <= ts < end.timestamp())


def grace_minutes():
    return int(os.environ.get('SLACK_STALL_GRACE_MIN', '45'))


def lease_minutes():
    return int(os.environ.get('SLACK_STALL_INFLIGHT_MIN', '75'))


def grace_checkpoint(now, worker_claims, grace_sec=None):
    """Latest time by which a due job should already have been picked up.

    Walks backward through pickup-allowed time (not wall-clock, so the quiet
    window does not count) until `grace` minutes have elapsed. None if that
    much allowed time has not happened yet (still in, or just out of, quiet).
    When worker_claims is false (legacy hourly desktop pickup), uses plain
    wall-clock grace ending at now - grace.
    """
    grace_sec = grace_minutes() * 60 if grace_sec is None else grace_sec
    if not worker_claims:
        return now - grace_sec
    t, left, step = now, grace_sec, 60
    for _ in range(48 * 60):
        t -= step
        if pickup_allowed(t):
            left -= step
            if left <= 0:
                return t
    return None


def last_slot_before(ts, worker_claims):
    """Last moment <= ts a pickup was expected. None during the quiet window."""
    if not worker_claims:
        local = datetime.fromtimestamp(ts, PHOENIX).replace(minute=0, second=0, microsecond=0)
        return local.timestamp()
    if pickup_allowed(ts):
        return ts
    return None


def next_slot_after(ts, worker_claims):
    """When the next pickup may start: now if allowed, else 10:00 AM Phoenix."""
    if not worker_claims:
        local = (datetime.fromtimestamp(ts, PHOENIX).replace(minute=0, second=0, microsecond=0)
                 + timedelta(hours=1))
        return local.timestamp()
    t = int(ts)
    for _ in range(12 * 60):
        if pickup_allowed(t):
            return float(t)
        t += 60
    return None


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def assess(jobs, status, now):
    """Dict with last_activity, in_flight, stuck (in-flight too long), and
    stalled_slot (a missed pickup), plus next_slot."""
    worker_claims = bool((status or {}).get('worker_claims'))
    paused = bool((status or {}).get('claims_paused'))
    # Any non-queued job update (claims, completions, policy moves to manual
    # during a claim) shows the pickup ran.
    touched = [j for j in jobs if j.get('state') != 'queued']
    last_activity = max((_f(j.get('updated')) for j in touched), default=None)
    in_flight = [j for j in jobs if j.get('state') in IN_FLIGHT]
    stuck = [j for j in in_flight
             if _f(j.get('lease_until'), 0) <= now or now - _f(j.get('updated'), now) > lease_minutes() * 60]
    stalled_slot = None
    if not paused and not in_flight:
        slot = grace_checkpoint(now, worker_claims)
        runnable = [j for j in jobs if j.get('state') in ('queued', 'retry') and _f(j.get('due'), now) <= (slot or 0)]
        if slot and runnable and (last_activity is None or last_activity < slot):
            stalled_slot = slot
    return {'worker_claims': worker_claims, 'claims_paused': paused, 'execution': (status or {}).get('execution'),
            'last_activity': last_activity, 'in_flight': in_flight, 'stuck': stuck,
            'stalled_slot': stalled_slot, 'next_slot': next_slot_after(now, worker_claims)}
