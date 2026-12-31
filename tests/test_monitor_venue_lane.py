"""Each venue lane's queue poll counts only its own due jobs (Dec 31 2026).

Before: the other-venues lane (data) and the TAO lane (data-tao) both counted
every due job. When only the other lane's job was due, the poll started a
pickup, the claim took nothing ("handled 0 of 1"), and the lane backed off
600 s, so its own next job could wait 10 minutes (Daniela Escobedo, Drai's).
"""
from datetime import datetime

import worker_monitor as wm

PHX = wm.PHOENIX
NOW = datetime(2026, 12, 31, 13, 43, tzinfo=PHX).timestamp()


def job(ref, venue, state="queued", due=NOW - 60, meta=None):
    return {"ref": ref, "state": state, "created": NOW - 120, "updated": NOW - 120,
            "due": due, "reason": "", "metadata": meta or {}, "attempts": 0,
            "raw": {"name": "Test Guest", "start_date": "2027-01-08", "end_date": "2027-01-08",
                    "venues": [venue], "female_count": 2, "male_count": 1}}


class FakeApi:
    queue_token = "x"

    def __init__(self, jobs):
        self.all = list(jobs)

    def jobs(self, state="queued", limit=100):
        return 200, {"jobs": [j for j in self.all if j["state"] == state]}

    def _call(self, method, path, body=None, token=None):
        return 200, {"jobs": self.all}


def monitor(tmp_path, jobs, group):
    return wm.Monitor(FakeApi(jobs), tmp_path, clock=lambda: NOW, sender=lambda p: True,
                      browser_plain=False, brand=None, exclude_brands=(), venue_group=group)


DRAIS = job("drais1", "Drai's After Hours")
HAKKASAN = job("hak1", "Hakkasan Nightclub")


def test_other_lane_ignores_due_tao_job(tmp_path):
    m = monitor(tmp_path, [HAKKASAN], "other")
    runs = []
    assert m.sweep(lambda r: runs.append(r), NOW) == {"status": "idle", "due": 0}
    assert runs == [] and m.backoff_until == 0.0


def test_tao_lane_ignores_due_other_job(tmp_path):
    m = monitor(tmp_path, [DRAIS], "tao")
    runs = []
    assert m.sweep(lambda r: runs.append(r), NOW) == {"status": "idle", "due": 0}
    assert runs == [] and m.backoff_until == 0.0


def test_other_lane_still_picks_up_its_own_job(tmp_path):
    m = monitor(tmp_path, [HAKKASAN, DRAIS], "other")
    runs = []
    out = m.sweep(lambda r: runs.append(r) or {"status": "run_done", "handled": 1}, NOW)
    assert runs == ["sweep"] and out["refs"] == ["drais1"]


def test_tao_lane_still_picks_up_its_own_job(tmp_path):
    m = monitor(tmp_path, [HAKKASAN, DRAIS], "tao")
    runs = []
    out = m.sweep(lambda r: runs.append(r) or {"status": "run_done", "handled": 1}, NOW)
    assert runs == ["sweep"] and out["refs"] == ["hak1"]


def test_handover_pinned_to_tao_counts_for_tao_lane_only(tmp_path):
    pinned = job("liv1", "LIV Nightclub", state="retry", meta={"venue_group": "tao"})
    assert monitor(tmp_path, [pinned], "tao").due_jobs(NOW)[0]["ref"] == "liv1"
    assert monitor(tmp_path, [pinned], "other").due_jobs(NOW) == []


def test_no_venue_group_keeps_shared_lane(tmp_path):
    m = monitor(tmp_path, [HAKKASAN, DRAIS], None)
    assert sorted(j["ref"] for j in m.due_jobs(NOW)) == ["drais1", "hak1"]


def test_lane_read_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AMY_WORKER_VENUE_GROUP", "tao")
    m = wm.Monitor(FakeApi([DRAIS, HAKKASAN]), tmp_path, clock=lambda: NOW, sender=lambda p: True,
                   browser_plain=False, brand=None, exclude_brands=())
    assert m.venue_group == "tao"
    assert [j["ref"] for j in m.due_jobs(NOW)] == ["hak1"]


def test_other_lane_job_does_not_delay_next_poll(tmp_path):
    """Tick path: a due TAO job leaves the other lane polling on its normal cadence."""
    m = monitor(tmp_path, [HAKKASAN], "other")
    runs = []
    pickup = lambda r: runs.append(r) or {"status": "run_done", "handled": 0}
    m.tick(pickup, NOW)
    assert runs == [] and m.backoff_until == 0.0
    out = m.tick(pickup, NOW + wm.SWEEP_SECONDS)
    assert "sweep" in (out or {}) and runs == []
    assert m.polls == 2
