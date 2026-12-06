"""Scottsdale door list selects sign-ups by EVENT date, not signup age (Tom,
Dec 5 2026): Jeremy Diebert signed up Nov 9 for Riot House Dec 13, past the
14-day Gmail window, and dropped off. Offline: temp queue, no Gmail, no email."""
from datetime import date, datetime

import pytest

import main
import queue_service as q

NIGHT = date(2026, 12, 13)
CUTOFF = datetime(2026, 12, 13, 19, 43, tzinfo=main.PHOENIX)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('AMY_QUEUE_DIR', str(tmp_path / 'queue'))
    monkeypatch.setattr(main, 'door_list_message_refs', lambda *a, **k: [])


def job(name, venue, start, order='', f=0, m=1, end=None):
    raw = {'name': name, 'email': name.lower().replace(' ', '.') + '@example.invalid', 'start_date': start,
           'end_date': end or start, 'venues': [venue], 'female_count': str(f), 'male_count': str(m)}
    if order:
        raw['posh'] = {'event_name': venue, 'order_number': order, 'ticket': 'Free Entry : Males Before 11P'}
    return raw


def test_far_ahead_signup_is_on_the_list_by_event_date():
    s = q.store()
    early = CUTOFF.timestamp() - 34 * 86400  # signed up 34 days ahead
    s.enqueue('jeremy', job('Jeremy Diebert', 'Riot House | Guest List', '2026-12-13', '40502156'), early)
    s.enqueue('other-night', job('Other Night', 'Riot House | Guest List', '2026-12-12', '1'), early)
    s.enqueue('af', job('AF Guest', 'Almost Famous', '2026-12-13', '2', f=2, m=0), early)
    s.enqueue('late', job('Too Late', 'Riot House | Guest List', '2026-12-13', '3'), CUTOFF.timestamp() + 60)
    stats = {}
    orders = main.collect_scottsdale_door_orders(None, 'Riot House', NIGHT, cutoff=CUTOFF, stats=stats)
    assert [o['name'] for o in orders] == ['Jeremy Diebert']
    assert orders[0]['order_number'] == '40502156' and orders[0]['men'] == 1
    assert stats['from_queue'] == 1
    af = main.collect_scottsdale_door_orders(None, 'Almost Famous', NIGHT, cutoff=CUTOFF)
    assert [(o['name'], o['women']) for o in af] == [('AF Guest', 2)]


def test_queue_signup_dedupes_against_gmail_order(monkeypatch):
    s = q.store()
    s.enqueue('jeremy', job('Jeremy Diebert', 'Riot House', '2026-12-13', '40502156'), 0)
    s.enqueue('jeremy-dupe', job('Jeremy Diebert', 'Riot House', '2026-12-13', '40502156'), 1)
    orders = main.collect_scottsdale_door_orders(None, 'Riot House', NIGHT, cutoff=CUTOFF)
    assert len(orders) == 1


def test_no_queue_file_means_gmail_only_and_no_file_created(tmp_path):
    assert main._queue_door_signups('Riot House', NIGHT) == []
    assert not (tmp_path / 'queue' / 'queue.sqlite3').exists()
