"""Per-ref skip list so a retry does not add another Marquee Dayclub order
(Tom, Dec 1 2026: Samin 1a20532633a0bf65 already has MDC Dec 26 booked)."""
from tests.test_booking_worker import FakeTao, NOW, make, raw
from tests.test_booking_worker import isolated  # noqa: F401


def _venues(s, ref):
    return [b["venue"] for b in s.get(ref)["metadata"]["evidence"]["bookings"]]


def test_skip_marquee_refs_file_skips_dayclub_addon(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(dayclubs=True))
    (tmp_path / "w" / "skip_marquee_refs").write_text(
        "# Samin already has Marquee Dayclub booked\n1a20532633a0bf65\n\n")
    s.enqueue("1a20532633a0bf65", raw(venues=["OMNIA Nightclub"],
                                      start_date="2026-11-24", end_date="2026-11-24"), NOW)
    assert worker.run_once()["status"] == "done"
    assert _venues(s, "1a20532633a0bf65") == ["OMNIA Nightclub"]


def test_other_refs_still_get_marquee_dayclub_addon(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(dayclubs=True))
    (tmp_path / "w" / "skip_marquee_refs").write_text("1a20532633a0bf65\n")
    s.enqueue("other", raw(venues=["OMNIA Nightclub"],
                           start_date="2026-11-24", end_date="2026-11-24"), NOW)
    assert worker.run_once()["status"] == "done"
    assert "Marquee Dayclub" in _venues(s, "other")
    assert "OMNIA Nightclub" in _venues(s, "other")


def test_missing_skip_file_still_adds_marquee_dayclub(tmp_path):
    s, api, worker = make(tmp_path, tao=FakeTao(dayclubs=True))
    s.enqueue("a", raw(venues=["OMNIA Nightclub"],
                       start_date="2026-11-24", end_date="2026-11-24"), NOW)
    assert worker.run_once()["status"] == "done"
    assert "Marquee Dayclub" in _venues(s, "a")
