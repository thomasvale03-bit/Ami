"""Thomas (Nov 28 2026): OMNIA's same-night list was closed and Ruby got an
"isn't open yet" hold email while Hakkasan, TAO and Marquee were all open.

The open lists had failed with "Submit Order stayed disabled", which the worker
filed as a CLOSED list. Rules now:
- a form that did not take on an OPEN list is never "closed"; the chain keeps
  trying every other open list;
- when the requested list is closed and another list is open, NEVER send a
  hold email: reroute, book, and confirm with the reroute wording.
"""
from datetime import datetime
from unittest.mock import Mock
import socket

import pytest

import booking_worker as bw
import queue_service as q
import tao_portal
from tests.test_booking_worker import TOKEN
from tests.test_closed_venue_fallback import booked, make_at
from tests.test_dark_night_fallback import MapTao
from tests.test_booking_worker import raw

SAT = datetime(2026, 11, 28, 19, 30, tzinfo=q.PHOENIX).timestamp()
NIGHT = "2026-11-28"
DISABLED = "Submit Order stayed disabled (terms, required fields, ticket quantity or captcha)"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('AMY_QUEUE_ENABLED', 'true')
    monkeypatch.setenv('AMY_QUEUE_API_TOKEN', TOKEN)
    monkeypatch.setenv('AMY_QUEUE_DIR', str(tmp_path / 'queue'))
    monkeypatch.setenv('AMY_JOBS_FILE', str(tmp_path / 'jobs.json'))
    monkeypatch.setenv('AMY_QUEUE_WORKER_CLAIMS', 'true')
    monkeypatch.setattr(socket, 'create_connection', Mock(side_effect=AssertionError('No network')))


class FormFails(MapTao):
    """Lists in `broken` are open, but their Submit Order never enables."""

    def __init__(self, open_nights, broken):
        super().__init__(open_nights)
        self.broken = set(broken)

    def submit(self, listing, guest, *, rehearse, screenshot_path, before_submit):
        if any(v.split()[0] in listing["event"] for v in self.broken):
            self.submits.append((listing["event"], rehearse))
            return {"confirmation_id": None, "verified": False, "reason": DISABLED}
        return super().submit(listing, guest, rehearse=rehearse, screenshot_path=screenshot_path,
                              before_submit=before_submit)


ALL_OPEN = {("Hakkasan Nightclub", NIGHT), ("TAO Nightclub", NIGHT), ("Marquee Nightclub", NIGHT)}


def omnia_tonight():
    return raw(venues=["OMNIA Nightclub"], start_date=NIGHT, end_date=NIGHT)


def holds(api):
    return [p for p in api.sent if "on hold" in p["subject"]]


def test_submit_disabled_on_one_open_list_tries_the_next_open_list(tmp_path):
    # OMNIA same-day Saturday list is closed; Marquee (first fallback) is open
    # but its form does not take -> the worker must still book the next open list.
    tao = FormFails(ALL_OPEN, broken={"Marquee Nightclub"})
    s, api, worker = make_at(tmp_path, SAT, tao)
    s.enqueue("r", omnia_tonight(), SAT)
    result = worker.run_once()
    assert result["status"] == "done", result
    venue = booked(s, "r")[0]
    assert venue[0] in ("Hakkasan Nightclub", "TAO Nightclub") and venue[2] is True
    assert holds(api) == []
    guest = next(p for p in api.sent if p["to"] == "guest@example.invalid")
    body = guest.get("text") or guest.get("body") or ""
    assert ("Oh no, we couldn't get you on OMNIA Nightclub, the guest list was already closed. "
            f"But good news, we put you on a different guest list: {venue[0]}.") in body
    assert "All guest list spots are subject to capacity." in body
    assert "skip" not in body.lower()


def test_every_open_list_failing_the_form_retries_without_a_hold_email(tmp_path):
    tao = FormFails(ALL_OPEN, broken={"Marquee Nightclub", "Hakkasan Nightclub", "TAO Nightclub"})
    s, api, worker = make_at(tmp_path, SAT, tao)
    s.enqueue("r", omnia_tonight(), SAT)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert "closed" not in result["reason"].split(";")[-1]  # not filed as a closed hold
    # All three open lists were tried before giving up.
    assert {e for e, _ in tao.submits} >= {"Guest List - Marquee Nightclub", "Guest List - Hakkasan Nightclub",
                                           "Guest List - TAO Nightclub"}
    assert api.sent == []  # no hold email, no "not open yet"
    assert s.get("r")["state"] == "retry"


def test_requested_list_form_error_is_a_retry_not_a_closed_list(tmp_path):
    tao = FormFails({("Hakkasan Nightclub", NIGHT)}, broken={"Hakkasan Nightclub"})
    s, api, worker = make_at(tmp_path, SAT, tao)
    s.enqueue("h", raw(venues=["Hakkasan Nightclub"], start_date=NIGHT, end_date=NIGHT), SAT)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert holds(api) == []


def test_closed_list_with_nothing_open_still_holds_once(tmp_path):
    # Only when no other list is open does the guest get the (one) hold email.
    s, api, worker = make_at(tmp_path, SAT, MapTao(set()))
    s.enqueue("n", omnia_tonight(), SAT)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert len(holds(api)) <= 1


class _Field:
    def __init__(self, value):
        self.value, self.fills = value, []
        self.first = self

    def count(self):
        return 1

    def is_visible(self):
        return True

    def input_value(self):
        return self.value

    def fill(self, v):
        self.fills.append(v)
        self.value = v

    def select_option(self, v):
        self.fills.append(v)
        self.value = v

    def evaluate(self, *a, **k):
        self.fills.append("event")


class _Page:
    def __init__(self, field):
        self.field = field

    def locator(self, _sel):
        return self.field


def test_already_correct_fields_are_not_refilled():
    # Each change event makes TicketDriver recalculate and disable Submit until
    # it answers; re-filling every 200 ms kept Submit disabled all night.
    field = _Field("Ruby")
    assert tao_portal._fill_first(_Page(field), ["#OrderFirstName"], "Ruby") is True
    assert field.fills == []
    field = _Field("")
    tao_portal._fill_first(_Page(field), ["#OrderFirstName"], "Ruby")
    assert field.fills == ["Ruby", "event"]
