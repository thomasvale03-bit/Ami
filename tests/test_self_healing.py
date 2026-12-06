"""Dec 5 2026 exemptions spec (secs 2, 5, 6, 10, 14): self-healing queue,
reconcile-before-retry, confirmation-only retry, archive of past events.
Offline only: in-process queue, fake TAO, fake /send-branded. No real
booking, no real email, no network."""
from datetime import datetime

import pytest

import booking_worker as bw
import queue_service as q
import worker_store
from tests.test_booking_worker import FakeTao, InProcessApi, NOW, TOKEN, isolated, raw  # noqa: F401


def make(tmp_path, tao=None, now=NOW):
    s = q.store()
    api = InProcessApi(s, now=now)
    clock = {'now': now}
    worker = bw.Worker(api, bw.Ledger(tmp_path / 'w' / 'ledger.json'), tao=tao or FakeTao(), mode='live',
                       evidence_dir=tmp_path / 'w', now=lambda: clock['now'], sleep=lambda s: None,
                       email_wait_seconds=0, alerts=False)
    return s, api, worker, clock


def advance(api, clock, seconds):
    clock['now'] += seconds
    api.now = clock['now']


def h(s, method, path, body=None, now=NOW):
    return q.handle(method, path, {'Authorization': 'Bearer ' + TOKEN}, body or {}, s=s, now=now)


# --- confirmation status separate from booking status (sec 6) ---------------

def test_send_cap_429_retries_confirmation_only_then_completes(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    api.send_responses = [(429, {'result': 'branded send limit reached, try later'})]
    first = worker.run_once()
    assert first['status'] == 'confirm_retry', first
    row = s.get('a')
    assert row['state'] == 'retry' and row['due'] == NOW + 600
    assert row['metadata']['confirmation_status'] == 'retry_scheduled'
    assert len(worker.tao.submits) == 1
    # Not due yet: nothing claimed.
    assert worker.run_once()['status'] == 'idle'
    advance(api, clock, 601)
    second = worker.run_once()
    assert second['status'] == 'done', second
    assert len(worker.tao.submits) == 1          # never rebooked
    assert [p['to'] for p in api.sent[-2:]] == ['guest@example.invalid', 'team@playmakerentertainment.com']
    assert s.get('a')['state'] == 'done'


def test_team_email_failure_resends_team_only(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    api.send_responses = [(200, {'result': {'sent': True, 'id': 'G-1'}}), (502, {'result': 'bad gateway'})]
    assert worker.run_once()['status'] == 'confirm_retry'
    advance(api, clock, 601)
    assert worker.run_once()['status'] == 'done'
    guest_sends = [p for p in api.sent if p['to'] == 'guest@example.invalid']
    assert len(guest_sends) == 1                   # guest confirmation never duplicated
    assert len(worker.tao.submits) == 1


def test_confirmation_retries_exhausted_escalate_without_rebook(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    api.send_responses = [(502, {'result': 'down'})] * 20
    for backoff in worker_store.CONFIRM_RETRY_BACKOFF:
        assert worker.run_once()['status'] == 'confirm_retry'
        assert s.get('a')['state'] == 'retry'
        advance(api, clock, backoff + 1)
    last = worker.run_once()
    row = s.get('a')
    assert row['state'] == 'manual' and 'DO NOT rebook' in row['reason']
    assert row['metadata']['confirmation_retry']['status'] == 'failed'
    assert len(worker.tao.submits) == 1


def test_confirm_retry_refused_without_saved_booking(raw_job=None):
    s = q.store()
    s.enqueue('x', raw(), NOW)
    token = h(s, 'POST', '/queue/claim', {'limit': 1})[1]['jobs'][0]['claim_token']
    code, body = h(s, 'POST', '/queue/jobs/x', {'claim_token': token, 'action': 'confirm_retry',
                                                 'metadata': {}, 'reason': 'email failed'})
    assert code == 409 and 'verified booking' in body['error']


def test_old_queue_without_confirm_retry_falls_back_to_manual(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    real = api.update

    def old_server(ref, token, action, metadata=None, reason=''):
        if action == 'confirm_retry':
            return 409, {'error': 'Unknown action'}
        return real(ref, token, action, metadata, reason)
    api.update = old_server
    api.send_responses = [(502, {'result': 'down'})]
    assert worker.run_once()['status'] == 'manual'
    assert s.get('a')['state'] == 'manual'


# --- expired worker claims (secs 2, 10) ---------------------------------------

def _claim(s, now=NOW):
    return h(s, 'POST', '/queue/claim', {'limit': 1}, now=now)[1]['jobs'][0]['claim_token']


def _progress(s, token, progress, now=NOW):
    return h(s, 'POST', '/queue/jobs/a', {'claim_token': token, 'action': 'progress',
                                          'metadata': {'progress': progress}}, now=now)


def test_claim_expired_mid_submit_is_uncertain_never_retried():
    s = q.store()
    s.enqueue('a', raw(), NOW)
    token = _claim(s)
    _progress(s, token, {'submitting': {'Marquee Nightclub|2026-11-25': True}})
    later = NOW + 3601
    assert h(s, 'POST', '/queue/claim', {'limit': 1}, now=later)[1]['jobs'] == []
    row = s.get('a')
    assert row['state'] == 'submission_uncertain'
    assert 'reconcile' in row['reason'] and 'Never resubmitted' in row['reason']


def test_claim_expired_after_booking_recovers_and_sends_missing_confirmation(tmp_path):
    """Chris Melendez, OMNIA Dec 5: booked, submit flag left set, worker died
    before the emails; the lease lapsed and the job sat in manual unsent."""
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    token = _claim(s)
    rec = {'verified': True, 'venue': 'Marquee Nightclub', 'date': '2026-11-25', 'order_id': 'ORDER-9',
           'party': {'female_count': 2, 'male_count': 1}}
    _progress(s, token, {'submitting': {'Marquee Nightclub|2026-11-25': True},
                         'bookings': {'Marquee Nightclub|2026-11-25': rec}})
    advance(api, clock, 3601)
    assert worker.run_once()['status'] == 'idle'     # recovered, backoff not elapsed
    row = s.get('a')
    assert row['state'] == 'retry' and row['metadata']['claim_recovery'][0]['outcome'] == 'retry'
    advance(api, clock, 301)
    result = worker.run_once()
    assert result['status'] == 'done', result
    assert worker.tao.submits == []                  # reused ORDER-9, nothing resubmitted
    assert 'ORDER-9' in api.sent[0]['text']


def test_claim_recovery_limit_then_manual():
    s = q.store()
    s.enqueue('a', raw(), NOW)
    now = NOW
    for n in range(worker_store.CLAIM_RECOVERY_MAX):
        _claim(s, now)
        now += 3601
        h(s, 'GET', '/queue/exceptions', now=now)
        assert s.get('a')['state'] == 'retry'
        now = s.get('a')['due'] + 1
    _claim(s, now)
    h(s, 'GET', '/queue/exceptions', now=now + 3601)
    assert s.get('a')['state'] == 'manual'


# --- browser crashes / reconcile before retry (sec 2, 5) ----------------------

def test_browser_crash_retries_with_backoff_and_books_once(tmp_path, monkeypatch):
    calls = {'n': 0}

    class Crashy(FakeTao):
        def listing(self, venue, night):
            calls['n'] += 1
            if calls['n'] <= 2:
                raise RuntimeError('Page.title: Target page, context or browser has been closed')
            return super().listing(venue, night)
    sleeps = []
    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: None)
    s, api, worker, clock = make(tmp_path, tao=Crashy())
    worker.sleep = sleeps.append
    s.enqueue('a', raw(), NOW)
    assert worker.run_once()['status'] == 'done'
    assert sleeps == list(bw.UNEXPECTED_BACKOFF)
    assert len(worker.tao.submits) == 1


def test_crash_after_a_booked_night_is_not_uncertain(tmp_path, monkeypatch):
    """Alma Monge, LIV Dec 4-8: nights already booked + a TargetClosedError
    before the next submit used to go submission_uncertain."""
    class CrashSecondNight(FakeTao):
        def listing(self, venue, night):
            if night.isoformat() == '2026-11-26':
                raise RuntimeError('Page.title: Target page, context or browser has been closed')
            return super().listing(venue, night)
    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: None)
    s, api, worker, clock = make(tmp_path, tao=CrashSecondNight())
    s.enqueue('a', raw(start_date='2026-11-25', end_date='2026-11-26'), NOW)
    result = worker.run_once()
    assert result['status'] == 'retry', result
    row = s.get('a')
    assert row['state'] == 'retry' and row['due'] == NOW + bw.UNEXPECTED_REQUEUE_SECONDS
    assert len(worker.tao.submits) == 1              # night 1 booked once


def test_multi_date_partial_only_books_remaining_nights(tmp_path, monkeypatch):
    broken = {'on': True}

    class Partial(FakeTao):
        def listing(self, venue, night):
            if broken['on'] and night.isoformat() >= '2026-11-28':
                raise RuntimeError('Page.goto: net::ERR_CONNECTION_RESET')
            return super().listing(venue, night)
    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: None)
    s, api, worker, clock = make(tmp_path, tao=Partial())
    s.enqueue('a', raw(start_date='2026-11-25', end_date='2026-11-29', venues=['Hakkasan Nightclub']), NOW)
    assert worker.run_once()['status'] == 'retry'
    assert len(worker.tao.submits) == 3
    broken['on'] = False
    advance(api, clock, bw.UNEXPECTED_REQUEUE_SECONDS + 1)
    assert worker.run_once()['status'] == 'done'
    assert len(worker.tao.submits) == 5              # 3 + the 2 remaining, never resubmitted


def test_resume_on_another_box_uses_queue_progress_not_local_ledger(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(venues=['OMNIA Nightclub']), NOW)
    token = _claim(s)
    rec = {'verified': True, 'venue': 'Hakkasan Nightclub', 'date': '2026-11-25', 'order_id': 'FALLBACK-1',
           'fallback': True, 'party': {'female_count': 2, 'male_count': 1}}
    _progress(s, token, {'bookings': {'Hakkasan Nightclub|2026-11-25': rec}})
    advance(api, clock, 3601)
    h(s, 'GET', '/queue/exceptions', now=clock['now'])
    advance(api, clock, 301)
    assert worker.run_once()['status'] == 'done'
    assert worker.tao.submits == []


def test_retry_in_backoff_is_bounded():
    s = q.store()
    s.enqueue('a', raw(), NOW)
    token = _claim(s)
    h(s, 'POST', '/queue/jobs/a', {'claim_token': token, 'action': 'retry', 'reason': 'crash',
                                   'metadata': {'submission_attempted': False, 'retry_in': 5}})
    assert s.get('a')['due'] == NOW + worker_store.RETRY_IN_MIN


# --- Tom's closed-venue rule stays: auto fallback, no customer approval -------

def test_same_day_omnia_saturday_falls_back_to_open_list(tmp_path):
    sat = datetime(2026, 11, 28, 18, 0, tzinfo=q.PHOENIX).timestamp()
    s, api, worker, clock = make(tmp_path, now=sat)
    s.enqueue('a', raw(venues=['OMNIA Nightclub'], start_date='2026-11-28', end_date='2026-11-28',
                       submitted_at='2026-11-28T17:00:00-07:00'), sat)
    result = worker.run_once()
    assert result['status'] == 'done', result
    rec = s.get('a')['metadata']['evidence']['bookings'][0]
    assert rec['venue'] != 'OMNIA Nightclub' and rec.get('fallback') is True
    assert all('OMNIA' not in e for e, _ in worker.tao.submits)


# --- archive past events (sec 10) ---------------------------------------------

@pytest.mark.parametrize('kw,meta,outcome', [
    (dict(submitted_at='2026-11-01T12:00:00-07:00'), {}, 'missed'),
    (dict(submitted_at='2026-11-08T12:00:00-07:00'), {}, 'signed_up_after_event'),
    (dict(submitted_at='11/07/2026, 11:30:00 PM PT'), {}, 'missed'),
    (dict(), {'progress': {'bookings': {'X|2026-11-07': {'verified': True, 'date': '2026-11-07',
                                                         'venue': 'X', 'order_id': 'O'}}}}, 'booked'),
    (dict(end_date='2026-11-08'), {'progress': {'bookings': {'X|2026-11-07': {
        'verified': True, 'date': '2026-11-07', 'venue': 'X', 'order_id': 'O'}}}}, 'partially_booked'),
    (dict(), {'progress': {'submitting': {'X|2026-11-07': True}}}, 'uncertain'),
])
def test_expiry_outcomes(kw, meta, outcome):
    job = raw(start_date='2026-11-07', end_date='2026-11-07')
    job.update(kw)
    assert worker_store.expiry_outcome(job, meta) == outcome


def test_archive_keeps_history_skips_terminal_and_held(monkeypatch):
    s = q.store()
    s.enqueue('past', raw(start_date='2026-11-07', end_date='2026-11-07'), NOW)
    s.enqueue('future', raw(), NOW)
    s.enqueue('1a1b3491f8da2fff', raw(start_date='2026-11-07', end_date='2026-11-07'), NOW)
    with s.connect() as db:
        db.execute("UPDATE queue_jobs SET state='manual',reason='x' WHERE ref IN ('past','1a1b3491f8da2fff')")
        archived = s.archive_past(db, NOW)
    assert archived == ['past']
    row = s.get('past')
    assert row['state'] == 'expired' and row['raw']['start_date'] == '2026-11-07'
    assert row['metadata']['expired']['previous_state'] == 'manual'
    assert s.get('future')['state'] == 'queued'
    assert s.get('1a1b3491f8da2fff')['state'] == 'manual'
    # Owner can still close/requeue an archived job.
    assert s.owner_close('past', 't-test', NOW, 'reviewed')['state'] == 'closed'
