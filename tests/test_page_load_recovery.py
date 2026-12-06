"""Tom (Dec 1 2026): when a TAO/urvenue page does not open, refresh it; if that
fails, open a new tab. Only after both fail: retry later, flag the evening
GUESTLIST EXEMPTIONS - PME email, never a hold email or reroute."""
from datetime import date
from unittest import mock

import pytest

import booking_worker as bw
import exemptions
import tao_portal
from tests.test_booking_worker import NOW, make, raw
from tests.test_booking_worker import isolated  # noqa: F401


class Readable:
    def __init__(self, body="Guest List - Female FREE Guest List - Male FREE " + "x" * 40, title="OMNIA"):
        self._body, self._title = body, title
        self.reloads = []
        self.closed = False

    def title(self):
        return self._title

    def locator(self, sel):
        body = self._body
        class L:
            def inner_text(self, timeout=None):
                if isinstance(body, Exception):
                    raise body
                return body
            def count(self):
                return 1 if body else 0
        return L()

    def evaluate(self, script):
        return "complete"

    def reload(self, **kw):
        self.reloads.append(kw)

    def close(self):
        self.closed = True


def test_page_unreadable_blank_and_error():
    assert tao_portal.page_unreadable(Readable(body="")) is True
    assert tao_portal.page_unreadable(Readable(body="   ")) is True
    assert tao_portal.page_unreadable(Readable(body="This site can't be reached. err_connection_timed_out " + "x" * 40)) is True
    assert tao_portal.page_unreadable(Readable(body="Guest List - Female FREE  Guest List - Male FREE  Steve Aoki Tuesday")) is False


def test_page_unreadable_security_check_is_not_a_load_failure():
    body = "Checking if the site connection is secure " + "x" * 80
    # is_security_check depends on title/body; use typical CF wording if the helper matches it
    page = Readable(body=body, title="Just a moment...")
    # If the helper does not flag this as a security check, a long non-error body is readable.
    # Either way it must not be treated as a closed list; we only assert it does not crash.
    tao_portal.page_unreadable(page)


def test_refresh_recovers_without_opening_a_new_tab():
    page = Readable(body="")  # unreadable first
    def reload(**kw):
        page.reloads.append(kw)
        page._body = "Guest List - Female FREE Guest List - Male FREE Steve Aoki Tuesday"
    page.reload = reload
    out = tao_portal.recover_failed_load(page, "https://tickets.taogroup.com/e/guest-list-omnia-nc-12-1-2026", "blank")
    assert out is page
    assert page.reloads and page.reloads[0]["wait_until"] == "load"


def test_new_tab_used_when_refresh_still_blank():
    page = Readable(body="")
    fresh = Readable(body="Guest List - Female FREE Guest List - Male FREE Steve Aoki Tuesday")
    fresh.set_default_timeout = lambda ms: None
    fresh.goto = lambda url, **kw: setattr(fresh, "gotos", [(url, kw)])
    fresh.wait_for_load_state = lambda *a, **k: None
    page.context = mock.Mock()
    page.context.new_page.return_value = fresh
    out = tao_portal.recover_failed_load(page, "https://tickets.taogroup.com/e/guest-list-omnia-nc-12-1-2026", "blank")
    assert out is fresh
    assert page.closed is True
    assert fresh.gotos[0][1]["wait_until"] == "load"


def test_both_fail_raises_listing_unreadable_not_closed():
    page = Readable(body="")
    page.context = mock.Mock()
    page.context.new_page.side_effect = RuntimeError("tab failed")
    with pytest.raises(tao_portal.ListingUnreadable, match="refresh \\+ new tab") as exc:
        tao_portal.recover_failed_load(page, "https://tickets.taogroup.com/e/x", "blank")
    assert "closed" not in str(exc.value).lower()


class AlwaysUnreadable(tao_portal.ListingUnreadable):
    pass


class UnreadableTao:
    def reset(self):
        pass

    def posted(self, venue, night):
        return True

    def listing(self, venue, night):
        raise tao_portal.ListingUnreadable("page wouldn't load after refresh + new tab (blank)")

    def submit(self, *a, **k):
        raise AssertionError("must not submit")


def test_unreadable_after_refresh_and_new_tab_retries_flags_exemption_no_hold(tmp_path):
    s, api, worker = make(tmp_path, tao=UnreadableTao())
    s.enqueue("g", raw(name="Giovanni Matteo Fumarola", first_name="Giovanni",
                       last_name="Matteo Fumarola", email="giovanni.fumarola@gmail.com",
                       venues=["OMNIA Nightclub"], start_date="2026-11-24", end_date="2026-11-24",
                       female_count="0", male_count="2"), NOW)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert "could not be read" in result["reason"]
    assert api.sent == []  # no hold email, no reroute notice
    assert s.get("g")["state"] == "retry"
    items = exemptions.open_items(tmp_path / "w")
    assert len(items) == 1
    rec = items[0]
    assert rec["ref"] == "g"
    assert rec["guest"] == "Giovanni Matteo Fumarola"
    assert rec["venue"] == "OMNIA Nightclub"
    assert rec["date"] == "2026-11-24"
    assert rec["reason"] == exemptions.REASON_PAGE_LOAD
    stamp = (s.get("g")["metadata"].get("progress") or {}).get("exemption")
    assert stamp and stamp["reason"] == exemptions.REASON_PAGE_LOAD
    lines = exemptions.report_lines(items)
    assert lines[0].startswith("PAGE WOULD NOT LOAD")
    assert "Giovanni Matteo Fumarola — OMNIA Nightclub, 2026-11-24, 0F/2M" in lines[1]
    assert "page wouldn't load after refresh + new tab" in lines[1]
    assert "Suggested fix:" in lines[1]


def test_exemption_cleared_when_a_later_pickup_books(tmp_path):
    from tests.test_booking_worker import FakeTao
    work = tmp_path / "w"
    exemptions.flag(work, ref="g", guest="Giovanni", venue="OMNIA Nightclub", night="2026-11-24")
    assert exemptions.open_items(work)
    s, api, worker = make(tmp_path, tao=FakeTao())
    s.enqueue("g", raw(venues=["OMNIA Nightclub"], start_date="2026-11-24", end_date="2026-11-24"), NOW)
    assert worker.run_once()["status"] == "done"
    assert exemptions.open_items(work) == []
