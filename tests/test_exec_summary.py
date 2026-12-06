"""Executive summary for the evening exemptions email (Dec 5 2026 spec sec 13).
Pure functions only: no network, no email."""
from datetime import datetime
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location('exec_summary', Path(__file__).resolve().parents[1] / 'tools' / 'exec_summary.py')
es = importlib.util.module_from_spec(spec)
spec.loader.exec_module(es)

NOW = datetime(2026, 12, 5, 21, 0, tzinfo=es.PHOENIX).timestamp()


def job(ref, state, start, end=None, reason='', meta=None, created=NOW - 3600, name='Guest', email=None, f=1, m=1,
        venues=('Hakkasan Nightclub',)):
    return {'ref': ref, 'state': state, 'reason': reason, 'created': created, 'due': created, 'metadata': meta or {},
            'raw': {'name': name, 'email': email or f'{ref}@example.invalid', 'start_date': start,
                    'end_date': end or start, 'venues': list(venues), 'female_count': str(f), 'male_count': str(m)}}


def booked(order, date, fallback=False):
    return {'verified': True, 'venue': 'Hakkasan Nightclub', 'date': date, 'order_id': order, 'fallback': fallback}


def test_only_open_actionable_future_items_deduped_and_ordered():
    jobs = [
        job('past', 'manual', '2026-12-03', reason='Past or invalid source date'),
        job('auto', 'retry', '2026-12-06', reason='guest list not posted'),
        job('later-big', 'manual', '2026-12-12', reason='Source request requires review; do not guess', f=6, m=4),
        job('later-small', 'manual', '2026-12-12', reason='Unspecified/unsupported venue', venues=('Riot House',)),
        job('soon', 'submission_uncertain', '2026-12-06', reason='submitted once but no confirmation'),
        job('dupe1', 'manual', '2026-12-07', reason='x', email='same@example.invalid'),
        job('dupe2', 'manual', '2026-12-07', reason='x', email='same@example.invalid'),
        job('unconf', 'done', '2026-12-06', meta={'evidence': {'bookings': [booked('O-1', '2026-12-06')]},
                                                   'completed_at': NOW - 60}),
        job('ok', 'done', '2026-12-06', meta={'evidence': {'bookings': [booked('O-2', '2026-12-06', True)],
                                                           'email_receipts': [{'kind': 'guest', 'id': 'G'}]},
                                              'completed_at': NOW - 60}),
    ]
    s = es.build(jobs, {}, {'overall': 'OK'}, NOW)
    refs = [i['refs'] for i in s['actionable']]
    assert refs == [['soon'], ['unconf'], ['dupe1', 'dupe2'], ['later-big'], ['later-small']]
    assert s['actionable'][1]['action'].startswith('Booked. Send the guest confirmation')
    c = s['counts']
    assert c['verified_bookings'] == 2 and c['confirmations'] == 1 and c['alternatives'] == 1
    assert c['checkins'] is None and c['est_commission'] is None and c['duplicates_prevented'] is None
    text = es.render(s)
    assert 'Verified check-ins: n/a' in text and 'Estimated commissions: n/a' in text
    assert 'past' not in [r for i in s['actionable'] for r in i['refs']]


def test_expired_reported_once_with_stale_posh_root_cause():
    exp = lambda outcome, at: {'expired': {'at': at, 'outcome': outcome}}  # noqa: E731
    jobs = [
        job('d1', 'expired', '2026-12-04', meta=exp('signed_up_after_event', NOW - 100), venues=("Drai's",)),
        job('d2', 'expired', '2026-12-04', meta=exp('signed_up_after_event', NOW - 100), venues=("Drai's",)),
        job('miss', 'expired', '2026-12-04', meta=exp('missed', NOW - 100)),
        job('old', 'expired', '2026-11-20', meta=exp('missed', NOW - 5 * 86400)),
    ]
    jobs[0]['raw']['posh'] = jobs[1]['raw']['posh'] = {'event_name': "Guestlist | Dria's After Hours"}
    s = es.build(jobs, {}, {}, NOW)
    assert s['stale_posh'][0]['event'] == "Guestlist | Dria's After Hours" and len(s['stale_posh'][0]['guests']) == 2
    assert [m['ref'] for m in s['missed']] == ['miss']          # 'old' was already reported
    assert s['counts']['expired'] == 3
    assert s['actionable'] == []
    assert 'NEEDS YOU: nothing' in es.render(s)


def test_booking_today_follows_1am_pacific():
    late = datetime(2026, 12, 5, 0, 30, tzinfo=es.PACIFIC).timestamp()
    assert es.booking_today(late).isoformat() == '2026-12-04'
