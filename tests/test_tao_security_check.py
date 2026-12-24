"""TAO Cloudflare check: click the visible checkbox, refresh, then continue
or raise TaoBlocked. No live TAO site and no guest submission."""
import os
import pathlib
import unittest
from unittest import mock

import tao_portal

MOCK = pathlib.Path(__file__).parent / "fixtures" / "tao_mock"


def playwright_available():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            tao_portal.launch_browser(p).close()
        return True
    except Exception:
        return False


class FakeChallengePage:
    """Minimal page: security check until the visible box is clicked and the
    page is refreshed, matching Tom's click-then-refresh flow."""

    def __init__(self, clears_on_reload=True, has_checkbox=True, clears_on_wait=False):
        self.clears_on_reload = clears_on_reload
        self.has_checkbox = has_checkbox
        self.clears_on_wait = clears_on_wait
        self.showing = True
        self.clicked = False
        self.goto_calls = self.reload_calls = self.click_calls = self.waits = 0

    def goto(self, url, **kwargs):
        self.goto_calls += 1

    def reload(self, **kwargs):
        self.reload_calls += 1
        if self.clears_on_reload and self.clicked:
            self.showing = False

    def wait_for_timeout(self, ms):
        self.waits += ms
        if self.clears_on_wait:
            self.showing = False

    def wait_for_load_state(self, *args, **kwargs):
        pass

    def title(self):
        return "Just a moment..." if self.showing else "TAO Group Hospitality"

    def locator(self, selector):
        page = self

        class Body:
            def inner_text(self, timeout=None):
                return "Verify you are human" if page.showing else "Marquee Nightclub Passes"

            def count(self):
                if selector == "body":
                    return 1
                if page.has_checkbox and page.showing and "checkbox" in str(selector):
                    return 1
                return 0

            def nth(self, index):
                return self

            def is_visible(self):
                return page.has_checkbox and page.showing and "checkbox" in str(selector)

            def click(self, timeout=None):
                page.click_calls += 1
                page.clicked = True

            def evaluate_all(self, js):
                return []

        return Body()


class SecurityCheckClickTests(unittest.TestCase):
    def setUp(self):
        self._settle = tao_portal._settle
        tao_portal._settle = lambda page: None
        self.addCleanup(setattr, tao_portal, "_settle", self._settle)

    def test_click_then_refresh_clears_the_check(self):
        page = FakeChallengePage()
        with mock.patch.dict(os.environ, {"TAO_CHALLENGE_WAIT_SECONDS": "3", "TAO_CHALLENGE_RETRIES": "3"}):
            tao_portal._open_promoter_page(page)
        self.assertEqual(page.click_calls, 1)
        self.assertGreaterEqual(page.reload_calls, 1)
        self.assertFalse(page.showing)

    def test_wait_and_reload_still_used_when_no_control_is_visible(self):
        page = FakeChallengePage(has_checkbox=False, clears_on_reload=False, clears_on_wait=True)
        with mock.patch.dict(os.environ, {"TAO_CHALLENGE_WAIT_SECONDS": "3", "TAO_CHALLENGE_RETRIES": "3"}):
            tao_portal._open_promoter_page(page)
        self.assertEqual(page.click_calls, 0)
        self.assertFalse(page.showing)

    def test_still_blocked_when_click_and_refresh_do_not_clear(self):
        page = FakeChallengePage(clears_on_reload=False)
        with mock.patch.dict(os.environ, {"TAO_CHALLENGE_WAIT_SECONDS": "3", "TAO_CHALLENGE_RETRIES": "3"}):
            with self.assertRaises(tao_portal.TaoBlocked):
                tao_portal._open_promoter_page(page)
        self.assertGreaterEqual(page.click_calls, 1)
        self.assertEqual(page.reload_calls, 3)

    def test_does_not_click_when_the_check_is_not_showing(self):
        page = FakeChallengePage()
        page.showing = False
        self.assertFalse(tao_portal.click_security_check(page))
        self.assertEqual(page.click_calls, 0)

    def test_missed_click_is_logged(self):
        page = FakeChallengePage(has_checkbox=False, clears_on_reload=False)
        with self.assertLogs("amy.tao", level="INFO") as captured:
            self.assertFalse(tao_portal.click_security_check(page))
        self.assertTrue(any("click did not land" in line for line in captured.output))

    def test_successful_click_is_logged(self):
        page = FakeChallengePage()
        with self.assertLogs("amy.tao", level="INFO") as captured:
            self.assertTrue(tao_portal.click_security_check(page))
        self.assertTrue(any("Clicked the visible TAO security-check" in line for line in captured.output))

    def test_form_page_with_human_check_wording_is_not_reloaded(self):
        class FormPage:
            def title(self):
                return "Guest List - OMNIA"
            def locator(self, selector):
                class L:
                    def inner_text(self, timeout=None):
                        return "Verify you are human Guest List - Female FREE"
                    def count(self):
                        return 1 if "OrderEmail" in selector or selector == "select" else 0
                    def evaluate_all(self, js):
                        return []
                return L()
        page = FormPage()
        self.assertFalse(tao_portal._security_check_showing(page))
        self.assertIs(tao_portal._wait_out_security_check(page), page)

    def test_verification_in_progress_is_not_interrupted_by_reload(self):
        class VerifyingPage(FakeChallengePage):
            def __init__(self):
                super().__init__(clears_on_reload=False)
                self.verifying = False
                self.verify_waits = 0
                self.interrupted = False

            def reload(self, **kwargs):
                self.reload_calls += 1
                if self.verifying:
                    self.interrupted = True
                    self.verifying = False
                    self.clicked = False

            def wait_for_timeout(self, ms):
                self.waits += ms
                if self.verifying:
                    self.verify_waits += ms
                    if self.verify_waits >= 6000:
                        self.verifying = False
                        self.showing = False

            def locator(self, selector):
                page = self
                body = super().locator(selector)

                class Body:
                    def inner_text(self, timeout=None):
                        if page.verifying:
                            return ("Performing security verification. "
                                    "Verifying you are human. This may take a few seconds.")
                        return body.inner_text(timeout=timeout)

                    def count(self):
                        return body.count()

                    def nth(self, index):
                        return self

                    def is_visible(self):
                        return (not page.verifying) and body.is_visible()

                    def click(self, timeout=None):
                        body.click(timeout=timeout)
                        page.verifying = True
                        page.verify_waits = 0

                    def evaluate_all(self, js):
                        return []

                return Body()

        page = VerifyingPage()
        with mock.patch.dict(os.environ, {"TAO_CHALLENGE_WAIT_SECONDS": "3", "TAO_CHALLENGE_RETRIES": "3"}):
            tao_portal._open_promoter_page(page)
        self.assertFalse(page.interrupted)
        self.assertEqual(page.reload_calls, 0)
        self.assertFalse(page.showing)
        self.assertGreaterEqual(page.verify_waits, 6000)

    def test_real_windows_mouse_is_used_when_available(self):
        clicks = []

        def fake_real(page, css_x, css_y):
            clicks.append((css_x, css_y))
            return True, ""

        page = mock.Mock()
        page._page = page
        page.mouse.click.side_effect = AssertionError("in-browser click should not run")
        with mock.patch.object(tao_portal, "_real_windows_mouse_click", side_effect=fake_real), \
             mock.patch.object(tao_portal.sys, "platform", "win32"), \
             self.assertLogs("amy.tao", level="INFO") as captured:
            self.assertTrue(tao_portal._css_click(page, 212, 336))
        self.assertEqual(clicks, [(212, 336)])
        page.mouse.click.assert_not_called()
        self.assertTrue(any("real Windows mouse" in line for line in captured.output))
        self.assertFalse(any("falling back" in line for line in captured.output))

    def test_falls_back_to_in_browser_click_when_real_mouse_cannot_run(self):
        page = mock.Mock()
        page._page = page
        with mock.patch.object(tao_portal, "_real_windows_mouse_click",
                               return_value=(False, "session locked")), \
             mock.patch.object(tao_portal.sys, "platform", "win32"), \
             self.assertLogs("amy.tao", level="INFO") as captured:
            self.assertTrue(tao_portal._css_click(page, 212, 336))
        page.mouse.click.assert_called_once_with(212.0, 336.0)
        self.assertTrue(any("session locked" in line and "falling back" in line
                            for line in captured.output))
        self.assertTrue(any("in-browser click" in line for line in captured.output))

    def test_personal_chrome_is_not_treated_as_the_worker_window(self):
        self.assertFalse(tao_portal._is_worker_chrome_command(
            r'"C:\Program Files\Google\Chrome\Application\chrome.exe"', port=9336))
        self.assertTrue(tao_portal._is_worker_chrome_command(
            r'chrome.exe --user-data-dir=C:\Users\user1\amy-worker-chrome --remote-debugging-port=9336',
            port=9336))
        self.assertTrue(tao_portal._is_worker_chrome_command(
            r'chrome.exe --user-data-dir=C:\Users\user1\amy-worker-chrome',
            port=9336))

    def test_screen_point_uses_viewport_metrics(self):
        page = mock.Mock()
        page._page = page
        page.evaluate.return_value = {
            "screenX": 0, "screenY": 0, "outerWidth": 1280, "outerHeight": 720,
            "innerWidth": 1280, "innerHeight": 585, "dpr": 1.5,
        }
        with mock.patch.object(tao_portal.sys, "platform", "linux"):
            point = tao_portal._screen_point_for_css(page, 212, 336)
        # chrome_top = 720 - 585 = 135; physical = CSS * 1.5
        self.assertEqual(point, (318, 706))

    def test_keep_awake_moves_mouse_without_clicking_and_skips_during_booking_click(self):
        moves = []
        clicks = []

        class User32:
            def SetCursorPos(self, x, y):
                moves.append((x, y))
                return 1

        tao_portal._last_keep_awake = 0.0
        with mock.patch.object(tao_portal.sys, "platform", "win32"), \
             mock.patch.object(tao_portal, "_windows_session_locked", return_value=False), \
             mock.patch.object(tao_portal, "_windows_cursor_pos", return_value=(100, 200)), \
             mock.patch("ctypes.windll", create=True) as windll, \
             self.assertLogs("amy.tao", level="INFO") as captured:
            windll.user32 = User32()
            self.assertTrue(tao_portal.keep_awake_mouse_tick(now=1_000))
            self.assertFalse(tao_portal.keep_awake_mouse_tick(now=1_000 + 10))
            tao_portal._begin_booking_click()
            try:
                self.assertFalse(tao_portal.keep_awake_mouse_tick(now=1_000 + 4000))
            finally:
                tao_portal._end_booking_click()
            self.assertTrue(tao_portal.keep_awake_mouse_tick(now=1_000 + 4000))
        self.assertEqual(clicks, [])
        self.assertEqual(moves, [(102, 200), (100, 200), (102, 200), (100, 200)])
        self.assertTrue(any("Keep-awake mouse move" in line for line in captured.output))

    def test_challenge_settle_does_not_wait_for_networkidle(self):
        class Page:
            def __init__(self):
                self.calls = []
            def wait_for_load_state(self, state, timeout=None):
                self.calls.append((state, timeout))
        page = Page()
        tao_portal._settle_challenge(page)
        self.assertEqual(page.calls, [("domcontentloaded", tao_portal.CHALLENGE_SETTLE_TIMEOUT_MS)])
        self.assertNotIn("networkidle", [state for state, _ in page.calls])

    def test_worker_retry_defaults_are_overridden_by_booking_worker(self):
        source = pathlib.Path(tao_portal.__file__).read_text()
        self.assertIn('TAO_CHALLENGE_RETRIES", "4"', source)
        self.assertIn('TAO_CHALLENGE_WAIT_SECONDS", "12"', source)
        worker = pathlib.Path(__file__).resolve().parents[1].joinpath("booking_worker.py").read_text()
        self.assertIn('setdefault("TAO_CHALLENGE_RETRIES", "15")', worker)
        self.assertIn('setdefault("TAO_CHALLENGE_WAIT_SECONDS", "20")', worker)


@unittest.skipUnless(playwright_available(), "Playwright/Chromium not installed")
class BrowserSecurityCheckTests(unittest.TestCase):
    def setUp(self):
        self._settle = tao_portal._settle
        tao_portal._settle = lambda page: None
        self.addCleanup(setattr, tao_portal, "_settle", self._settle)

    def _open(self, name):
        from playwright.sync_api import sync_playwright
        url = (MOCK / name).as_uri()
        with mock.patch.object(tao_portal, "TAO_PROMOTER_URL", url), \
             mock.patch.dict(os.environ, {"TAO_CHALLENGE_WAIT_SECONDS": "3", "TAO_CHALLENGE_RETRIES": "3",
                                          "AMY_BROWSER_HEADLESS": "true"}):
            with sync_playwright() as p:
                browser = tao_portal.launch_browser(p)
                page = browser.new_page()
                try:
                    tao_portal._open_promoter_page(page)
                    return page.title(), page.locator("body").inner_text()
                finally:
                    browser.close()

    def test_checkbox_click_and_refresh_opens_the_listing(self):
        title, body = self._open("challenge.html")
        self.assertFalse(tao_portal.is_security_check(title, body))
        self.assertIn("TAO Group Hospitality", title)

    def test_iframe_checkbox_click_and_refresh_opens_the_listing(self):
        title, body = self._open("challenge-iframe.html")
        self.assertFalse(tao_portal.is_security_check(title, body))
        self.assertIn("Marquee Nightclub Passes", body)

    def test_no_iframe_closed_shadow_checkbox_click_and_refresh_opens_the_listing(self):
        from playwright.sync_api import sync_playwright
        url = (MOCK / "challenge-no-iframe.html").as_uri()
        with sync_playwright() as p:
            browser = tao_portal.launch_browser(p)
            page = browser.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded")
                self.assertEqual(page.evaluate("document.querySelectorAll('iframe').length"), 0)
                self.assertEqual(page.locator("iframe").count(), 0)
                self.assertEqual(page.locator('input[type="checkbox"]').count(), 0)
                self.assertTrue(tao_portal._security_check_showing(page))
                with self.assertLogs("amy.tao", level="INFO") as captured:
                    clicked = tao_portal.click_security_check(page)
                self.assertTrue(clicked)
                self.assertTrue(any("Clicked the visible TAO security-check" in line
                                    for line in captured.output))
            finally:
                browser.close()
        title, body = self._open("challenge-no-iframe.html")
        self.assertFalse(tao_portal.is_security_check(title, body))
        self.assertIn("Marquee Nightclub Passes", body)

    def test_shadow_iframe_widget_click_and_refresh_opens_the_listing(self):
        from playwright.sync_api import sync_playwright
        url = (MOCK / "challenge-shadow-iframe.html").as_uri()
        with sync_playwright() as p:
            browser = tao_portal.launch_browser(p)
            page = browser.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded")
                self.assertEqual(page.evaluate("document.querySelectorAll('iframe').length"), 0)
                self.assertEqual(page.locator("iframe").count(), 0)
                self.assertGreaterEqual(len(page.frames), 2)
            finally:
                browser.close()
        title, body = self._open("challenge-shadow-iframe.html")
        self.assertFalse(tao_portal.is_security_check(title, body))
        self.assertIn("Marquee Nightclub Passes", body)

    def test_click_that_starts_verification_is_not_interrupted_by_reload(self):
        from playwright.sync_api import sync_playwright
        url = (MOCK / "challenge-verifying.html").as_uri()
        reloads = []
        with mock.patch.object(tao_portal, "TAO_PROMOTER_URL", url), \
             mock.patch.dict(os.environ, {"TAO_CHALLENGE_WAIT_SECONDS": "3", "TAO_CHALLENGE_RETRIES": "3",
                                          "AMY_BROWSER_HEADLESS": "true"}):
            with sync_playwright() as p:
                browser = tao_portal.launch_browser(p)
                page = browser.new_page()
                real_reload = page.reload

                def spy_reload(*args, **kwargs):
                    reloads.append(True)
                    return real_reload(*args, **kwargs)

                page.reload = spy_reload
                try:
                    tao_portal._open_promoter_page(page)
                    title, body = page.title(), page.locator("body").inner_text()
                finally:
                    browser.close()
        self.assertEqual(reloads, [])
        self.assertFalse(tao_portal.is_security_check(title, body))
        self.assertIn("Marquee Nightclub Passes", body)

    def test_stuck_check_raises_tao_blocked(self):
        from playwright.sync_api import sync_playwright
        url = (MOCK / "challenge-stuck.html").as_uri()
        with mock.patch.object(tao_portal, "TAO_PROMOTER_URL", url), \
             mock.patch.dict(os.environ, {"TAO_CHALLENGE_WAIT_SECONDS": "3", "TAO_CHALLENGE_RETRIES": "2",
                                          "AMY_BROWSER_HEADLESS": "true"}):
            with sync_playwright() as p:
                browser = tao_portal.launch_browser(p)
                page = browser.new_page()
                try:
                    with self.assertRaises(tao_portal.TaoBlocked):
                        tao_portal._open_promoter_page(page)
                finally:
                    browser.close()

    def test_cleared_check_is_logged_after_refresh(self):
        from playwright.sync_api import sync_playwright
        url = (MOCK / "challenge.html").as_uri()
        with mock.patch.object(tao_portal, "TAO_PROMOTER_URL", url), \
             mock.patch.dict(os.environ, {"TAO_CHALLENGE_WAIT_SECONDS": "3", "TAO_CHALLENGE_RETRIES": "3",
                                          "AMY_BROWSER_HEADLESS": "true"}):
            with sync_playwright() as p:
                browser = tao_portal.launch_browser(p)
                page = browser.new_page()
                try:
                    with self.assertLogs("amy.tao", level="INFO") as captured:
                        tao_portal._open_promoter_page(page)
                    self.assertTrue(any("cleared after refresh" in line or "cleared after click" in line
                                        or "cleared after verification" in line
                                        for line in captured.output))
                finally:
                    browser.close()


if __name__ == "__main__":
    unittest.main()
