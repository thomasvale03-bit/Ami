"""Scottsdale door-list signups must not freeze the Vegas booking queue.

Dec 12 2026, ~9:04 PM MST: Almost Famous order 300423248 (Kadiance Olson,
ref 1a26d9319fbca470) was stored as a non-queue_owned job_tracker row with
status queued, done_at null, and attempts 0. legacy_backlog() marked it
review_required, and POST /queue/claim answered 409 for every Vegas job
until that one row was reviewed by hand.

These tests run with AMYI_WEBHOOK_URL unset. They do not send mail or book.
"""
from datetime import timedelta
import os
import socket
from unittest.mock import Mock

import pytest

import job_tracker
import main
import posh_webhook as pw
import queue_service as q
from config import rules
from tests.test_posh_webhook import BASE

AUTH = {'Authorization': 'Bearer ' + 't' * 32}
POSH = (os.path.join(os.path.dirname(__file__), 'fixtures', 'posh_signup.txt'))
INCIDENT_REF = '1a26d9319fbca470'
LEGACY_409 = 'Legacy backlog review required'


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.delenv('AMYI_WEBHOOK_URL', raising=False)
    assert not os.environ.get('AMYI_WEBHOOK_URL')
    monkeypatch.setenv('AMY_QUEUE_ENABLED', 'true')
    monkeypatch.setenv('AMY_QUEUE_API_TOKEN', 't' * 32)
    monkeypatch.setenv('AMY_QUEUE_DIR', str(tmp_path / 'queue'))
    monkeypatch.setenv('AMY_JOBS_FILE', str(tmp_path / 'jobs.json'))
    monkeypatch.setenv('AMY_QUEUE_WORKER_CLAIMS', 'true')
    monkeypatch.setattr(socket, 'create_connection', Mock(side_effect=AssertionError('No network')))
    main._WEBSITE_REFS_SEEN.clear()


def night():
    return (q.booking_today() + timedelta(days=3)).isoformat()


def vegas_raw(name, venue, ref):
    day = night()
    first, last = name.split(' ', 1)
    return dict(name=name, first_name=first, last_name=last, email=f'{ref}@example.invalid',
                start_date=day, end_date=day, venues=[venue], male_count=1, female_count=1,
                authorization='YES', submitted_at='2026-12-12T21:04:00-07:00', source='Posh')


def seed_vegas_queue():
    """Tonight's worker queue: one Hakkasan job and one OMNIA job, both claimable."""
    q.enqueue('raymond-hakkasan', vegas_raw('Raymond Guest', 'Hakkasan Nightclub', 'raymond'))
    q.enqueue('omnia-guest', vegas_raw('Omnia Guest', 'OMNIA Nightclub', 'omnia'))
    return q.store()


def claim(s):
    return q.handle('POST', '/queue/claim', AUTH, {'limit': 10}, s=s)


def assert_claim_open(s, *refs):
    code, body = claim(s)
    assert code == 200, body
    assert LEGACY_409 not in str(body)
    got = {job['ref'] for job in body['jobs']}
    for ref in refs:
        assert ref in got
    blocking = [row['ref'] for row in q.legacy_backlog(s) if row['review_required']]
    assert blocking == []
    return body


def posh_body(event, order='300423248', guest='Kadiance Olson'):
    text = open(POSH).read()
    text = text.replace('Playmaker Tuesdays at OMNIA', event)
    text = text.replace('2026-10-07T05:30:00.000Z', night() + 'T22:30:00.000Z')
    text = text.replace('Order Number: 1001', 'Order Number: ' + order)
    text = text.replace('Jane Sample', guest)
    return text


def website_body(**overrides):
    payload = dict(source='playmaker', first_name='Kadiance', last_name='Olson',
                   email='kadiance@example.invalid', phone='6025550100', city='Scottsdale',
                   venue='Almost Famous', date=night(), women=1, men=1, age_21_confirmed=True,
                   ref='pm-scottsdale')
    payload.update(overrides)
    clean, err = pw.validate_website(payload)
    assert err is None, err
    return pw.to_website_text(clean)


def run_message(monkeypatch, message_id, body, *, send_ok=True, already_handled=False,
                already_confirmed=False):
    """Drive handle_message. During the guest send, the ledger must not yet
    hold an open legacy row, and /queue/claim must already succeed."""
    seen = {'during_guest_send': None}

    def fake_send(service, mid, to, subject, text, html, dedupe_query=None, source=None):
        if to != rules.PLAYMAKER_EMAIL and seen['during_guest_send'] is None:
            s = q.store()
            assert job_tracker.get(message_id) is None
            code, resp = claim(s)
            seen['during_guest_send'] = (code, resp)
            if send_ok is False:
                return False
        return True

    monkeypatch.setattr(main, '_send_branded_or_gmail', fake_send)
    monkeypatch.setattr(main.gmail_client, 'posh_order_already_handled', Mock(return_value=already_handled))
    monkeypatch.setattr(main.gmail_client, 'already_sent', Mock(return_value=already_confirmed))
    monkeypatch.setattr(main.gmail_client, 'website_ref_already_handled', Mock(return_value=False))
    monkeypatch.setattr(main.gmail_client, 'get_plain_text_body', Mock(return_value=({}, body)))
    monkeypatch.setattr(main.gmail_client, 'get_subject', Mock(return_value=''))
    out = main.handle_message(Mock(), message_id, False, {})
    return out, seen['during_guest_send']


def incident_row(ref=INCIDENT_REF, venue='Almost Famous', **extra):
    row = job_tracker.record(ref, order_id='300423248', guest='Kadiance Olson',
                             email='kadiance@example.invalid', venue=venue,
                             dates=['2026-12-12'], now=1)
    assert row['status'] == 'queued' and row['done_at'] is None and row['attempts'] == 0
    assert not row.get('queue_owned')
    if extra:
        row = job_tracker.update(ref, **extra)
    return row


def test_production_incident_row_does_not_block_vegas_claim():
    s = seed_vegas_queue()
    incident_row()
    projected = next(row for row in q.legacy_backlog(s) if row['ref'] == INCIDENT_REF)
    assert projected['classification'] == 'email_only'
    assert projected['review_required'] is False
    assert projected['legacy']['status'] == 'queued'
    assert_claim_open(s, 'raymond-hakkasan', 'omnia-guest')
    assert s.get(INCIDENT_REF) is None  # not imported, not booked


@pytest.mark.parametrize('venue', [
    'Almost Famous', 'Riot House', 'El Hefe', 'Cake Nightclub', 'Maya Dayclub',
    'Riot House Scottsdale', 'El Hefe Scottsdale',
])
def test_each_scottsdale_venue_in_the_incident_shape_stays_claimable(venue):
    s = seed_vegas_queue()
    incident_row(ref='row-' + venue, venue=venue)
    assert_claim_open(s, 'raymond-hakkasan', 'omnia-guest')
    assert s.get('row-' + venue) is None


def test_unreviewed_vegas_legacy_still_blocks_even_beside_scottsdale():
    s = seed_vegas_queue()
    incident_row()
    job_tracker.record('legacy-hakkasan', guest='Raymond Legacy', email='raymond@example.invalid',
                       venue='Hakkasan Nightclub', dates=['2026-12-20'], now=1)
    job_tracker.record('legacy-drais', guest='Drais Legacy', venue="Drai's After Hours", dates=['2026-12-20'], now=1)
    job_tracker.record('legacy-zouk', guest='Zouk Legacy', venue='ZOUK Nightclub', dates=['2026-12-20'], now=1)
    job_tracker.record('legacy-ghost', guest='Ghost Legacy', venue='Ghostbar', dates=['2026-12-20'], now=1)
    job_tracker.record('legacy-blank', guest='Unnamed', now=1)
    job_tracker.record('legacy-mixed', guest='Mixed', venue='Almost Famous, OMNIA Nightclub', now=1)
    job_tracker.record('legacy-pending', dates=['2026-12-20'], now=1)
    job_tracker.update('legacy-pending', status='pending_event')
    # A flag must not launder a real Vegas booking out of the review gate.
    job_tracker.record('legacy-flagged', venue='OMNIA Nightclub', now=1)
    job_tracker.update('legacy-flagged', email_only=True)
    code, body = claim(s)
    assert code == 409 and LEGACY_409 in body['error']
    assert s.get('raymond-hakkasan')['state'] == 'queued'  # claim never started

    rows = {row['ref']: row for row in q.handle('GET', '/queue/legacy', AUTH, None, s=s)[1]['jobs']}
    assert rows[INCIDENT_REF]['review_required'] is False
    for ref in ('legacy-hakkasan', 'legacy-drais', 'legacy-zouk', 'legacy-ghost',
                'legacy-blank', 'legacy-mixed', 'legacy-pending', 'legacy-flagged'):
        assert rows[ref]['review_required'] is True
        assert s.get(ref) is None

    held = sorted(q.HELD_REFS)[0]
    job_tracker.record(held, guest='Held Guest', venue='Almost Famous', dates=['2026-12-12'], now=1)
    assert next(row['review_required'] for row in q.legacy_backlog(s) if row['ref'] == held)

    review = rows['legacy-hakkasan']
    assert q.handle('POST', '/queue/legacy/legacy-hakkasan', AUTH, {
        'fingerprint': review['fingerprint'], 'decision': 'manual_followup',
        'reason': 'Keep this Vegas job out of automatic replay',
    }, s=s)[0] == 200
    # One reviewed Vegas row is not enough: the others still block, and none were imported.
    assert claim(s)[0] == 409
    assert s.get('legacy-hakkasan') is None
    assert s.get(INCIDENT_REF) is None


def test_scottsdale_signups_arriving_while_vegas_jobs_are_queued(monkeypatch):
    monkeypatch.setenv('POSH_CONSENT_ON_FILE', 'true')
    s = seed_vegas_queue()
    cases = [
        ('af-posh', posh_body('Almost Famous Guestlist', order='300423248')),
        ('riot-posh', posh_body('Riot House | Guest List', order='300423249', guest='Riot Guest')),
        ('hefe-posh', posh_body('El Hefe Scottsdale', order='300423250', guest='Hefe Guest')),
        ('cake-posh', posh_body('Cake Nightclub', order='300423251', guest='Cake Guest')),
        ('maya-posh', posh_body('Maya Dayclub', order='300423252', guest='Maya Guest')),
        ('af-web', website_body(ref='pm-af', venue='Almost Famous')),
        ('hefe-web', website_body(ref='pm-hefe', venue='El Hefe', first_name='El', last_name='Hefe')),
        ('riot-web', website_body(ref='pm-riot', venue='Riot House', first_name='Riot', last_name='House')),
        ('cake-web', website_body(ref='pm-cake', venue='Cake', first_name='Cake', last_name='Guest')),
        ('gg-riot', website_body(source='guestlistgo', ref='gg-riot', venue='Riot House',
                                 first_name='Guest', last_name='List')),
    ]
    for message_id, body in cases:
        out, during = run_message(monkeypatch, message_id, body)
        assert out == main.gmail_client.PROCESSED_LABEL
        if message_id == 'gg-riot':
            assert during is None  # GuestlistGo sends no Playmaker confirmation
            assert job_tracker.get(message_id) is None
        else:
            assert during[0] == 200, during[1]
            assert LEGACY_409 not in str(during[1])
            row = job_tracker.get(message_id)
            assert row['status'] == 'done'
            assert row['done_at']
            assert row['email_only'] is True
            assert row['attempts'] == 0
            assert not row.get('queue_owned')
            assert row['status'] != 'queued'
        assert s.get(message_id) is None
        assert not any(row['review_required'] for row in q.legacy_backlog(s))
    assert_claim_open(s, 'raymond-hakkasan', 'omnia-guest')


def test_failed_scottsdale_send_does_not_block_claim(monkeypatch):
    s = seed_vegas_queue()
    out, during = run_message(monkeypatch, 'af-failed', posh_body('Almost Famous'), send_ok=False)
    assert out == main.gmail_client.EXCEPTION_LABEL
    assert during[0] == 200
    row = job_tracker.get('af-failed')
    assert row['status'] == 'send_failed'
    assert row['done_at'] is None
    assert row['email_only'] is True
    assert row['attempts'] == 0
    assert not row.get('queue_owned')
    projected = next(item for item in q.legacy_backlog(s) if item['ref'] == 'af-failed')
    assert projected['review_required'] is False
    assert projected['classification'] == 'email_only'
    assert_claim_open(s, 'raymond-hakkasan', 'omnia-guest')
    assert s.get('af-failed') is None
    # The Vegas watchdog must not refire a door-list send. Queue-owned Vegas
    # rows still count as open for the poll loop; this failure does not.
    assert job_tracker.watchdog(Mock(), Mock(), Mock(), now=10**9) == []
    assert not any(
        not row.get('queue_owned') and not row.get('email_only') and not row.get('done_at')
        and row.get('status') not in ('done', 'manual', 'pending_event', 'send_failed', 'email_only')
        for row in job_tracker.all_rows().values())


def test_confirmed_retry_closes_the_stuck_incident_row(monkeypatch):
    s = seed_vegas_queue()
    incident_row(ref='af-retry')
    out, during = run_message(
        monkeypatch, 'af-retry', posh_body('Almost Famous', order='300423248'), already_confirmed=True)
    assert out == main.gmail_client.PROCESSED_LABEL
    assert during is None  # returned before any send
    row = job_tracker.get('af-retry')
    assert row['status'] == 'done' and row['done_at'] and row['email_only'] is True
    assert_claim_open(s, 'raymond-hakkasan', 'omnia-guest')


def test_duplicate_notice_drops_queued_without_inventing_completion(monkeypatch):
    s = seed_vegas_queue()
    incident_row(ref='af-dup')
    out, _during = run_message(
        monkeypatch, 'af-dup', posh_body('Almost Famous'), already_handled=True)
    assert out == main.gmail_client.PROCESSED_LABEL
    row = job_tracker.get('af-dup')
    assert row['status'] == 'email_only'
    assert row['done_at'] is None
    assert row['email_only'] is True
    assert_claim_open(s, 'raymond-hakkasan', 'omnia-guest')
    assert s.get('af-dup') is None


def test_other_signup_paths_are_queue_owned_and_claim_stays_open(monkeypatch):
    monkeypatch.setenv('POSH_CONSENT_ON_FILE', 'true')
    s = seed_vegas_queue()
    bodies = {
        'vegas-posh': posh_body('Hakkasan Nightclub Guest List', order='4001', guest='Raymond Posher'),
        'drais-posh': posh_body("Guestlist | Drai's After Hours", order='4002', guest='Drais Guest'),
        'vegas-web': website_body(source='playmaker', city='Las Vegas', venue='OMNIA', ref='pm-omnia',
                                  first_name='Web', last_name='Guest'),
        'gg-omnia': website_body(source='guestlistgo', city='Las Vegas', venue='OMNIA', ref='gg-omnia',
                                 first_name='Go', last_name='Guest'),
        'zouk-web': website_body(source='playmaker', city='Las Vegas', venue='ZOUK', ref='pm-zouk',
                                 first_name='Zouk', last_name='Guest'),
        'ghost-web': website_body(source='guestlistgo', city='Las Vegas', venue='Ghostbar', ref='gg-ghost',
                                  first_name='Ghost', last_name='Guest'),
    }
    for message_id, body in bodies.items():
        out, _during = run_message(monkeypatch, message_id, body)
        assert out == main.gmail_client.PROCESSED_LABEL
        row = job_tracker.get(message_id)
        assert row['queue_owned'] is True, message_id
        assert row['status'].startswith('queue:'), row
        assert not any(item['ref'] == message_id for item in q.legacy_backlog(s))
        queued = s.get(message_id)
        assert queued is not None
        assert queued['state'] in ('queued', 'manual')
    # One claim, before anything is assigned: seeded Vegas jobs and the new
    # queue-owned Posh jobs are all picked up. None of these intakes 409.
    assert_claim_open(s, 'raymond-hakkasan', 'omnia-guest', 'vegas-posh', 'drais-posh')


def test_done_scottsdale_row_is_not_replayed_as_a_booking():
    s = seed_vegas_queue()
    out_ref = 'af-done'
    job_tracker.record(out_ref, guest='Kadiance Olson', email='kadiance@example.invalid',
                       venue='Almost Famous', dates=['2026-12-12'], email_only=True,
                       status='done', done_at=1)
    replay = q.enqueue(out_ref, vegas_raw('Kadiance Olson', 'OMNIA Nightclub', 'replay'))
    assert replay['state'] == 'manual'
    assert 'do not rebook' in replay['reason'].lower()
    body = assert_claim_open(s, 'raymond-hakkasan', 'omnia-guest')
    assert out_ref not in {job['ref'] for job in body['jobs']}
    assert s.get(out_ref)['state'] == 'manual'


def test_enqueue_sets_queue_owned_on_the_first_ledger_write(monkeypatch):
    seen = {}
    real_update = job_tracker.update

    def spy(ref, **fields):
        seen['row'] = job_tracker.get(ref)
        return real_update(ref, **fields)

    monkeypatch.setattr(job_tracker, 'update', spy)
    q.enqueue('fresh-vegas', vegas_raw('New Guest', 'Hakkasan Nightclub', 'fresh'))
    assert seen['row']['queue_owned'] is True
    assert seen['row']['status'].startswith('queue:')
    assert not any(row['review_required'] for row in q.legacy_backlog(q.store()))


def test_track_helper_cannot_open_a_scottsdale_legacy_job():
    s = seed_vegas_queue()
    main._track('tracked-af', name='Kadiance Olson', email='kadiance@example.invalid',
                venue='Almost Famous', dates=['2026-12-12'], order_id='300423248')
    row = job_tracker.get('tracked-af')
    assert row['email_only'] is True and row['status'] == 'email_only'
    main._notify_exception('exc-af', {
        'name': 'Kadiance Olson', 'email': 'kadiance@example.invalid',
        'venues': ['Riot House'], 'start_date': '2026-12-12', 'end_date': '2026-12-12',
        'source': 'Posh', 'posh': {'order_number': '9', 'event_name': 'Riot House'},
    }, 'door list note')
    assert job_tracker.get('exc-af')['status'] == 'email_only'
    assert_claim_open(s, 'raymond-hakkasan', 'omnia-guest')

    main._track('tracked-vegas', name='Raymond', email='raymond@example.invalid',
                venue='Hakkasan Nightclub', dates=[night()])
    assert job_tracker.get('tracked-vegas')['status'] == 'queued'
    assert not job_tracker.get('tracked-vegas').get('email_only')
    code, body = claim(s)
    assert code == 409 and LEGACY_409 in body['error']
    assert s.get('tracked-vegas') is None


def test_posh_and_website_accept_do_not_write_a_legacy_row(monkeypatch):
    g = Mock()
    messages = g.users.return_value.messages.return_value
    messages.list.return_value.execute.return_value = {}
    messages.insert.return_value.execute.return_value = {'id': 'gmail-1'}
    monkeypatch.setattr(pw, 'notify_team_website', Mock())
    intake = pw.Intake(lambda: g, 'inbox@example.invalid', lookup=lambda *a, **k: None)
    almost_famous = dict(BASE, event_name='Almost Famous', order_number='300423248',
                         account_first_name='Kadiance', account_last_name='Olson',
                         account_email='kadiance@example.invalid')
    assert intake.accept(almost_famous)[0] == 200
    drais = dict(BASE, event_name="Drai's After Hours", order_number='300423300',
                 account_email='drais@example.invalid')
    assert intake.accept(drais)[0] == 200
    clean, err = pw.validate_website(dict(
        source='playmaker', first_name='Kadiance', last_name='Olson',
        email='kadiance@example.invalid', phone='6025550100', city='Scottsdale',
        venue='El Hefe', date=night(), women=1, men=0, age_21_confirmed=True, ref='pm-accept'))
    assert err is None
    assert pw.accept_website(intake, dict(
        source='playmaker', first_name='Kadiance', last_name='Olson',
        email='kadiance@example.invalid', phone='6025550100', city='Scottsdale',
        venue='El Hefe', date=night(), women=1, men=0, age_21_confirmed=True, ref='pm-accept-2'))[0] == 200
    assert job_tracker.snapshot_strict() == {}
    assert clean['venue'] == 'El Hefe'
