"""Offline tests for the Railway booking worker. No browser, network or email:
the queue API runs in-process against a temp SQLite store, TAO/Speakeasy and
/send-branded are fakes."""
from datetime import date, datetime
import socket
from unittest.mock import Mock

import pytest

import booking_worker as bw
import queue_service as q
import tao_portal

NOW = datetime(2026, 11, 10, 18, 30, tzinfo=q.PHOENIX).timestamp()  # 6:30 PM: outside hourly window
TOKEN = 't' * 32


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('AMY_QUEUE_ENABLED', 'true')
    monkeypatch.setenv('AMY_QUEUE_API_TOKEN', TOKEN)
    monkeypatch.setenv('AMY_QUEUE_DIR', str(tmp_path / 'queue'))
    monkeypatch.setenv('AMY_JOBS_FILE', str(tmp_path / 'jobs.json'))
    monkeypatch.setenv('AMY_QUEUE_WORKER_CLAIMS', 'true')
    monkeypatch.setattr(socket, 'create_connection', Mock(side_effect=AssertionError('No network')))


def raw(**kw):
    base = dict(name='Mock Guest', first_name='Mock', last_name='Guest', email='guest@example.invalid',
                start_date='2026-11-25', end_date='2026-11-25', venues=['Marquee Nightclub'],
                male_count='1', female_count='2', source_message_id='mock', authorization='YES',
                submitted_at='2026-11-10T12:00:00-07:00', source='Posh', phone='7025550100')
    base.update(kw)
    return base


class InProcessApi:
    """Same contract as booking_worker.Api, backed by queue_service.handle."""

    def __init__(self, store, now=NOW):
        self.store, self.now, self.sent, self.updates = store, now, [], []
        self.send_responses = []

    def _h(self, method, path, body=None):
        return q.handle(method, path, {'Authorization': 'Bearer ' + TOKEN}, body or {}, s=self.store, now=self.now)

    def claim(self, active_only=False, limit=1, **extra):
        from worker_brand import claim_payload
        body = claim_payload(limit=limit, active_only=active_only)
        brand, exclude = extra.get('brand'), extra.get('exclude')
        if brand or exclude:
            body.pop('brand', None)
            body.pop('exclude_brand', None)
            body.pop('exclude_brands', None)
            if brand:
                body['brand'] = brand
            if exclude:
                brands = sorted(exclude)
                body['exclude_brands'] = brands
                if len(brands) == 1:
                    body['exclude_brand'] = brands[0]
        return self._h('POST', '/queue/claim', body)

    def jobs(self, state='queued', limit=100):
        return self._h('GET', f'/queue/jobs?state={state}&limit={limit}')

    def update(self, ref, token, action, metadata=None, reason=''):
        self.updates.append((ref, action, reason))
        return self._h('POST', '/queue/jobs/' + ref, {'claim_token': token, 'action': action,
                                                       'metadata': metadata or {}, 'reason': reason})

    def send_branded(self, payload):
        self.sent.append(payload)
        if self.send_responses:
            return self.send_responses.pop(0)
        return 200, {'result': {'sent': True, 'id': f'MSG-{len(self.sent)}@playmakerentertainment.com'}}


class FakeTao:
    def __init__(self, posted=True, listing=True, submit=None, dayclubs=False):
        self.posted_value, self.listing_value, self.submit_fn = posted, listing, submit
        self.dayclubs = dayclubs
        self.submits = []
        self.guest_parties = []

    def reset(self):
        pass

    def posted(self, venue, night):
        if venue == "Marquee Dayclub":
            return bool(self.dayclubs)
        return self.posted_value

    def listing(self, venue, night):
        if isinstance(self.listing_value, Exception):
            raise self.listing_value
        if not self.listing_value:
            return None
        return {'event': f'Guest List - {venue}', 'event_time': '10:30 PM', 'listing_type': 'Passes', 'price': 0,
                'listing_url': 'https://tickets.taogroup.com/e/guest-list-x-11-25-2026/tickets'}

    def submit(self, listing, guest, *, rehearse, screenshot_path, before_submit):
        self.submits.append((listing['event'], rehearse))
        self.guest_parties.append({'female_count': guest.get('female_count'), 'male_count': guest.get('male_count'),
                                   'event': listing.get('event')})
        if self.submit_fn:
            return self.submit_fn(before_submit)
        if rehearse:
            return {'rehearsal': True, 'submit_button': 'Submit Order'}
        before_submit()
        n = len(self.submits)
        return {'verified': True, 'confirmation_id': f'ORDER-{n}',
                'confirmation_url': f'https://tickets.taogroup.com/orders/confirmation/order-{n}'}


def make(tmp_path, tao=None, drais=None, **kw):
    s = q.store()
    api = InProcessApi(s)
    worker = bw.Worker(api, bw.Ledger(tmp_path / 'w' / 'ledger.json'), tao=tao or FakeTao(), drais=drais,
                       mode='live', evidence_dir=tmp_path / 'w', now=lambda: NOW, sleep=lambda s: None,
                       email_wait_seconds=0, alerts=False, **kw)
    return s, api, worker


def test_full_cycle_books_emails_and_completes(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(dayclubs=True))
    s.enqueue('a', raw(venues=['Hakkasan Nightclub', 'Marquee Dayclub']), NOW)
    result = worker.run_once()
    assert result['status'] == 'done', result
    row = s.get('a')
    assert row['state'] == 'done'
    orders = sorted(b['order_id'] for b in row['metadata']['evidence']['bookings'])
    assert orders == ['ORDER-1', 'ORDER-2']
    assert [p['to'] for p in api.sent] == ['guest@example.invalid', 'team@playmakerentertainment.com']
    assert api.sent[0]['subject'] == "You're on the Playmaker Entertainment guest list for November 25"
    assert 'ORDER-1' in api.sent[0]['text'] and 'Amy Ref: a' in api.sent[1]['text']
    assert all('jarvis' not in p['to'] for p in api.sent)
    # Nothing else to do: idle, and no second submit.
    assert worker.run_once()['status'] == 'idle'
    assert len(worker.tao.submits) == 2


def test_worker_claims_outside_hourly_window_and_hourly_mode_unchanged(tmp_path, monkeypatch):
    s, api, worker = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    assert api.claim()[1]['jobs'][0]['state'] == 'assigned'
    monkeypatch.delenv('AMY_QUEUE_WORKER_CLAIMS')
    assert api.claim()[0] == 200  # in-flight job still returned
    assert api.claim()[1]['execution'] == 'amyi-own-desktop-only'


def test_past_dated_jobs_do_not_consume_the_claim_and_soonest_first(tmp_path, monkeypatch):
    monkeypatch.delenv('AMY_QUEUE_WORKER_CLAIMS')  # also fixed for the hourly pickup
    s = q.store()
    s.enqueue('old', raw(start_date='2026-11-07', end_date='2026-11-07'), NOW - 30)
    s.enqueue('later', raw(start_date='2026-12-01', end_date='2026-12-01'), NOW - 20)
    s.enqueue('soon', raw(start_date='2026-11-12', end_date='2026-11-12'), NOW - 10)
    hourly = datetime(2026, 11, 10, 19, 2, tzinfo=q.PHOENIX).timestamp()
    code, body = q.handle('POST', '/queue/claim', {'Authorization': 'Bearer ' + TOKEN}, {'limit': 1}, s=s, now=hourly)
    assert code == 200
    assert [j['ref'] for j in body['jobs']] == ['soon']
    # Dec 5 2026: a past night is archived (expired), not parked as manual.
    assert s.get('old')['state'] == 'expired'
    # Signed up (Nov 10) after the Nov 7 night was over: stale source date.
    assert s.get('old')['metadata']['expired']['outcome'] == 'signed_up_after_event'
    assert s.get('later')['state'] == 'queued'


def test_worker_today_follows_1am_pacific_night_cutoff(tmp_path):
    s, api, worker = make(tmp_path)
    worker.now = lambda: datetime(2026, 12, 4, 0, 30, tzinfo=q.PACIFIC).timestamp()
    assert worker._today() == date(2026, 12, 3)
    worker.now = lambda: datetime(2026, 12, 4, 1, 0, tzinfo=q.PACIFIC).timestamp()
    assert worker._today() == date(2026, 12, 4)


def test_crash_after_click_is_uncertain_never_resubmitted(tmp_path):
    def crash(before_submit):
        before_submit()
        raise RuntimeError('browser died')
    s, api, worker = make(tmp_path, tao=FakeTao(submit=crash))
    s.enqueue('a', raw(), NOW)
    assert worker.run_once()['status'] == 'uncertain'
    assert s.get('a')['state'] == 'submission_uncertain'
    assert api.sent == []


def test_ledger_submitting_marker_blocks_resubmit_on_reclaim(tmp_path):
    s, api, worker = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    worker.ledger.put(bw.night_key('a', 'Marquee Nightclub', '2026-11-25'), {'state': 'submitting'})
    assert worker.run_once()['status'] == 'uncertain'
    assert worker.tao.submits == []


def test_booked_night_is_reused_after_email_failure_no_rebook(tmp_path):
    s, api, worker = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    api.send_responses = [(502, {'result': 'send failed'})]
    result = worker.run_once()
    # Dec 5 2026: booked but not confirmed -> confirmation-only retry, not manual.
    assert result['status'] == 'confirm_retry' and 'DO NOT rebook' in result['reason']
    row = s.get('a')
    assert row['state'] == 'retry'
    assert row['metadata']['confirmation_retry']['count'] == 1
    assert row['metadata']['progress']['bookings']['Marquee Nightclub|2026-11-25']['order_id'] == 'ORDER-1'
    assert not row['metadata']['progress'].get('submitting')  # flag cleared once booked
    assert len(worker.tao.submits) == 1


def test_rate_limited_email_waits_then_sends(tmp_path):
    s, api, worker = make(tmp_path)
    worker.email_wait = 600
    s.enqueue('a', raw(), NOW)
    api.send_responses = [(429, {'result': 'branded send limit reached, try later'})]
    assert worker.run_once()['status'] == 'done'


def test_duplicate_send_response_is_manual_not_fabricated(tmp_path):
    s, api, worker = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    api.send_responses = [(200, {'result': 'duplicate (already in Sent)'})]
    assert worker.run_once()['status'] == 'manual'
    assert s.get('a')['state'] == 'manual'


@pytest.mark.parametrize('tao,expected,state', [
    (FakeTao(listing=False), 'retry', 'retry'),
    (FakeTao(listing=tao_portal.TaoBlocked('Cloudflare did not clear')), 'manual', 'manual'),
    (FakeTao(posted=False), 'retry', 'retry'),
    (FakeTao(submit=lambda b: (_ for _ in ()).throw(tao_portal.SubmissionUncertain('spinner'))), 'uncertain',
     'submission_uncertain'),
    (FakeTao(submit=lambda b: {'verified': False, 'reason': 'female quantity 2 is not available'}), 'manual', 'manual'),
])
def test_stops_are_terminal_with_reasons(tmp_path, tao, expected, state):
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == expected, result
    assert s.get('a')['state'] == state
    if expected == 'retry':
        # Held (list not open / closed): ONE hold-status email to the guest, team@ on BCC.
        assert [p['to'] for p in api.sent] == ['guest@example.invalid']
        assert api.sent[0]['bcc'] == 'team@playmakerentertainment.com'
        assert 'on hold for now' in api.sent[0]['subject']
    else:
        assert api.sent == []



def test_second_signup_is_always_booked(tmp_path):
    s, api, worker = make(tmp_path)
    s.enqueue('first', raw(), NOW - 5)
    assert worker.run_once()['status'] == 'done'
    s.enqueue('again', raw(source_message_id='again'), NOW)
    result = worker.run_once()
    assert result['status'] == 'done', result
    assert len(worker.tao.submits) == 2
    assert s.get('again')['state'] == 'done'


def test_tao_success_without_order_id_is_booked_and_emailed(tmp_path):
    class NoIdTao(FakeTao):
        def submit(self, listing, guest, *, rehearse, screenshot_path, before_submit):
            before_submit()
            self.submits.append((listing['event'], rehearse))
            return {'verified': True, 'confirmation_id': 'TAO accepted, no order id',
                    'no_order_id': True,
                    'confirmation_url': 'https://tickets.taogroup.com/e/guest-list-omnia-nc-11-24-2026/tickets'}

    s, api, worker = make(tmp_path, tao=NoIdTao())
    s.enqueue('p', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'done', result
    booking = s.get('p')['metadata']['evidence']['bookings'][0]
    assert booking['order_id'] == 'TAO accepted, no order id' and booking.get('no_order_id') is True
    guest, team = api.sent
    assert "You're on the Playmaker" in guest['subject']
    assert 'Order ID TAO accepted' not in guest['text']
    assert 'on the guest list' in guest['text']
    assert 'TAO accepted, no order id' in team['text']
    assert 'https://tickets.taogroup.com/e/guest-list-omnia-nc-11-24-2026/tickets' in team['text']


class FakeDrais:
    def __init__(self):
        self.calls = []

    def add(self, listing_date, first, last, male, female, *, rehearse, screenshot_path, before_submit):
        self.calls.append(listing_date)
        before_submit()
        raise AssertionError("Drai's jobs must not call Speakeasy")


def test_drais_skips_speakeasy_and_sends_guest_and_team(tmp_path):
    drais = FakeDrais()
    s, api, worker = make(tmp_path, drais=drais)
    s.enqueue('d', raw(venues=["Drai's"], start_date='2026-11-26', end_date='2026-11-26'), NOW)
    assert worker.run_once()['status'] == 'done'
    assert drais.calls == []  # Thomas, Nov 10 2026: never add on Speakeasy
    assert [p['to'] for p in api.sent] == ['guest@example.invalid', 'team@playmakerentertainment.com']
    guest, team = api.sent
    assert "Drai's After Hours" in guest['subject'] and 'PLAYMAKER ENTERTAINMENT' in guest['text']
    assert 'skip the line' not in guest['html'].lower() and 'speakeasygo.com/ms/playmaker' in guest['html']
    assert team['subject'].startswith('Signed up: Mock Guest - Drai') and ',' not in team['subject']
    assert 'AMY ref: d' in team['text']
    ev = s.get('d')['metadata']['evidence']
    assert ev['bookings'][0]['system'] == 'email_only' and 'entry_id' not in ev['bookings'][0]
    assert {r['kind'] for r in ev['email_receipts']} == {'guest', 'team'}
    assert worker.tao.submits == []  # never TAO for Drai's
    key = "d|Drai's|2026-11-26"
    assert worker.ledger.get(key)['state'] == 'email_only'


def test_drais_email_only_ignores_speakeasy_flags(tmp_path, monkeypatch):
    monkeypatch.setenv('AMY_WORKER_DRAIS', 'false')
    monkeypatch.setenv('DRAIS_SPEAKEASY_DAY_OFFSET', 'tomorrow')
    drais = FakeDrais()
    s, api, worker = make(tmp_path, drais=drais)
    s.enqueue('d', raw(venues=["Drai's"], start_date='2026-11-26', end_date='2026-11-26'), NOW)
    assert worker.run_once()['status'] == 'done'
    assert drais.calls == []
    ev = s.get('d')['metadata']['evidence']
    assert ev['bookings'][0]['system'] == 'email_only'
    assert {r['kind'] for r in ev['email_receipts']} == {'guest', 'team'}


def test_box_lock_busy_releases_job_for_retry(tmp_path, monkeypatch):
    lock = tmp_path / 'lock'
    lock.mkdir()
    (lock / 'owner').write_text('amyi-computeruse\n%d\n' % int(__import__('time').time()))
    monkeypatch.setenv('AMY_WORKER_BOX_LOCK', 'true')
    from tools import browser_lock
    monkeypatch.setattr(browser_lock, 'LOCK_DIR', str(lock))
    monkeypatch.setattr(browser_lock.acquire, '__defaults__',
                        (str(lock), str(tmp_path / 'l.log'), 0.01, 0.05, 720.0, __import__('time').time, lambda _s: None))
    s, api, worker = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'retry', result
    assert s.get('a')['state'] == 'retry' and worker.tao.submits == []
    assert 'TIMEOUT' in (tmp_path / 'l.log').read_text()


def test_browser_host_refuses_computeruse_profile(monkeypatch):
    import browser_host
    monkeypatch.setenv('AMY_BROWSER_LAUNCH', 'plain')
    monkeypatch.setenv('AMY_BROWSER_PROFILE', '/home/box/chrome-profile/Fork-2')
    with pytest.raises(RuntimeError):
        browser_host.start()
    monkeypatch.delenv('AMY_BROWSER_LAUNCH')
    assert browser_host.start() is None


def test_dry_run_never_claims_or_sends(tmp_path):
    s, api, worker = make(tmp_path)
    worker.mode = 'dry-run'
    s.enqueue('old', raw(start_date='2026-11-07', end_date='2026-11-07'), NOW - 5)
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'rehearsed' and result['ref'] == 'a'
    assert worker.tao.submits == [('Guest List - Marquee Nightclub', True)]
    assert s.get('a')['state'] == 'queued' and s.get('old')['state'] == 'queued'
    assert api.sent == [] and api.updates == []


def test_exceptions_endpoint_lists_review_work(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(listing=tao_portal.TaoBlocked('Cloudflare did not clear')))
    s.enqueue('a', raw(), NOW)
    s.enqueue('held', raw(start_date='2026-11-01', end_date='2026-11-01'), NOW)
    worker.run_once()
    code, body = q.handle('GET', '/queue/exceptions', {'Authorization': 'Bearer ' + TOKEN}, None, s=s, now=NOW)
    assert code == 200
    # The past-dated job is archived (expired) and drops off the review list.
    assert {j['ref'] for j in body['jobs']} == {'a'}
    assert body['by_state'] == {'manual': 1}
    assert s.get('held')['state'] == 'expired'
    assert 'claim_token' not in str(body)
    assert q.handle('GET', '/queue/exceptions', {}, None, s=s)[0] == 401


def test_live_needs_explicit_switch_and_no_assisted(monkeypatch):
    monkeypatch.setenv('BRANDED_SEND_TOKEN', 'x')
    assert any('AMY_WORKER_LIVE_CONFIRM' in p for p in bw.check_config('live'))
    monkeypatch.setenv('AMY_WORKER_LIVE_CONFIRM', 'yes')
    assert bw.check_config('live') == []
    monkeypatch.setenv('AMY_SIGNUP_MODE', 'assisted')
    assert bw.check_config('live')


def test_blocked_recipient_guard():
    import worker_emails
    assert not worker_emails.allowed_recipient('infojarvis@mail.grokbot.com')
    assert worker_emails.allowed_recipient('team@playmakerentertainment.com')


def test_proxy_parsing(monkeypatch):
    monkeypatch.setenv('AMY_BROWSER_PROXY', 'http://us%40er:p%3Ass@proxy.example:8000')
    assert tao_portal.browser_proxy() == {'server': 'http://proxy.example:8000', 'username': 'us@er', 'password': 'p:ss'}
    monkeypatch.delenv('AMY_BROWSER_PROXY')
    assert tao_portal.browser_proxy() is None


def _ts(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=q.PHOENIX).timestamp()


@pytest.mark.parametrize('day', [9, 10, 11])  # Mon-Wed Nov 9-11 2026: no quiet window
def test_pickup_allowed_all_day_mon_wed(day):
    assert all(bw.pickup_allowed(_ts(2026, 11, day, h, m)) for h in range(24) for m in (0, 30, 59))


@pytest.mark.parametrize('day', [12, 13, 14, 15])  # Thu-Sun Nov 12-15 2026: PST, quiet 2:00-9:59 AM Phoenix
def test_pickup_quiet_window_thu_sun_winter(day):
    quiet = {h for h in range(24) if not bw.pickup_allowed(_ts(2026, 11, day, h, 0))}
    assert quiet == set(range(2, 10))
    assert bw.pickup_allowed(_ts(2026, 11, day, 1, 59)) and not bw.pickup_allowed(_ts(2026, 11, day, 2, 0))
    assert not bw.pickup_allowed(_ts(2026, 11, day, 9, 59)) and bw.pickup_allowed(_ts(2026, 11, day, 10, 0))


@pytest.mark.parametrize('day', [9, 10, 11, 12])  # Thu-Sun Jul 9-12 2026: PDT, quiet 1:00-9:59 AM Phoenix
def test_pickup_quiet_window_thu_sun_summer(day):
    quiet = {h for h in range(24) if not bw.pickup_allowed(_ts(2026, 7, day, h, 0))}
    assert quiet == set(range(1, 10))
    assert bw.pickup_allowed(_ts(2026, 7, day, 0, 59)) and not bw.pickup_allowed(_ts(2026, 7, day, 1, 0))
    assert not bw.pickup_allowed(_ts(2026, 7, day, 9, 59)) and bw.pickup_allowed(_ts(2026, 7, day, 10, 0))


def test_quiet_window_starts_at_1am_pacific_via_zoneinfo():
    """Start hour is 1 AM America/Los_Angeles converted to Phoenix, not a month table."""
    from zoneinfo import ZoneInfo
    pacific = ZoneInfo("America/Los_Angeles")
    # Winter: 1 AM PST = 2 AM Phoenix. Summer: 1 AM PDT = 1 AM Phoenix.
    # DST 2026: starts Sun Mar 8, ends Sun Nov 1.
    def start_hour(y, mo, d):
        return datetime(y, mo, d, 1, 0, tzinfo=pacific).astimezone(q.PHOENIX).hour
    assert start_hour(2026, 11, 13) == 2 and start_hour(2026, 7, 10) == 1
    assert start_hour(2026, 3, 8) == 2   # spring-forward Sunday, still PST at 1 AM
    assert start_hour(2026, 11, 1) == 1  # fall-back Sunday, first 1 AM is still PDT
    # And pickup_allowed agrees with that converted hour (Thu-Sun only).
    assert bw.pickup_allowed(_ts(2026, 11, 13, start_hour(2026, 11, 13) - 1, 59))
    assert not bw.pickup_allowed(_ts(2026, 11, 13, start_hour(2026, 11, 13), 0))
    assert bw.pickup_allowed(_ts(2026, 7, 10, start_hour(2026, 7, 10) - 1, 59))
    assert not bw.pickup_allowed(_ts(2026, 7, 10, start_hour(2026, 7, 10), 0))
    assert bw.pickup_allowed(_ts(2026, 3, 8, 1, 59)) and not bw.pickup_allowed(_ts(2026, 3, 8, 2, 0))
    assert bw.pickup_allowed(_ts(2026, 11, 1, 0, 59)) and not bw.pickup_allowed(_ts(2026, 11, 1, 1, 0))


def test_next_pickup_label():
    assert bw.next_pickup_label(_ts(2026, 11, 13, 3, 30)) == 'Fri Nov 13 10:00 AM MST'
    assert bw.next_pickup_label(_ts(2026, 11, 13, 1, 30)) == 'now'  # winter: still before 1 AM Pacific
    assert bw.next_pickup_label(_ts(2026, 11, 13, 10, 0)) == 'now'
    assert bw.next_pickup_label(_ts(2026, 11, 16, 3, 30)) == 'now'  # Monday
    assert bw.next_pickup_label(_ts(2026, 7, 10, 1, 30)) == 'Fri Jul 10 10:00 AM MST'  # summer quiet


@pytest.mark.parametrize('flag', ['true', '1', 'TRUE', 'yes'])
def test_disable_quiet_window_allows_pickup_thu_sun(flag, monkeypatch):
    monkeypatch.setenv('AMY_WORKER_DISABLE_QUIET_WINDOW', flag)
    assert bw.quiet_window_disabled()
    assert bw.pickup_allowed(_ts(2026, 11, 13, 3, 0))  # Fri 3 AM Phoenix, normally quiet
    assert bw.pickup_allowed(_ts(2026, 7, 10, 1, 30))
    assert bw.next_pickup_label(_ts(2026, 11, 13, 3, 30)) == 'now'


@pytest.mark.parametrize('flag', [None, '', 'false', '0', 'no'])
def test_quiet_window_default_and_false_preserve_thu_sun(flag, monkeypatch):
    if flag is None:
        monkeypatch.delenv('AMY_WORKER_DISABLE_QUIET_WINDOW', raising=False)
    else:
        monkeypatch.setenv('AMY_WORKER_DISABLE_QUIET_WINDOW', flag)
    assert not bw.quiet_window_disabled()
    assert not bw.pickup_allowed(_ts(2026, 11, 13, 3, 0))
    assert bw.pickup_allowed(_ts(2026, 11, 13, 10, 0))
    assert bw.next_pickup_label(_ts(2026, 11, 13, 3, 30)) == 'Fri Nov 13 10:00 AM MST'


def test_disable_quiet_window_kick_runs_in_quiet_hours(tmp_path, monkeypatch):
    w = CountingWorker()
    state = bw.SlotState(tmp_path)
    quiet = _ts(2026, 11, 13, 3, 0)
    monkeypatch.delenv('AMY_WORKER_DISABLE_QUIET_WINDOW', raising=False)
    assert bw.pickup_step(w, state, quiet, kicked=True) == (None, None)
    monkeypatch.setenv('AMY_WORKER_DISABLE_QUIET_WINDOW', 'true')
    slot, result = bw.pickup_step(w, state, quiet, kicked=True)
    assert slot is not None and w.runs == 1


def test_run_pickup_clears_queue_one_job_at_a_time(tmp_path):
    s, api, worker = make(tmp_path)
    for i, d in enumerate(['2026-11-20', '2026-11-12', '2026-11-15']):
        s.enqueue(f'j{i}', raw(start_date=d, end_date=d, email=f'g{i}@example.invalid', source_message_id=f'm{i}'), NOW)
    claims = []
    real_claim = api.claim
    def claim():
        code, body = real_claim()
        claims.append([j['ref'] for j in body.get('jobs', [])])
        return code, body
    api.claim = claim
    result = worker.run_pickup()
    assert result['handled'] == 3
    assert claims[:3] == [['j1'], ['j2'], ['j0']]  # soonest date first, one per claim
    assert all(s.get(r)['state'] == 'done' for r in ('j0', 'j1', 'j2'))
    assert len(api.sent) == 6


class CountingWorker:
    def __init__(self):
        self.runs = 0

    def run_pickup(self):
        self.runs += 1
        return {'status': 'run_done', 'handled': 0}


def test_pickup_step_only_runs_on_kick_and_never_in_quiet_window(tmp_path):
    w = CountingWorker()
    state = bw.SlotState(tmp_path)
    t = _ts(2026, 11, 9, 6, 3)
    assert bw.pickup_step(w, state, t) == (None, None)  # no scheduled runs any more
    assert w.runs == 0
    assert bw.pickup_step(w, state, t, kicked=True)[0] is not None
    assert bw.pickup_step(w, state, t + 60, kicked=True)[0] is not None  # no once-per-hour gate
    assert w.runs == 2 and state.last() is None
    assert bw.pickup_step(w, state, _ts(2026, 11, 13, 3, 0), kicked=True) == (None, None)  # Fri 3 AM
    assert w.runs == 2


class PollMonitor:
    """Stands in for worker_monitor.Monitor: counts ticks."""
    sweep_every, audit_every = 75, 1800

    def __init__(self):
        self.ticks = []

    def tick(self, run_pickup, now=None):
        self.ticks.append(now)


def test_live_loop_uses_wall_clock_and_ticks_monitor_every_step(tmp_path):
    """A paused VM resumes with wall time jumped ahead; every step re-reads the clock."""
    w, m = CountingWorker(), PollMonitor()
    times = iter([_ts(2026, 11, 9, 2, 58), _ts(2026, 11, 9, 2, 58), _ts(2026, 11, 9, 2, 59),
                  _ts(2026, 11, 9, 3, 17), _ts(2026, 11, 9, 3, 17), _ts(2026, 11, 9, 3, 18)])
    calls = []

    def clock():
        try:
            return next(times)
        except StopIteration:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        bw.live_loop(w, tmp_path, step=5, clock=clock, sleep=calls.append, monitor=m, heartbeat=10**9)
    assert w.runs == 0 and calls == [5, 5]  # idle loop launches nothing itself
    assert m.ticks == [_ts(2026, 11, 9, 2, 59), _ts(2026, 11, 9, 3, 17)]  # each tick saw the fresh wall clock


def test_kick_file_triggers_run_in_window(tmp_path):
    w = CountingWorker()
    state = bw.SlotState(tmp_path)
    state.kick_file.touch()
    assert state.take_kick() and not state.take_kick()


class BatchWorker:
    def __init__(self, sizes):
        self.sizes, self.calls = list(sizes), 0

    def run_pickup(self):
        self.calls += 1
        n = self.sizes.pop(0)
        return {'status': 'run_done', 'handled': n,
                'results': [{'status': 'booked'}] * n + ([{'status': 'idle'}] if n < 25 else [])}


def test_run_now_claims_again_after_full_batch():
    w = BatchWorker([25, 2])
    assert bw.run_now(w) == {'status': 'run_now_done', 'batches': 2, 'handled': 27}


def test_run_now_file_runs_once_and_keeps_slot(tmp_path):
    w = BatchWorker([3])
    state = bw.SlotState(tmp_path)
    state.run_now_file.touch()
    times = iter([_ts(2026, 11, 9, 4, 1)] * 3)

    def clock():
        try:
            return next(times)
        except StopIteration:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        bw.live_loop(w, tmp_path, step=5, clock=clock, sleep=lambda s: None)
    assert w.calls == 1 and state.last() is None and not state.run_now_file.exists()

def test_browser_lost_detects_cdp_refused():
    assert bw.browser_lost(RuntimeError(
        'BrowserType.connect_over_cdp: connect ECONNREFUSED 127.0.0.1:9335'))
    assert bw.browser_lost(ConnectionError('Connection refused'))
    assert not bw.browser_lost(RuntimeError('list is closed'))
    assert not bw.browser_lost(ValueError('bad date'))


def test_ensure_is_noop_unless_plain_launch(monkeypatch):
    import browser_host
    monkeypatch.delenv('AMY_BROWSER_LAUNCH', raising=False)
    monkeypatch.delenv('AMY_BROWSER_CDP_URL', raising=False)
    assert browser_host.ensure() is None
    assert browser_host.start() is None
    assert browser_host.restart() is None


def test_ensure_reuses_healthy_chrome_and_restarts_when_down(monkeypatch):
    import browser_host
    monkeypatch.setenv('AMY_BROWSER_LAUNCH', 'plain')
    monkeypatch.setenv('AMY_BROWSER_CDP_URL', 'http://127.0.0.1:9335')
    monkeypatch.setattr(browser_host, 'healthy', lambda url=None, timeout=2: True)
    assert browser_host.ensure() == 'http://127.0.0.1:9335'
    calls = []
    monkeypatch.setattr(browser_host, 'healthy', lambda url=None, timeout=2: False)
    monkeypatch.setattr(browser_host, 'restart', lambda: calls.append('restart') or 'http://127.0.0.1:9335')
    assert browser_host.ensure() == 'http://127.0.0.1:9335' and calls == ['restart']


def test_cdp_refused_restarts_browser_and_retries_job(tmp_path, monkeypatch):
    calls = {'listings': 0, 'restarts': 0}

    class Flaky(FakeTao):
        def listing(self, venue, night):
            calls['listings'] += 1
            if calls['listings'] == 1:
                raise RuntimeError(
                    'BrowserType.connect_over_cdp: connect ECONNREFUSED 127.0.0.1:9335\n'
                    'Call log:\n  - <ws preparing> retrieving websocket url from http://127.0.0.1:9335')
            return super().listing(venue, night)

    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: calls.__setitem__('restarts', calls['restarts'] + 1))
    s, api, worker = make(tmp_path, tao=Flaky())
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'done', result
    assert calls['restarts'] == 1 and calls['listings'] == 2
    assert s.get('a')['state'] == 'done'
    assert api.updates[-1][1] == 'complete'


def test_cdp_error_after_click_is_uncertain_not_retried(tmp_path, monkeypatch):
    def boom(before_submit):
        before_submit()
        raise RuntimeError('BrowserType.connect_over_cdp: connect ECONNREFUSED 127.0.0.1:9335')

    restarts = []
    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: restarts.append(1))
    s, api, worker = make(tmp_path, tao=FakeTao(submit=boom))
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'uncertain', result
    assert restarts == []
    assert s.get('a')['state'] == 'submission_uncertain'


def test_cdp_retry_goes_manual_if_browser_stays_down(tmp_path, monkeypatch):
    class Down(FakeTao):
        def listing(self, venue, night):
            raise RuntimeError('BrowserType.connect_over_cdp: connect ECONNREFUSED 127.0.0.1:9335')

    restarts = []
    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: restarts.append(1))
    s, api, worker = make(tmp_path, tao=Down())
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    # Up to 3 tries in process (2 restarts with backoff), then leave the job
    # queued for a backoff retry rather than parking it as manual.
    assert result['status'] == 'retry', result
    assert restarts == [1, 1]
    assert 'auto-retry after 3 tries' in result['reason']
    assert s.get('a')['state'] == 'retry'


def _timeout():
    return type('TimeoutError', (Exception,), {})('Timeout 15000ms exceeded.')


def test_retryable_browser_error_covers_timeouts_and_navigation():
    assert bw.retryable_browser_error(_timeout())
    assert bw.retryable_browser_error(RuntimeError(
        'Page.goto: net::ERR_CONNECTION_TIMED_OUT at https://tickets.taogroup.com/promoter/x'))
    assert bw.retryable_browser_error(bw.JobTimeExpired('Job exceeded the 360s time cap'))
    assert bw.retryable_browser_error(RuntimeError(
        'BrowserType.connect_over_cdp: connect ECONNREFUSED 127.0.0.1:9335'))
    assert not bw.retryable_browser_error(RuntimeError('list is closed'))
    assert not bw.retryable_browser_error(ValueError('bad date'))


def test_timeout_before_submit_restarts_and_retries_job(tmp_path, monkeypatch):
    calls = {'listings': 0, 'restarts': 0}

    class Flaky(FakeTao):
        def listing(self, venue, night):
            calls['listings'] += 1
            if calls['listings'] == 1:
                raise _timeout()
            return super().listing(venue, night)

    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: calls.__setitem__('restarts', calls['restarts'] + 1))
    s, api, worker = make(tmp_path, tao=Flaky())
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'done', result
    assert calls['restarts'] == 1 and calls['listings'] == 2
    assert s.get('a')['state'] == 'done'


def test_timeout_before_submit_leaves_queued_if_retry_fails(tmp_path, monkeypatch):
    class Down(FakeTao):
        def listing(self, venue, night):
            raise _timeout()

    restarts = []
    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: restarts.append(1))
    s, api, worker = make(tmp_path, tao=Down())
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'retry', result
    assert restarts == [1, 1]
    assert 'auto-retry after 3 tries' in result['reason']
    assert s.get('a')['state'] == 'retry'


def test_navigation_error_before_submit_is_retryable(tmp_path, monkeypatch):
    class Down(FakeTao):
        def listing(self, venue, night):
            raise RuntimeError('Page.goto: net::ERR_CONNECTION_RESET at https://tickets.taogroup.com/promoter/x')

    restarts = []
    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: restarts.append(1))
    s, api, worker = make(tmp_path, tao=Down())
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'retry', result
    assert restarts == [1, 1]
    assert s.get('a')['state'] == 'retry'


def test_timeout_after_click_is_uncertain_not_retried(tmp_path, monkeypatch):
    def boom(before_submit):
        before_submit()
        raise _timeout()

    restarts = []
    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: restarts.append(1))
    s, api, worker = make(tmp_path, tao=FakeTao(submit=boom))
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'uncertain', result
    assert restarts == []
    assert s.get('a')['state'] == 'submission_uncertain'


def test_disabled_submit_clears_flag_and_is_not_uncertain(tmp_path):
    def no_click(before_submit):
        # Button never enabled: submit_registration does not call before_submit.
        return {'verified': False, 'confirmation_id': None,
                'reason': 'Submit Order stayed disabled (terms, required fields, ticket quantity or captcha)'}

    s, api, worker = make(tmp_path, tao=FakeTao(submit=no_click))
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    key = bw.night_key('a', 'Marquee Nightclub', '2026-11-25')
    assert worker.ledger.get(key) is None
    assert result['status'] != 'uncertain', result
    assert s.get('a')['state'] != 'submission_uncertain'
    sub = ((s.get('a').get('metadata') or {}).get('progress') or {}).get('submitting') or {}
    assert not any(sub.values()) if isinstance(sub, dict) else not sub


def test_unregistered_click_clears_submitting_and_is_not_uncertain(tmp_path):
    def no_register(before_submit):
        before_submit()
        return {'verified': False, 'confirmation_id': None,
                'reason': 'Submit Order click did not register (no order POST or navigation); nothing submitted'}

    s, api, worker = make(tmp_path, tao=FakeTao(submit=no_register))
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    key = bw.night_key('a', 'Marquee Nightclub', '2026-11-25')
    assert worker.ledger.get(key) is None
    assert result['status'] != 'uncertain', result
    assert s.get('a')['state'] != 'submission_uncertain'
    sub = ((s.get('a').get('metadata') or {}).get('progress') or {}).get('submitting') or {}
    assert not any(sub.values()) if isinstance(sub, dict) else not sub


def test_job_time_cap_unsticks_hung_listing_and_retries(tmp_path, monkeypatch):
    import threading
    released = threading.Event()
    calls = {'listings': 0, 'restarts': 0}

    class Hung(FakeTao):
        def listing(self, venue, night):
            calls['listings'] += 1
            if calls['listings'] == 1:
                if not released.wait(timeout=2):
                    raise AssertionError('job cap did not unstick the hung listing')
                raise _timeout()
            return super().listing(venue, night)

    import browser_host

    def restart():
        calls['restarts'] += 1
        released.set()

    monkeypatch.setattr(browser_host, 'restart', restart)
    s, api, worker = make(tmp_path, tao=Hung())
    worker.job_time_cap = 0.05
    # Use wall-clock time so the cap timer can fire; the frozen NOW clock
    # would never advance toward the deadline on its own.
    worker.now = __import__('time').time
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'done', result
    assert calls['restarts'] >= 1 and calls['listings'] == 2
    assert s.get('a')['state'] == 'done'


def test_job_time_cap_after_submit_is_uncertain_not_retried(tmp_path, monkeypatch):
    def boom(before_submit):
        before_submit()
        raise bw.JobTimeExpired('Job exceeded the 360s time cap')

    restarts = []
    import browser_host
    monkeypatch.setattr(browser_host, 'restart', lambda: restarts.append(1))
    s, api, worker = make(tmp_path, tao=FakeTao(submit=boom))
    s.enqueue('a', raw(), NOW)
    result = worker.run_once()
    assert result['status'] == 'uncertain', result
    assert restarts == []
    assert s.get('a')['state'] == 'submission_uncertain'


def test_run_with_deadline_cancels_timer_and_does_not_fire_after_success():
    fired = []
    result = bw.run_with_deadline(lambda: 'ok', 0.2, on_expire=lambda: fired.append(1))
    assert result == 'ok'
    __import__('time').sleep(0.3)
    assert fired == []


def test_run_with_deadline_fires_on_expire_when_overrun():
    import threading
    released = threading.Event()

    def hung():
        if not released.wait(timeout=2):
            raise AssertionError('deadline did not fire')
        raise bw.JobTimeExpired('Job exceeded the 0s time cap')

    def expire():
        released.set()

    try:
        bw.run_with_deadline(hung, 0.05, on_expire=expire)
        assert False, 'expected JobTimeExpired'
    except bw.JobTimeExpired:
        pass


def test_duplicate_guest_email_completes_with_prior_receipt(tmp_path):
    """Nov 16 2026: an already-sent guest email that listed the same orders
    completes with the earlier email's id instead of stopping at manual."""
    s, api, worker = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    api.send_responses = [(200, {'result': {'sent': False, 'duplicate': True,
                                            'prior': {'id': 'gmail:abc', 'source': 'gmail_sent', 'order_ids': ['ORDER-1']}}})]
    assert worker.run_once()['status'] == 'done'
    receipts = {r['kind']: r['id'] for r in s.get('a')['metadata']['evidence']['email_receipts']}
    assert receipts['guest'] == 'gmail:abc' and receipts['team'].startswith('MSG-')
    assert all(p.get('report_prior') for p in api.sent) and len(api.sent) == 2


def test_second_order_same_night_sends_updated_guest_and_team(tmp_path):
    s, api, worker = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    other = {'id': 'MID-0', 'source': 'branded_log', 'order_ids': ['OTHER-ORDER']}
    api.send_responses = [(200, {'result': {'sent': False, 'duplicate': True, 'prior': other}}),
                          (200, {'result': {'sent': True, 'id': 'UPD-G'}}),
                          (200, {'result': {'sent': False, 'duplicate': True, 'prior': other}}),
                          (200, {'result': {'sent': True, 'id': 'UPD-T'}})]
    assert worker.run_once()['status'] == 'done'
    assert api.sent[1]['subject'].startswith('Updated: ') and api.sent[3]['subject'].startswith('Updated: Signed up:')
    assert {r['kind']: r['id'] for r in s.get('a')['metadata']['evidence']['email_receipts']} == {'guest': 'UPD-G', 'team': 'UPD-T'}


def test_added_venue_after_confirmation_sends_updated(tmp_path):
    import time
    s, api, worker = make(tmp_path, tao=FakeTao(dayclubs=True))
    s.enqueue('a', raw(venues=['Hakkasan Nightclub', 'Marquee Dayclub']), NOW)
    old = {'verified': True, 'venue': 'Hakkasan Nightclub', 'date': '2026-11-25', 'order_id': 'OLD-1',
           'party': {'male_count': 1, 'female_count': 2}}
    worker.ledger.put(bw.night_key('a', 'Hakkasan Nightclub', '2026-11-25'), {'state': 'booked', 'record': old, 'meta': {}})
    time.sleep(0.01)
    worker.ledger.put('a|emails', {'receipts': {'guest': 'G0', 'team': 'T0'}})
    time.sleep(0.01)
    assert worker.run_once()['status'] == 'done'
    assert [p['subject'].split(':')[0] for p in api.sent] == ['Updated', 'Updated']
    assert 'OLD-1' in api.sent[0]['text']


def test_duplicate_without_prior_id_stays_manual(tmp_path):
    s, api, worker = make(tmp_path)
    s.enqueue('a', raw(), NOW)
    nothing = (200, {'result': {'sent': False, 'duplicate': True, 'prior': None}})
    api.send_responses = [nothing, nothing]
    assert worker.run_once()['status'] == 'manual'


def test_night_party_note_books_lavo_as_one_female(tmp_path):
    """A Party by night note books Saturday as 1F even when the request is 2F."""
    s, api, worker = make(tmp_path, tao=FakeTao(dayclubs=True))
    payload = raw(
        start_date='2026-11-21', end_date='2026-11-22',
        venues=['LAVO Party Brunch', 'TAO Nightclub', 'Marquee Dayclub'],
        female_count='2', male_count='0',
        itinerary='2026-11-21 LAVO Party Brunch + Marquee Dayclub; 2026-11-22 TAO Nightclub + Marquee Dayclub',
        comments='Party by night: 2026-11-21 1F 0M; 2026-11-22 2F 0M',
    )
    s.enqueue('ouns', payload, NOW)
    result = worker.run_once()
    assert result['status'] == 'done', result
    parties = {(b['venue'], b['date']): b['party'] for b in result['evidence']['bookings']}
    sat = {'male_count': 0, 'female_count': 1}
    sun = {'male_count': 0, 'female_count': 2}
    assert parties[('LAVO Party Brunch', '2026-11-21')] == sat
    assert parties[('Marquee Dayclub', '2026-11-21')] == sat
    assert parties[('TAO Nightclub', '2026-11-22')] == sun
    assert parties[('Marquee Dayclub', '2026-11-22')] == sun
    by_event = {p['event']: p for p in worker.tao.guest_parties}
    assert by_event['Guest List - LAVO Party Brunch']['female_count'] == 1
    assert by_event['Guest List - TAO Nightclub']['female_count'] == 2


def test_drais_night_party_email_only_uses_per_night_counts(tmp_path):
    s, api, worker = make(tmp_path, drais=FakeDrais())
    payload = raw(
        venues=["Drai's After Hours"], start_date='2026-11-21', end_date='2026-11-22',
        female_count='2', male_count='0',
        itinerary="2026-11-21 Drai's After Hours; 2026-11-22 Drai's After Hours",
        comments='Party by night: 2026-11-21 1F 0M; 2026-11-22 2F 0M',
    )
    s.enqueue('drais-ouns', payload, NOW)
    result = worker.run_once()
    assert result['status'] == 'done', result
    parties = {(b['venue'], b['date']): b['party'] for b in result['evidence']['bookings']}
    assert parties[("Drai's After Hours", '2026-11-21')] == {'male_count': 0, 'female_count': 1}
    assert parties[("Drai's After Hours", '2026-11-22')] == {'male_count': 0, 'female_count': 2}
    assert any("Sat 2026-11-21 (1F 0M)" in p['text'] for p in api.sent if p['to'].startswith('team@'))



def test_owner_add_night_books_second_club_skips_mdc_and_defers_email(tmp_path):
    """A Sunday already booked at TAO can still get an OMNIA add-night job.
    The worker must not treat TAO as filling the night, must not add MDC,
    and must complete without sending confirmation emails."""
    s, api, worker = make(tmp_path, tao=FakeTao(dayclubs=True))
    parent = raw(start_date='2026-12-03', end_date='2026-12-06',
                 venues=['XS Nightclub', 'OMNIA Nightclub', 'TAO Nightclub'])
    s.enqueue('parent', parent, NOW)
    worker.ledger.put(bw.night_key('parent', 'TAO Nightclub', '2026-12-06'), {
        'state': 'booked',
        'record': {'verified': True, 'venue': 'TAO Nightclub', 'date': '2026-12-06',
                   'order_id': 'TAO-KEEP', 'party': {'male_count': 1, 'female_count': 2}},
        'meta': {'event': 'Ritual Sundays'},
    })
    code, claimed = api.claim()
    assert code == 200 and claimed['jobs'][0]['ref'] == 'parent'
    api.update('parent', claimed['jobs'][0]['claim_token'], 'uncertain', {}, 'already booked TAO')
    code, row = api._h('POST', '/queue/owner-add-night/parent', {
        'owner_approval': 'pt1381u', 'venue': 'OMNIA Nightclub', 'date': '2026-12-06'})
    assert code == 200, row
    child_ref = row['ref']
    result = worker.run_once()
    assert result['status'] == 'done', result
    child = s.get(child_ref)
    assert child['state'] == 'done'
    bookings = child['metadata']['evidence']['bookings']
    assert [b['venue'] for b in bookings] == ['OMNIA Nightclub']
    assert bookings[0]['order_id'] == 'ORDER-1'
    assert child['metadata']['evidence'].get('confirmation_deferred') is True
    assert 'email_receipts' not in child['metadata']['evidence']
    assert api.sent == []
    # Only OMNIA was submitted, not TAO and not Marquee Dayclub.
    assert worker.tao.submits == [('Guest List - OMNIA Nightclub', False)]
    # Parent job was not reopened or completed.
    assert s.get('parent')['state'] == 'submission_uncertain'


def test_owner_add_night_reuses_existing_same_venue_and_does_not_resubmit(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(dayclubs=True))
    parent = raw(start_date='2026-12-06', end_date='2026-12-06', venues=['OMNIA Nightclub'])
    s.enqueue('parent', parent, NOW)
    worker.ledger.put(bw.night_key('parent', 'OMNIA Nightclub', '2026-12-06'), {
        'state': 'booked',
        'record': {'verified': True, 'venue': 'OMNIA Nightclub', 'date': '2026-12-06',
                   'order_id': 'ALREADY', 'party': {'male_count': 1, 'female_count': 2}},
        'meta': {'event': 'DESEO'},
    })
    code, claimed = api.claim()
    assert code == 200 and claimed['jobs'][0]['ref'] == 'parent'
    api.update('parent', claimed['jobs'][0]['claim_token'], 'uncertain', {}, 'already booked OMNIA')
    code, row = api._h('POST', '/queue/owner-add-night/parent', {
        'owner_approval': 'pt1381u', 'venue': 'OMNIA Nightclub', 'date': '2026-12-06'})
    assert code == 200, row
    result = worker.run_once()
    assert result['status'] == 'done', result
    bookings = s.get(row['ref'])['metadata']['evidence']['bookings']
    assert bookings[0]['order_id'] == 'ALREADY'
    assert worker.tao.submits == []
    assert api.sent == []
