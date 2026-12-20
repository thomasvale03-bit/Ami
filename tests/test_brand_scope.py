"""Brand-scoped claim lanes, stall recovery, monitor sweeps, and box-launcher isolation.

Two booking workers (Playmaker and GuestlistGo) share one queue. A claim,
stall recovery, or monitor sweep for one brand must not take, requeue, alert
on, or kill the other brand's job or process. No brand filter keeps the old
single lane.
"""
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pytest

import booking_worker as bw
import queue_service as q
import stall_watchdog as sw
import worker_brand
import worker_monitor as wm
from tests.test_booking_worker import TOKEN, InProcessApi, FakeTao, make, raw
from tests.test_worker_monitor import NOW as MONITOR_NOW, FakeApi, job, mon, ts

NOW = datetime(2026, 11, 10, 18, 0, tzinfo=q.PHOENIX).timestamp()
AUTH = {'Authorization': 'Bearer ' + TOKEN}
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('AMY_QUEUE_ENABLED', 'true')
    monkeypatch.setenv('AMY_QUEUE_API_TOKEN', TOKEN)
    monkeypatch.setenv('AMY_QUEUE_DIR', str(tmp_path / 'queue'))
    monkeypatch.setenv('AMY_JOBS_FILE', str(tmp_path / 'jobs.json'))
    monkeypatch.setenv('AMY_QUEUE_WORKER_CLAIMS', 'true')
    monkeypatch.delenv('AMY_WORKER_BRAND', raising=False)
    monkeypatch.delenv('AMY_WORKER_EXCLUDE_BRANDS', raising=False)
    monkeypatch.delenv('AMY_WORKER_EXCLUDE_BRAND', raising=False)
    monkeypatch.delenv('AMYI_WEBHOOK_URL', raising=False)
    monkeypatch.delenv('AMYI_WEBHOOK_AUTH', raising=False)
    monkeypatch.delenv('AMY_ALERT_ENV', raising=False)


def claim(s, **body):
    payload = {'limit': 1, **body}
    return q.handle('POST', '/queue/claim', AUTH, payload, s=s, now=NOW)


def gg(**kw):
    base = dict(source='guestlistgo', promoter='GuestlistGo', source_message_id='gg')
    base.update(kw)
    return raw(**base)


def enqueue_pair(s):
    s.enqueue('pm', raw(source_message_id='pm'), NOW - 10)
    s.enqueue('gg', gg(), NOW - 5)
    return s


# --- detection ----------------------------------------------------------------

def test_brand_detection_matches_guest_email_rules():
    assert worker_brand.job_brand({'source': 'guestlistgo'}) == 'guestlistgo'
    assert worker_brand.job_brand({'promoter': 'Guestlist Go'}) == 'guestlistgo'
    assert worker_brand.job_brand({'brand': 'GuestlistGo'}) == 'guestlistgo'
    assert worker_brand.job_brand({'source': 'Posh'}) == 'playmaker'
    assert worker_brand.job_brand({'source': 'playmaker'}) == 'playmaker'
    import worker_emails
    assert worker_emails.hold_brand({'source': 'guestlistgo'}) == 'guestlistgo'
    assert worker_emails.hold_brand({'source': 'Posh'}) == 'playmaker'


def test_claim_payload_from_env(monkeypatch):
    assert worker_brand.claim_payload() == {'limit': 1}
    monkeypatch.setenv('AMY_WORKER_BRAND', 'GuestlistGo')
    assert worker_brand.claim_payload()['brand'] == 'guestlistgo'
    monkeypatch.delenv('AMY_WORKER_BRAND')
    monkeypatch.setenv('AMY_WORKER_EXCLUDE_BRANDS', 'guestlistgo, guestlistgo')
    body = worker_brand.claim_payload(active_only=True)
    assert body['exclude_brand'] == 'guestlistgo'
    assert body['exclude_brands'] == ['guestlistgo']
    assert body['active_only'] is True
    assert 'brand' not in body


def test_api_claim_sends_the_worker_brand(monkeypatch):
    monkeypatch.setenv('AMY_WORKER_EXCLUDE_BRANDS', 'guestlistgo')
    api = bw.Api('https://example.test', TOKEN, '')
    seen = {}

    def _call(method, path, body=None, token=None):
        seen['body'] = body
        return 200, {'jobs': []}

    api._call = _call
    api.claim()
    assert seen['body']['exclude_brand'] == 'guestlistgo'
    assert 'brand' not in seen['body']
    api.claim(active_only=True)
    assert seen['body']['active_only'] is True


# --- queue claim --------------------------------------------------------------

def test_guestlistgo_claim_does_not_take_playmaker_jobs():
    s = enqueue_pair(q.store())
    code, body = claim(s, brand='guestlistgo')
    assert code == 200
    assert [j['ref'] for j in body['jobs']] == ['gg']
    assert body['brand'] == 'guestlistgo'
    assert s.get('gg')['state'] == 'assigned'
    assert s.get('pm')['state'] == 'queued'


def test_exclude_brand_and_playmaker_brand_skip_guestlistgo():
    s = enqueue_pair(q.store())
    code, body = claim(s, exclude_brand='guestlistgo')
    assert code == 200 and [j['ref'] for j in body['jobs']] == ['pm']
    assert s.get('gg')['state'] == 'queued'
    s2 = enqueue_pair(q.store())
    code, body = claim(s2, brand='Playmaker')
    assert code == 200 and [j['ref'] for j in body['jobs']] == ['pm']
    assert s2.get('gg')['state'] == 'queued'


def test_promoter_and_brand_fields_count_as_guestlistgo():
    s = q.store()
    s.enqueue('promo', raw(source='website', promoter='Guestlist Go', source_message_id='promo'), NOW)
    s.enqueue('field', raw(source='Posh', brand='GuestlistGo', source_message_id='field'), NOW)
    code, body = claim(s, brand='guestlistgo', limit=5)
    assert code == 200
    assert {j['ref'] for j in body['jobs']} == {'promo', 'field'}
    assert all(j['state'] == 'assigned' for j in body['jobs'])


def test_per_brand_lanes_do_not_block_or_return_each_other():
    s = enqueue_pair(q.store())
    pm = claim(s, brand='playmaker')[1]['jobs'][0]
    gg = claim(s, brand='guestlistgo')[1]['jobs'][0]
    assert pm['ref'] == 'pm' and gg['ref'] == 'gg'
    assert pm['claim_token'] != gg['claim_token']
    assert s.get('pm')['state'] == 'assigned' and s.get('gg')['state'] == 'assigned'
    # A second GuestlistGo claim gets the in-flight GuestlistGo job only.
    again = claim(s, brand='guestlistgo')[1]['jobs']
    assert [j['ref'] for j in again] == ['gg']
    assert again[0]['claim_token'] == gg['claim_token']
    # And it does not hand back the Playmaker token.
    assert pm['claim_token'] not in {j['claim_token'] for j in again}
    # Playmaker's lane is still its own job, not the GuestlistGo one.
    play = claim(s, exclude_brands=['guestlistgo'])[1]['jobs']
    assert [j['ref'] for j in play] == ['pm']
    assert play[0]['claim_token'] == pm['claim_token']


def test_assigned_playmaker_job_does_not_block_a_guestlistgo_claim():
    s = enqueue_pair(q.store())
    claim(s, brand='playmaker')
    code, body = claim(s, brand='guestlistgo')
    assert code == 200 and body['jobs'][0]['ref'] == 'gg'
    assert s.get('pm')['state'] == 'assigned'
    assert s.get('gg')['state'] == 'assigned'


def test_unscoped_claim_stays_one_shared_lane():
    s = enqueue_pair(q.store())
    code, body = claim(s)
    assert code == 200
    assert 'brand' not in body and 'exclude_brands' not in body
    # Soonest-then-arrival, one job, no brand preference.
    assert [j['ref'] for j in body['jobs']] == ['pm']
    assert s.get('gg')['state'] == 'queued'
    # While that job is in flight, a second unscoped caller gets it and does
    # not start a second lane.
    again = claim(s)[1]['jobs']
    assert [j['ref'] for j in again] == ['pm']
    assert again[0]['claim_token'] == body['jobs'][0]['claim_token']
    assert s.get('gg')['state'] == 'queued'


def test_unscoped_claim_returns_every_in_flight_job():
    s = enqueue_pair(q.store())
    claim(s, brand='playmaker')
    claim(s, brand='guestlistgo')
    refs = [j['ref'] for j in claim(s)[1]['jobs']]
    assert refs == ['pm', 'gg']


def test_active_only_never_claims_a_new_job():
    s = enqueue_pair(q.store())
    code, body = claim(s, brand='guestlistgo', active_only=True)
    assert code == 200 and body['jobs'] == []
    assert s.get('gg')['state'] == 'queued' and s.get('pm')['state'] == 'queued'
    claim(s, brand='guestlistgo')
    jobs = claim(s, brand='guestlistgo', active_only=True)[1]['jobs']
    assert [j['ref'] for j in jobs] == ['gg']
    assert s.get('pm')['state'] == 'queued'


def test_other_brands_policy_failures_are_left_queued():
    s = q.store()
    s.enqueue('gg', gg(venues=['Not A Real Venue']), NOW)
    s.enqueue('pm', raw(), NOW)
    assert claim(s, exclude_brand='guestlistgo')[1]['jobs'][0]['ref'] == 'pm'
    assert s.get('gg')['state'] == 'queued'
    assert s.get('pm')['state'] == 'assigned'


def test_live_worker_books_only_its_brand(tmp_path, monkeypatch):
    monkeypatch.setenv('AMY_WORKER_BRAND', 'guestlistgo')
    s, api, worker = make(tmp_path, tao=FakeTao())
    s.enqueue('pm', raw(source_message_id='pm'), NOW)
    s.enqueue('gg', gg(), NOW)
    result = worker.run_once()
    assert result['status'] == 'done', result
    assert result['ref'] == 'gg'
    assert s.get('gg')['state'] == 'done'
    assert s.get('pm')['state'] == 'queued'
    assert worker.run_once()['status'] == 'idle'


def test_dry_run_skips_the_other_brand(tmp_path, monkeypatch):
    monkeypatch.setenv('AMY_WORKER_EXCLUDE_BRANDS', 'guestlistgo')
    s, api, worker = make(tmp_path, tao=FakeTao())
    worker.mode = 'dry-run'
    s.enqueue('gg', gg(), NOW)
    assert worker.run_once()['status'] == 'idle'
    assert worker.tao.submits == []


# --- stall recovery -----------------------------------------------------------

def _stall_api(tmp_path):
    s = q.store()
    api = InProcessApi(s, now=NOW)
    api.stall_requeue = lambda ref, reason='': api._h('POST', '/queue/stall-requeue/' + ref, {'reason': reason})
    ledger = bw.Ledger(tmp_path / 'ledger.json')
    return s, api, ledger


def test_stall_recovery_requeues_only_this_brand(tmp_path):
    s, api, ledger = _stall_api(tmp_path)
    enqueue_pair(s)
    claim(s, brand='playmaker')
    claim(s, brand='guestlistgo')
    result = sw.recover_assigned_jobs(api, ledger, brand='guestlistgo')
    assert result['requeued'] == ['gg']
    assert s.get('gg')['state'] == 'queued'
    assert s.get('pm')['state'] == 'assigned'


def test_stall_recovery_does_not_claim_the_other_brands_queued_job(tmp_path):
    s, api, ledger = _stall_api(tmp_path)
    enqueue_pair(s)
    claim(s, brand='playmaker')
    result = sw.recover_assigned_jobs(api, ledger, brand='guestlistgo', exclude=())
    assert result['requeued'] == []
    assert s.get('gg')['state'] == 'queued'
    assert s.get('pm')['state'] == 'assigned'


def test_unscoped_stall_recovery_still_requeues_every_assigned_job(tmp_path):
    s, api, ledger = _stall_api(tmp_path)
    enqueue_pair(s)
    claim(s, brand='playmaker')
    claim(s, brand='guestlistgo')
    result = sw.recover_assigned_jobs(api, ledger)
    assert result['requeued'] == ['pm', 'gg']
    assert s.get('pm')['state'] == 'queued' and s.get('gg')['state'] == 'queued'


def test_stall_releases_only_this_workers_tao_lock(tmp_path):
    lock = tmp_path / 'lock'
    lock.mkdir()
    (lock / 'owner').write_text('worker:pm-job\n1\n')
    assert sw.release_worker_lock(lock_dir=str(lock), only_ref='gg-job') is None
    assert lock.exists()
    assert sw.release_worker_lock(lock_dir=str(lock), only_ref='pm-job') == 'worker:pm-job'
    assert not lock.exists()


# --- monitor ------------------------------------------------------------------

def _branded(ref, source):
    row = job(ref, 'queued', created=MONITOR_NOW - 3600)
    row['raw']['source'] = source
    return row


def test_sweep_and_audit_ignore_the_other_brand(tmp_path):
    pm = _branded('pm', 'Posh')
    gg = _branded('gg', 'guestlistgo')
    api = FakeApi([pm, gg])
    m, _ = mon(tmp_path, api, brand='guestlistgo')
    runs = []
    out = m.sweep(lambda reason: runs.append(reason) or {'status': 'run_done', 'handled': 1}, MONITOR_NOW)
    assert runs == ['sweep'] and out['refs'] == ['gg']
    flagged = [i['ref'] for i in m.audit(jobs=[pm, gg], now=MONITOR_NOW)['items'] if i.get('ref') in ('pm', 'gg')]
    assert flagged == ['gg']


def test_monitor_does_not_requeue_the_other_brands_worker_error(tmp_path):
    pm = job('pm', 'manual', reason='Worker error: browser disconnected', updated=MONITOR_NOW - 120)
    gg = job('gg', 'manual', reason='Worker error: browser disconnected', updated=MONITOR_NOW - 120)
    gg['raw']['source'] = 'guestlistgo'
    api = FakeApi([pm, gg])
    m, _ = mon(tmp_path, api, exclude_brands=['guestlistgo'])
    m.audit(jobs=[pm, gg], now=MONITOR_NOW)
    assert api.requeued == ['pm']


def test_guestlistgo_monitor_does_not_alert_posh_silence(tmp_path):
    fri = ts(2026, 12, 4, 22, 0)
    old = job('p', 'done', created=fri - 4 * 3600)
    old['raw']['posh'] = {'order_number': '1'}
    m, _ = mon(tmp_path, FakeApi([]), brand='guestlistgo')
    assert 'posh_webhook_silent' not in [i['problem'] for i in m.audit(jobs=[old], now=fri)['items']]


def test_playmaker_excluding_guestlistgo_watches_posh_freshness(tmp_path):
    """Playmaker still receives Drai's / XS / LIV Posh orders, so a Playmaker
    worker that excludes guestlistgo watches the shared webhook again. A
    recent GuestlistGo TAO order still proves the webhook is alive."""
    fri = ts(2026, 12, 4, 22, 0)
    old = job('p', 'done', created=fri - 4 * 3600)
    old['raw']['posh'] = {'order_number': '1'}
    old['raw']['source'] = 'guestlistgo'
    m, _ = mon(tmp_path, FakeApi([]), exclude_brands=['guestlistgo'])
    assert 'posh_webhook_silent' in [i['problem'] for i in m.audit(jobs=[old], now=fri)['items']]
    unscoped, _ = mon(tmp_path / 'all', FakeApi([]))
    assert 'posh_webhook_silent' in [i['problem'] for i in unscoped.audit(jobs=[old], now=fri)['items']]

    fresh_pm = job('liv', 'done', created=fri - 600)
    fresh_pm['raw']['posh'] = {'order_number': '2'}
    fresh_pm['raw']['source'] = 'Posh'
    fresh_pm['raw']['brand'] = 'playmaker'
    m_ok, _ = mon(tmp_path / 'pm', FakeApi([]), exclude_brands=['guestlistgo'])
    assert 'posh_webhook_silent' not in [i['problem'] for i in m_ok.audit(jobs=[old, fresh_pm], now=fri)['items']]

    fresh_gg = job('tao', 'done', created=fri - 600)
    fresh_gg['raw']['posh'] = {'order_number': '3'}
    fresh_gg['raw']['source'] = 'guestlistgo'
    fresh_gg['raw']['brand'] = 'guestlistgo'
    m_gg, _ = mon(tmp_path / 'gg', FakeApi([]), exclude_brands=['guestlistgo'])
    assert 'posh_webhook_silent' not in [i['problem'] for i in m_gg.audit(jobs=[old, fresh_gg], now=fri)['items']]


def test_alert_file_is_this_workers_not_a_leaked_amyi_webhook(tmp_path, monkeypatch):
    monkeypatch.setenv('AMYI_WEBHOOK_URL', 'https://amyi.example/hook')
    monkeypatch.setenv('AMYI_WEBHOOK_AUTH', 'Bearer amyi')
    home = tmp_path / 'guestlistgo-worker'
    data = home / 'data'
    data.mkdir(parents=True)
    (home / 'alert.env').write_text(
        "AMYI_WEBHOOK_URL='https://glg.example/hook'\nAMYI_WEBHOOK_AUTH='Bearer glg'\n")
    monkeypatch.setenv('AMY_WORKER_DIR', str(data))
    assert wm.load_alert_env() == ('https://glg.example/hook', 'Bearer glg')
    monkeypatch.setenv('AMY_ALERT_ENV', str(home / 'alert.env'))
    assert wm.load_alert_env() == ('https://glg.example/hook', 'Bearer glg')


def test_missing_explicit_alert_file_does_not_fall_through_to_process_env(tmp_path, monkeypatch):
    monkeypatch.setenv('AMYI_WEBHOOK_URL', 'https://amyi.example/hook')
    assert wm.load_alert_env(tmp_path / 'missing') == ('', '')


# --- box launcher -------------------------------------------------------------

def _launcher_env(tmp_path, home, **extra):
    env = os.environ.copy()
    env.pop('AMYI_WEBHOOK_URL', None)
    env.pop('AMYI_WEBHOOK_AUTH', None)
    env.update({
        'AMY_WORKER_HOME': str(home),
        'AMY_WORKER_DIR': str(home / 'data'),
        'AMY_BROWSER_PROFILE': str(home / 'profile'),
        'AMY_BROWSER_RUNTIME_DIR': str(home / 'runtime'),
        'AMY_BROWSER_CDP_PORT': '9335',
        'AMY_ALERT_ENV': str(home / 'alert.env'),
        'AMY_WORKER_ENV_FILE': str(tmp_path / 'no-such.env'),
        'AMY_WORKER_EXCLUDE_BRANDS': 'guestlistgo',
    })
    env.update(extra)
    return env


def _marker(argv0):
    proc = subprocess.Popen(['bash', '-c', f"exec -a '{argv0}' sleep 120"])
    deadline = time.time() + 3
    while time.time() < deadline:
        try:
            cmd = Path(f'/proc/{proc.pid}/cmdline').read_bytes().replace(b'\0', b' ').decode()
        except OSError:
            cmd = ''
        if argv0 in cmd:
            return proc
        time.sleep(0.05)
    return proc


def test_launcher_stop_patterns_are_scoped_to_one_worker():
    text = (REPO / 'tools' / 'run_worker_box.sh').read_text()
    assert 'pkill -f "stall_watchdog.py --supervise"' not in text
    assert 'pkill -f "booking_worker.py --loop"' not in text
    assert '--worker-dir' in text
    assert 'AMY_WORKER_BOX_LOCK=true' in text
    assert 'TAO_LOCK_DIR' not in text or 'Do not set TAO_LOCK_DIR' in text
    glg = (REPO / 'tools' / 'run_glg_worker_box.sh').read_text()
    assert '9345' in glg
    assert '/workspace/guestlistgo-worker' in glg
    assert '/workspace/guestlistgo-worker-profile' in glg
    assert '/tmp/glg-worker-runtime' in glg
    assert '/home/box/.config/guestlistgo-worker.env' in glg
    assert 'AMY_WORKER_BRAND' in glg
    assert 'AMY_WORKER_DISABLE_QUIET_WINDOW' in glg
    assert '.tao_browser.lock' in glg
    assert 'amy-worker-loop:' in text


def test_stop_does_not_kill_the_other_workers_processes(tmp_path):
    home_a = tmp_path / 'amy-worker'
    home_b = tmp_path / 'glg-worker'
    (home_a / 'data').mkdir(parents=True)
    (home_b / 'data').mkdir(parents=True)
    data_a = str(home_a / 'data')
    data_b = str(home_b / 'data')
    proc_a = _marker(f'booking_worker.py --loop --worker-dir {data_a}')
    proc_b = _marker(f'booking_worker.py --loop --worker-dir {data_b}')
    unrelated = subprocess.Popen(['sleep', '120'])
    procs = (proc_a, proc_b, unrelated)
    try:
        (home_a / 'worker.pid').write_text(str(unrelated.pid))
        (home_a / 'booking.pid').write_text(str(proc_a.pid))
        env = _launcher_env(tmp_path, home_a)
        status = subprocess.run(
            ['bash', str(REPO / 'tools' / 'run_worker_box.sh'), 'status'],
            env=env, cwd=REPO, check=True, text=True, capture_output=True)
        assert 'exclude=guestlistgo' in status.stdout
        assert 'port=9335' in status.stdout
        assert data_a in status.stdout
        subprocess.run(
            ['bash', str(REPO / 'tools' / 'run_worker_box.sh'), 'stop'],
            env=env, cwd=REPO, check=True, text=True, capture_output=True)
        proc_a.wait(timeout=5)
        assert proc_b.poll() is None
        assert unrelated.poll() is None
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_stop_kills_restart_wrapper_loop(tmp_path):
    """stop must terminate the bash restart loop so a later start cannot leave
    duplicate supervisors. The other brand's loop stays up."""
    home_a = tmp_path / 'amy-worker'
    home_b = tmp_path / 'glg-worker'
    (home_a / 'data').mkdir(parents=True)
    (home_b / 'data').mkdir(parents=True)
    data_a = str(home_a / 'data')
    data_b = str(home_b / 'data')
    loop_a = subprocess.Popen(
        ['bash', '-c', 'while true; do sleep 30; done', f'amy-worker-loop:{data_a}', data_a])
    loop_b = subprocess.Popen(
        ['bash', '-c', 'while true; do sleep 30; done', f'amy-worker-loop:{data_b}', data_b])
    try:
        (home_a / 'worker.pid').write_text(str(loop_a.pid))
        env = _launcher_env(tmp_path, home_a)
        subprocess.run(
            ['bash', str(REPO / 'tools' / 'run_worker_box.sh'), 'stop'],
            env=env, cwd=REPO, check=True, text=True, capture_output=True)
        loop_a.wait(timeout=5)
        assert loop_b.poll() is None
        env_b = _launcher_env(tmp_path, home_b, AMY_WORKER_EXCLUDE_BRANDS='')
        (home_b / 'worker.pid').write_text(str(loop_b.pid))
        subprocess.run(
            ['bash', str(REPO / 'tools' / 'run_glg_worker_box.sh'), 'stop'],
            env=env_b, cwd=REPO, check=True, text=True, capture_output=True)
        loop_b.wait(timeout=5)
    finally:
        for proc in (loop_a, loop_b):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
