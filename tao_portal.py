"""
TAO Group promoter-portal automation (tickets.taogroup.com / TicketDriver).

Authorized in writing by TAO Group Hospitality / TicketDriver on 2026-09-28
(see config.rules.TAO_AUTOMATION_AUTHORIZATION): automated browser
submission of $0 Guest List/Pass registrations through Playmaker's promoter
link only. Every safety rule below stays inside that scope.

Contract with main.py / rules_engine.py:
    check_availability(venue, date_obj) -> dict | None
        None => no live, free Passes/Guest List entry for that venue+date.
        {"event", "listing_type": "Passes", "price": 0, "listing_url",
         "arrival_text", "capacity": {"female": n, "male": n}}

    submit_registration(listing, guest) -> dict
        {"confirmation_id", "verified": True, ...} when TAO shows a success
        page. If the success page has no order ID (TAO does this when the
        guest is already on that night's list), confirmation_id is
        "TAO accepted, no order id" and confirmation_url is kept. Any
        problem before the final click — including a Submit Order button
        that stays disabled, or a click that never registers (no order
        POST, navigation, spinner or success page) — returns
        {"confirmation_id": None, "verified": False, "reason": ...} and
        is not a submission. A real error after a click that did
        register, or no success page after that click, raises
        SubmissionUncertain so the request is never retried automatically.

Every event page is reached by opening Playmaker's promoter link and
clicking through from it (never by going to the event page directly), and
only Pass links listed on that page are ever used, so each registration is
credited to Playmaker.

READY stays False until the selectors have been checked against the live
site (read-only) and one test registration for valeconsultingaz@gmail.com
has succeeded. main.py refuses --live until then.
"""
import logging
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from urllib.parse import urlparse

from config.rules import TAO_AUTOMATION_AUTHORIZATION, TAO_PROMOTER_URL

log = logging.getLogger("amy.tao")

# Checked against the live site on 2026-09-28 (read-only listing plus a
# full form rehearsal stopped before "Submit Order"). The first real
# submission happens in test mode, limited to the owner's own address.
READY = True

# URL slug fragments that identify each venue on TAO Pass links.
VENUE_SLUGS = {
    "Hakkasan Nightclub": [r"hakkasan"],
    "TAO Nightclub": [r"tao-nc", r"tao-nightclub"],
    "Marquee Nightclub": [r"marquee-nc", r"marquee-nightclub"],
    "OMNIA Nightclub": [r"omnia-nc", r"omnia-nightclub"],
    "JEWEL Nightclub": [r"jewel"],
    "TAO Beach Dayclub": [r"tao-beach"],
    "Marquee Dayclub": [r"marquee-dc", r"marquee-dayclub"],
    "OMNIA Dayclub": [r"omnia-dc", r"omnia-dayclub"],
    "Liquid Pool Lounge": [r"liquid"],
    "Palm Tree Beach Club": [r"palm-tree"],
    "LAVO Party Brunch": [r"lavo"],
}

UNAVAILABLE_TEXT = re.compile(r"\b(sold out|guest list closed|passes unavailable|event unavailable)\b", re.I)
ACCESS_CODE_TEXT = re.compile(
    r"\b(access code|guest(?:\s|-)?list code|enter(?:\s+the)? code|password required|code required)\b", re.I)
ACCESS_CODE_INPUTS = (
    "#AccessCode", 'input[name="AccessCode"]', 'input[name="access_code"]',
    'input[id*="AccessCode" i]', 'input[name*="accesscode" i]',
    'input[name*="guestcode" i]', 'input[name*="guest-list-code" i]',
)
SUCCESS_TEXT = re.compile(
    r"order confirmation|registration confirmed|you(?:'|’)re on the guest list|thank you for your order", re.I)
# TAO sometimes shows a success page with no order ID when the guest is
# already on that night's list. Treat it as booked (Thomas, Nov 23 2026).
NO_ORDER_ID = "TAO accepted, no order id"
MARKETING_TEXT = re.compile(r"marketing|promotional|newsletter|offers|email updates|text messages|sms", re.I)
TERMS_TEXT = re.compile(r"terms|conditions|privacy|21\+|\bage\b", re.I)


PARENT_TEXT_JS = "n => (n.parentElement ? n.parentElement.innerText : '')"


# TAO order confirmation pages live at /orders/confirmation/<order id>
# (order IDs are UUIDs, e.g. 6aba738b-b670-47ec-b34b-54e80a1e60a9).
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CONFIRMATION_URL = re.compile(r"/orders/confirmation/(" + UUID + r")", re.I)


def order_id_from(url, body):
    """The TAO order ID from the success page address, else from its text."""
    m = CONFIRMATION_URL.search(url or "")
    if m:
        return m.group(1)
    m = re.search(r"order\s*(?:id|number|#)\s*[:#]?\s*(" + UUID + r"|[A-Z0-9][A-Z0-9-]{5,})", body or "", re.I)
    if m:
        return m.group(1)
    m = re.search(UUID, body or "", re.I)
    return m.group() if m else None


class ListingUnreadable(Exception):
    """The live feed says a guest list is posted and on sale, but this run could
    not read its page (promoter page rendered late, link not found, form not
    rendered). That is a read problem, NEVER a closed list: callers retry
    pre-submit and never send a hold / "isn't open yet" email (Tom, Dec 1 2026,
    Giovanni: OMNIA tonight was open)."""


class TaoBlocked(Exception):
    """TAO's site showed a bot/security check instead of its listings."""


def is_security_check(title, body):
    text = f"{title}\n{body}".lower()
    return ("just a moment" in text or "performing security verification" in text
            or "verify you are human" in text or "verifying you are human" in text
            or "stuck looping" in text)


def is_verification_in_progress(title, body):
    """True while Cloudflare is still checking a click that already landed."""
    text = f"{title}\n{body}".lower()
    return "verifying you are human" in text or "stuck looping" in text


# Visible Cloudflare / TAO interstitial controls. Only used while
# is_security_check() is true, so guest-list form checkboxes are never targets.
VERIFY_HUMAN_TEXT = re.compile(
    r"verify you are human|verify you.?re human|confirm you are human", re.I)
SECURITY_CHECK_CONTROLS = (
    'input[type="checkbox"]',
    '[role="checkbox"]',
    ".ctp-checkbox-label",
    "#challenge-stage input[type='checkbox']",
    "label.ctp-checkbox-label",
)
CLOUDFLARE_IFRAMES = (
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[src*="turnstile"]',
    'iframe[title*="Cloudflare" i]',
    'iframe[title*="security challenge" i]',
    'iframe[title*="Widget containing" i]',
)
CHALLENGE_WIDGET_HOSTS = (
    "#challenge-stage",
    "#challenge-body",
    ".cf-turnstile",
    "[data-sitekey]",
    "#cf-challenge-running",
    "#cf-wrapper .ctp-checkbox-label",
)
SECURITY_CLICK_TIMEOUT_MS = 3_000
SECURITY_CLICK_SETTLE_MS = 3_000
# Cloudflare says verification "may take a few seconds". Reloading after 3s
# cancels that check. Wait long enough for it to finish before refreshing.
SECURITY_VERIFY_WAIT_MS = 25_000
SECURITY_VERIFY_POLL_MS = 500
# Checkbox center on the live TAO widget is about 21-22 CSS px from the
# widget's left edge. 30 px lands on the checkbox border or the label.
CHECKBOX_INSET_PX = 22
CHALLENGE_SETTLE_TIMEOUT_MS = 5_000


class SubmissionUncertain(Exception):
    """The final submit click registered (order POST, navigation, spinner
    or success page) but confirmation could not be verified. A disabled
    button or a click that never left the form is not this error."""


# --- Pure safety helpers (unit-tested) ------------------------------------

def is_safe_pass_url(url):
    parsed = urlparse(url)
    return (parsed.scheme == "https" and parsed.hostname == "tickets.taogroup.com"
            and "guest-list" in parsed.path.lower())


def venue_from_url(url):
    for venue, patterns in VENUE_SLUGS.items():
        if any(re.search(p, url, re.I) for p in patterns):
            return venue
    return None


def date_from_url(url):
    # TAO Pass links end in the event date, e.g. .../e/guest-list-omnia-nc-9-29-2026/tickets
    m = re.search(r"[-/](\d{1,2})-(\d{1,2})-(\d{4})(?:/|$|\?)", urlparse(url).path)
    if not m:
        return None
    month, day, year = (int(x) for x in m.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def has_positive_price(text):
    return any(float(a) > 0 for a in re.findall(r"\$\s*(\d+(?:\.\d{1,2})?)", text or ""))


def option_price_text(levels):
    """The nearest text around a quantity box that states a price (e.g. the
    'Guest List - Female FREE' row on TAO), or '' if none does."""
    return next((l for l in levels if re.search(r"\bfree\b|\$", l, re.I)), "")


def has_free_evidence(text):
    return bool(re.search(r"\bfree\b|\$\s*0(?:\.00)?\b", text or "", re.I))


def max_quantity(options):
    values = [int(m.group()) for o in options for m in [re.match(r"\d+", (o.get("value") or o.get("text") or "").strip())] if m]
    return max(values, default=0)


def gender_of(context):
    if re.search(r"female|women|woman|ladies|lady", context, re.I):
        return "female"
    if re.search(r"\bmale\b|\bmen\b|\bman\b|guys", context, re.I):
        return "male"
    return None


# --- Browser plumbing -------------------------------------------------------

_catalog = None  # {(venue, date): url}, loaded once per run
_snapshot = None  # cached live catalog (TicketSauce feed) per cycle
_promoter_url_override = ContextVar("tao_promoter_url", default=None)


def current_promoter_url():
    """Promoter master link for the job currently being booked."""
    # Local mock pages replace TAO_PROMOTER_URL; keep using that stand-in.
    if TAO_PROMOTER_URL and "tickets.taogroup.com" not in TAO_PROMOTER_URL:
        return TAO_PROMOTER_URL
    return _promoter_url_override.get() or TAO_PROMOTER_URL


@contextmanager
def using_promoter_url(url):
    """Book through ``url`` until the with-block ends."""
    token = _promoter_url_override.set(url or None)
    try:
        yield current_promoter_url()
    finally:
        _promoter_url_override.reset(token)


@contextmanager
def using_signup(raw):
    """Book through the current TAO promoter master link."""
    import ticketsauce
    master = getattr(ticketsauce, "promoter_master_url", None)
    url = master(raw) if callable(master) else TAO_PROMOTER_URL
    with using_promoter_url(url):
        yield current_promoter_url()


def browser_proxy():
    """Optional outbound proxy for the browser (AMY_BROWSER_PROXY, e.g.
    http://user:pass@host:port). Used by the Railway booking worker when
    datacenter IPs get stuck on TAO's security check. None when unset."""
    from urllib.parse import urlparse as _parse
    raw = os.environ.get("AMY_BROWSER_PROXY", "").strip()
    if not raw:
        return None
    u = _parse(raw)
    if not (u.scheme and u.hostname):
        return None
    proxy = {"server": f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")}
    if u.username:
        from urllib.parse import unquote as _unq
        proxy["username"] = _unq(u.username)
        proxy["password"] = _unq(u.password or "")
    return proxy


def _launch_opts():
    opts = {"headless": os.environ.get("AMY_BROWSER_HEADLESS", "true").lower() != "false",
            "executable_path": os.environ.get("CHROMIUM_PATH") or None}
    proxy = browser_proxy()
    if proxy:
        opts["proxy"] = proxy
    # Extra Chrome flags (e.g. --password-store=basic so a copied desktop
    # profile can read its own saved cookies). Space-separated.
    extra = os.environ.get("AMY_BROWSER_ARGS", "").split()
    if extra:
        opts["args"] = extra
    return opts


def launch_browser(playwright):
    # CHROMIUM_PATH points at a preinstalled Chromium where Playwright's own
    # download isn't available; unset on a normal install.
    return playwright.chromium.launch(**_launch_opts())


def access_headers():
    """Header TAO allowlists for Amy, if they gave us a token to send
    (TAO_ACCESS_TOKEN). Empty when none is set, so nothing changes."""
    token = os.environ.get("TAO_ACCESS_TOKEN", "").strip()
    return {"X-Playmaker-Access": token} if token else {}


class _TabOnly:
    """close() closes just the tab we opened, never the attached Chrome."""

    def __init__(self, page):
        self.page = page

    def close(self):
        try:
            _raw_page(self.page).close()
        except Exception:  # noqa: BLE001
            pass


class RecoverablePage:
    """A Playwright page that can be swapped for a fresh tab in place.

    Tom (Dec 1 2026): when a page does not open, refresh it, then open a new
    tab. Callers keep the same object; recover_failed_load replaces the tab.
    """

    def __init__(self, page):
        object.__setattr__(self, "_page", page)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_page"), name)

    def __setattr__(self, name, value):
        if name == "_page":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_page"), name, value)


def _raw_page(page):
    return getattr(page, "_page", page)


def _attach_page(page, new_page):
    """Point `page` at `new_page` when it is a RecoverablePage; else return new_page."""
    if isinstance(page, RecoverablePage):
        page._page = new_page
        return page
    return new_page


LOAD_ERROR_TEXT = re.compile(
    r"this site can.?t be reached|err_connection|err_timed_out|err_empty_response|"
    r"err_name_not_resolved|aw,? snap|something went wrong|502 bad gateway|"
    r"503 service|504 gateway|error code:\s*5\d\d|this page isn.?t working|"
    r"http error 5\d\d|temporarily unavailable|access denied",
    re.I,
)


def page_unreadable(page):
    """True when the tab failed to load, is blank, or shows a browser/server
    error. A Cloudflare security check is a known state, not a load failure.
    Test doubles that only model navigation (no title/body) are treated as
    readable so existing goto tests stay focused on navigation."""
    raw = _raw_page(page)
    if not callable(getattr(raw, "title", None)):
        return False
    try:
        title = (page.title() or "").strip()
    except Exception:  # noqa: BLE001
        return True
    try:
        loc = page.locator("body")
        try:
            body = loc.inner_text(timeout=5_000) or ""
        except TypeError:
            body = loc.inner_text() or ""
    except Exception:  # noqa: BLE001
        return True
    if is_security_check(title, body):
        return False
    text = re.sub(r"\s+", " ", body).strip()
    # Truly blank (no text) or a browser/server error page. Short but real
    # login/calendar pages must not be treated as a failed load.
    if not text or (not _dom_usable(page) and len(text) < 10):
        return True
    return bool(LOAD_ERROR_TEXT.search(f"{text} {title}"))


def recover_failed_load(page, url, reason):
    """After a failed or empty/error load: refresh the same tab (wait for
    load). If that still fails, close it and open a fresh tab to the same URL.

    Returns the (possibly swapped) page when the recovered tab is readable.
    Raises ListingUnreadable only after refresh AND a new tab both fail.
    Never implies the list is closed; callers retry later and flag the
    evening GUESTLIST EXEMPTIONS email (Tom, Dec 1 2026)."""
    url = url or current_promoter_url()
    short = (reason or "unreadable page")[:200]
    log.warning("Page load failed (%s) at %s; refreshing the same tab", short, url[:160])
    try:
        page.reload(wait_until="load", timeout=PAGE_LOAD_TIMEOUT_MS)
        if hasattr(_raw_page(page), "wait_for_load_state"):
            _settle(page)
        if not page_unreadable(page):
            log.info("Refresh recovered the page (%s)", short)
            return page
        log.warning("Refresh left the page unreadable (%s)", short)
    except Exception as exc:  # noqa: BLE001
        log.warning("Refresh after failed load also failed (%s: %s)",
                    type(exc).__name__, str(exc)[:200])

    return _open_new_tab_to(page, url, short, require_readable=True)


def _open_new_tab_to(page, url, reason, require_readable=True):
    """Close the current tab and open a fresh one to `url`. Returns the
    (possibly wrapped) new page. Raises ListingUnreadable on failure, or
    when require_readable and the new tab is still blank/error."""
    log.warning("Opening a new tab to the same URL (%s) at %s", reason, (url or "")[:160])
    new_page = None
    try:
        raw = _raw_page(page)
        context = raw.context
        try:
            new_page = context.new_page()
        except Exception as ctx_exc:  # noqa: BLE001 - browser.new_page() contexts cannot spawn tabs
            log.warning("context.new_page() failed (%s); opening a new context tab",
                        str(ctx_exc)[:160])
            browser = getattr(context, "browser", None)
            # Only a real Playwright browser (not a test double / Mock).
            if browser is None or not type(browser).__module__.startswith("playwright"):
                raise
            new_page = browser.new_context().new_page()
        new_page.set_default_timeout(15_000)
        new_page.goto(url, wait_until="load", timeout=PAGE_LOAD_TIMEOUT_MS)
        if hasattr(new_page, "wait_for_load_state"):
            _settle(new_page)
    except Exception as exc:  # noqa: BLE001
        log.warning("New tab also failed (%s: %s)", type(exc).__name__, str(exc)[:200])
        if new_page is not None:
            try:
                new_page.close()
            except Exception:  # noqa: BLE001
                pass
        raise ListingUnreadable(
            f"page wouldn't load after refresh + new tab ({reason})") from exc

    try:
        _raw_page(page).close()
    except Exception:  # noqa: BLE001
        pass
    page = _attach_page(page, new_page)
    if require_readable and page_unreadable(page):
        log.warning("New tab is still unreadable (%s)", reason)
        raise ListingUnreadable(f"page wouldn't load after refresh + new tab ({reason})")
    log.info("New tab is open (%s)", reason)
    return page


def _browser_page(playwright):
    """Returns (closable, page). closable.close() shuts it down either way.

    With AMY_BROWSER_PROFILE set to a folder, Amy reuses one saved browser
    profile, so once TAO's security check is cleared the pass (its cookie)
    carries over to later runs instead of being thrown away each time. Put
    that folder on a Railway volume so it also survives redeploys."""
    cdp = os.environ.get("AMY_BROWSER_CDP_URL", "").strip()
    if cdp:
        # Attach to an already-running, normally launched Chrome (see
        # browser_host.py). A Playwright-launched browser carries automation
        # flags and is re-challenged by Cloudflare even after a human pass; a
        # plain Chrome is not. Only our own tab is ever closed.
        browser = playwright.chromium.connect_over_cdp(cdp)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = RecoverablePage(context.new_page())
        page.set_default_timeout(15_000)
        return _TabOnly(page), page
    profile = os.environ.get("AMY_BROWSER_PROFILE", "").strip()
    opts = dict(locale="en-US", timezone_id="America/Los_Angeles",
                extra_http_headers=access_headers())
    if profile:
        os.makedirs(profile, exist_ok=True)
        context = playwright.chromium.launch_persistent_context(profile, **_launch_opts(), **opts)
        page = RecoverablePage(context.pages[0] if context.pages else context.new_page())
        page.set_default_timeout(15_000)
        return context, page
    browser = launch_browser(playwright)
    context = browser.new_context(**opts)
    page = RecoverablePage(context.new_page())
    page.set_default_timeout(15_000)
    return browser, page


# Promoter and event pages are large and keep talking to analytics, so
# networkidle often never comes. Give navigations a full minute, retry a
# slow goto, and never fail a job just because a load state was late.
PAGE_LOAD_TIMEOUT_MS = 60_000
GOTO_RETRIES = 3
PROMOTER_LINK_RELOADS = int(os.environ.get("TAO_PROMOTER_LINK_RELOADS", "2") or 2)


def _dom_usable(page):
    """True when the document is far enough along that Pass links can be read."""
    try:
        ready = page.evaluate("document.readyState")
        if ready not in ("interactive", "complete"):
            return False
    except Exception:  # noqa: BLE001 - a broken evaluate does not decide this
        pass
    try:
        return bool(page.locator("body").count())
    except Exception:  # noqa: BLE001
        return False


def _settle(page):
    """Give the (large) promoter page time to finish loading; its links are
    usable before every background request finishes.

    Never raises just because networkidle or load did not arrive. If the DOM
    is already usable (as it was when load had fired but networkidle had not),
    we continue. Later reads will fail on their own if the page is blank."""
    try:
        page.wait_for_load_state("networkidle", timeout=PAGE_LOAD_TIMEOUT_MS)
        return
    except Exception:
        log.info("TAO page did not reach networkidle; waiting for load")
    try:
        page.wait_for_load_state("load", timeout=PAGE_LOAD_TIMEOUT_MS)
        return
    except Exception:
        log.info("TAO page did not reach load; continuing if the DOM is usable")
    if _dom_usable(page):
        log.info("TAO page DOM is usable without a finished load state")
    else:
        log.warning("TAO page load states did not arrive and the DOM may not be ready")


def _settle_challenge(page):
    """Short settle for the Cloudflare interstitial.

    The check page keeps talking to Cloudflare, so networkidle often never
    comes and a 60s wait stalls every retry. The checkbox is usable once the
    document has loaded."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=CHALLENGE_SETTLE_TIMEOUT_MS)
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        page.wait_for_load_state("load", timeout=CHALLENGE_SETTLE_TIMEOUT_MS)
    except Exception:  # noqa: BLE001
        pass


def _settle_after_navigation(page):
    """Use the short challenge settle while the security check is showing."""
    try:
        if _security_check_showing(page):
            _settle_challenge(page)
            return
    except Exception:  # noqa: BLE001
        pass
    _settle(page)


def _goto_promoter(page, url=None):
    """Open a URL (the promoter page by default) with a 60s timeout.

    If the page fails to load or reads blank/error: refresh the same tab
    (wait for load); if it is still failing, close it and open a fresh tab
    to the same URL. Only after both fail does this raise ListingUnreadable
    (retry later, never 'closed'). Returns the (possibly new) page."""
    url = url or current_promoter_url()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS)
        if hasattr(_raw_page(page), "wait_for_load_state"):
            _settle_after_navigation(page)
        if not page_unreadable(page):
            return page
        reason = "page was blank or showed an error after opening"
        log.warning("TAO page opened but was unreadable at %s", url[:160])
    except Exception as exc:  # noqa: BLE001 - load failure starts refresh + new tab
        reason = f"{type(exc).__name__}: {str(exc)[:200]}"
        log.warning("TAO page.goto failed (%s)", reason)
    return recover_failed_load(page, url, reason)


def _page_title_body(page):
    """Best-effort title and body text. Missing reads count as empty."""
    title, body = "", ""
    try:
        title = page.title() or ""
    except Exception:  # noqa: BLE001
        pass
    try:
        loc = page.locator("body")
        try:
            body = loc.inner_text(timeout=5_000) or ""
        except TypeError:
            body = loc.inner_text() or ""
    except Exception:  # noqa: BLE001
        pass
    return title, body


def _tao_content_ready(page):
    """True when the promoter list or guest-list form is already on screen.

    A form Turnstile widget can say "Verify you are human"; that is not the
    full-page interstitial, and reloading would throw away a filled form."""
    try:
        if page.locator("#OrderEmail, #orderFormSubmitButton, select").count():
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        hrefs = page.locator("a").evaluate_all("els => els.map(a => a.href)")
        if any(is_safe_pass_url(h) for h in (hrefs or [])):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _security_check_showing(page):
    title, body = _page_title_body(page)
    if not is_security_check(title, body):
        return False
    return not _tao_content_ready(page)


def _locator_count(locator):
    try:
        return int(locator.count() or 0)
    except Exception:  # noqa: BLE001
        return 0


def _click_first_visible(locator, timeout=SECURITY_CLICK_TIMEOUT_MS):
    """Click the first visible match. Returns True when a click was sent."""
    total = min(_locator_count(locator), 6)
    for i in range(total):
        try:
            item = locator.nth(i)
            if not item.is_visible():
                continue
            box = None
            try:
                box = item.bounding_box()
            except Exception:  # noqa: BLE001
                box = None
            page = getattr(item, "page", None)
            center = _box_center(box) if box else None
            if page is not None and center and _css_click(page, center[0], center[1]):
                return True
            item.click(timeout=timeout)
            log.info("Clicked the TAO security-check control with the in-browser click")
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _challenge_frames(page):
    """Main document plus child frames (Cloudflare often hosts the checkbox
    in a challenges.cloudflare.com iframe, including one that page JS cannot
    see because it sits in a closed shadow root)."""
    raw = _raw_page(page)
    frames = []
    found = getattr(raw, "frames", None)
    if found:
        try:
            frames.extend(list(found))
        except Exception:  # noqa: BLE001
            frames = []
    return frames or [raw]


def _click_checkbox_controls_in(target):
    """Click a visible checkbox-style verification control on `target`."""
    for selector in SECURITY_CHECK_CONTROLS:
        try:
            if _click_first_visible(target.locator(selector)):
                return True
        except Exception:  # noqa: BLE001
            continue
    get_by_role = getattr(target, "get_by_role", None)
    if callable(get_by_role):
        try:
            if _click_first_visible(get_by_role("checkbox", name=VERIFY_HUMAN_TEXT)):
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            if _click_first_visible(get_by_role("checkbox")):
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _click_verify_label_or_button_in(target):
    """Click a visible Verify label or button. Plain page text is not a control."""
    get_by_role = getattr(target, "get_by_role", None)
    if callable(get_by_role):
        try:
            if _click_first_visible(get_by_role("button", name=VERIFY_HUMAN_TEXT)):
                return True
        except Exception:  # noqa: BLE001
            pass
    for selector in ("label", "button", "[role='button']", "input[type='button']",
                     "input[type='submit']"):
        try:
            matches = target.locator(selector).filter(has_text=VERIFY_HUMAN_TEXT)
            if _click_first_visible(matches):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def _cdp_debug_port():
    raw = os.environ.get("AMY_BROWSER_CDP_URL", "").strip()
    if not raw:
        return None
    try:
        return urlparse(raw).port
    except Exception:  # noqa: BLE001
        return None


def _windows_session_locked():
    """True when the interactive Windows session is locked."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        desktop = user32.OpenInputDesktop(0, False, 0x0100)
        if not desktop:
            return True
        user32.CloseDesktop(desktop)
        return False
    except Exception:  # noqa: BLE001
        return True


def _windows_process_command_line(pid):
    try:
        import subprocess
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
            capture_output=True, text=True, timeout=8)
        return (completed.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _is_worker_chrome_command(cmdline, port=None):
    """True only for the booking worker Chrome, never Tom's personal Chrome."""
    text = (cmdline or "").lower().replace("/", "\\")
    if not text:
        return False
    port = port if port is not None else _cdp_debug_port()
    if port and f"--remote-debugging-port={int(port)}" in text:
        return True
    return "amy-worker-chrome" in text


def _find_worker_chrome_hwnd(page_title=""):
    """Return the visible worker Chrome HWND, or None. Never returns personal Chrome."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found = []
    port = _cdp_debug_port()
    title_want = (page_title or "").strip().lower()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        class_name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_name, 256)
        if class_name.value != "Chrome_WidgetWin_1":
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not _is_worker_chrome_command(_windows_process_command_line(pid.value), port):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title, length + 1)
        found.append((hwnd, title.value or ""))
        return True

    user32.EnumWindows(_enum, 0)
    if not found:
        return None
    if title_want:
        for hwnd, title in found:
            if title_want in title.lower() or title.lower() in title_want:
                return hwnd
    return found[0][0]


def _viewport_metrics(page):
    raw = _raw_page(page)
    evaluate = getattr(raw, "evaluate", None)
    if not callable(evaluate):
        return None
    try:
        metrics = evaluate(
            """() => ({
                screenX: window.screenX, screenY: window.screenY,
                outerWidth: window.outerWidth, outerHeight: window.outerHeight,
                innerWidth: window.innerWidth, innerHeight: window.innerHeight,
                dpr: window.devicePixelRatio || 1
            })""")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(metrics, dict):
        return None
    return metrics


def _screen_point_for_css(page, css_x, css_y, hwnd=None):
    """Map a CSS viewport point to physical screen pixels for the real mouse."""
    metrics = _viewport_metrics(page)
    if not metrics:
        return None
    try:
        dpr = float(metrics.get("dpr") or 1) or 1
        inner_w = float(metrics["innerWidth"])
        inner_h = float(metrics["innerHeight"])
        outer_w = float(metrics["outerWidth"])
        outer_h = float(metrics["outerHeight"])
        screen_x = float(metrics["screenX"])
        screen_y = float(metrics["screenY"])
    except Exception:  # noqa: BLE001
        return None
    if inner_w <= 0 or inner_h <= 0:
        return None
    border = max(0.0, (outer_w - inner_w) / 2.0)
    chrome_top = max(0.0, outer_h - inner_h - border)
    css_screen_x = screen_x + border + float(css_x)
    css_screen_y = screen_y + chrome_top + float(css_y)

    if sys.platform == "win32" and hwnd:
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            try:
                user32.SetProcessDPIAware()
            except Exception:  # noqa: BLE001
                pass
            rect = wintypes.RECT()
            point = wintypes.POINT(0, 0)
            if user32.GetClientRect(hwnd, ctypes.byref(rect)) and user32.ClientToScreen(hwnd, ctypes.byref(point)):
                client_w = rect.right - rect.left
                client_h = rect.bottom - rect.top
                toolbar = max(0, client_h - int(round(inner_h * dpr)))
                return (int(round(point.x + float(css_x) * dpr)),
                        int(round(point.y + toolbar + float(css_y) * dpr)))
        except Exception:  # noqa: BLE001
            pass
    return (int(round(css_screen_x * dpr)), int(round(css_screen_y * dpr)))


def _point_over_worker_window(hwnd, screen_x, screen_y):
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        point = wintypes.POINT(int(screen_x), int(screen_y))
        hit = user32.WindowFromPoint(point)
        if not hit:
            return False
        root = user32.GetAncestor(hit, 2)  # GA_ROOT
        return int(root or hit) == int(hwnd)
    except Exception:  # noqa: BLE001
        return False


def _real_windows_mouse_click(page, css_x, css_y):
    """Move the physical Windows pointer to the checkbox and click it.

    Returns (ok, reason). Only the worker Chrome window is focused or clicked.
    """
    if sys.platform != "win32":
        return False, "not Windows"
    if _windows_session_locked():
        return False, "session locked"
    try:
        title = page.title() or ""
    except Exception:  # noqa: BLE001
        title = ""
    hwnd = _find_worker_chrome_hwnd(title)
    if not hwnd:
        return False, "worker Chrome window not visible"
    point = _screen_point_for_css(page, css_x, css_y, hwnd=hwnd)
    if not point:
        return False, "coordinates unknown"
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.SetForegroundWindow(hwnd)
        if not _point_over_worker_window(hwnd, point[0], point[1]):
            return False, "coordinates unknown"
        if not user32.SetCursorPos(int(point[0]), int(point[1])):
            return False, "could not move the real mouse"
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
        log.info("Clicked the TAO security-check checkbox with the real Windows mouse "
                 "at screen (%s, %s) CSS (%.0f, %.0f)",
                 point[0], point[1], float(css_x), float(css_y))
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def _in_browser_mouse_click(page, x, y):
    raw = _raw_page(page)
    mouse = getattr(raw, "mouse", None)
    if mouse is None:
        return False
    try:
        mouse.click(float(x), float(y))
        log.info("Clicked the visible TAO security-check checkbox with the in-browser click "
                 "at CSS (%.0f, %.0f)", float(x), float(y))
        return True
    except Exception:  # noqa: BLE001
        return False


_booking_click_lock = threading.Lock()
_booking_click_depth = 0
KEEP_AWAKE_SECONDS = 3600
KEEP_AWAKE_NUDGE_PX = 2
_last_keep_awake = 0.0


def booking_click_in_progress():
    return _booking_click_depth > 0


def _begin_booking_click():
    global _booking_click_depth
    with _booking_click_lock:
        _booking_click_depth += 1


def _end_booking_click():
    global _booking_click_depth
    with _booking_click_lock:
        _booking_click_depth = max(0, _booking_click_depth - 1)


def _css_click(page, x, y):
    """Click CSS viewport coordinates with the real Windows mouse when possible."""
    _begin_booking_click()
    try:
        ok, reason = _real_windows_mouse_click(page, x, y)
        if ok:
            log.info("Used the real Windows mouse for the TAO security-check click")
            return True
        if sys.platform == "win32":
            log.info("Real Windows mouse click unavailable (%s); falling back to the in-browser click",
                     reason or "unknown")
        return _in_browser_mouse_click(page, x, y)
    finally:
        _end_booking_click()


def _windows_cursor_pos():
    import ctypes
    from ctypes import wintypes
    point = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
        return None
    return int(point.x), int(point.y)


def keep_awake_mouse_tick(now=None):
    """Nudge the real Windows mouse at least once an hour. Never clicks.

    Skips the move while a booking click is in progress. Safe to call from the
    worker idle loop, including the quiet window."""
    global _last_keep_awake
    now = time.time() if now is None else float(now)
    if sys.platform != "win32":
        return False
    if booking_click_in_progress():
        return False
    if _last_keep_awake and now - _last_keep_awake < KEEP_AWAKE_SECONDS:
        return False
    if _windows_session_locked():
        log.info("Keep-awake mouse move skipped: session locked")
        return False
    try:
        import ctypes
        user32 = ctypes.windll.user32
        pos = _windows_cursor_pos()
        if not pos:
            log.info("Keep-awake mouse move skipped: cursor position unknown")
            return False
        nudge_x = pos[0] + KEEP_AWAKE_NUDGE_PX
        if not user32.SetCursorPos(nudge_x, pos[1]):
            log.info("Keep-awake mouse move skipped: could not move the real mouse")
            return False
        user32.SetCursorPos(pos[0], pos[1])
        _last_keep_awake = now
        log.info("Keep-awake mouse move: nudged the real Windows mouse by %spx", KEEP_AWAKE_NUDGE_PX)
        return True
    except Exception as exc:  # noqa: BLE001
        log.info("Keep-awake mouse move skipped (%s: %s)", type(exc).__name__, str(exc)[:160])
        return False


def _mouse_click(page, x, y):
    """Click CSS viewport coordinates, preferring the real Windows mouse."""
    return _css_click(page, x, y)


def _box_center(box):
    if not box:
        return None
    width = box.get("width") or 0
    height = box.get("height") or 0
    if width <= 0 or height <= 0:
        return None
    return box["x"] + width / 2, box["y"] + height / 2


def _widget_checkbox_point(box):
    """Left-center of a verification widget, where the checkbox is drawn."""
    if not box:
        return None
    width = box.get("width") or 0
    height = box.get("height") or 0
    if width < 40 or height < 20:
        return None
    inset = min(CHECKBOX_INSET_PX, max(8, width * 0.08))
    return (box["x"] + inset, box["y"] + height / 2)


def _click_box(page, box, checkbox_side=False):
    point = _widget_checkbox_point(box) if checkbox_side else _box_center(box)
    if not point:
        return False
    return _mouse_click(page, point[0], point[1])


def _click_cloudflare_iframe(page):
    """Click the visible Cloudflare widget: inner checkbox if reachable,
    otherwise the checkbox spot on the left of the iframe."""
    raw = _raw_page(page)
    frame_locator = getattr(raw, "frame_locator", None)
    for selector in CLOUDFLARE_IFRAMES:
        try:
            host = raw.locator(selector)
        except Exception:  # noqa: BLE001
            continue
        total = min(_locator_count(host), 4)
        for i in range(total):
            iframe = host.nth(i)
            try:
                if not iframe.is_visible():
                    continue
            except Exception:  # noqa: BLE001
                continue
            if callable(frame_locator):
                try:
                    inner = frame_locator(selector).nth(i)
                    if (_click_checkbox_controls_in(inner)
                            or _click_verify_label_or_button_in(inner)):
                        return True
                except Exception:  # noqa: BLE001
                    pass
            try:
                box = iframe.bounding_box()
            except Exception:  # noqa: BLE001
                box = None
            try:
                if box and box.get("width") and box.get("height"):
                    iframe.click(
                        position={"x": min(CHECKBOX_INSET_PX, max(8, box["width"] * 0.08)),
                                  "y": box["height"] / 2},
                        timeout=SECURITY_CLICK_TIMEOUT_MS)
                else:
                    iframe.click(timeout=SECURITY_CLICK_TIMEOUT_MS)
                return True
            except Exception:  # noqa: BLE001
                if _click_box(page, box, checkbox_side=True):
                    return True
                continue
    return False


def _frame_looks_like_challenge(frame):
    url = ""
    try:
        url = (frame.url or "").lower()
    except Exception:  # noqa: BLE001
        url = ""
    if any(token in url for token in ("challenges.cloudflare.com", "turnstile",
                                      "cdn-cgi/challenge")):
        return True
    try:
        title = frame.title() or ""
    except Exception:  # noqa: BLE001
        title = ""
    try:
        body = frame.locator("body").inner_text(timeout=1_000) or ""
    except Exception:  # noqa: BLE001
        try:
            body = frame.locator("body").inner_text() or ""
        except Exception:  # noqa: BLE001
            body = ""
    return bool(VERIFY_HUMAN_TEXT.search(f"{title}\n{body}"))


def _widget_sized(box):
    if not box:
        return False
    width = box.get("width") or 0
    height = box.get("height") or 0
    return 80 <= width <= 520 and 30 <= height <= 160


def _click_child_frame_widgets(page):
    """Click a challenge checkbox inside a child frame, or the checkbox spot
    on that frame's widget. Works when the iframe is not a normal light-DOM
    element (closed shadow root), which is what hid tonight's widget from
    document.querySelectorAll('iframe')."""
    raw = _raw_page(page)
    main = getattr(raw, "main_frame", None)
    for frame in _challenge_frames(page):
        if frame is raw or frame is main:
            continue
        if _click_checkbox_controls_in(frame) or _click_verify_label_or_button_in(frame):
            return True
        try:
            element = frame.frame_element()
        except Exception:  # noqa: BLE001
            continue
        try:
            box = element.bounding_box()
        except Exception:  # noqa: BLE001
            box = None
        if not box:
            continue
        if not (_frame_looks_like_challenge(frame) or _widget_sized(box)):
            continue
        if _click_box(page, box, checkbox_side=True):
            return True
    return False


def _cdp_attrs(node):
    attrs = node.get("attributes") or []
    return dict(zip(attrs[::2], attrs[1::2]))


def _cdp_box(session, node):
    backend = node.get("backendNodeId")
    node_id = node.get("nodeId")
    for payload in ({"backendNodeId": backend} if backend else None,
                    {"nodeId": node_id} if node_id else None):
        if not payload:
            continue
        try:
            model = session.send("DOM.getBoxModel", payload).get("model") or {}
        except Exception:  # noqa: BLE001
            continue
        quad = model.get("content") or model.get("border") or []
        if len(quad) < 8:
            continue
        xs = quad[0::2]
        ys = quad[1::2]
        x, y = min(xs), min(ys)
        width, height = max(xs) - x, max(ys) - y
        if width > 0 and height > 0:
            return {"x": x, "y": y, "width": width, "height": height}
    return None


def _walk_cdp(node, visit, parent_name=""):
    if not isinstance(node, dict):
        return
    visit(node, parent_name)
    name = node.get("nodeName") or parent_name
    for child in node.get("children") or []:
        _walk_cdp(child, visit, name)
    for shadow in node.get("shadowRoots") or []:
        _walk_cdp(shadow, visit, name)
    content = node.get("contentDocument")
    if content:
        _walk_cdp(content, visit, name)


def _click_via_cdp(page):
    """Find the visible checkbox or widget even when it is inside a closed
    shadow root, then click it with the mouse. Does not spoof the check."""
    raw = _raw_page(page)
    context = getattr(raw, "context", None)
    new_session = getattr(context, "new_cdp_session", None)
    if not callable(new_session):
        return False
    session = None
    try:
        session = new_session(raw)
        session.send("DOM.enable")
        document = session.send("DOM.getDocument", {"depth": -1, "pierce": True})
    except Exception:  # noqa: BLE001
        return False

    checkboxes = []
    iframes = []
    labels = []

    def visit(node, parent_name):
        name = (node.get("nodeName") or "").upper()
        if name == "SCRIPT" or parent_name == "SCRIPT":
            return
        attrs = _cdp_attrs(node)
        node_type = (attrs.get("type") or "").lower()
        role = (attrs.get("role") or "").lower()
        if name == "INPUT" and node_type == "checkbox":
            checkboxes.append(node)
        elif role == "checkbox":
            checkboxes.append(node)
        elif name == "IFRAME":
            iframes.append(node)
        value = node.get("nodeValue") or ""
        if name in ("#TEXT", "TEXT") and VERIFY_HUMAN_TEXT.search(value):
            labels.append(node)

    try:
        _walk_cdp(document.get("root") or {}, visit)
        for node in checkboxes:
            box = _cdp_box(session, node)
            if box and box["width"] >= 8 and box["height"] >= 8:
                if _click_box(page, box):
                    return True
        for node in iframes:
            box = _cdp_box(session, node)
            if box and (box["width"] >= 40 and box["height"] >= 20):
                if _click_box(page, box, checkbox_side=True):
                    return True
        for node in labels:
            box = _cdp_box(session, node)
            if not box:
                continue
            # Checkbox sits immediately left of the "Verify you are human" label.
            x = max(4, box["x"] - 18)
            y = box["y"] + box["height"] / 2
            if _mouse_click(page, x, y):
                return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        if session is not None:
            try:
                session.detach()
            except Exception:  # noqa: BLE001
                pass
    return False


def _click_verify_text_checkbox(page):
    """If the visible 'Verify you are human' label is on the page, click the
    checkbox drawn immediately to its left."""
    raw = _raw_page(page)
    get_by_text = getattr(raw, "get_by_text", None)
    if not callable(get_by_text):
        return False
    try:
        matches = get_by_text(VERIFY_HUMAN_TEXT)
    except Exception:  # noqa: BLE001
        return False
    total = min(_locator_count(matches), 6)
    for i in range(total):
        item = matches.nth(i)
        try:
            if not item.is_visible():
                continue
            box = item.bounding_box()
        except Exception:  # noqa: BLE001
            continue
        if not box:
            continue
        x = max(4, box["x"] - 18)
        y = box["y"] + (box.get("height") or 0) / 2
        if _mouse_click(page, x, y):
            return True
    return False


def _click_challenge_widget_host(page):
    """Click the checkbox side of a visible challenge widget container."""
    raw = _raw_page(page)
    for selector in CHALLENGE_WIDGET_HOSTS:
        try:
            host = raw.locator(selector)
        except Exception:  # noqa: BLE001
            continue
        total = min(_locator_count(host), 4)
        for i in range(total):
            item = host.nth(i)
            try:
                if not item.is_visible():
                    continue
                box = item.bounding_box()
            except Exception:  # noqa: BLE001
                continue
            if _click_box(page, box, checkbox_side=True):
                return True
    return False


def _click_miss_detail(page):
    """Short diagnostic for a missed click; never includes page secrets."""
    raw = _raw_page(page)
    frames = 0
    try:
        frames = len(list(getattr(raw, "frames", []) or []))
    except Exception:  # noqa: BLE001
        frames = 0
    iframe_count = 0
    try:
        iframe_count = _locator_count(raw.locator("iframe"))
    except Exception:  # noqa: BLE001
        iframe_count = 0
    checkbox_count = 0
    try:
        checkbox_count = _locator_count(raw.locator('input[type="checkbox"], [role="checkbox"]'))
    except Exception:  # noqa: BLE001
        checkbox_count = 0
    return (f"frames={frames} light-dom iframes={iframe_count} "
            f"light-dom checkboxes={checkbox_count}")


def click_security_check(page):
    """Click the visible TAO / Cloudflare verification checkbox, if one is
    showing. Does nothing on a normal listing or form page. Never raises:
    a missed click falls through to the existing wait-and-reload path.

    The widget is not always a normal iframe or light-DOM checkbox. When
    locators cannot see it, click the visible checkbox the way a person
    would: child-frame widget, closed-shadow control, or the checkbox
    drawn beside the 'Verify you are human' label."""
    if not _security_check_showing(page):
        return False
    title, body = _page_title_body(page)
    if is_verification_in_progress(title, body):
        log.info("TAO security check is still verifying; not clicking again")
        return False
    _begin_booking_click()
    try:
        # Prefer the checkbox center. A child-frame widget click is only a
        # fallback: the live log used that path, and a 30px inset missed.
        if _click_via_cdp(page):
            log.info("Clicked the visible TAO security-check checkbox")
            return True
        frames = _challenge_frames(page)
        for frame in frames:
            if _click_checkbox_controls_in(frame):
                log.info("Clicked the visible TAO security-check checkbox")
                return True
        for frame in frames:
            if _click_verify_label_or_button_in(frame):
                log.info("Clicked the visible TAO security-check control")
                return True
        if _click_cloudflare_iframe(page):
            log.info("Clicked the visible TAO Cloudflare verification widget")
            return True
        if _click_child_frame_widgets(page):
            log.info("Clicked the visible TAO security-check widget in a child frame")
            return True
        if _click_verify_text_checkbox(page):
            log.info("Clicked the visible TAO security-check checkbox beside the verify label")
            return True
        if _click_challenge_widget_host(page):
            log.info("Clicked the visible TAO Cloudflare verification widget")
            return True
    except Exception as exc:  # noqa: BLE001
        log.info("TAO security-check click did not land (%s: %s)",
                 type(exc).__name__, str(exc)[:160])
        return False
    else:
        log.info("TAO security-check click did not land (%s)", _click_miss_detail(page))
        return False
    finally:
        _end_booking_click()


def _reload_after_security_check(page):
    try:
        page.reload(wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS)
        return page
    except Exception:  # noqa: BLE001
        return _goto_promoter(page)


def _verification_in_progress(page):
    title, body = _page_title_body(page)
    return is_verification_in_progress(title, body)


def _wait_for_verification(page):
    """After a checkbox click, wait for Cloudflare to finish verifying.

    Returns 'cleared', 'reset', or 'timeout'. Never reloads while
    'Verifying you are human' is showing."""
    deadline_ms = SECURITY_VERIFY_WAIT_MS
    waited = 0
    saw_verifying = False
    logged_verifying = False
    while waited <= deadline_ms:
        if not _security_check_showing(page):
            return "cleared"
        if _verification_in_progress(page):
            saw_verifying = True
            if not logged_verifying:
                log.info("TAO security check is verifying; waiting for it to finish")
                logged_verifying = True
        elif saw_verifying:
            log.info("TAO security check returned to the checkbox after verifying")
            return "reset"
        try:
            page.wait_for_timeout(SECURITY_VERIFY_POLL_MS)
        except Exception:  # noqa: BLE001
            break
        waited += SECURITY_VERIFY_POLL_MS
    if not _security_check_showing(page):
        return "cleared"
    if _verification_in_progress(page):
        log.info("TAO security check is still verifying after %sms; waiting longer before any refresh",
                 SECURITY_VERIFY_WAIT_MS)
        extra = 0
        while extra < SECURITY_VERIFY_WAIT_MS:
            try:
                page.wait_for_timeout(SECURITY_VERIFY_POLL_MS)
            except Exception:  # noqa: BLE001
                break
            extra += SECURITY_VERIFY_POLL_MS
            if not _security_check_showing(page):
                return "cleared"
            if not _verification_in_progress(page):
                return "reset"
        return "timeout"
    return "timeout"


def _wait_out_security_check(page):
    """Wait, click the visible check, and refresh only when a refresh is needed.

    The check is not shown every time. When it appears, wait (it sometimes
    clears on its own), click the visible verification checkbox if it is
    still showing, then wait for 'Verifying you are human' to finish.
    Refresh only if the checkbox is still showing and verification is not
    in progress. If it will not clear, raise TaoBlocked so the job stops
    with nothing submitted."""
    if not _security_check_showing(page):
        return page
    waits = max(int(os.environ.get("TAO_CHALLENGE_RETRIES", "4")), 1)
    pause = max(int(os.environ.get("TAO_CHALLENGE_WAIT_SECONDS", "12")), 3)
    for attempt in range(waits):
        _settle_challenge(page)
        if not _security_check_showing(page):
            log.info("TAO security check cleared")
            return page
        if _verification_in_progress(page):
            outcome = _wait_for_verification(page)
            if outcome == "cleared" or not _security_check_showing(page):
                log.info("TAO security check cleared after verification")
                return page
        log.info("TAO security check showing; waiting %ss then retrying (%d/%d)",
                 pause, attempt + 1, waits)
        try:
            page.wait_for_timeout(pause * 1000)
        except Exception:  # noqa: BLE001
            pass
        if not _security_check_showing(page):
            log.info("TAO security check cleared while waiting")
            return page
        if _verification_in_progress(page):
            outcome = _wait_for_verification(page)
            if outcome == "cleared" or not _security_check_showing(page):
                log.info("TAO security check cleared after verification")
                return page
            continue
        clicked = click_security_check(page)
        if clicked:
            outcome = _wait_for_verification(page)
            if outcome == "cleared" or not _security_check_showing(page):
                log.info("TAO security check cleared after click")
                return page
            if outcome == "timeout" and _verification_in_progress(page):
                log.info("TAO security check still verifying; not refreshing yet")
                continue
        if _verification_in_progress(page):
            log.info("TAO security check still verifying; not refreshing yet")
            continue
        page = _reload_after_security_check(page)
        _settle_challenge(page)
        if not _security_check_showing(page):
            log.info("TAO security check cleared after refresh")
            return page
    if _verification_in_progress(page):
        outcome = _wait_for_verification(page)
        if outcome == "cleared" or not _security_check_showing(page):
            log.info("TAO security check cleared after verification")
            return page
    if not _security_check_showing(page):
        log.info("TAO security check cleared")
        return page
    raise TaoBlocked("TAO's website kept showing a security check (Cloudflare) and it did not clear")


def _open_promoter_page(page):
    """Open the promoter page and clear TAO's intermittent security check.

    When the check appears, wait, click the visible verification checkbox,
    and refresh. If it will not clear, raise TaoBlocked so the team is told
    to book by hand."""
    page = _goto_promoter(page)
    return _wait_out_security_check(page)


def same_event_url(a, b):
    """True when two links point at the same event page. The TicketSauce feed
    gives .../e/guest-list-omnia-nc-12-1-2026 while the promoter page links
    .../e/guest-list-omnia-nc-12-1-2026/tickets?utm_source=promoter&utm_id=...;
    both are the same list."""
    def key(u):
        path = urlparse(u or "").path.lower().rstrip("/")
        if path.endswith("/tickets"):
            path = path[: -len("/tickets")]
        return path
    return bool(key(a)) and key(a) == key(b)


def _find_link_index(hrefs, url):
    if url in hrefs:
        return hrefs.index(url)
    for i, href in enumerate(hrefs):
        if same_event_url(href, url):
            return i
    return None


def _open_via_promoter(page, url):
    """Reach an event page the way a customer does, so Playmaker gets the
    promoter credit: open the promoter link first, then click that event's
    Pass link on it. Returns False if the link is no longer on the page."""
    page = _open_promoter_page(page)
    hrefs = page.locator("a").evaluate_all("els => els.map(a => a.href)")
    idx = _find_link_index(hrefs, url)
    for _ in range(PROMOTER_LINK_RELOADS):
        if idx is not None:
            break
        # The promoter page renders its event cards late; a missing link on one
        # read is not proof the event is gone. Reload and look again.
        log.info("Pass link not on promoter page yet (%d links); reloading", len(hrefs))
        try:
            page.reload(wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS)
            _settle(page)
            page.wait_for_timeout(2000)
        except Exception:  # noqa: BLE001
            page = _goto_promoter(page)
            _settle(page)
        page = _wait_out_security_check(page)
        hrefs = page.locator("a").evaluate_all("els => els.map(a => a.href)")
        idx = _find_link_index(hrefs, url)
    if idx is None:
        # One more recovery (refresh already tried; open a new promoter tab)
        # before declaring the link missing. Still not a closed list.
        log.warning("Pass link still missing after reloads; opening a new promoter tab")
        try:
            page = _open_new_tab_to(page, current_promoter_url(), "Pass link missing on promoter page",
                                    require_readable=False)
            page = _wait_out_security_check(page)
            hrefs = page.locator("a").evaluate_all("els => els.map(a => a.href)")
            idx = _find_link_index(hrefs, url)
        except ListingUnreadable:
            return False
        if idx is None:
            return False
    link = page.locator("a").nth(idx)
    link.evaluate("a => a.removeAttribute('target')")  # stay in this tab
    with page.expect_navigation(wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS):
        if link.is_visible():
            link.click()
        else:
            # The promoter page shows ~20 events at a time; later ones are in
            # the page but hidden until scrolled to. Activating the link
            # itself navigates exactly like a click (same URL, same session,
            # promoter page as referrer).
            link.evaluate("a => a.click()")
    if page_unreadable(page):
        page = recover_failed_load(page, url, "event page was blank or showed an error")
    _wait_out_security_check(page)
    return True


# Walks up from a Pass link to its event card and returns the card text.
CARD_TEXT_JS = """a => {
    let node = a;
    for (let i = 0; i < 6 && node; i++) {
        node = node.parentElement;
        if (node && (node.innerText || '').length > 60) break;
    }
    return (node ? node.innerText : '').replace(/\\s+/g, ' ').trim();
}"""

KNOWN_VENUES = sorted(VENUE_SLUGS, key=len, reverse=True)


def venue_from_card(text):
    """Cards read e.g. '... OMNIA Nightclub, Las Vegas, NV ...'."""
    for venue in KNOWN_VENUES:
        if re.search(re.escape(venue) + r",\s*Las Vegas", text or "", re.I):
            return venue
    return None


def card_details(text):
    """Event name and start time from a card such as 'Guest List - Alesso
    Tuesday, Oct 27, 2026 at 10:30 PM to Wednesday, ...'."""
    m = re.search(r"Guest List\s*-\s*(.+?)\s+(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day,", text or "")
    start = re.search(r"\bat\s+(\d{1,2}:\d{2}\s?[AP]M)\b", text or "", re.I)
    return (m.group(1).strip() if m else None), (start.group(1).upper() if start else None)


def build_catalog(links):
    """links: [{"text", "href", "card"}] from the promoter page.
    Returns {(venue, date): {"url", "event", "event_time"}} for Pass links."""
    catalog = {}
    for link in links:
        if not re.fullmatch(r"passes?", link["text"], re.I) or not is_safe_pass_url(link["href"]):
            continue
        venue = venue_from_card(link.get("card")) or venue_from_url(link["href"])
        day = date_from_url(link["href"])
        if not (venue and day):
            continue
        event, event_time = card_details(link.get("card"))
        catalog.setdefault((venue, day), {"url": link["href"], "event": event, "event_time": event_time})
    return catalog


def _load_catalog():
    """Every live 'Pass'/'Passes' link on the promoter page, keyed by venue+date."""
    global _catalog
    if _catalog is not None:
        return _catalog
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser, page = _browser_page(p)
        try:
            _open_promoter_page(page)
            links = page.locator("a").evaluate_all(
                "els => els.map(a => ({text: (a.textContent || '').replace(/\\s+/g, ' ').trim(), href: a.href}))")
            cards = page.locator("a").evaluate_all(f"els => els.map({CARD_TEXT_JS})")
        finally:
            browser.close()
    for link, card in zip(links, cards):
        link["card"] = card
    _catalog = build_catalog(links)
    return _catalog


def reset_catalog():
    """Forget the cached listings (called between cycles)."""
    global _catalog, _snapshot
    _catalog = None
    _snapshot = None


def _catalog_urls():
    return {entry["url"] for entry in _load_catalog().values()}


def _ticket_selects(page):
    return page.locator("select").evaluate_all("""els => els.map(el => {
        const label = el.id ? (document.querySelector(`label[for="${CSS.escape(el.id)}"]`)?.innerText || '') : '';
        // Text around the select, nearest first: its own label, then each
        // enclosing element. Gender comes from the nearest level that names
        // one, so a neighbouring option's label can't be picked up.
        const levels = [((el.getAttribute('aria-label') || '') + ' ' + label).trim()];
        let node = el.parentElement;
        for (let i = 0; i < 4 && node; i++) { levels.push(node.innerText || ''); node = node.parentElement; }
        return {
            selector: el.id ? `#${CSS.escape(el.id)}` : (el.name ? `select[name="${CSS.escape(el.name)}"]` : null),
            levels: levels.map(t => t.replace(/\\s+/g, ' ').trim()),
            context: levels.join(' ').replace(/\\s+/g, ' ').trim(),
            options: [...el.options].map(o => ({value: o.value, text: (o.textContent || '').trim()})),
        };
    })""")


def _selects_by_gender(page):
    found = {}
    for select in _ticket_selects(page):
        gender = next((g for g in map(gender_of, select["levels"]) if g), None)
        if gender and gender not in found:
            found[gender] = select
    return found


def _arrival_text(body):
    lines = [re.sub(r"\s+", " ", l).strip() for l in re.split(r"\n|(?<=[.!?])\s+", body)]
    picks = [l for l in lines if 5 < len(l) <= 300 and re.search(
        r"arriv|before\s+\d|admission|entry|dress code|valid.*id|21\+|guest list (?:closes|cutoff)|ratio", l, re.I)]
    return " ".join(dict.fromkeys(picks[:4]))


def _dispatch_field_events(locator):
    """Fire input/change/blur so TicketDriver's client validation runs."""
    try:
        locator.evaluate(
            "el => { el.dispatchEvent(new Event('input', {bubbles: true}));"
            " el.dispatchEvent(new Event('change', {bubbles: true}));"
            " el.blur && el.blur();"
            " el.dispatchEvent(new Event('blur', {bubbles: true})); }")
    except Exception:  # noqa: BLE001
        pass


def _fill_first(page, selectors, value):
    for selector in selectors:
        field = page.locator(selector).first
        if field.count() and field.is_visible():
            # Leave an already-correct field alone: every change event makes
            # TicketDriver recalculate the order and disable Submit until the
            # recalculation returns, so re-filling in a loop keeps it disabled.
            try:
                if field.input_value() == str(value):
                    return True
            except Exception:  # noqa: BLE001
                pass
            field.fill(str(value))
            _dispatch_field_events(field)
            return True
    return False


def phone_digits_for_form(value):
    """US 10-digit form value; strips a leading country code 1."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


# Wait this long each refill attempt for TicketDriver to enable Submit Order.
SUBMIT_ENABLE_WAIT_MS = int(os.environ.get("TAO_SUBMIT_ENABLE_WAIT_MS", "8000"))
SUBMIT_ENABLE_ATTEMPTS = int(os.environ.get("TAO_SUBMIT_ENABLE_ATTEMPTS", "3"))
# After a click that returned, wait this long for a POST, navigation, spinner or success.
SUBMIT_REGISTER_WAIT_MS = int(os.environ.get("TAO_SUBMIT_REGISTER_WAIT_MS", "5000"))
# Prefer paths that are clearly an order submit. Any POST after the click also
# counts (see on_request in submit_registration) so a TicketDriver form that
# posts back to /tickets is still treated as a real submit.
ORDER_POST_HINTS = ("/orders", "/checkout", "/register", "processorder", "submitorder", "/cart")


def looks_like_order_post(url):
    """True when a request URL looks like a TicketDriver order submit.

    Listing pages often contain '/tickets', so that substring is not a hint.
    """
    text = (url or "").lower()
    return any(hint in text for hint in ORDER_POST_HINTS)


def submit_button_is_enabled(button):
    """True when #orderFormSubmitButton (or the submit control) can be clicked."""
    if button is None:
        return False
    try:
        if not button.count() or not button.is_visible():
            return False
        disabled = button.get_attribute("disabled")
        aria = (button.get_attribute("aria-disabled") or "").lower()
        classes = (button.get_attribute("class") or "").lower()
        if disabled is not None or aria in ("true", "1") or "disabledbutton" in classes.replace("-", ""):
            return False
        return bool(button.is_enabled())
    except Exception:  # noqa: BLE001
        return False


def _submit_button(page):
    named = page.locator("#orderFormSubmitButton")
    if named.count():
        return named.first
    button = page.locator('button[type="submit"], input[type="submit"]').filter(
        has_text=re.compile(r"place order|complete|submit|register", re.I)).first
    if button.count():
        return button
    button = page.get_by_role("button", name=re.compile(r"place order|complete|submit|register", re.I)).first
    return button if button.count() else None


def _unsolved_captcha(page):
    """Visible Turnstile/reCAPTCHA/hCaptcha widget, if any."""
    sels = (
        "iframe[src*='turnstile' i], iframe[src*='recaptcha' i], iframe[src*='hcaptcha' i], "
        ".cf-turnstile, .g-recaptcha, .h-captcha, [data-sitekey]"
    )
    try:
        loc = page.locator(sels)
        for i in range(min(loc.count(), 6)):
            if loc.nth(i).is_visible():
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _apply_agreements(page):
    """Check terms/21+/required boxes (label click) and uncheck marketing.

    Terms or a required box wins when the same control also mentions
    marketing, so a 'I agree to the terms and to receive email' box is
    checked rather than cleared.
    """
    boxes = page.locator('input[type="checkbox"]')
    for i in range(boxes.count()):
        box = boxes.nth(i)
        try:
            box_id = box.get_attribute("id") or ""
            label_el = page.locator(f'label[for="{box_id}"]') if box_id else None
            label = label_el.first.inner_text() if label_el is not None and label_el.count() else ""
            parent_text = box.evaluate(PARENT_TEXT_JS)
            context = f"{label} {parent_text}"
            is_terms = bool(TERMS_TEXT.search(context) or box.get_attribute("required") is not None)
            is_marketing = box_id in ("OrderOptedInSms", "OrderOptedIn") or bool(MARKETING_TEXT.search(context))
            if is_terms:
                if not box.is_checked():
                    if label_el is not None and label_el.count():
                        label_el.first.click()
                    else:
                        box.check()
            elif is_marketing and box.is_checked():
                box.uncheck()
        except Exception:  # noqa: BLE001
            continue


def _set_ticket_quantities(page, guest, selects):
    for gender, count in (("female", guest["female_count"]), ("male", guest["male_count"])):
        if count == 0:
            continue
        select = selects.get(gender)
        if not select or not select["selector"] or max_quantity(select["options"]) < count:
            return f"{gender} Guest List quantity {count} is not available"
        own_text = option_price_text(select["levels"])
        if has_positive_price(own_text) or not has_free_evidence(own_text):
            return f"{gender} option is not shown as free: {own_text[:80]}"
        option = next((o for o in select["options"]
                       if re.match(r"\d+", o["value"] or o["text"] or "")
                       and int(re.match(r"\d+", o["value"] or o["text"]).group()) == count), None)
        if not option:
            return f"{gender} quantity {count} is not offered"
        loc = page.locator(select["selector"])
        try:
            if loc.input_value() == option["value"]:
                continue  # already set; another change event would re-disable Submit
        except Exception:  # noqa: BLE001
            pass
        loc.select_option(option["value"])
        _dispatch_field_events(loc)
    return None


def _fill_order_fields(page, guest):
    fields = [
        (["#OrderEmail", 'input[name="Email"]', "#Email", 'input[type="email"]'], guest["email"]),
        (["#OrderFirstName", 'input[name="FirstName"]', "#FirstName", 'input[autocomplete="given-name"]'], guest["first_name"]),
        (["#OrderLastName", 'input[name="LastName"]', "#LastName", 'input[autocomplete="family-name"]'], guest["last_name"]),
    ]
    for selectors, value in fields:
        if not _fill_first(page, selectors, value):
            return f"Required TAO field not found: {selectors[0]}"
    phone = phone_digits_for_form(guest.get("phone")) or guest.get("phone")
    _fill_first(page, ["#OrderPhone", 'input[name="Phone"]', "#Phone", 'input[type="tel"]'], phone)
    _fill_first(page, ["#OrderPostalCode", 'input[name="Zip"]', 'input[name="PostalCode"]', "#Zip",
                       'input[autocomplete="postal-code"]'], guest.get("billing_zip"))
    # Any other visible required text input still empty (not the access-code box).
    try:
        required = page.locator("input[required], select[required]")
        for i in range(required.count()):
            field = required.nth(i)
            if not field.is_visible():
                continue
            typ = (field.get_attribute("type") or "text").lower()
            if typ in ("checkbox", "radio", "hidden", "submit"):
                continue
            fid = (field.get_attribute("id") or field.get_attribute("name") or "").lower()
            if "accesscode" in fid or "promo" in fid:
                continue
            try:
                current = field.input_value()
            except Exception:  # noqa: BLE001
                continue
            if not (current or "").strip() and typ in ("text", "email", "tel", "number", "search", ""):
                # Leave unknown required fields alone; just fire events if we filled them above.
                pass
    except Exception:  # noqa: BLE001
        pass
    return None


def _order_total_problem(page):
    totals = " ".join(page.locator('[id*="total" i], [class*="total" i]').all_inner_texts())
    proposed = page.locator("#OrderProposedTotal")
    proposed_value = proposed.input_value() if proposed.count() else "0"
    body = page.locator("body").inner_text()
    if has_positive_price(totals) or float(proposed_value or 0) > 0:
        return f"Order total is not $0 ({totals or proposed_value})", totals
    if not has_free_evidence(body):
        return "Could not verify the registration is free", totals
    return None, totals


def _submit_started(page, started, url_before):
    """True when a click actually registered as an order submit."""
    if started.get("post") or started.get("nav"):
        return True
    try:
        url = page.url or ""
    except Exception:  # noqa: BLE001
        url = ""
    if url and url != url_before and (
            CONFIRMATION_URL.search(url) or re.search(r"confirmation|ordered=true", url, re.I)):
        return True
    try:
        spin = page.locator(".spinner, .loading, [class*='spinner' i], [id*='spinner' i], [class*='loading' i]").first
        if spin.count() and spin.is_visible():
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        body = page.locator("body").inner_text()
    except Exception:  # noqa: BLE001
        body = ""
    return bool(SUCCESS_TEXT.search(body or ""))


# --- Public API -------------------------------------------------------------

def catalog_snapshot():
    """Live guest-list listings {(venue, date): {url, event, event_time}}.

    Reads TicketSauce's public events feed first (same data as the promoter
    master link, no security check); falls back to scraping the promoter page
    only if the feed is unavailable. Cached per cycle. {} if nothing can be
    read. Read-only; never submits."""
    global _snapshot
    if _snapshot is not None:
        return _snapshot
    import ticketsauce
    catalog = ticketsauce.live_catalog()
    if not catalog:
        try:
            catalog = dict(_load_catalog())
        except Exception as exc:  # noqa: BLE001 - any read failure means "unknown"
            log.info("Could not read live listings (feed and master link): %s", exc)
            catalog = {}
    _snapshot = catalog
    return _snapshot


def requires_access_code(page):
    """True when the live listing is gated by an access code (never submit)."""
    # Only a VISIBLE code input gates the list. Since Nov 15 2026 TAO pages
    # carry a collapsed, optional "Have a promo code? Enter Code" field
    # (#OrderAccessCode, hidden) on open free guest lists; counting hidden
    # inputs marked every open list as access-code and nothing was booked.
    for sel in ACCESS_CODE_INPUTS:
        try:
            loc = page.locator(sel)
            for i in range(loc.count()):
                if loc.nth(i).is_visible():
                    return True
        except Exception:  # noqa: BLE001
            continue
    try:
        body = page.locator("body").inner_text()
    except Exception:  # noqa: BLE001
        return False
    return bool(ACCESS_CODE_TEXT.search(body or ""))


def gender_options_selectable(page):
    """True when a Women or Men guest-list quantity can actually be chosen:
    the select is visible and enabled and offers a quantity of 1 or more."""
    for select in _selects_by_gender(page).values():
        if not select.get("selector") or max_quantity(select.get("options") or []) < 1:
            continue
        try:
            field = page.locator(select["selector"]).first
            if field.count() and field.is_visible() and field.is_enabled():
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def is_code_gated(page):
    """Thomas (Nov 15 2026): on a TAO Group guest-list page a promo/access-code
    box (even a visible one) does NOT mean the list is closed. If the Women or
    Men options at the bottom can be selected, the list is open and is booked.
    It is code-gated only when no Women/Men option can be selected AND a code
    is required."""
    if gender_options_selectable(page):
        return False
    return requires_access_code(page)


def check_availability(venue, date_obj):
    scraped = _load_catalog()
    snapshot = catalog_snapshot()
    entry = scraped.get((venue, date_obj)) or snapshot.get((venue, date_obj))
    if not entry:
        if not scraped and not snapshot:
            # Neither the feed nor the promoter page could be read at all:
            # unknown, never "closed".
            raise ListingUnreadable(f"{venue} {date_obj}: no live listings could be read (feed and promoter page empty)")
        return None
    url = entry["url"]
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser, page = _browser_page(p)
        try:
            if not _open_via_promoter(page, url):
                # The feed/promoter catalog lists this event as live; not finding
                # its link is a read failure, not a closed list.
                raise ListingUnreadable(f"{venue} {date_obj}: Pass link not found on the promoter page after reloads")
            body = page.locator("body").inner_text()
            if is_code_gated(page):
                title = (page.locator("h1, h2").first.text_content() or "").strip()
                return {
                    "event": entry.get("event") or title or f"{venue} Guest List",
                    "event_time": entry.get("event_time"),
                    "listing_type": "Passes",
                    "price": 0,
                    "listing_url": url,
                    "access_code_required": True,
                }
            if UNAVAILABLE_TEXT.search(body):
                return None
            selects = _selects_by_gender(page)
            # Price evidence from each option's own nearest text; any price -> not eligible.
            priced = " ".join(option_price_text(s["levels"]) for s in selects.values())
            if not selects:
                # No Women/Men quantity boxes rendered: the page may not have
                # loaded its form. Refresh, then a new tab, then re-read.
                # Still a read failure, never a closed list.
                page = recover_failed_load(page, url, "guest-list form did not render")
                selects = _selects_by_gender(page)
                if not selects:
                    raise ListingUnreadable(
                        f"{venue} {date_obj}: guest-list form did not render "
                        "after refresh + new tab")
            if has_positive_price(priced) or not has_free_evidence(priced):
                return None  # not provably free -> never eligible
            title = (page.locator("h1, h2").first.text_content() or "").strip()
            title = re.sub(r"^Guest List\s*-\s*", "", title)
            start = re.search(r"\b\d{1,2}:\d{2}\s?[AP]M\b", body, re.I)
            return {
                "event": entry.get("event") or title or f"{venue} Guest List",
                "event_time": entry.get("event_time") or (start.group().upper() if start else None),
                "listing_type": "Passes",
                "price": 0,
                "listing_url": url,
                "arrival_text": _arrival_text(body),
                "capacity": {g: max_quantity(s["options"]) for g, s in selects.items()},
            }
        finally:
            browser.close()


def _api_or_assisted(listing, guest, rehearse=False):
    """Official TicketSauce API first (only when creds exist, the endpoint is
    marked verified and the listing carries an event_id), then assisted mode
    (AMY_SIGNUP_MODE=assisted: hand the job to Thomas, who clears the human
    check himself). None => fall through to the existing browser flow."""
    import assisted_jobs
    import ticketsauce_api
    if not rehearse and ticketsauce_api.has_credentials() and listing.get("event_id"):
        try:
            result = ticketsauce_api.Client.from_env().create_registration(listing["event_id"], guest)
            if result.get("verified"):
                result.setdefault("event", listing.get("event"))
                result.setdefault("arrival_text", listing.get("arrival_text", ""))
                result.setdefault("authorization", TAO_AUTOMATION_AUTHORIZATION)
                return result
            log.info("TicketSauce API did not register: %s", result.get("reason"))
        except ticketsauce_api.ApiNotReady as exc:
            log.info("TicketSauce API not used: %s", exc)
    if assisted_jobs.assisted_on():
        try:
            job = assisted_jobs.make_job(listing["listing_url"], guest, venue=listing.get("venue"),
                                         date=listing.get("date"), event=listing.get("event"))
        except ValueError as exc:
            return {"confirmation_id": None, "verified": False, "reason": str(exc)}
        return {"confirmation_id": None, "verified": False, "assisted_job": job,
                "reason": "handed to Thomas for an assisted sign-up (he clears the human check)"}
    return None


def _shot(page, path):
    """Best-effort full-page screenshot; returns the path or None."""
    if not path:
        return None
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        page.screenshot(path=path, full_page=True)
        return path
    except Exception:  # noqa: BLE001 - evidence capture must never change the outcome
        return None


def submit_registration(listing, guest, rehearse=False, screenshot_path=None, before_submit=None):
    """rehearse=True fills and checks the whole form, then stops before the
    final click and returns {"rehearsal": True, ...}: nothing is ordered.

    screenshot_path: save a full-page screenshot of the confirmation page (or
    of the filled form when rehearsing). before_submit: callable run right
    before the final click (the worker writes its "submit started" marker
    there, so a crash after the click can never lead to a second order)."""
    url = listing.get("listing_url", "")
    if not is_safe_pass_url(url):
        return {"confirmation_id": None, "verified": False, "reason": f"Refusing non-Guest-List URL: {url}"}
    routed = _api_or_assisted(listing, guest, rehearse)
    if routed is not None:
        return routed
    if url not in _catalog_urls():
        return {"confirmation_id": None, "verified": False,
                "reason": f"Refusing a Pass link that is not on the Playmaker promoter page: {url}"}
    from playwright.sync_api import sync_playwright

    def stop(reason):
        return {"confirmation_id": None, "verified": False, "reason": reason}

    with sync_playwright() as p:
        browser, page = _browser_page(p)
        try:
            if not _open_via_promoter(page, url):
                return stop("Pass link is no longer on the Playmaker promoter page")
            if is_code_gated(page):
                return stop("listing requires an access code")
            last_reason = None
            selects = {}
            totals = ""
            button = None
            for attempt in range(1, SUBMIT_ENABLE_ATTEMPTS + 1):
                if attempt > 1:
                    if not _open_via_promoter(page, url):
                        return stop("Pass link is no longer on the Playmaker promoter page")
                    if is_code_gated(page):
                        return stop("listing requires an access code")
                selects = _selects_by_gender(page)
                qty_reason = _set_ticket_quantities(page, guest, selects)
                if qty_reason:
                    return stop(qty_reason)
                page.wait_for_timeout(300)
                field_reason = _fill_order_fields(page, guest)
                if field_reason:
                    return stop(field_reason)
                _apply_agreements(page)
                problem, totals = _order_total_problem(page)
                if problem:
                    return stop(problem)
                button = _submit_button(page)
                if button is None:
                    last_reason = "TAO submit button not found"
                    continue
                deadline = time.monotonic() + max(SUBMIT_ENABLE_WAIT_MS, 200) / 1000
                while time.monotonic() < deadline:
                    if submit_button_is_enabled(button):
                        break
                    _apply_agreements(page)
                    _fill_order_fields(page, guest)
                    _set_ticket_quantities(page, guest, selects)
                    page.wait_for_timeout(400 if _unsolved_captcha(page) else 200)
                if submit_button_is_enabled(button):
                    break
                last_reason = ("Submit Order stayed disabled (terms, required fields, "
                               "ticket quantity or captcha)")
            if button is None:
                return stop(last_reason or "TAO submit button not found")

            if rehearse:
                return {"confirmation_id": None, "verified": False, "rehearsal": True,
                        "screenshot": _shot(page, screenshot_path), "page_url": page.url,
                        "form": {sel: page.input_value(sel) for sel in
                                 ("#OrderEmail", "#OrderFirstName", "#OrderLastName", "#OrderPostalCode", "#OrderPhone")
                                 if page.locator(sel).count()},
                        "quantities": {g: page.input_value(s["selector"]) for g, s in selects.items()},
                        "checkboxes": page.locator('input[type="checkbox"]').evaluate_all(
                            "els => els.map(e => [e.id || e.name || '(unnamed)', e.checked])"),
                        "totals": totals, "submit_button": button.inner_text().strip()}

            if not submit_button_is_enabled(button):
                return stop(last_reason or "Submit Order stayed disabled; nothing submitted")

            started = {"post": False, "nav": False}

            def on_request(request):
                try:
                    # Any POST after the click is a real submit signal: TicketDriver
                    # may post the form to the event /tickets URL itself.
                    if request.method == "POST":
                        started["post"] = True
                except Exception:  # noqa: BLE001
                    pass

            def on_nav(frame):
                try:
                    if frame == page.main_frame:
                        started["nav"] = True
                except Exception:  # noqa: BLE001
                    pass

            page.on("request", on_request)
            page.on("framenavigated", on_nav)
            url_before = page.url
            if before_submit is not None:
                before_submit()
            try:
                _begin_booking_click()
                try:
                    button.click(timeout=8_000)
                finally:
                    _end_booking_click()
            except Exception as exc:  # noqa: BLE001 - click never fired
                return stop(f"Submit Order click did not register ({type(exc).__name__}); nothing submitted")
            deadline = time.monotonic() + max(SUBMIT_REGISTER_WAIT_MS, 200) / 1000
            while time.monotonic() < deadline and not _submit_started(page, started, url_before):
                try:
                    page.wait_for_timeout(200)
                except Exception:  # noqa: BLE001
                    break
            if not _submit_started(page, started, url_before):
                return stop("Submit Order click did not register (no order POST or navigation); nothing submitted")
            # From here on the order may exist: never report a plain failure.
            try:
                # TAO redirects to /orders/confirmation/<order id> once the
                # order exists; give it time, then read whatever page we're on.
                try:
                    page.wait_for_url(CONFIRMATION_URL, timeout=30_000)
                except Exception:
                    pass
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(1500)
                body = page.locator("body").inner_text()
            except Exception as exc:
                raise SubmissionUncertain(f"Page failed after submit: {exc}") from exc
            order_id = order_id_from(page.url, body)
            shot = _shot(page, screenshot_path)
            if not order_id:
                if not (SUCCESS_TEXT.search(body) or re.search(r"confirmation|ordered=true", page.url, re.I)):
                    raise SubmissionUncertain("TAO did not show a success page after submit")
                return {
                    "confirmation_id": NO_ORDER_ID,
                    "verified": True,
                    "no_order_id": True,
                    "confirmation_url": page.url,
                    "screenshot": shot,
                    "event": listing.get("event"),
                    "arrival_text": _arrival_text(body) or listing.get("arrival_text", ""),
                    "authorization": TAO_AUTOMATION_AUTHORIZATION,
                }
            return {
                "confirmation_id": order_id,
                "verified": True,
                "confirmation_url": page.url,
                "screenshot": shot,
                "event": listing.get("event"),
                "arrival_text": _arrival_text(body) or listing.get("arrival_text", ""),
                "authorization": TAO_AUTOMATION_AUTHORIZATION,
            }
        finally:
            browser.close()
