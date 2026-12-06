"""Offline queue-only API tests: no browser, email, network or guest actions."""
from datetime import date, datetime
import socket
from unittest.mock import Mock

import pytest
import queue_service as q
from worker_store import Store

NOW = datetime(2026, 11, 10, 18, 0, tzinfo=q.PHOENIX).timestamp()
AUTH = {'Authorization': 'Bearer ' + 't' * 32}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('AMY_QUEUE_ENABLED', 'true')
    monkeypatch.setenv('AMY_QUEUE_API_TOKEN', 't' * 32)
    monkeypatch.setenv('AMY_QUEUE_DIR', str(tmp_path / 'queue'))
    monkeypatch.setenv('AMY_JOBS_FILE', str(tmp_path / 'jobs.json'))
    monkeypatch.setattr(socket, 'create_connection', Mock(side_effect=AssertionError('No network')))


@pytest.fixture
def raw():
    return dict(name='Mock Guest', first_name='Mock', last_name='Guest', email='guest@example.invalid',
                start_date='2026-11-25', end_date='2026-11-25', venues=['Marquee Nightclub'],
                male_count=1, female_count=2, source_message_id='mock', authorization='YES', submitted_at='2026-11-10T12:00:00-07:00')


def api(s, path, body=None, now=NOW, method='POST'):
    return q.handle(method, path, AUTH, body or {}, s=s, now=now)


def assigned(raw):
    s = q.store()
    s.enqueue('mock', raw, NOW)
    code, result = api(s, '/queue/claim')
    assert code == 200
    return s, result['jobs'][0]['claim_token']


def update(s, token, action, metadata=None, now=NOW, reason=''):
    return api(s, '/queue/jobs/mock', dict(claim_token=token, action=action,
        metadata=metadata or {}, reason=reason), now)


def evidence(raw):
    return {'evidence': {'verified': True, 'bookings': [dict(verified=True,
        venue=raw['venues'][0], date=raw['start_date'], order_id='MOCK-ORDER', party={'male_count': 1, 'female_count': 2})],
        'email_receipts': [dict(kind='guest', id='MOCK-GUEST'), dict(kind='team', id='MOCK-TEAM')]}}


def test_persistent_payload_idempotent_intake(raw):
    s = q.store()
    s.enqueue('mock', raw, NOW)
    s.enqueue('mock', {**raw, 'email': 'not-the-original@example.invalid'}, NOW)
    assert Store(s.path).get('mock')['raw'] == raw


def test_status_and_authenticated_payload_list(raw, monkeypatch):
    s = q.store()
    s.enqueue('mock', raw, NOW)
    assert q.handle('GET', '/queue/jobs', {}, None, s=s)[0] == 401
    assert api(s, '/queue/jobs?limit=1000', method='GET')[1]['jobs'][0]['raw'] == raw
    assert api(s, '/queue/jobs/mock', method='GET')[1]['raw'] == raw
    assert 'claim_token' not in api(s, '/queue/jobs/mock', method='GET')[1]
    assert api(s, '/queue/status', method='GET')[1]['execution'] == 'amyi-own-desktop-only'
    monkeypatch.delenv('AMY_QUEUE_API_TOKEN')
    assert not q.authorized('Bearer ')
    monkeypatch.delenv('AMY_QUEUE_ENABLED')
    assert api(s, '/queue/status', method='GET')[0] == 404


@pytest.mark.parametrize('hour', range(24))
def test_hourly_weekend_window_only(hour):
    s = q.store()
    now = datetime(2026, 11, 7, hour, 0, tzinfo=q.PHOENIX).timestamp()
    assert api(s, '/queue/claim', now=now)[0] == 200
    # An hour's retry returns the SAME batch; it never picks up new arrivals.
    assert api(s, '/queue/claim', now=now + 1200)[0] == 200


def test_late_first_claim_rejected():
    assert api(q.store(), '/queue/claim', now=NOW + 601)[0] == 409


def test_claim_atomic_repeat_same_batch_no_new_jobs(raw):
    s, token = assigned(raw)
    s.enqueue('second', raw, NOW + 1)
    jobs = api(Store(s.path), '/queue/claim')[1]['jobs']
    assert [j['ref'] for j in jobs] == ['mock']
    assert jobs[0]['claim_token'] == token
    assert update(s, token, 'complete', evidence(raw))[0] == 200
    assert api(s, '/queue/claim')[1]['jobs'][0]['state'] == 'done'
    assert s.get('second')['state'] == 'queued'
    assert api(s, '/queue/claim', now=NOW + 3600)[1]['jobs'][0]['ref'] == 'second'


def test_completion_evidence_consistency_and_idempotency(raw):
    s, token = assigned(raw)
    assert update(s, 'wrong', 'complete', evidence(raw))[0] == 409
    assert update(s, token, 'complete', {})[0] == 409
    bad = evidence(raw)
    bad['evidence']['bookings'][0]['date'] = '2026-11-26'
    assert update(s, token, 'complete', bad)[0] == 409
    assert update(s, token, 'complete', evidence(raw))[1]['state'] == 'done'
    assert update(s, token, 'complete', evidence(raw))[1]['state'] == 'done'


def test_human_pause_requires_actual_same_local_session_clearance(raw):
    s, token = assigned(raw)
    assert update(s, token, 'pause_human', {'desktop_session_id': 'mock-local-tab'}, reason='Cloudflare')[1]['state'] == 'awaiting_human_verification'
    assert update(s, token, 'complete', evidence(raw))[0] == 409
    assert update(s, token, 'resume_human', {'desktop_session_id': 'other', 'human_cleared': True, 'clearance_checked': True})[0] == 409
    assert update(s, token, 'resume_human', {'desktop_session_id': 'mock-local-tab', 'human_cleared': True})[0] == 409
    assert update(s, token, 'resume_human', {'desktop_session_id': 'mock-local-tab', 'human_cleared': True, 'clearance_checked': True})[1]['state'] == 'assigned'
    assert update(s, token, 'complete', evidence(raw))[1]['state'] == 'done'


def test_expired_human_session_with_nothing_submitted_is_recovered_with_backoff(raw):
    # Dec 5 2026: nothing was mid-submit, so a lapsed pause/claim is requeued
    # with backoff (the worker reuses verified bookings) instead of manual.
    s, token = assigned(raw)
    update(s, token, 'pause_human', {'desktop_session_id': 'mock'}, reason='Human check')
    assert update(s, token, 'resume_human', {}, now=NOW + 901)[0] == 409
    assert s.get('mock')['state'] == 'awaiting_human_verification'  # rejected transaction rolls back safely
    assert api(s, '/queue/claim', now=NOW + 3600)[0] == 200
    row = s.get('mock')
    assert row['state'] == 'retry' and row['due'] == NOW + 3600 + 300
    assert row['metadata']['claim_recovery'][0]['outcome'] == 'retry'


def test_unknown_submit_never_retry(raw):
    s, token = assigned(raw)
    assert update(s, token, 'retry', {'submission_attempted': True}, reason='uncertain')[0] == 409
    assert update(s, token, 'uncertain', reason='Click happened, no confirmation')[1]['state'] == 'submission_uncertain'
    assert api(s, '/queue/claim', now=NOW + 3600)[1]['jobs'] == []


def test_safe_pre_submit_retry_bounded_to_three(raw):
    s, token = assigned(raw)
    for attempt in range(3):
        now = NOW + 3600 * attempt
        assert update(s, token, 'retry', {'submission_attempted': False}, now=now, reason='Before any submit')[0] == 200
        jobs = api(s, '/queue/claim', now=now + 3600)[1]['jobs']
        if jobs:
            token = jobs[0]['claim_token']
    assert s.get('mock')['state'] == 'manual'
    assert s.get('mock')['attempts'] == 3


@pytest.mark.parametrize('ref', q.HELD_REFS)
def test_held_exceptions_not_claimed(raw, ref):
    s = q.store()
    s.enqueue(ref, raw, NOW)
    assert api(s, '/queue/claim')[1]['jobs'] == []
    assert s.get(ref)['state'] == 'manual'


@pytest.mark.parametrize('change', [
    {'start_date': '2026-11-09'}, {'venues': []}, {'venues': ['Unknown']},
    {'venues': ["Drai's After Hours", 'TAO Nightclub']},
    {'_action_needed': ['ambiguous date', 'review']},
])
def test_source_constraints_preserve_payload(raw, change):
    s = q.store()
    original = {**raw, **change}
    s.enqueue('mock', original, NOW)
    assert api(s, '/queue/claim')[1]['jobs'] == []
    assert s.get('mock')['state'] == 'manual'
    assert s.get('mock')['raw'] == original


def test_drais_speakeasy_only_no_emails(raw):
    raw['venues'] = ["Drai's After Hours"]
    raw['start_date'] = raw['end_date'] = '2026-11-26'
    s, token = assigned(raw)
    good = {'evidence': {'verified': True, 'no_guest_or_team_email': True, 'bookings': [dict(
        venue="Drai's After Hours", date='2026-11-26', verified=True, system='speakeasy', entry_id='MOCK-ENTRY', party={'male_count': 1, 'female_count': 2},
        submitted_fields=['first_name', 'last_name', 'male_count', 'female_count'])]}}
    bad = {'evidence': {**good['evidence'], 'email_receipts': [{'id': 'not-allowed'}]}}
    assert update(s, token, 'complete', bad)[0] == 409
    assert update(s, token, 'complete', good)[1]['state'] == 'done'


def test_drais_email_receipts_complete_without_speakeasy_entry(raw):
    raw['venues'] = ["Drai's After Hours"]
    raw['start_date'] = raw['end_date'] = '2026-11-26'
    s, token = assigned(raw)
    missing = {'evidence': {'verified': True, 'bookings': [dict(
        venue="Drai's After Hours", date='2026-11-26', verified=True, system='email_only',
        party={'male_count': 1, 'female_count': 2})]}}
    assert update(s, token, 'complete', missing)[0] == 409
    good = {'evidence': {**missing['evidence'], 'email_receipts': [
        dict(kind='guest', id='MOCK-GUEST'), dict(kind='team', id='MOCK-TEAM')]}}
    assert update(s, token, 'complete', good)[1]['state'] == 'done'
    ev = s.get('mock')['metadata']['evidence']
    assert ev['bookings'][0]['system'] == 'email_only' and 'entry_id' not in ev['bookings'][0]


def test_intake_no_browser_email_or_wake(raw, monkeypatch):
    import main
    monkeypatch.setattr(main.gmail_client, 'get_plain_text_body', Mock(return_value=({}, 'mock-source')))
    monkeypatch.setattr(main.gmail_client, 'get_subject', Mock(return_value='mock'))
    monkeypatch.setattr(main.posh, 'is_posh_signup', Mock(return_value=False))
    monkeypatch.setattr(main.gmail_client, 'is_own_team_copy', Mock(return_value=False))
    monkeypatch.setattr(main.gmail_client, 'parse_request', Mock(return_value=raw))
    browser, email = Mock(side_effect=AssertionError('No browser')), Mock(side_effect=AssertionError('No email'))
    monkeypatch.setattr(main, 'concierge_handoff', browser)
    monkeypatch.setattr(main.gmail_client, 'send_once', email)
    assert main.handle_message(Mock(), 'mock', False, {}) == main.gmail_client.PROCESSED_LABEL
    assert q.store().get('mock')['raw'] == raw
    browser.assert_not_called()
    email.assert_not_called()
    import amyi
    assert not amyi.notify('posh_guest', ref='mock')
    assert main.posh_webhook.send_branded(Mock(), {})[0] == 400  # existing endpoint retained


def test_persistence_failure_preserves_inbox_source(monkeypatch):
    import main
    monkeypatch.setattr(main.gmail_client, 'list_pending_requests', Mock(return_value=[{'id': 'mock'}]))
    monkeypatch.setattr(main, 'handle_message', Mock(side_effect=OSError('volume full')))
    labels = Mock()
    monkeypatch.setattr(main.gmail_client, 'set_labels', labels)
    main.run_once(Mock(), 'live', {})
    labels.assert_not_called()


def test_owned_watchdog_suppressed():
    import job_tracker
    job_tracker.record('mock', now=0)
    job_tracker.update('mock', queue_owned=True)
    callbacks = [Mock(), Mock(), Mock()]
    assert job_tracker.watchdog(*callbacks, now=NOW) == []
    for callback in callbacks:
        callback.assert_not_called()


def test_legacy_backlog_visible_review_gate_never_imports(raw):
    import job_tracker
    job_tracker.record('legacy-future', dates=['2026-12-01'], now=NOW)
    job_tracker.update('legacy-future', status='pending_event', payload={'date': '2026-12-01'})
    job_tracker.record('legacy-done', now=NOW)
    job_tracker.mark_done('legacy-done', now=NOW)
    s = q.store()
    s.enqueue('mock', raw, NOW)
    before = job_tracker.snapshot_strict()
    assert api(s, '/queue/claim')[0] == 409
    rows = api(s, '/queue/legacy', method='GET')[1]['jobs']
    future = next(r for r in rows if r['ref'] == 'legacy-future')
    assert future['classification'] == 'pending_event_review'
    assert future['legacy']['dates'] == ['2026-12-01']
    body = {'fingerprint': future['fingerprint'], 'decision': 'retain_pending_event', 'reason': 'Parent retains future review path'}
    assert api(s, '/queue/legacy/legacy-future', body)[1]['runnable'] is False
    assert job_tracker.snapshot_strict() == before
    assert s.get('legacy-future') is None
    assert api(s, '/queue/claim')[1]['jobs'][0]['ref'] == 'mock'
    job_tracker.update('legacy-future', status='unknown-new-state')
    assert api(s, '/queue/status', method='GET')[1]['legacy_review_required'] == 1


def test_legacy_held_and_corrupt_ledger_fail_closed(raw):
    import job_tracker
    from pathlib import Path
    ref = sorted(q.HELD_REFS)[0]
    job_tracker.record(ref, now=NOW)
    s = q.store()
    row = api(s, '/queue/legacy', method='GET')[1]['jobs'][0]
    assert api(s, '/queue/legacy/' + ref, {'fingerprint': row['fingerprint'], 'decision': 'manual_followup', 'reason': 'no'})[0] == 409
    assert api(s, '/queue/legacy/' + ref, {'fingerprint': row['fingerprint'], 'decision': 'retain_hold', 'reason': 'Awaiting Thomas'})[0] == 200
    Path(job_tracker._path()).write_text('{invalid')
    s.enqueue('mock', raw, NOW)
    assert api(s, '/queue/claim')[0] == 409
    assert s.get('mock')['state'] == 'queued'


def test_posh_http_receipt_precedes_ack_and_background(monkeypatch):
    import io, json
    import posh_webhook as pw
    from tests.test_posh_webhook import BASE
    intake = Mock(dry_run=False)
    cls = pw.make_handler(intake)
    handler = object.__new__(cls)
    payload = json.dumps(BASE).encode()
    handler.path, handler.headers = '/webhooks/posh', {'Content-Length': str(len(payload))}
    handler.rfile, handler._reply = io.BytesIO(payload), Mock()
    monkeypatch.setattr(pw, 'token_ok', Mock(return_value=True))
    thread = Mock()
    monkeypatch.setattr(pw.threading, 'Thread', thread)
    handler.do_POST()
    assert q.store().intake_listing()[0]['state'] == 'pending'
    assert q.store().intake_get(q.store().intake_listing()[0]['key'])['payload'] == BASE
    handler._reply.assert_called_once_with(200, 'accepted')
    intake.accept.assert_not_called()  # fake background thread not executed
    # A durable-write failure must not acknowledge/drop an authenticated request.
    handler.rfile, handler._reply = io.BytesIO(payload), Mock()
    monkeypatch.setattr(q, 'persist_intake', Mock(side_effect=OSError('mock full volume')))
    handler.do_POST()
    handler._reply.assert_called_once_with(503, 'durable intake unavailable')
    assert thread.call_count == 1


def test_unauthenticated_posh_never_persisted(monkeypatch):
    import posh_webhook as pw
    handler = object.__new__(pw.make_handler(Mock(dry_run=False)))
    handler.path, handler.headers, handler._reply = '/webhooks/posh', {}, Mock()
    monkeypatch.setattr(pw, 'token_ok', Mock(return_value=False))
    persist = Mock()
    monkeypatch.setattr(q, 'persist_intake', persist)
    handler.do_POST()
    handler._reply.assert_called_once_with(401, 'unauthorized')
    persist.assert_not_called()


def test_website_receipt_survives_bridge_failure(monkeypatch):
    import posh_webhook as pw
    from tests.test_website_form import payload
    p = payload()
    intake = pw.Intake(Mock(), 'inbox@example.invalid', dry_run=False)
    monkeypatch.setattr(pw, '_deliver_website', Mock(side_effect=RuntimeError('mock Gmail unavailable')))
    with pytest.raises(RuntimeError):
        pw.accept_website(intake, p)
    receipts = q.store().intake_listing()
    assert len(receipts) == 1
    assert q.store().intake_get(receipts[0]['key'])['payload'] == p
    assert q.store().listing() == []  # vendor payload never guessed into runnable booking
    assert pw.accept_website(intake, {**p, 'venue': 'unknown'})[0] == 400
    assert len(q.store().intake_listing()) == 1


def test_intake_recovery_bounded_and_readable(monkeypatch):
    s = q.store()
    s.intake('mock-receipt', 'posh', {'event_name': "Drai's", 'event_start': 'ambiguous'}, NOW - 301)
    intake = Mock(dry_run=False)
    intake.accept.side_effect = RuntimeError('mock outage')
    for i in range(4):
        q.retry_intake(intake, s=s, now=NOW + i * 301)
    assert intake.accept.call_count == 3
    assert s.intake_listing()[0]['state'] == 'review'
    assert api(s, '/queue/intake/mock-receipt', method='GET')[1]['payload']['event_name'] == "Drai's"
    assert s.listing() == []


def test_queue_mode_preserves_unrelated_scheduled_sends(monkeypatch):
    import main
    monkeypatch.setattr(main.sys, 'argv', ['main.py', '--live'])
    monkeypatch.delenv('PORT', raising=False)
    monkeypatch.setenv('AMY_START_AFTER', '0')
    monkeypatch.setenv('FOLLOW_UPS_ENABLED', 'true')
    monkeypatch.setenv('WEEKLY_LINEUP_ENABLED', 'true')
    monkeypatch.setenv('SCOTTSDALE_DOOR_LISTS_ENABLED', 'true')
    monkeypatch.setattr(main.gmail_client, 'get_service', Mock(return_value=Mock()))
    monkeypatch.setattr(main.gmail_client, 'get_account_email', Mock(return_value=main.rules.INTAKE_EMAIL))
    monkeypatch.setattr(main.gmail_client, 'get_or_create_label', Mock())
    monkeypatch.setattr(main, 'outbound_ip', Mock(return_value='mock'))
    mocks = {}
    for name in ['run_once', 'prep_weekly_lineup', 'send_weekly_lineup', 'send_follow_ups',
                 'send_scottsdale_door_lists', 'run_job_watchdog', 'run_speakeasy_test']:
        mocks[name] = Mock()
        monkeypatch.setattr(main, name, mocks[name])
    main.main()
    for name in ['run_once', 'send_weekly_lineup', 'send_follow_ups', 'send_scottsdale_door_lists']:
        mocks[name].assert_called_once()
    mocks['run_job_watchdog'].assert_not_called()
    mocks['run_speakeasy_test'].assert_not_called()


def test_queue_mode_branded_endpoint_preserves_cap_and_resend_guard(monkeypatch):
    import posh_webhook as pw
    import gmail_client
    service = Mock()
    service.users().messages().send().execute.return_value = {'id': 'MOCK-SEND'}
    monkeypatch.setattr(pw, '_branded_times', [])
    monkeypatch.setattr(pw, '_zoho_sent', set())
    monkeypatch.setattr(pw, 'zoho_configured', Mock(return_value=False))
    sent_check = Mock(return_value=False)
    monkeypatch.setattr(gmail_client, 'already_sent', sent_check)
    p = {'to': 'guest@example.invalid', 'subject': 'Mock', 'text': 'Mock', 'html': '<p>Mock</p>'}
    sent_check.return_value = True
    assert pw.send_branded(service, p)[1] == 'duplicate (already in Sent)'
    sent_check.return_value = False
    for i in range(19):  # Existing limiter counts deduped attempts too.
        assert pw.send_branded(service, {**p, 'subject': f'Mock-{i}'})[0] == 200
    assert pw.send_branded(service, p)[0] == 429


def test_completed_or_existing_legacy_ref_never_blindly_migrates(raw):
    import job_tracker
    job_tracker.record('old-complete', now=NOW)
    job_tracker.mark_done('old-complete', now=NOW)
    job_tracker.record('old-pending', dates=['2026-12-01'], now=NOW)
    job_tracker.update('old-pending', status='pending_event')
    before = job_tracker.snapshot_strict()
    for ref in before:
        assert q.enqueue(ref, raw)['state'] == 'manual'
    assert job_tracker.snapshot_strict() == before
    assert all(not r.get('queue_owned') for r in job_tracker.snapshot_strict().values())


def test_website_form_still_emails_team_in_queue_mode(monkeypatch):
    import datetime, main
    from config import rules
    send = Mock(return_value=True)
    monkeypatch.setattr(main.gmail_client, 'send_once', send)
    monkeypatch.setattr(main.posh_webhook, 'to_website_text', Mock(return_value='body'))
    clean = {'ref': 'r1', 'email': 'g@example.com', 'night': datetime.date(2026, 11, 20), 'source': 'playmaker'}
    assert main.posh_webhook.notify_team_website(Mock(), clean, 'subj')
    assert send.call_args[0][2] == rules.PLAYMAKER_EMAIL == 'team@playmakerentertainment.com'


def test_stall_requeue_puts_assigned_job_back_on_queue(raw, monkeypatch):
    monkeypatch.setenv('AMY_QUEUE_WORKER_CLAIMS', 'true')
    s, token = assigned(raw)
    assert s.get('mock')['state'] == 'assigned'
    code, row = api(s, '/queue/stall-requeue/mock', {'reason': 'Stall watchdog: never submitted'})
    assert code == 200
    assert row['state'] == 'queued' and row['due'] == NOW
    assert 'claim_token' not in row


def test_stall_requeue_refuses_submitted_progress(raw, monkeypatch):
    monkeypatch.setenv('AMY_QUEUE_WORKER_CLAIMS', 'true')
    s, token = assigned(raw)
    update(s, token, 'progress', {'progress': {'submitting': {'Marquee Nightclub|2026-11-25': True}}})
    code, body = api(s, '/queue/stall-requeue/mock', {'reason': 'stall'})
    assert code == 409
    assert s.get('mock')['state'] == 'assigned'
def _manual(raw, reason='Duplicate suspicion'):
    s, token = assigned(raw)
    assert api(s, '/queue/jobs/mock', {'claim_token': token, 'action': 'manual', 'reason': reason})[0] == 200
    return s


def test_owner_requeue_one_manual_job(raw):
    s = _manual(raw)
    assert api(s, '/queue/requeue/mock', {})[0] == 409  # approval required
    code, row = api(s, '/queue/requeue/mock', {'owner_approval': 'pt861u'})
    assert code == 200 and row['state'] == 'queued'
    assert row['metadata']['owner_requeue']['approval'] == 'pt861u'
    assert api(s, '/queue/requeue/mock', {'owner_approval': 'pt861u'})[0] == 409  # not manual any more


def test_owner_requeue_corrects_guessed_date_and_clears_review(raw):
    raw.update(start_date='2026-11-24', end_date='2026-11-24',
               _action_needed=['Posh recurring event: night is a guess.', 'Check Posh.'])
    s = q.store()
    held = q.enqueue('mock', raw)
    assert held['state'] == 'manual' and held['raw']['start_date'] == '2026-11-24'
    assert held['raw']['_action_needed']
    code, row = api(s, '/queue/requeue/mock', {
        'owner_approval': 'pt1195u', 'start_date': '2026-12-19', 'end_date': '2026-12-19'})
    assert code == 200 and row['state'] == 'queued'
    assert row['raw']['start_date'] == row['raw']['end_date'] == '2026-12-19'
    assert '_action_needed' not in row['raw']
    assert row['metadata']['owner_requeue']['approval'] == 'pt1195u'
    assert row['metadata']['owner_requeue']['corrected_dates'] == {
        'from': ['2026-11-24', '2026-11-24'], 'to': ['2026-12-19', '2026-12-19']}
    # Worker source policy must now allow the job to be claimed and booked.
    from datetime import date
    import queue_service as qs
    assert qs.source_policy('mock', row['raw'], date(2026, 11, 23)) == ''
    assert api(s, '/queue/requeue/mock', {
        'owner_approval': 'pt1195u', 'start_date': 'not-a-date'})[0] == 409


def test_owner_requeue_refuses_submitted_or_done(raw):
    s, token = assigned(raw)
    api(s, '/queue/jobs/mock', {'claim_token': token, 'action': 'progress',
                                'metadata': {'progress': {'submitting': {'x': True}}}})
    api(s, '/queue/jobs/mock', {'claim_token': token, 'action': 'manual', 'reason': 'x'})
    assert s.get('mock')['state'] == 'manual'
    assert api(s, '/queue/requeue/mock', {'owner_approval': 'pt861u'})[0] == 409
    assert api(s, '/queue/requeue/unknown', {'owner_approval': 'pt861u'})[0] == 409


def test_progress_false_clears_submitting_flag(raw):
    s, token = assigned(raw)
    api(s, '/queue/jobs/mock', {'claim_token': token, 'action': 'progress',
                                'metadata': {'progress': {'submitting': {'OMNIA Nightclub|2026-12-19': True}}}})
    api(s, '/queue/jobs/mock', {'claim_token': token, 'action': 'progress',
                                'metadata': {'progress': {'submitting': {'OMNIA Nightclub|2026-12-19': False}}}})
    sub = ((s.get('mock').get('metadata') or {}).get('progress') or {}).get('submitting') or {}
    assert 'OMNIA Nightclub|2026-12-19' not in sub


def test_owner_requeue_clears_bogus_submitting_without_order(raw):
    s, token = assigned(raw)
    api(s, '/queue/jobs/mock', {'claim_token': token, 'action': 'progress',
                                'metadata': {'progress': {'submitting': {'OMNIA Nightclub|2026-12-19': True}}}})
    api(s, '/queue/jobs/mock', {'claim_token': token, 'action': 'uncertain',
                                'reason': 'Submit Order stayed disabled; click never registered'})
    assert s.get('mock')['state'] == 'submission_uncertain'
    # Without the owner clear flag, refuse — a real submit must not be retried.
    assert api(s, '/queue/requeue/mock', {'owner_approval': 'pt1195u'})[0] == 409
    code, row = api(s, '/queue/requeue/mock', {
        'owner_approval': 'pt1195u', 'clear_unsubmitted': True})
    assert code == 200 and row['state'] == 'queued'
    sub = ((row.get('metadata') or {}).get('progress') or {}).get('submitting') or {}
    assert not sub
    assert row['metadata']['owner_requeue']['cleared_submitting'] == ['OMNIA Nightclub|2026-12-19']
    assert row['metadata']['owner_requeue']['approval'] == 'pt1195u'


def test_owner_requeue_clear_unsubmitted_refuses_real_booking(raw):
    s, token = assigned(raw)
    api(s, '/queue/jobs/mock', {'claim_token': token, 'action': 'progress',
                                'metadata': {'progress': {
                                    'submitting': {'OMNIA Nightclub|2026-12-19': True},
                                    'bookings': {'OMNIA Nightclub|2026-12-19': {
                                        'verified': True, 'order_id': 'KEEP-ME'}}}}})
    api(s, '/queue/jobs/mock', {'claim_token': token, 'action': 'uncertain',
                                'reason': 'check TAO'})
    assert api(s, '/queue/requeue/mock', {
        'owner_approval': 'pt1195u', 'clear_unsubmitted': True})[0] == 409


def test_owner_close_marks_manual_closed_keeps_evidence_and_is_not_claimed(raw):
    s = _manual(raw, reason='Past or invalid source date; never move to tonight')
    s.set_meta('mock', 'progress', {'bookings': {'Marquee Nightclub|2026-11-25': {
        'verified': True, 'order_id': 'KEEP-ME'}}})
    assert api(s, '/queue/owner-close/mock', {})[0] == 409  # approval required
    assert api(s, '/queue/owner-close/mock', {'owner_approval': 't1281s5555'})[0] == 409  # reason required
    code, row = api(s, '/queue/owner-close/mock', {
        'owner_approval': 't1281s5555', 'reason': 'Closed per Tom Nov 27: night passed'})
    assert code == 200 and row['state'] == 'closed'
    assert row['reason'] == 'Closed per Tom Nov 27: night passed'
    assert row['metadata']['owner_close']['approval'] == 't1281s5555'
    assert row['metadata']['owner_close']['previous_state'] == 'manual'
    assert row['metadata']['progress']['bookings']['Marquee Nightclub|2026-11-25']['order_id'] == 'KEEP-ME'
    assert 'claim_token' not in row
    assert api(s, '/queue/status', method='GET')[1]['counts'].get('closed') == 1
    assert s.claim(None, NOW, allow_new=True, limit=10) == []
    # Already closed is idempotent and does not wipe evidence.
    code2, row2 = api(s, '/queue/owner-close/mock', {
        'owner_approval': 't1281s5555', 'reason': 'Closed per Tom Nov 27: night passed'})
    assert code2 == 200 and row2['state'] == 'closed'
    assert row2['metadata']['progress']['bookings']['Marquee Nightclub|2026-11-25']['order_id'] == 'KEEP-ME'


def test_owner_close_refuses_assigned_or_done(raw):
    s, token = assigned(raw)
    body = {'owner_approval': 't1281s5555', 'reason': 'Closed per Tom Nov 27: night passed'}
    assert api(s, '/queue/owner-close/mock', body)[0] == 409
    assert update(s, token, 'complete', evidence(raw))[0] == 200
    assert s.get('mock')['state'] == 'done'
    assert api(s, '/queue/owner-close/mock', body)[0] == 409
    assert api(s, '/queue/owner-close/unknown', body)[0] == 409


def test_complete_accepts_per_night_party(raw):
    raw.update(start_date='2026-11-21', end_date='2026-11-22',
               venues=['LAVO Party Brunch', 'TAO Nightclub'],
               female_count=2, male_count=0,
               itinerary='2026-11-21 LAVO Party Brunch; 2026-11-22 TAO Nightclub',
               comments='Party by night: 2026-11-21 1F 0M; 2026-11-22 2F 0M')
    s, token = assigned(raw)
    receipts = [dict(kind='guest', id='G'), dict(kind='team', id='T')]
    wrong = {'evidence': {'verified': True, 'bookings': [
        dict(verified=True, venue='LAVO Party Brunch', date='2026-11-21', order_id='A',
             party={'male_count': 0, 'female_count': 2}),
        dict(verified=True, venue='TAO Nightclub', date='2026-11-22', order_id='B',
             party={'male_count': 0, 'female_count': 2}),
    ], 'email_receipts': receipts}}
    assert update(s, token, 'complete', wrong)[0] == 409
    good = {'evidence': {'verified': True, 'bookings': [
        dict(verified=True, venue='LAVO Party Brunch', date='2026-11-21', order_id='A',
             party={'male_count': 0, 'female_count': 1}),
        dict(verified=True, venue='TAO Nightclub', date='2026-11-22', order_id='B',
             party={'male_count': 0, 'female_count': 2}),
    ], 'email_receipts': receipts}}
    assert update(s, token, 'complete', good)[1]['state'] == 'done'


def test_owner_add_night_enqueues_one_venue_and_is_idempotent(raw):
    raw.update(start_date='2026-12-03', end_date='2026-12-06',
               venues=['XS Nightclub', 'OMNIA Nightclub', 'TAO Nightclub'],
               itinerary='2026-12-03 OMNIA Nightclub; 2026-12-06 TAO Nightclub')
    s = q.store()
    s.enqueue('parent', raw, NOW)
    # Parent already has submission progress: add-night still works (unlike requeue).
    code, claimed = api(s, '/queue/claim')
    assert code == 200 and claimed['jobs'][0]['ref'] == 'parent'
    token = claimed['jobs'][0]['claim_token']
    assert api(s, '/queue/jobs/parent', {'claim_token': token, 'action': 'progress',
        'metadata': {'progress': {'bookings': {'TAO Nightclub|2026-12-06': {
            'verified': True, 'order_id': 'TAO-KEEP'}}}}})[0] == 200
    assert api(s, '/queue/jobs/parent', {'claim_token': token, 'action': 'uncertain',
                                         'reason': 'check TAO'})[0] == 200
    assert s.get('parent')['state'] == 'submission_uncertain'
    assert api(s, '/queue/requeue/parent', {'owner_approval': 'pt1381u'})[0] == 409
    assert api(s, '/queue/owner-add-night/parent', {})[0] == 409
    assert api(s, '/queue/owner-add-night/parent', {
        'owner_approval': 'pt1381u', 'venue': 'OMNIA Nightclub'})[0] == 409
    assert api(s, '/queue/owner-add-night/parent', {
        'owner_approval': 'pt1381u', 'venue': 'OMNIA Nightclub', 'date': '2026-12-07'})[0] == 409
    assert api(s, '/queue/owner-add-night/unknown', {
        'owner_approval': 'pt1381u', 'venue': 'OMNIA Nightclub', 'date': '2026-12-06'})[0] == 409
    code, row = api(s, '/queue/owner-add-night/parent', {
        'owner_approval': 'pt1381u', 'venue': 'OMNIA Nightclub', 'date': '2026-12-06'})
    assert code == 200
    assert row['ref'] == 'parent-add-20261206-omnianightclub'
    assert row['state'] == 'queued'
    assert row['raw']['venues'] == ['OMNIA Nightclub']
    assert row['raw']['start_date'] == row['raw']['end_date'] == '2026-12-06'
    assert 'itinerary' not in row['raw']
    assert row['metadata']['parent_ref'] == 'parent'
    assert row['metadata']['add_night'] == {'venue': 'OMNIA Nightclub', 'date': '2026-12-06'}
    assert row['metadata']['skip_emails'] is True
    assert row['metadata']['skip_marquee'] is True
    assert row['metadata']['owner_add_night']['approval'] == 'pt1381u'
    assert 'claim_token' not in row
    # Parent is unchanged.
    assert s.get('parent')['raw']['start_date'] == '2026-12-03'
    # Second call while queued is idempotent.
    code2, row2 = api(s, '/queue/owner-add-night/parent', {
        'owner_approval': 'pt1381u', 'venue': 'OMNIA Nightclub', 'date': '2026-12-06'})
    assert code2 == 200 and row2['ref'] == row['ref']


def test_completion_accepts_deferred_confirmation_without_emails(raw):
    raw.update(start_date='2026-12-06', end_date='2026-12-06', venues=['OMNIA Nightclub'])
    s, token = assigned(raw)
    deferred = {'evidence': {'verified': True, 'confirmation_deferred': True, 'bookings': [
        dict(verified=True, venue='OMNIA Nightclub', date='2026-12-06', order_id='OMNIA-1',
             party={'male_count': 1, 'female_count': 2})]}}
    code, row = update(s, token, 'complete', deferred)
    assert code == 200 and row['state'] == 'done'


def test_completion_still_requires_emails_without_deferred_flag(raw):
    raw.update(start_date='2026-12-06', end_date='2026-12-06', venues=['OMNIA Nightclub'])
    s, token = assigned(raw)
    missing = {'evidence': {'verified': True, 'bookings': [
        dict(verified=True, venue='OMNIA Nightclub', date='2026-12-06', order_id='OMNIA-1',
             party={'male_count': 1, 'female_count': 2})]}}
    assert update(s, token, 'complete', missing)[0] == 409


def pt(y, mo, d, h, mi=0, s=0):
    """Unix timestamp for a wall-clock time in America/Los_Angeles."""
    return datetime(y, mo, d, h, mi, s, tzinfo=q.PACIFIC).timestamp()


def test_booking_today_night_runs_until_1am_pacific():
    # 10:52 PM and 11:01 PM PT Dec 3 (Orlando Cordero): still the Dec 3 night,
    # even though 11:01 PM PT is already 12:01 AM Dec 4 in Phoenix.
    assert q.booking_today(pt(2026, 12, 3, 22, 52)) == date(2026, 12, 3)
    assert q.booking_today(pt(2026, 12, 3, 23, 1)) == date(2026, 12, 3)
    assert q.booking_today(pt(2026, 12, 4, 0, 0)) == date(2026, 12, 3)
    assert q.booking_today(pt(2026, 12, 4, 0, 59, 59)) == date(2026, 12, 3)
    assert q.booking_today(pt(2026, 12, 4, 1, 0)) == date(2026, 12, 4)
    assert q.booking_today(pt(2026, 12, 4, 13, 0)) == date(2026, 12, 4)
    # PDT (summer): the 1 AM cutoff follows America/Los_Angeles, not a fixed offset.
    assert q.booking_today(pt(2026, 7, 4, 0, 30)) == date(2026, 7, 3)
    assert q.booking_today(pt(2026, 7, 4, 1, 0)) == date(2026, 7, 4)


def test_source_policy_same_night_is_current_until_1am_pacific(raw):
    raw.update(start_date='2026-12-03', end_date='2026-12-03')
    assert q.source_policy('1a23fd3a2fa9df10', raw, q.booking_today(pt(2026, 12, 3, 23, 1))) == ''
    assert q.source_policy('1a23fdbf00d0f17b', raw, q.booking_today(pt(2026, 12, 4, 0, 30))) == ''


def test_source_policy_past_after_1am_pacific_never_moved_to_tonight(raw):
    raw.update(start_date='2026-12-03', end_date='2026-12-03')
    reason = 'Past or invalid source date; never move to tonight'
    assert q.source_policy('1a23fd3a2fa9df10', raw, q.booking_today(pt(2026, 12, 4, 1, 0))) == reason
    # A genuinely earlier night stays past even before 1 AM.
    raw.update(start_date='2026-12-02', end_date='2026-12-02')
    assert q.source_policy('old', raw, q.booking_today(pt(2026, 12, 4, 0, 30))) == reason


def test_enqueue_keeps_same_night_job_before_1am_pacific(raw, monkeypatch):
    raw.update(start_date='2026-12-03', end_date='2026-12-03')
    now = pt(2026, 12, 3, 23, 1)  # 11:01 PM PT == 12:01 AM Phoenix Dec 4
    monkeypatch.setattr(q.time, 'time', lambda: now)
    row = q.enqueue('1a23fd3a2fa9df10', raw)
    assert row['state'] == 'queued'
    assert row['reason'] in ('', None)


def test_enqueue_marks_past_after_1am_pacific(raw, monkeypatch):
    raw.update(start_date='2026-12-03', end_date='2026-12-03')
    monkeypatch.setattr(q.time, 'time', lambda: pt(2026, 12, 4, 1, 0))
    row = q.enqueue('1a23fd3a2fa9df10', raw)
    assert row['state'] == 'manual'
    assert row['reason'] == 'Past or invalid source date; never move to tonight'


def test_claim_keeps_same_night_job_in_phoenix_next_day_window(raw):
    # Claim at 12:01 AM Phoenix / 11:01 PM PT Dec 3, inside the :00-:09 window.
    # Old Phoenix calendar-date cutoff would have parked this as past-dated.
    raw.update(start_date='2026-12-03', end_date='2026-12-03')
    now = pt(2026, 12, 3, 23, 1)
    s = q.store()
    s.enqueue('orlando', raw, now)
    code, body = api(s, '/queue/claim', {'limit': 1}, now=now)
    assert code == 200
    assert [j['ref'] for j in body['jobs']] == ['orlando']
    assert s.get('orlando')['state'] == 'assigned'


def test_claim_marks_past_dated_after_1am_pacific(raw):
    raw.update(start_date='2026-12-03', end_date='2026-12-03')
    now = pt(2026, 12, 4, 1, 2)  # 1:02 AM PT == 2:02 AM Phoenix, still in :00-:09
    s = q.store()
    s.enqueue('orlando', raw, now)
    code, body = api(s, '/queue/claim', {'limit': 1}, now=now)
    assert code == 200
    assert body['jobs'] == []
    assert s.get('orlando')['state'] == 'expired'
    assert s.get('orlando')['metadata']['expired']['previous_state'] == 'queued'
    assert s.get('orlando')['reason'].startswith('Event date passed; archived')
