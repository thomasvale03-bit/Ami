"""Thomas (Dec 1 2026): Giovanni got an "isn't open yet" hold email for tonight's
OMNIA while the list (guest-list-omnia-nc-12-1-2026, shown as "Passes" on the
promoter page) was open. The worker could not read the page that run, filed the
night as CLOSED, tried every fallback the same way and sent the hold email.

Rules now:
- the TicketSauce feed URL and the promoter page's "/tickets?utm_..." link are the
  same event;
- a list the feed says is posted whose page cannot be read is a read failure:
  retry, never closed, never a hold email, never a reroute;
- the page read gets one more attempt in the same run.
"""
from datetime import date
import pytest

import booking_worker as bw
import tao_portal
from tests.test_booking_worker import FakeTao, NOW, make, raw
from tests.test_booking_worker import isolated  # noqa: F401


def test_feed_url_matches_promoter_pass_link():
    feed = "https://tickets.taogroup.com/e/guest-list-omnia-nc-12-1-2026"
    promoter = ("https://tickets.taogroup.com/e/guest-list-omnia-nc-12-1-2026/tickets"
                "?utm_source=promoter&utm_id=abc")
    assert tao_portal.same_event_url(feed, promoter)
    assert tao_portal.same_event_url(promoter, feed + "/")
    assert not tao_portal.same_event_url(feed, promoter.replace("12-1-2026", "12-3-2026"))
    assert not tao_portal.same_event_url("", "")
    hrefs = ["https://x/", promoter]
    assert tao_portal._find_link_index(hrefs, feed) == 1
    assert tao_portal._find_link_index(hrefs, promoter) == 1
    assert tao_portal._find_link_index(["https://x/"], feed) is None


class Page:
    """Promoter page that never shows the link."""
    def __init__(self):
        self.reloads = 0

    def locator(self, sel):
        page = self

        class L:
            def evaluate_all(self, js):
                return ["https://tickets.taogroup.com/e/other-12-2-2026/tickets"]
        return L()

    def reload(self, **k):
        self.reloads += 1

    def wait_for_timeout(self, ms):
        pass


def test_missing_link_reloads_then_reports_not_found(monkeypatch):
    page = Page()
    monkeypatch.setattr(tao_portal, "_open_promoter_page", lambda p: None)
    monkeypatch.setattr(tao_portal, "_settle", lambda p: None)
    assert tao_portal._open_via_promoter(page, "https://tickets.taogroup.com/e/guest-list-omnia-nc-12-1-2026") is False
    assert page.reloads == tao_portal.PROMOTER_LINK_RELOADS >= 1


def test_posted_list_with_missing_link_is_unreadable_not_none(monkeypatch):
    entry = {"url": "https://tickets.taogroup.com/e/guest-list-omnia-nc-12-1-2026", "event": "Steve Aoki", "event_time": "10:30 PM"}
    key = ("OMNIA Nightclub", date(2026, 12, 1))
    monkeypatch.setattr(tao_portal, "_load_catalog", lambda: {})
    monkeypatch.setattr(tao_portal, "catalog_snapshot", lambda: {key: entry})
    monkeypatch.setattr(tao_portal, "_open_via_promoter", lambda page, url: False)

    class Closer:
        def close(self):
            pass

    class Ctx:
        def __enter__(self):
            return object()

        def __exit__(self, *a):
            return False

    import sys, types
    sync_api = types.SimpleNamespace(sync_playwright=lambda: Ctx())
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    monkeypatch.setattr(tao_portal, "_browser_page", lambda p: (Closer(), object()))
    with pytest.raises(tao_portal.ListingUnreadable):
        tao_portal.check_availability("OMNIA Nightclub", date(2026, 12, 1))


def test_nothing_readable_at_all_is_unreadable(monkeypatch):
    monkeypatch.setattr(tao_portal, "_load_catalog", lambda: {})
    monkeypatch.setattr(tao_portal, "catalog_snapshot", lambda: {})
    with pytest.raises(tao_portal.ListingUnreadable):
        tao_portal.check_availability("OMNIA Nightclub", date(2026, 12, 1))


class Flaky(FakeTao):
    def __init__(self, fails):
        super().__init__()
        self.fails, self.calls, self.resets = fails, 0, 0

    def reset(self):
        self.resets += 1

    def listing(self, venue, night):
        self.calls += 1
        if self.calls <= self.fails:
            raise tao_portal.ListingUnreadable("Pass link not found on the promoter page after reloads")
        return super().listing(venue, night)


def test_unreadable_once_is_retried_in_run_and_books(tmp_path):
    tao = Flaky(fails=1)
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("g", raw(venues=["OMNIA Nightclub"], start_date="2026-11-24", end_date="2026-11-24"), NOW)
    assert worker.run_once()["status"] == "done"
    assert tao.calls == 2
    assert [p for p in api.sent if "on hold" in p["subject"]] == []


def test_unreadable_every_time_retries_with_no_hold_email_and_no_reroute(tmp_path):
    tao = Flaky(fails=99)
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("g", raw(venues=["OMNIA Nightclub"], start_date="2026-11-24", end_date="2026-11-24"), NOW)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert "could not be read" in result["reason"]
    assert api.sent == []  # no "isn't open yet", no reroute notice
    assert tao.submits == []
    assert tao.calls == bw.LISTING_READ_ATTEMPTS  # requested venue only; no fallback venues tried
    assert s.get("g")["state"] == "retry"
