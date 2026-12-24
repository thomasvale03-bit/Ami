"""LIV Nightclub and LIV Beach book on Speakeasy Manager (FOOTFALL LLC).

XS Nightclub, Encore Beach Club and Encore Beach Club At Night stay on urvenue.
Nothing is submitted before Save Guest List. A save we cannot confirm raises
SubmissionUncertain and is not retried.
"""
import inspect
import json
import re
from datetime import date

import pytest

import booking_worker as bw
import speakeasy
from config import rules
from tests.test_booking_worker import NOW, FakeTao, isolated, make, raw  # noqa: F401
from tests.test_urvenue import FakeUrvenue

GUEST = {"first_name": "Mock", "last_name": "Guest", "email": "guest@example.invalid",
         "male_count": 1, "female_count": 2}
NIGHT = {
    "code": "EVE-48QCDT", "name": "Knolldoll", "date": "2026-12-13",
    "start": "10:30 PM", "end": "4:00 AM", "venue": "LIV Las Vegas",
    "status": "", "tab": "active", "night": True,
    "event_id": "5768a63a-4472-428e-942c-2e500cdb148b",
    "url": "https://manager.spkeasy.com/event-detail/EVE-48QCDT?isMode=View",
}
DAY = {
    "code": "EVE-DAY01", "name": "Pool Party", "date": "2026-12-13",
    "start": "11:00 AM", "end": "6:00 PM", "venue": "LIV Las Vegas",
    "status": "", "tab": "active", "night": False,
}


@pytest.fixture(autouse=True)
def speakeasy_creds(monkeypatch):
    monkeypatch.setenv("SPEAKEASY_EMAIL", "liv@example.invalid")
    monkeypatch.setenv("SPEAKEASY_PASSWORD", "x")
    monkeypatch.setenv("URVENUE_PASSWORD", "x")
    monkeypatch.setenv("URVENUE_API_DISABLE", "true")
    monkeypatch.delenv("AMYI_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("SPEAKEASY_LOGIN_URL", raising=False)


class FakeSpeakeasy:
    def __init__(self, outcomes=None):
        self.outcomes = outcomes or {}
        self.adds = []
        self.calls = []

    def add(self, venue, night, guest, *, ref, rehearse, screenshot_path, before_submit):
        day = night.isoformat() if hasattr(night, "isoformat") else str(night)[:10]
        self.calls.append({"venue": venue, "night": day, "rehearse": rehearse,
                           "male": int(guest.get("male_count") or 0),
                           "female": int(guest.get("female_count") or 0)})
        out = self.outcomes.get((venue, day), "ok")
        if out == "notposted":
            raise speakeasy.NotPosted("no event")
        if out == "closed":
            raise speakeasy.NotOpen("Closed", "Knolldoll")
        if out == "error":
            raise speakeasy.SpeakeasyError("Add new missing")
        if rehearse:
            return {"rehearsal": True, "form_filled": True, "saved": False, "event": "Knolldoll",
                    "org": "FOOTFALL LLC"}
        before_submit()
        self.adds.append((venue, day))
        if out == "uncertain":
            raise speakeasy.SubmissionUncertain("row not visible")
        return {"verified": True, "confirmation_id": speakeasy.confirmation_ref(ref, venue, day),
                "row": "Mock Guest", "event": "Knolldoll", "event_time": "10:30 PM",
                "page_url": f"https://manager.spkeasy.com/guest-details?date={day}",
                "org": "FOOTFALL LLC"}


def _worker(tmp_path, spk=None, uv=None, tao=None):
    uv = uv or FakeUrvenue()
    spk = spk or FakeSpeakeasy()
    s, api, worker = make(tmp_path, tao=tao or FakeTao(), urvenue=uv, speakeasy=spk)
    return s, api, worker, uv, spk


class _Counter:
    def __init__(self, value=0):
        self.value = value
        self.presses = []

    def read(self):
        return self.value

    def press(self, action):
        self.presses.append(action)
        self.value += 1 if action == "+" else -1


class _SumTotal:
    def __init__(self, men, women):
        self.men, self.women = men, women
        self.presses = []

    def read(self):
        return self.men.value + self.women.value

    def press(self, action):
        self.presses.append(action)


def _matches(name, text):
    if name is None:
        return False
    if hasattr(name, "search"):
        return bool(name.search(text or ""))
    return str(name).strip().lower() == (text or "").strip().lower()


# Live popup row: initials, the org, and the Subpromoter label. Not an exact name.
LIVE_FOOTFALL_OPTION = "FO\nFOOTFALL LLC\nSubpromoter"


def _is_button_combobox(sel):
    text = str(sel or "").lower().replace('"', "'")
    return "button" in text and "combobox" in text and "input" not in text


class _ComboItem:
    """One button[role=combobox]. The mobile twin is visible to Playwright and off-screen."""

    def __init__(self, page, index):
        self.page, self.index = page, index

    def _spec(self):
        return self.page.combos[self.index]

    def bounding_box(self):
        spec = self._spec()
        return {"x": spec["x"], "y": 8, "width": spec["width"], "height": 36}

    def evaluate(self, script):
        return bool(self._spec().get("mobile"))

    def is_visible(self):
        return True

    def inner_text(self):
        return self.page.org

    def click(self):
        self.page.clicks.append(f"combobox-{self.index}")
        spec = self._spec()
        if spec.get("mobile") or spec["x"] < 0:
            self.page.clicked_offscreen = True
            return
        self.page.menu_open = True


class _SwitcherLoc:
    def __init__(self, page, role, name=None):
        self.page, self.role, self.name = page, role, name

    def count(self):
        if self.role == "locator":
            sel = str(self.name or "")
            if _is_button_combobox(sel):
                return len(self.page.combos) if self.page.combobox else 0
            if "input" in sel.lower() and "combobox" in sel.lower():
                # The open popup's search box. Never the sidebar switcher.
                return 1 if self.page.menu_open else 0
            return 0
        if self.role == "button":
            # Live switcher is role=combobox, so a plain button search misses it.
            if self.page.combobox or self.page.menu_open:
                return 0
            return 1 if _matches(self.name, self.page.org) else 0
        if self.page.menu_open and self.role == "option":
            return 1 if _matches(self.name, LIVE_FOOTFALL_OPTION) else 0
        if self.page.menu_open and self.role in ("menuitem", "text"):
            return 1 if _matches(self.name, LIVE_FOOTFALL_OPTION) else 0
        return 0

    def nth(self, index):
        if self.role == "locator" and _is_button_combobox(self.name):
            return _ComboItem(self.page, index)
        return self

    @property
    def first(self):
        return self.nth(0)

    def is_visible(self):
        return self.count() > 0

    def inner_text(self):
        return self.page.org

    def wait_for(self, state="visible", timeout=None):
        self.page.option_wait = timeout
        if self.count() <= 0:
            raise TimeoutError("option not visible")

    def click(self):
        label = str(self.name) if self.role == "locator" else self.role
        self.page.clicks.append(label)
        if self.role == "locator" and _is_button_combobox(self.name) and not self.page.menu_open:
            self.page.menu_open = True
            return
        if self.role == "button" and not self.page.combobox and not self.page.menu_open:
            self.page.menu_open = True
            return
        if self.page.menu_open and self.role in ("option", "menuitem", "text"):
            self.page.menu_open = False
            if self.page.stick:
                self.page.org = speakeasy.FOOTFALL_ORG


class SwitcherPage:
    """Live sidebar: on-screen <button role="combobox"> plus an off-screen mobile twin.

    While the popup is open an <input role="combobox"> search box also exists.
    """

    def __init__(self, org="Drais After Hours", stick=True, combobox=True, combos=None):
        self.org, self.stick, self.combobox = org, stick, combobox
        self.combos = combos if combos is not None else [{"x": 16, "width": 220, "mobile": False}]
        self.menu_open = False
        self.clicks = []
        self.option_wait = None
        self.clicked_offscreen = False

    def locator(self, sel):
        return _SwitcherLoc(self, "locator", sel)

    def get_by_role(self, role, name=None):
        return _SwitcherLoc(self, role, name)

    def get_by_text(self, text, exact=False):
        return _SwitcherLoc(self, "text", text)

    def wait_for_timeout(self, ms):
        pass


class _FlowLoc:
    def __init__(self, page, role, name=None):
        self.page, self.role, self.name = page, role, name

    def _label(self):
        if hasattr(self.name, "pattern"):
            return self.name.pattern
        return "" if self.name is None else str(self.name)

    def count(self):
        label = self._label()
        if self.role == "button" and "Add new" in label:
            return 1
        if self.role == "dialog":
            return 1
        if self.role == "button" and ("Save Guest List" in label or "Cancel" in label):
            return 1
        return 0

    def nth(self, index):
        return self

    @property
    def first(self):
        return self

    def is_visible(self):
        return self.count() > 0

    def click(self):
        label = self._label()
        self.page.clicks.append(label)
        if "Save Guest List" in label:
            self.page.saved = True
            if self.page.confirm:
                self.page.body += "\nMock Guest\nTotal 4\n"

    def wait_for(self, timeout=None):
        pass

    def get_by_role(self, role, name=None):
        return _FlowLoc(self.page, role, name)

    def inner_text(self):
        if self.role == "dialog":
            return "Add Guest – Create a guest for Sunday, December 13, 2026."
        return self.page.body


class _Body:
    def __init__(self, page):
        self.page = page

    def inner_text(self):
        return self.page.body

    def count(self):
        return 1


class FlowPage:
    def __init__(self, confirm=False, body=None):
        self.confirm = confirm
        self.clicks = []
        self.saved = False
        self.url = "https://manager.spkeasy.com/guest-details?date=2026-12-13&eventId=abc"
        self.body = body if body is not None else "Name Guests\nMale 1\nFemale 2\nUnisex 0\nTotal 3\n"

    def locator(self, sel):
        return _Body(self)

    def get_by_role(self, role, name=None):
        return _FlowLoc(self, role, name)

    def wait_for_timeout(self, ms):
        pass

    def goto(self, url, wait_until=None):
        self.url = url

    def screenshot(self, path=None, full_page=False):
        return None


def _ready(monkeypatch, page, events):
    monkeypatch.setattr(speakeasy, "ensure_footfall", lambda p, org=None: speakeasy.FOOTFALL_ORG)
    monkeypatch.setattr(speakeasy, "load_events", lambda p, night=None, venue=None: events)
    monkeypatch.setattr(speakeasy, "open_guest_list", lambda p, event, night: page.url)


# --- urls, routing, venue config --------------------------------------------

def test_default_login_url_and_override(monkeypatch):
    assert speakeasy.DEFAULT_LOGIN_URL == "https://manager.spkeasy.com/login"
    assert "manager.speakeasygo.com" not in speakeasy.DEFAULT_LOGIN_URL
    assert "manager.speakeasygo.com" not in speakeasy.DEFAULT_EVENT_MANAGER_URL
    assert "manager.speakeasygo.com" not in bw.DraisBooker.LIST_URL
    assert speakeasy.login_url() == speakeasy.DEFAULT_LOGIN_URL
    monkeypatch.setenv("SPEAKEASY_LOGIN_URL", "https://example.test/login")
    assert speakeasy.login_url() == "https://example.test/login"


def test_liv_routes_to_speakeasy_and_xs_encore_stay_on_urvenue():
    import config.venues as venue_cfg
    venue_cfg._data.cache_clear()
    for name in ("LIV Nightclub", "LIV", "LIV Beach", "LIV Dayclub", "liv beach"):
        assert rules.is_speakeasy_liv(name), name
        assert not rules.is_urvenue(name), name
    assert rules.is_speakeasy_liv("LIV Dayclub")
    assert rules.normalize_venue_name("LIV Dayclub") == "LIV Beach"
    for name in ("XS Nightclub", "XS", "Encore Beach Club", "EBC",
                 "Encore Beach Club At Night", "Encore Beach Club Night"):
        assert rules.is_urvenue(name), name
        assert not rules.is_speakeasy_liv(name), name
    assert "LIV Nightclub" not in rules.URVENUE_VENUES
    assert "LIV Beach" not in rules.URVENUE_VENUES
    assert rules.URVENUE_VENUES == {"XS Nightclub", "Encore Beach Club", "Encore Beach Club At Night"}
    assert rules.URVENUE_NIGHTCLUBS == {"XS Nightclub"}
    assert rules.SPEAKEASY_LIV_NIGHTCLUBS == {"LIV Nightclub"}
    assert rules.is_nightclub("LIV Nightclub") and rules.is_nightclub("XS Nightclub")
    assert not rules.is_nightclub("LIV Beach")
    assert venue_cfg.provider_for("LIV Nightclub") == "speakeasy"
    assert venue_cfg.provider_for("LIV Beach") == "speakeasy"
    assert venue_cfg.provider_for("LIV Dayclub") == "speakeasy"
    assert venue_cfg.provider_for("XS Nightclub") == "urvenue"
    assert venue_cfg.provider_for("Encore Beach Club") == "urvenue"
    assert venue_cfg.provider_for("Encore Beach Club At Night") == "urvenue"


def test_probe_args_join_liv_venue_and_date():
    assert speakeasy.parse_probe_args(["LIV", "Nightclub", "2026-12-13"]) == ("2026-12-13", "LIV Nightclub")
    assert speakeasy.parse_probe_args(["2026-12-13"]) == ("2026-12-13", None)
    assert speakeasy.parse_probe_args(["LIV Beach"]) == (None, "LIV Beach")
    assert speakeasy.parse_probe_args([]) == (None, None)


# --- event choice, party size, org switch -----------------------------------

def test_parse_and_choose_day_versus_night():
    text = "Knolldoll\nSun, Dec 13, 2026\n10:30 PM – 4:00 AM PST\nLIV Las Vegas\nEVE-48QCDT\n"
    card = speakeasy.parse_event_card(text, "/event-detail/EVE-48QCDT?isMode=View")
    assert card["code"] == "EVE-48QCDT" and card["name"] == "Knolldoll"
    assert card["date"] == "2026-12-13" and card["night"] is True
    assert card["venue"] == "LIV Las Vegas"
    assert card["url"].startswith("https://manager.spkeasy.com/event-detail/")
    day_text = "Pool Party\nSun, Dec 13, 2026\n11:00 AM – 6:00 PM\nLIV Las Vegas\nEVE-DAY01\n"
    day = speakeasy.parse_event_card(day_text, "")
    assert day["night"] is False and day["name"] == "Pool Party"
    when = date(2026, 12, 13)
    assert speakeasy.choose_event([card, day], "LIV Nightclub", when)["code"] == "EVE-48QCDT"
    assert speakeasy.choose_event([card, day], "LIV Beach", when)["code"] == "EVE-DAY01"
    # Only the night event is up: the beach list is not posted.
    with pytest.raises(speakeasy.NotPosted):
        speakeasy.choose_event([card], "LIV Beach", when)
    with pytest.raises(speakeasy.NotPosted):
        speakeasy.choose_event([], "LIV Nightclub", when)
    closed = {**card, "status": "closed"}
    with pytest.raises(speakeasy.NotOpen) as exc:
        speakeasy.choose_event([closed], "LIV Nightclub", when)
    assert exc.value.event == "Knolldoll"
    past = {**card, "tab": "past", "status": "closed"}
    with pytest.raises(speakeasy.NotOpen):
        speakeasy.choose_event([past], "LIV Nightclub", when)
    # Live Event Manager row: no EVE- code, slash-separated, Upcoming is open.
    live = ("Knolldoll / Upcoming / Sun, Dec 13, 2026 / 10:30 PM PST / LIV Las Vegas")
    row = speakeasy.parse_event_row(live)
    assert row["code"] == "" and row["name"] == "Knolldoll"
    assert row["date"] == "2026-12-13" and row["status"] == "upcoming" and row["night"] is True
    assert row["venue"] == "LIV Las Vegas" and row["start"] == "10:30 PM"
    plain = speakeasy.parse_event_row("Pool Party / Upcoming / Dec 13, 2026 / 11:00 AM PST / LIV Las Vegas")
    assert plain["date"] == "2026-12-13" and plain["night"] is False
    assert speakeasy.choose_event([row, plain], "LIV Nightclub", when)["name"] == "Knolldoll"


class _GridButtons:
    def __init__(self, page, data):
        self.page, self.data = page, data

    def count(self):
        return 2

    def nth(self, index):
        return _GridButton(self.page, self.data, index)


class _GridButton:
    def __init__(self, page, data, index):
        self.page, self.data, self.index = page, data, index

    def click(self):
        if self.index != 0:
            self.page.menu_clicks += 1
            return
        self.page.row_clicks.append(self.data["name"])
        self.page.url = f"https://manager.spkeasy.com/event-detail/{self.data['code']}?isMode=View"
        self.page.on_detail = True


class _GridRow:
    def __init__(self, page, data):
        self.page, self.data = page, data

    def inner_text(self):
        return self.data["text"]

    def locator(self, sel):
        if "button" in sel:
            return _GridButtons(self.page, self.data)
        return _Miss()

    def scroll_into_view_if_needed(self):
        self.page.scrolls += 1


class _GridRows:
    def __init__(self, page):
        self.page = page

    def count(self):
        return len(self.page.visible)

    def nth(self, index):
        return _GridRow(self.page, self.page.visible[index])


class _Miss:
    def count(self):
        return 0

    def nth(self, index):
        return self

    @property
    def first(self):
        return self

    def is_visible(self):
        return False

    def inner_text(self):
        return ""


class _NextButton:
    def __init__(self, page):
        self.page = page

    def count(self):
        return 0 if self.page.shown >= len(self.page.batches) else 1

    def nth(self, index):
        return self

    @property
    def first(self):
        return self

    def is_visible(self):
        return self.count() > 0

    def is_disabled(self):
        return self.count() == 0

    def click(self):
        self.page.next_clicks += 1
        self.page.shown += 1
        self.page.visible.extend(self.page.batches[self.page.shown - 1])


class _GuestListButton:
    def __init__(self, page):
        self.page = page

    def count(self):
        return 1 if self.page.on_detail else 0

    def nth(self, index):
        return self

    @property
    def first(self):
        return self

    def is_visible(self):
        return self.count() > 0

    def click(self):
        self.page.url = ("https://manager.spkeasy.com/guest-details?date=2026-12-13"
                         "&eventId=5768a63a-4472-428e-942c-2e500cdb148b")


class GridPage:
    """Event Manager rows are div.grid > button, with no EVE- code in the text."""

    def __init__(self, batches):
        self.batches = batches
        self.shown = 1
        self.visible = list(batches[0])
        self.url = "https://manager.spkeasy.com/event-manager?tab=active"
        self.on_detail = False
        self.row_clicks = []
        self.menu_clicks = 0
        self.next_clicks = 0
        self.scrolls = 0

    def locator(self, sel):
        if "div.grid" in sel:
            return _GridRows(self)
        return _Miss()

    def get_by_role(self, role, name=None):
        label = name.pattern if hasattr(name, "pattern") else str(name or "")
        if role == "button" and "Next" in label:
            return _NextButton(self)
        if role == "button" and "Guest list" in label:
            return _GuestListButton(self)
        return _Miss()

    def get_by_placeholder(self, pattern):
        return _Miss()

    def get_by_text(self, pattern):
        return _Miss()

    def wait_for_timeout(self, ms):
        pass

    def goto(self, url, wait_until=None):
        self.url = url


KNOLL_ROW = "Knolldoll / Upcoming / Sun, Dec 13, 2026 / 10:30 PM PST / LIV Las Vegas"
EARLY_ROW = "Other Night / Upcoming / Sun, Dec 6, 2026 / 10:30 PM PST / LIV Las Vegas"
MON_ROW = "Monday Dark / Upcoming / Mon, Dec 14, 2026 / 10:30 PM PST / LIV Las Vegas"
THU_ROW = "Thursday Dark / Upcoming / Thu, Dec 17, 2026 / 10:30 PM PST / LIV Las Vegas"


def test_grid_row_without_eve_code_opens_event_detail_then_guest_list():
    assert "EVE-" not in KNOLL_ROW
    page = GridPage([[{"text": KNOLL_ROW, "code": "EVE-48QCDT", "name": "Knolldoll"}]])
    cards = speakeasy.collect_cards(page, "2026-12-13")
    assert len(cards) == 1
    assert cards[0]["name"] == "Knolldoll" and cards[0]["code"] == ""
    assert cards[0]["date"] == "2026-12-13" and cards[0]["status"] == "upcoming"
    url = speakeasy.open_guest_list(page, cards[0], date(2026, 12, 13))
    assert page.row_clicks == ["Knolldoll"] and page.menu_clicks == 0
    assert cards[0]["code"] == "EVE-48QCDT"
    assert "event-detail/EVE-48QCDT" in cards[0]["url"]
    assert url.endswith("eventId=5768a63a-4472-428e-942c-2e500cdb148b")
    assert cards[0]["event_id"] == "5768a63a-4472-428e-942c-2e500cdb148b"


def test_event_list_pages_forward_to_a_later_date():
    page = GridPage([
        [{"text": EARLY_ROW, "code": "EVE-EARLY1", "name": "Other Night"}],
        [{"text": KNOLL_ROW, "code": "EVE-48QCDT", "name": "Knolldoll"}],
    ])
    cards = speakeasy.collect_cards(page, "2026-12-13")
    assert page.next_clicks == 1
    assert any(card["name"] == "Knolldoll" and card["date"] == "2026-12-13" for card in cards)
    assert all(not card["code"] for card in cards)


class _HarvestOpener:
    def __init__(self, row):
        self.row = row

    def click(self):
        self.row.page.clicks.append(self.row.index)


class _HarvestButtons:
    def __init__(self, row):
        self.row = row

    def count(self):
        return 1

    def nth(self, index):
        return _HarvestOpener(self.row)


class _HarvestRow:
    def __init__(self, page, index):
        self.page, self.index = page, index

    @property
    def text(self):
        return self.page.texts[self.index]

    def inner_text(self):
        self.page.inner_calls.append(self.index)
        if self.index in self.page.inner_errors:
            raise RuntimeError("inner_text failed")
        return self.text

    def locator(self, sel):
        if "button" in str(sel):
            return _HarvestButtons(self)
        return _Miss()

    def scroll_into_view_if_needed(self):
        self.page.scrolls += 1


class _PlainRows:
    """Grid locator with no evaluate_all, same as the older page mocks."""

    def __init__(self, page):
        self.page = page

    def count(self):
        return len(self.page.texts)

    def nth(self, index):
        return _HarvestRow(self.page, index)


class _EvalRows(_PlainRows):
    def evaluate_all(self, script):
        self.page.scripts.append(script)
        if self.page.eval_mode == "raise":
            raise RuntimeError("evaluate_all failed")
        if self.page.eval_mode == "short":
            return self.page.texts[:1]
        return list(self.page.texts)


class _HarvestLinks:
    def __init__(self, links):
        self.links = links

    def count(self):
        return len(self.links)

    def nth(self, index):
        return self.links[index]


class _HarvestLink:
    def __init__(self, href, text):
        self.href, self.text = href, text

    def get_attribute(self, name):
        return self.href if name == "href" else ""

    def inner_text(self):
        return self.text


class HarvestPage:
    """Event Manager list with a record of CDP calls.

    eval_mode: "batch" (one evaluate_all), "raise", "short" (wrong length),
    or "missing" (no evaluate_all, per-row inner_text).
    """

    def __init__(self, texts, eval_mode="batch", links=()):
        self.texts = list(texts)
        self.eval_mode = eval_mode
        self.links = [_HarvestLink(href, text) for href, text in links]
        self.scripts = []
        self.inner_calls = []
        self.inner_errors = set()
        self.gotos = []
        self.clicks = []
        self.scrolls = 0
        self.url = "https://manager.spkeasy.com/event-manager?tab=active"

    def locator(self, sel):
        sel = str(sel)
        if "div.grid" in sel:
            if self.eval_mode == "missing":
                return _PlainRows(self)
            return _EvalRows(self)
        if "event-detail" in sel:
            return _HarvestLinks(self.links)
        return _Miss()

    def get_by_role(self, role, name=None):
        return _Miss()

    def get_by_placeholder(self, pattern):
        return _Miss()

    def get_by_text(self, pattern):
        return _Miss()

    def wait_for_timeout(self, ms):
        pass

    def goto(self, url, wait_until=None):
        self.gotos.append(url)
        self.url = url


def _spy_opener(monkeypatch):
    opened = []
    real = speakeasy._row_opener

    def spy(row):
        opened.append(row)
        return real(row)

    monkeypatch.setattr(speakeasy, "_row_opener", spy)
    return opened


def test_harvest_rows_reads_every_row_in_one_evaluate_all(monkeypatch):
    opened = _spy_opener(monkeypatch)
    page = HarvestPage([MON_ROW, KNOLL_ROW, THU_ROW])
    cards = speakeasy.collect_cards(page, "2026-12-13")
    assert speakeasy._ROW_TEXT_JS == "els => els.map(e => e.innerText || '')"
    assert page.scripts == [speakeasy._ROW_TEXT_JS]
    assert page.inner_calls == []
    assert [card["name"] for card in cards] == ["Monday Dark", "Knolldoll", "Thursday Dark"]
    assert [row.index for row in opened] == [1]
    assert cards[1]["opener"] is not None
    assert cards[0]["opener"] is None and cards[2]["opener"] is None
    assert cards[1]["date"] == "2026-12-13"


def test_harvest_rows_falls_back_to_inner_text_when_evaluate_all_raises(monkeypatch):
    opened = _spy_opener(monkeypatch)
    page = HarvestPage([MON_ROW, KNOLL_ROW], eval_mode="raise")
    cards = speakeasy._harvest_rows(page, set(), "2026-12-13")
    assert page.scripts == [speakeasy._ROW_TEXT_JS]
    assert page.inner_calls == [0, 1]
    assert [row.index for row in opened] == [1]
    assert [card["name"] for card in cards] == ["Monday Dark", "Knolldoll"]
    assert cards[1]["date"] == "2026-12-13" and cards[0]["opener"] is None


def test_harvest_rows_falls_back_to_inner_text_when_evaluate_all_is_missing(monkeypatch):
    opened = _spy_opener(monkeypatch)
    page = HarvestPage([MON_ROW, KNOLL_ROW], eval_mode="missing")
    assert not hasattr(page.locator("div.grid"), "evaluate_all")
    cards = speakeasy._harvest_rows(page, set(), "2026-12-13")
    assert page.scripts == []
    assert page.inner_calls == [0, 1]
    assert [row.index for row in opened] == [1]
    assert [card["name"] for card in cards] == ["Monday Dark", "Knolldoll"]


def test_harvest_rows_falls_back_when_evaluate_all_length_does_not_match():
    """A short batch would attach the wrong opener. Read each row instead."""
    page = HarvestPage([MON_ROW, KNOLL_ROW], eval_mode="short")
    cards = speakeasy._harvest_rows(page, set(), "2026-12-13")
    assert page.scripts == [speakeasy._ROW_TEXT_JS]
    assert page.inner_calls == [0, 1]
    assert [card["date"] for card in cards] == ["2026-12-14", "2026-12-13"]
    assert cards[0]["opener"] is None and cards[1]["opener"] is not None


def test_harvest_rows_skips_a_row_whose_inner_text_raises():
    page = HarvestPage([MON_ROW, KNOLL_ROW], eval_mode="missing")
    page.inner_errors.add(0)
    cards = speakeasy._harvest_rows(page, set(), "2026-12-13")
    assert page.inner_calls == [0, 1]
    assert [card["name"] for card in cards] == ["Knolldoll"]
    assert cards[0]["opener"] is not None


def test_harvest_rows_opens_every_row_when_night_is_not_given(monkeypatch):
    opened = _spy_opener(monkeypatch)
    page = HarvestPage([MON_ROW, KNOLL_ROW])
    cards = speakeasy._harvest_rows(page, set())
    assert [row.index for row in opened] == [0, 1]
    assert all(card["opener"] is not None for card in cards)


def test_harvest_rows_still_reads_anchor_links_when_the_grid_is_empty():
    href = "/event-detail/EVE-48QCDT?isMode=View"
    page = HarvestPage([], links=[(href, KNOLL_ROW)])
    cards = speakeasy._harvest_rows(page, set(), "2026-12-13")
    assert page.scripts == [] and page.inner_calls == []
    assert len(cards) == 1
    assert cards[0]["code"] == "EVE-48QCDT" and cards[0]["date"] == "2026-12-13"
    assert "opener" not in cards[0]
    assert cards[0]["url"].endswith(href)


def test_load_events_scans_only_the_active_list(monkeypatch):
    """Closed LIV nights used to re-scan past/closed/completed, which re-render Active."""
    monkeypatch.delenv("SPEAKEASY_EVENT_MANAGER_URL", raising=False)
    opened = _spy_opener(monkeypatch)
    missing = HarvestPage([MON_ROW, THU_ROW])
    found = speakeasy.load_events(missing, date(2026, 12, 19), "LIV Nightclub")
    active = speakeasy.event_manager_url("active")
    assert missing.gotos == [active]
    assert len(missing.scripts) == 1
    assert opened == []
    for tab in speakeasy.OTHER_EVENT_TABS:
        assert speakeasy.event_manager_url(tab) not in missing.gotos
    assert found and all(card["tab"] == "active" for card in found)
    with pytest.raises(speakeasy.NotPosted):
        speakeasy.choose_event(found, "LIV Nightclub", date(2026, 12, 19))

    posted = HarvestPage([THU_ROW, KNOLL_ROW, MON_ROW])
    found = speakeasy.load_events(posted, date(2026, 12, 13), "LIV Nightclub")
    assert posted.gotos == [active]
    assert len(posted.scripts) == 1
    for tab in speakeasy.OTHER_EVENT_TABS:
        assert speakeasy.event_manager_url(tab) not in posted.gotos
    assert speakeasy.choose_event(found, "LIV Nightclub", date(2026, 12, 13))["name"] == "Knolldoll"
    assert [row.index for row in opened] == [1]


def test_party_size_sets_men_and_women_and_checks_total():
    assert speakeasy.party_plan(1, 2) == {"Men": 1, "Women": 2, "Total": 3}
    assert speakeasy.stepper_actions(0, 3) == ["+", "+", "+"]
    assert speakeasy.stepper_actions(4, 1) == ["-", "-", "-"]
    assert speakeasy.stepper_actions(2, 2) == []
    with pytest.raises(speakeasy.SpeakeasyError):
        speakeasy.party_plan(0, 0)
    with pytest.raises(speakeasy.SpeakeasyError):
        speakeasy.party_plan(600, 500)
    men, women = _Counter(0), _Counter(1)
    total = _SumTotal(men, women)
    plan = speakeasy.apply_party({"Men": men, "Women": women, "Total": total}, 2, 3)
    assert plan["Total"] == 5
    assert men.presses == ["+", "+"] and men.value == 2
    assert women.presses == ["+", "+"] and women.value == 3
    assert total.presses == []

    class Stuck:
        def read(self):
            return 0

        def press(self, action):
            pass

    with pytest.raises(speakeasy.SpeakeasyError, match="Total"):
        speakeasy.apply_party({"Men": _Counter(), "Women": _Counter(), "Total": Stuck()}, 1, 1)


def test_footfall_switch_uses_button_combobox_not_a_plain_button():
    """Live DOM: <button role="combobox">, option text 'FO / FOOTFALL LLC / Subpromoter'."""
    already = SwitcherPage(org=speakeasy.FOOTFALL_ORG)
    assert speakeasy.ensure_footfall(already) == speakeasy.FOOTFALL_ORG
    assert already.clicks == []
    # A plain role=button search does not see the live switcher.
    assert already.get_by_role("button", name=re.compile("FOOTFALL LLC")).count() == 0
    assert already.locator("button[role='combobox']").inner_text() == "FOOTFALL LLC"

    page = SwitcherPage(org="Drais After Hours")
    assert page.locator("button[role='combobox']").inner_text() == "Drais After Hours"
    assert speakeasy.ensure_footfall(page) == speakeasy.FOOTFALL_ORG
    assert page.clicks == ["combobox-0", "option"]
    assert page.option_wait == 5000
    assert page.org == speakeasy.FOOTFALL_ORG
    assert not any("input" in click.lower() for click in page.clicks)
    # The popup's search box is an input combobox and is not the switcher.
    assert page.locator("input[role='combobox']").count() == 0
    # Persists: a second pass does not click again.
    assert speakeasy.ensure_footfall(page) == speakeasy.FOOTFALL_ORG
    assert page.clicks == ["combobox-0", "option"]

    stuck = SwitcherPage(org="Drais After Hours", stick=False)
    with pytest.raises(speakeasy.SpeakeasyError, match="sidebar shows"):
        speakeasy.ensure_footfall(stuck)
    assert stuck.org == "Drais After Hours"


def test_switcher_skips_offscreen_mobile_combobox():
    assert speakeasy.switcher_usable({"x": 16, "width": 220}, False) is True
    assert speakeasy.switcher_usable({"x": -208, "width": 180}, False) is False
    assert speakeasy.switcher_usable({"x": 16, "width": 180}, True) is False
    assert speakeasy.switcher_usable({"x": 16, "width": 0}, False) is False
    assert speakeasy.switcher_usable(None, False) is False
    # Playwright reports the mobile copy as visible. It sits at x=-208 inside mobileSidebar.
    page = SwitcherPage(org="Drais After Hours", combos=[
        {"x": -208, "width": 180, "mobile": True},
        {"x": 24, "width": 220, "mobile": False},
    ])
    mobile = page.locator("button[role='combobox']").nth(0)
    desktop = page.locator("button[role='combobox']").nth(1)
    assert mobile.is_visible() and mobile.bounding_box()["x"] < 0
    assert desktop.bounding_box()["x"] >= 0
    assert speakeasy.ensure_footfall(page) == speakeasy.FOOTFALL_ORG
    assert page.clicks == ["combobox-1", "option"]
    assert page.clicked_offscreen is False
    assert page.option_wait == 5000


def test_footfall_switch_falls_back_to_a_labelled_button_without_combobox():
    page = SwitcherPage(org="Drais After Hours", combobox=False)
    assert page.locator("button[role='combobox']").count() == 0
    assert speakeasy.ensure_footfall(page) == speakeasy.FOOTFALL_ORG
    assert page.clicks == ["button", "option"]


def test_dialog_date_must_match_before_anything_is_saved():
    class Modal:
        def inner_text(self):
            return "Add Guest – Create a guest for Monday, December 14, 2026."

    with pytest.raises(speakeasy.SpeakeasyError, match="dialog date"):
        speakeasy.fill_guest_modal(Modal(), "Mock", "Guest", 1, 2, "", date(2026, 12, 13))


def test_added_confirmed_counts_a_new_row_or_a_higher_total():
    assert not speakeasy.added_confirmed("Mock Guest\nTotal 3\n", "Mock Guest\nTotal 3\n", "Mock", "Guest")
    assert speakeasy.added_confirmed("Mock Guest\nTotal 3\n", "Mock Guest\nMock Guest\nTotal 4\n", "Mock", "Guest")
    assert speakeasy.added_confirmed("Total 3\n", "Total 4\n", "Mock", "Guest")
    assert speakeasy.guest_list_url(date(2026, 12, 13), NIGHT["event_id"]) == (
        "https://manager.spkeasy.com/guest-details?date=2026-12-13&eventId=" + NIGHT["event_id"])


# --- page flow: rehearsal, not posted, not open, uncertain -------------------

def test_rehearsal_fills_and_cancels_without_save(monkeypatch):
    page = FlowPage()
    _ready(monkeypatch, page, [NIGHT])
    monkeypatch.setattr(speakeasy, "fill_guest_modal", lambda *a, **k: None)
    started = {"n": 0}
    out = speakeasy._add_liv_on_page(
        page, "LIV Nightclub", date(2026, 12, 13), GUEST, ref="r", rehearse=True,
        before_submit=lambda: started.__setitem__("n", 1))
    assert out["rehearsal"] is True and out["saved"] is False and out["form_filled"] is True
    assert out["org"] == "FOOTFALL LLC"
    assert started["n"] == 0 and page.saved is False
    assert any("Cancel" in click for click in page.clicks)
    assert not any("Save Guest List" in click for click in page.clicks)


def test_not_posted_and_not_open_happen_before_add_new(monkeypatch):
    page = FlowPage()
    _ready(monkeypatch, page, [])
    with pytest.raises(speakeasy.NotPosted):
        speakeasy._add_liv_on_page(page, "LIV Nightclub", date(2026, 12, 13), GUEST, ref="r",
                                   before_submit=lambda: pytest.fail("must not submit"))
    assert page.clicks == [] and page.saved is False
    closed = FlowPage()
    _ready(monkeypatch, closed, [{**NIGHT, "status": "closed"}])
    with pytest.raises(speakeasy.NotOpen):
        speakeasy._add_liv_on_page(closed, "LIV Nightclub", date(2026, 12, 13), GUEST, ref="r",
                                   before_submit=lambda: pytest.fail("must not submit"))
    assert closed.saved is False


def test_form_error_before_save_is_not_uncertain(monkeypatch):
    page = FlowPage()
    _ready(monkeypatch, page, [NIGHT])

    def boom(*args, **kwargs):
        raise speakeasy.SpeakeasyError("party Total is 0, expected 3")

    monkeypatch.setattr(speakeasy, "fill_guest_modal", boom)
    started = {"n": 0}
    with pytest.raises(speakeasy.SpeakeasyError, match="Total"):
        speakeasy._add_liv_on_page(
            page, "LIV Nightclub", date(2026, 12, 13), GUEST, ref="r",
            before_submit=lambda: started.__setitem__("n", 1))
    assert started["n"] == 0 and page.saved is False


def test_save_without_a_new_row_is_submission_uncertain(monkeypatch):
    page = FlowPage(confirm=False)
    _ready(monkeypatch, page, [NIGHT])
    monkeypatch.setattr(speakeasy, "fill_guest_modal", lambda *a, **k: None)
    started = {"n": 0}
    with pytest.raises(speakeasy.SubmissionUncertain):
        speakeasy._add_liv_on_page(
            page, "LIV Nightclub", date(2026, 12, 13), GUEST, ref="r",
            before_submit=lambda: started.__setitem__("n", 1))
    assert started["n"] == 1 and page.saved is True
    assert any("Save Guest List" in click for click in page.clicks)


def test_duplicate_name_is_still_saved_when_the_count_grows(monkeypatch):
    page = FlowPage(confirm=True, body="Mock Guest\nTotal 3\n")
    _ready(monkeypatch, page, [NIGHT])
    monkeypatch.setattr(speakeasy, "fill_guest_modal", lambda *a, **k: None)
    out = speakeasy._add_liv_on_page(
        page, "LIV Nightclub", date(2026, 12, 13), GUEST, ref="r", before_submit=lambda: None)
    assert out["verified"] is True and out["confirmation_id"].startswith("SPK-")
    assert page.saved is True


# --- worker routing ----------------------------------------------------------

def test_worker_books_liv_on_speakeasy_not_urvenue(tmp_path):
    s, api, worker, uv, spk = _worker(tmp_path)
    s.enqueue("liv", raw(venues=["LIV"], start_date="2026-11-27", end_date="2026-11-27"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert spk.adds == [("LIV Nightclub", "2026-11-27")]
    assert spk.calls[0]["male"] == 1 and spk.calls[0]["female"] == 2
    assert uv.adds == []
    rec = s.get("liv")["metadata"]["evidence"]["bookings"][0]
    assert rec["system"] == "speakeasy" and rec["venue"] == "LIV Nightclub"
    assert rec["order_id"].startswith("SPK-")
    guest, team = api.sent
    assert "bcc" not in guest
    assert "<!-- Ticket-in banner -->" in guest["html"]
    assert "border:3px solid #D4AF37" in guest["html"]
    assert "Save or Screenshot This EMAIL to get in" in guest["text"]
    assert "Order ID" not in guest["text"] and "SPK-" not in guest["text"]
    assert "Speakeasy Manager" in team["text"] and "FOOTFALL LLC" in team["text"]
    assert "urvenue" not in team["text"].lower()
    assert worker.run_once()["status"] == "idle"
    assert spk.adds == [("LIV Nightclub", "2026-11-27")]


def test_worker_liv_dayclub_and_liv_beach_use_speakeasy(tmp_path):
    s, api, worker, uv, spk = _worker(tmp_path)
    for i, (venue, canon) in enumerate((("LIV Dayclub", "LIV Beach"), ("LIV Beach", "LIV Beach"))):
        s.enqueue(f"b{i}", raw(venues=[venue]), NOW)
        assert worker.run_once()["status"] == "done", venue
        assert spk.adds[i] == (canon, "2026-11-25")
    assert uv.adds == []


@pytest.mark.parametrize("venue,canon", [
    ("XS", "XS Nightclub"),
    ("Encore Beach Club", "Encore Beach Club"),
    ("Encore Beach Club At Night", "Encore Beach Club At Night"),
])
def test_worker_xs_and_encore_stay_on_urvenue(tmp_path, venue, canon):
    s, api, worker, uv, spk = _worker(tmp_path)
    night = "2026-11-27" if canon == "XS Nightclub" else "2026-11-25"  # XS open Fri/Sat only (Dec 24 2026)
    s.enqueue("w", raw(venues=[venue], start_date=night, end_date=night), NOW)
    assert worker.run_once()["status"] == "done"
    assert uv.adds == [(canon, night, 1, 2)]
    assert spk.calls == [] and spk.adds == []
    rec = s.get("w")["metadata"]["evidence"]["bookings"][0]
    assert rec["system"] == "urvenue" and rec["order_id"].startswith("UV-")
    assert "urvenue" in api.sent[1]["text"]


def test_worker_closed_liv_falls_back_and_beach_holds(tmp_path):
    spk = FakeSpeakeasy({("LIV Nightclub", "2026-11-27"): "closed"})
    s, api, worker, uv, spk = _worker(tmp_path, spk=spk)
    s.enqueue("f", raw(venues=["LIV"], start_date="2026-11-27", end_date="2026-11-27"), NOW)
    assert worker.run_once()["status"] == "done"
    assert s.get("f")["metadata"]["evidence"]["bookings"][0]["venue"] == "OMNIA Nightclub"
    assert spk.adds == [] and uv.adds == []

    spk = FakeSpeakeasy({("LIV Beach", "2026-11-25"): "closed"})
    s, api, worker, uv, spk = _worker(tmp_path, spk=spk)
    s.enqueue("c", raw(venues=["LIV Beach"]), NOW)
    result = worker.run_once()
    assert result["status"] == "retry"
    assert "on hold" in api.sent[0]["subject"]
    assert spk.adds == [] and uv.adds == []


def test_worker_not_posted_holds_like_urvenue(tmp_path):
    spk = FakeSpeakeasy({("LIV Nightclub", "2026-11-27"): "notposted"})
    s, api, worker, uv, spk = _worker(tmp_path, spk=spk)
    s.enqueue("h", raw(venues=["LIV"], start_date="2026-11-27", end_date="2026-11-27"), NOW)
    result = worker.run_once()
    assert result["status"] == "retry" and "not posted on Speakeasy" in result["reason"]
    assert spk.adds == [] and api.sent[0]["bcc"] == "team@playmakerentertainment.com"


def test_worker_uncertain_is_never_resubmitted(tmp_path):
    spk = FakeSpeakeasy({("LIV Nightclub", "2026-11-27"): "uncertain"})
    s, api, worker, uv, spk = _worker(tmp_path, spk=spk)
    s.enqueue("u", raw(venues=["LIV"], start_date="2026-11-27", end_date="2026-11-27"), NOW)
    assert worker.run_once()["status"] == "uncertain"
    assert spk.adds == [("LIV Nightclub", "2026-11-27")]
    assert api.sent == []
    assert s.get("u")["state"] == "submission_uncertain"
    assert worker.run_once()["status"] == "idle"
    assert spk.adds == [("LIV Nightclub", "2026-11-27")]


def test_worker_rehearsal_does_not_save(tmp_path):
    s, api, worker, uv, spk = _worker(tmp_path)
    request = {"first_name": "Mock", "last_name": "Guest", "email": "guest@example.invalid",
               "female_count": 2, "male_count": 1}
    out = worker._book_speakeasy_liv("r", "LIV Nightclub", "2026-11-25", request, True, None)
    assert out["rehearsal"] is True and out["system"] == "speakeasy"
    assert spk.calls[0]["rehearse"] is True and spk.adds == []


def test_worker_missing_speakeasy_creds_retries_before_add(tmp_path, monkeypatch):
    monkeypatch.delenv("SPEAKEASY_EMAIL", raising=False)
    monkeypatch.delenv("SPEAKEASY_PASSWORD", raising=False)
    s, api, worker, uv, spk = _worker(tmp_path)
    s.enqueue("p", raw(venues=["LIV"], start_date="2026-11-27", end_date="2026-11-27"), NOW)
    result = worker.run_once()
    assert result["status"] == "retry" and "SPEAKEASY_PASSWORD" in result["reason"]
    assert spk.calls == [] and uv.adds == [] and api.sent == []


def test_worker_no_list_does_not_add(tmp_path, monkeypatch):
    """Party-specific no-list (all women, men still comp) is closed before any add.
    The default 1M/1F reading of that rule is not closed, so this hits the check
    inside the booker rather than the schedule skip."""
    path = tmp_path / "liv-night-rules.json"
    path.write_text(json.dumps({"nights": {"LIV Nightclub|2026-11-27": {
        "women": "no list", "men": "Comp"}}}))
    monkeypatch.setenv("LIV_NIGHT_RULES", str(path))
    s, api, worker, uv, spk = _worker(tmp_path)
    s.enqueue("n", raw(venues=["LIV"], male_count="0", female_count="2",
                       start_date="2026-11-27", end_date="2026-11-27"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert spk.calls == [] and uv.adds == []
    assert s.get("n")["metadata"]["evidence"]["bookings"][0]["venue"] == "OMNIA Nightclub"


def test_speakeasy_confirmation_keeps_gold_ticket_without_team_bcc():
    import worker_emails
    booking = {"venue": "LIV Nightclub", "date": "2026-12-13", "order_id": "SPK-ABCDEF12",
               "system": "speakeasy", "event": "Knolldoll", "event_time": "10:30 PM"}
    request = {"first_name": "Ada", "email": "ada@example.invalid",
               "start_date": "2026-12-13", "end_date": "2026-12-13",
               "female_count": 1, "male_count": 1}
    mail = worker_emails.guest_email(request, [booking])
    assert "bcc" not in mail
    assert worker_emails.is_liv(booking)
    assert "<!-- Ticket-in banner -->" in mail["html"]
    assert "border:3px solid #D4AF37" in mail["html"]
    assert "Save or Screenshot This EMAIL to get in" in mail["text"]
    assert "Knolldoll" in mail["text"] and "Order ID" not in mail["text"]
    assert "SPK-ABCDEF12" not in mail["text"]
    team = worker_emails.team_email("ref1", {"source_message_id": "m"}, request, [booking])
    assert "Speakeasy Manager" in team["text"] and "FOOTFALL LLC" in team["text"]
    assert "urvenue" not in team["text"].lower()
    # A historical urvenue LIV row still gets the same door ticket.
    old = {**booking, "system": "urvenue", "order_id": "UV-ABCDEF12"}
    assert worker_emails.is_liv(old)
    old_mail = worker_emails.guest_email(request, [old])
    assert "<!-- Ticket-in banner -->" in old_mail["html"]
    assert "bcc" not in old_mail


KNOLL_ROWS = (
    "Yeyman De La Rosa 2 (0m, 2f) (0m, 0f)\n"
    "ava hammond 2 (0m, 2f) (0m, 0f)\n"
)


def test_knolldoll_guest_list_sums_the_check_in_column():
    """Sun Dec 13 2026: two parties of 2, Check In (0m, 0f) on each row."""
    parsed = speakeasy.parse_guest_list_text(KNOLL_ROWS)
    assert parsed == {"guests": 4, "checked_in": 0, "rows": 2}
    partial = speakeasy.parse_guest_list_text(
        "Sam Example 3 (1m, 2f) (1m, 0f)\nAlex 3 (1m, 1f) (0m, 1f)\n")
    # Leading number is the party size, so unisex in 3 (1m, 1f) counts.
    assert partial["guests"] == 6
    assert partial["checked_in"] == 2


def test_guest_list_without_check_in_column_does_not_invent_zero():
    parsed = speakeasy.parse_guest_list_text("Yeyman De La Rosa 2 (0m, 2f)\n")
    assert parsed["guests"] == 2 and parsed["checked_in"] is None


class _SnapPage:
    def __init__(self, snaps):
        self.snaps = list(snaps)
        self.i = 0
        self.scrolls = 0

    def evaluate(self, script):
        if script == speakeasy._SCROLL_GUEST_LIST_JS:
            self.scrolls += 1
            self.i = min(self.i + 1, len(self.snaps) - 1)
            return True
        return self.snaps[self.i]

    def wait_for_timeout(self, ms):
        pass

    def locator(self, sel):
        raise AssertionError("snapshot page should not read body text")


def test_collect_reads_check_in_cells_and_does_not_click():
    page = _SnapPage([{
        "headers": ["Guests", "Check In", "Check In Time"],
        "rows": [
            "Yeyman De La Rosa 2 (0m, 2f) (0m, 0f)",
            "ava hammond 2 (0m, 2f) (0m, 0f)",
        ],
        "total": 4,
        "checkins": [0, 0],
        "atEnd": True,
    }])
    counts = speakeasy.collect_guest_list_counts(page)
    assert counts["guests"] == 4 and counts["checked_in"] == 0
    assert page.scrolls == 0


def test_collect_uses_footer_when_the_virtual_list_hides_rows():
    page = _SnapPage([{
        "headers": ["Guests", "Check In"],
        "rows": ["Yeyman De La Rosa 2 (0m, 2f) (0m, 0f)"],
        "total": 4,
        "checkins": [0, 0],
        "atEnd": True,
    }])
    counts = speakeasy.collect_guest_list_counts(page)
    assert counts["guests"] == 4 and counts["checked_in"] == 0


def test_collect_scrolls_until_every_row_is_mounted():
    page = _SnapPage([
        {"headers": ["Check In"], "rows": ["Yeyman De La Rosa 2 (0m, 2f) (0m, 0f)"],
         "total": 4, "checkins": [0, 0], "atEnd": False},
        {"headers": ["Check In"], "rows": [
            "Yeyman De La Rosa 2 (0m, 2f) (0m, 0f)",
            "ava hammond 2 (0m, 2f) (1m, 1f)",
         ], "total": 4, "checkins": [1, 1], "atEnd": True},
    ])
    counts = speakeasy.collect_guest_list_counts(page)
    assert page.scrolls == 1
    assert counts["guests"] == 4 and counts["checked_in"] == 2


def test_collect_refuses_a_page_with_no_check_in_column():
    page = _SnapPage([{"headers": ["Notes"], "rows": [], "total": None, "checkins": [], "atEnd": True}])

    class _Body:
        def inner_text(self):
            return "Add new\nNo guests yet"

    page.locator = lambda sel: _Body()
    with pytest.raises(speakeasy.SpeakeasyError, match="Check In column"):
        speakeasy.collect_guest_list_counts(page)


def test_report_read_uses_footfall_and_only_the_active_list(monkeypatch):
    monkeypatch.setattr(speakeasy, "ensure_footfall", lambda page, org=None: "FOOTFALL LLC")
    monkeypatch.setattr(speakeasy, "open_guest_list", lambda page, event, night: page.url)
    monkeypatch.setattr(speakeasy, "collect_guest_list_counts",
                        lambda page: {"guests": 4, "checked_in": 0, "rows": 2})
    page = HarvestPage([KNOLL_ROW])
    page.url = "https://manager.spkeasy.com/event-manager?tab=active"
    out = speakeasy.read_liv_night_counts(date(2026, 12, 13), page=page)
    assert out["ok"] is True
    assert out["guests"] == 4 and out["checked_in"] == 0
    assert out["event"] == "Knolldoll"
    assert out["org"] == "FOOTFALL LLC"
    assert out["tab"] == "active"
    active = speakeasy.event_manager_url("active")
    assert page.gotos == [active]
    for tab in speakeasy.OTHER_EVENT_TABS:
        assert speakeasy.event_manager_url(tab) not in page.gotos
    for fn in (speakeasy.collect_guest_list_counts, speakeasy._read_liv_on_page):
        src = inspect.getsource(fn)
        assert "Add new" not in src and "Save Guest List" not in src
    assert "load_events" in inspect.getsource(speakeasy._read_liv_on_page)


def test_report_still_counts_an_active_event_marked_ended(monkeypatch):
    """The morning after, the row can say Ended and still sit on Active."""
    ended = "Knolldoll / Ended / Sun, Dec 13, 2026 / 10:30 PM PST / LIV Las Vegas"
    card = speakeasy.parse_event_row(ended)
    assert card["status"] == "closed" and card["date"] == "2026-12-13"
    with pytest.raises(speakeasy.NotOpen):
        speakeasy.choose_event([card], "LIV Nightclub", date(2026, 12, 13))
    picked = speakeasy.choose_event([card], "LIV Nightclub", date(2026, 12, 13), allow_closed=True)
    assert picked["name"] == "Knolldoll"
    monkeypatch.setattr(speakeasy, "ensure_footfall", lambda page, org=None: "FOOTFALL LLC")
    monkeypatch.setattr(speakeasy, "open_guest_list", lambda page, event, night: page.url)
    monkeypatch.setattr(speakeasy, "collect_guest_list_counts",
                        lambda page: {"guests": 4, "checked_in": 0, "rows": 2})
    page = HarvestPage([ended])
    page.url = "https://manager.spkeasy.com/event-manager?tab=active"
    out = speakeasy.read_liv_night_counts(date(2026, 12, 13), page=page)
    assert out["guests"] == 4 and out["checked_in"] == 0
    assert out["event"] == "Knolldoll"
    assert page.gotos == [speakeasy.event_manager_url("active")]


def test_missing_active_liv_event_does_not_open_other_tabs(monkeypatch):
    monkeypatch.setattr(speakeasy, "ensure_footfall", lambda page, org=None: "FOOTFALL LLC")
    page = HarvestPage([MON_ROW])
    page.url = "https://manager.spkeasy.com/event-manager?tab=active"
    with pytest.raises(speakeasy.NotPosted):
        speakeasy.read_liv_night_counts(date(2026, 12, 13), page=page)
    assert page.gotos == [speakeasy.event_manager_url("active")]
    for tab in speakeasy.OTHER_EVENT_TABS:
        assert speakeasy.event_manager_url(tab) not in page.gotos
    assert speakeasy.report_failure_reason(speakeasy.NotPosted("no event")) == "no longer on Speakeasy Active list"
    assert "password" not in speakeasy.report_failure_reason(speakeasy.LoginUnavailable("x"))


def test_failure_reasons_do_not_include_the_exception_text():
    reason = speakeasy.report_failure_reason(speakeasy.SpeakeasyError("password=hunter2 token=abc"))
    assert reason == "Speakeasy guest list could not be read"
    assert "hunter2" not in reason and "token" not in reason


def test_report_read_logs_in_from_a_blank_cdp_tab(monkeypatch):
    """A new tab in the worker's Chrome over CDP starts at about:blank."""
    logins = []

    def fake_login(page):
        logins.append(page.url)
        page.url = "https://manager.spkeasy.com/event-manager?tab=active"

    monkeypatch.setattr(speakeasy, "_login", fake_login)
    monkeypatch.setattr(speakeasy, "ensure_footfall", lambda page, org=None: "FOOTFALL LLC")
    monkeypatch.setattr(speakeasy, "open_guest_list", lambda page, event, night: page.url)
    monkeypatch.setattr(speakeasy, "collect_guest_list_counts",
                        lambda page: {"guests": 4, "checked_in": 0, "rows": 2})
    page = HarvestPage([KNOLL_ROW])
    page.url = "about:blank"
    out = speakeasy.read_liv_night_counts(date(2026, 12, 13), page=page)
    assert logins == ["about:blank"]
    assert out["guests"] == 4 and out["checked_in"] == 0
    assert page.gotos == [speakeasy.event_manager_url("active")]


def test_report_read_skips_login_when_already_on_speakeasy(monkeypatch):
    monkeypatch.setattr(speakeasy, "_login",
                        lambda page: (_ for _ in ()).throw(AssertionError("already signed in")))
    monkeypatch.setattr(speakeasy, "ensure_footfall", lambda page, org=None: "FOOTFALL LLC")
    monkeypatch.setattr(speakeasy, "open_guest_list", lambda page, event, night: page.url)
    monkeypatch.setattr(speakeasy, "collect_guest_list_counts",
                        lambda page: {"guests": 4, "checked_in": 0, "rows": 2})
    page = HarvestPage([KNOLL_ROW])
    page.url = "https://manager.spkeasy.com/event-manager?tab=active"
    assert speakeasy.read_liv_night_counts(date(2026, 12, 13), page=page)["guests"] == 4


def test_night_off_active_list_says_no_longer_on_active(monkeypatch):
    monkeypatch.setattr(speakeasy, "ensure_footfall", lambda page, org=None: "FOOTFALL LLC")
    page = HarvestPage([MON_ROW])
    page.url = "https://manager.spkeasy.com/event-manager?tab=active"
    with pytest.raises(speakeasy.NotPosted):
        speakeasy.read_liv_night_counts(date(2026, 12, 13), page=page)
    assert speakeasy.report_failure_reason(speakeasy.NotPosted("gone")) == "no longer on Speakeasy Active list"
    for tab in speakeasy.OTHER_EVENT_TABS:
        assert speakeasy.event_manager_url(tab) not in page.gotos
