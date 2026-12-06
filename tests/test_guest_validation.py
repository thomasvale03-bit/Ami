"""Dec 5 2026 spec secs 7 and 10: guest-detail validation with a one-time
correction email, central venue config (Scottsdale never goes to TAO) and the
Scottsdale door list with promoter attribution. Offline only: in-process
queue, fake TAO, fake /send-branded. No real booking, email or network."""
import json

import booking_worker as bw
import guest_validation as gv
import queue_service as q
import worker_store
from config import venues as venue_cfg
from tests.test_booking_worker import FakeTao, NOW, isolated, raw  # noqa: F401
from tests.test_self_healing import advance, h, make

EMOJI = '\U0001F60E \U0001F62E\u200d\U0001F4A8'


def test_problem_codes():
    assert gv.problems(raw()) == []
    assert gv.problems(raw(name=EMOJI, first_name=EMOJI, last_name='')) == ['name_emoji']
    assert gv.problems(raw(name='J', first_name='J', last_name='')) == ['name_incomplete']
    assert gv.problems(raw(email='not-an-email')) == ['email']
    assert gv.problems(raw(billing_zip='8528')) == ['zip']
    assert gv.problems(raw(billing_zip='')) == []          # missing ZIP uses the default
    assert gv.problems(raw(billing_zip='85281-1234')) == []
    assert gv.problems(raw(name='José Núñez', first_name='José', last_name='Núñez')) == []


def test_correction_email_matches_tom_wording():
    r = raw(name=EMOJI, first_name=EMOJI, last_name='', venues=['LAVO Party Brunch'], start_date='2026-12-12',
            end_date='2026-12-12', posh={'order_number': '1'})
    p = gv.correction_email(r, gv.problems(r))
    assert p['subject'] == 'Quick fix needed for your LAVO Brunch guest list - Sat Dec 12'
    assert ',' not in p['subject'] and ';' not in p['subject']
    assert 'the name on your Posh order is only emojis, and TAO needs a real name' in p['text']
    assert '- Your first and last name as it appears on your ID\n- Your ZIP code' in p['text']
    assert p['text'].endswith('Playmaker Entertainment')


def test_worker_sends_correction_once_and_keeps_job_pending(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(name=EMOJI, first_name=EMOJI, last_name=''), NOW)
    out = worker.run_once()
    row = s.get('a')
    assert row['state'] == 'retry' and row['metadata']['last_retry']['kind'] == 'awaiting_customer', (out, row)
    assert row['due'] == NOW + worker_store.AWAITING_CUSTOMER_RECHECK
    assert worker.tao.submits == []
    assert [p['subject'] for p in api.sent] == ['Quick fix needed for your Marquee guest list - Wed Nov 25']
    assert 'team@' not in json.dumps(api.sent)            # no team BCC on the guest correction
    # Re-checks never resend, never book, and never fall to manual on attempts.
    for _ in range(5):
        advance(api, clock, worker_store.AWAITING_CUSTOMER_RECHECK + 1)
        worker.run_once()
        assert s.get('a')['state'] == 'retry'
    assert len(api.sent) == 1 and worker.tao.submits == []


def test_owner_correct_then_worker_books(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(name=EMOJI, first_name=EMOJI, last_name=''), NOW)
    worker.run_once()
    code, body = h(s, 'POST', '/queue/owner-correct/a', {'owner_approval': 'guest reply msg 123',
                                                          'fields': {'first_name': 'Walter', 'last_name': 'White'}})
    assert code == 200 and body['state'] == 'queued' and body['raw']['name'] == 'Walter White'
    assert body['metadata']['owner_correct'][0]['old']['first_name'] == EMOJI
    assert worker.run_once()['status'] == 'done'
    assert len(worker.tao.submits) == 1


def test_owner_correct_rejects_unknown_fields_and_missing_approval(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(name=EMOJI, first_name=EMOJI, last_name=''), NOW)
    worker.run_once()
    assert h(s, 'POST', '/queue/owner-correct/a', {'fields': {'first_name': 'W'}})[0] == 409
    assert h(s, 'POST', '/queue/owner-correct/a', {'owner_approval': 'x', 'fields': {'venues': ['XS']}})[0] == 409


def test_protected_lavo_job_is_never_emailed(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('1a1de65fcaa8eb6b', raw(name=EMOJI, first_name=EMOJI, last_name=''), NOW)
    worker.run_once()
    assert api.sent == [] and worker.tao.submits == []
    assert s.get('1a1de65fcaa8eb6b')['metadata']['last_retry']['kind'] == 'awaiting_customer'


def test_invalid_email_goes_to_manual_without_sending(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(email='nope'), NOW)
    worker.run_once()
    row = s.get('a')
    assert row['state'] == 'manual' and 'cannot be asked' in row['reason']
    assert api.sent == [] and worker.tao.submits == []


def test_correction_send_failure_retries_without_marking_sent(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('a', raw(name=EMOJI, first_name=EMOJI, last_name=''), NOW)
    api.send_responses = [(429, {'result': 'limit'})]
    worker.run_once()
    row = s.get('a')
    assert row['state'] == 'retry' and row['metadata']['last_retry']['kind'] == 'form_error'
    assert not worker.ledger.get('a|correction')
    advance(api, clock, 3601)
    worker.run_once()
    assert s.get('a')['metadata']['last_retry']['kind'] == 'awaiting_customer'
    assert worker.ledger.get('a|correction')['message_id']


# --- central venue config ----------------------------------------------------

def test_venue_config_scottsdale_never_tao():
    for name in ('Riot House', 'Almost Famous Scottsdale', 'El Hefe', 'Cake', 'Maya Dayclub'):
        assert venue_cfg.never_tao(name), name
        assert venue_cfg.venue_info(name)['city'] == 'Scottsdale'
        assert venue_cfg.venue_info(name)['tz'] == 'America/Phoenix'
    for name in ('OMNIA', 'Hakkasan Nightclub', 'LAVO Party Brunch', 'Marquee Dayclub'):
        assert venue_cfg.books_on_tao(name) and not venue_cfg.never_tao(name), name
    assert venue_cfg.provider_for('XS Nightclub') == 'urvenue'
    assert venue_cfg.venue_info('OMNIA')['operating_days'] == ['Tuesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
    assert venue_cfg.venue_info('omnia')['max_per_submission'] == {'female': 10, 'male': 10}
    assert venue_cfg.venue_info('Nope Club') is None
    assert not venue_cfg.never_tao('Nope Club')          # unknown keeps existing routing


def test_book_tao_guard_refuses_scottsdale(tmp_path):
    s, api, worker, clock = make(tmp_path)
    try:
        worker._book_tao('a', 'Riot House', '2026-11-25', {}, False, None, False)
    except bw.Stop as stop:
        assert stop.action == 'manual' and 'not a TAO venue' in stop.reason
    else:
        raise AssertionError('Scottsdale reached TAO')
    assert worker.tao.submits == []


def test_scottsdale_job_goes_to_door_list_not_tao(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('sc', raw(venues=['Riot House'], promoter='Jacob'), NOW)
    worker.run_once()
    row = s.get('sc')
    assert row['reason'] == q.SCOTTSDALE_REASON and worker.tao.submits == [] and api.sent == []


def test_door_list_endpoint_by_event_date_with_promoter(tmp_path):
    s, api, worker, clock = make(tmp_path)
    s.enqueue('r1', raw(venues=['Riot House'], start_date='2026-12-13', end_date='2026-12-13',
                        posh={'order_number': 'P1', 'tracking_link': 'jacob'}), NOW)
    s.enqueue('r2', raw(venues=['Riot House'], start_date='2026-12-13', end_date='2026-12-13', email='b@x.com',
                        female_count='3', male_count='0'), NOW)
    s.enqueue('r3', raw(venues=['Almost Famous'], start_date='2026-12-13', end_date='2026-12-13'), NOW)
    s.enqueue('r4', raw(venues=['Riot House'], start_date='2026-12-12', end_date='2026-12-12'), NOW)
    code, body = h(s, 'GET', '/queue/door-list?venue=Riot%20House&night=2026-12-13')
    assert code == 200
    assert body['count'] == 2 and body['women'] == 5 and body['men'] == 1
    assert {g['promoter'] for g in body['guests']} == {'jacob', 'Playmaker'}
    assert body['workflow'] == 'scottsdale_door_list'
