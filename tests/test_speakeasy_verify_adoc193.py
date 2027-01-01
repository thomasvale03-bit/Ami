"""ADOC-193: post-save verify finds a guest anywhere in the alphabetical,
virtualized Speakeasy list, and the footer total reads the number above "Total"."""
from datetime import date

import pytest

import speakeasy

FOOTER = "\nGUESTS\n\n31\nMale\n42\nFemale\n0\nUnisex\n73\nTotal\n\nMALE CHECK-INS\n"
TOP = "2LIT Bros\nAlyssa Sooley\nAndrew Carrillo\nChristian Peach"
SAMIA = "Samia Allen 2 (0m, 2f) (0m, 0f) - Dom Dolla - New Year's Day - samia.1221884@gmail.com 1a2d3380bb2154ab"
ALYSSA = "Alyssa Sooley 4 (0m, 4f) (0m, 0f) - Dom Dolla - New Year's Day - alyssa.sooley28@gmail.com 1a2d33d0f77dba85"


def test_footer_total_reads_number_above_total():
    assert speakeasy.footer_total(TOP + FOOTER) == 73


def test_footer_total_keeps_old_formats():
    assert speakeasy.footer_total("Mock Guest\nTotal 3\n") == 3
    assert speakeasy.footer_total("Total: 12") == 12
    assert speakeasy.footer_total("nothing here") is None


def test_footer_increase_confirms_with_real_layout():
    before = TOP + FOOTER.replace("73\nTotal", "71\nTotal")
    assert speakeasy.added_confirmed(before, TOP + FOOTER, "Samia", "Allen")


class ListPage:
    """Alphabetical virtualized list: body text only has the top rows."""

    def __init__(self, rows, search=True, confirm=False):
        self.rows = rows
        self.search = search
        self.confirm = confirm
        self.query = ""
        self.fills = []
        self.clicks = []
        self.saved = False
        self.url = "https://manager.spkeasy.com/guest-details?date=2027-01-01&eventId=abc"
        self.body = TOP + FOOTER

    # body
    def locator(self, sel):
        return self

    def inner_text(self):
        return self.body

    def count(self):
        return 1

    def evaluate(self, script):
        rows = [r for r in self.rows if self.query.lower() in r.lower()] if self.query else list(self.rows)
        return {"headers": [], "rows": rows, "total": None, "checkins": [], "atEnd": True}

    def get_by_placeholder(self, text):
        page = self

        class Box:
            @property
            def first(self):
                return self

            def count(self):
                return 1 if page.search else 0

            def fill(self, value):
                page.query = value
                page.fills.append(value)
        return Box()

    def get_by_role(self, role, name=None):
        return _Loc(self, role, name)

    def wait_for_timeout(self, ms):
        pass

    def goto(self, url, wait_until=None):
        self.url = url

    def screenshot(self, path=None, full_page=False):
        return None


class _Loc:
    def __init__(self, page, role, name=None):
        self.page, self.role, self.name = page, role, name

    def _label(self):
        if hasattr(self.name, "pattern"):
            return self.name.pattern
        return "" if self.name is None else str(self.name)

    def count(self):
        label = self._label()
        if self.role == "button" and ("Add new" in label or "Save Guest List" in label or "Cancel" in label):
            return 1
        if self.role == "dialog":
            return 1
        return 0

    def nth(self, i):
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

    def wait_for(self, timeout=None):
        pass

    def get_by_role(self, role, name=None):
        return _Loc(self.page, role, name)

    def inner_text(self):
        if self.role == "dialog":
            return "Add Guest – Create a guest for Friday, January 1, 2027."
        return self.page.body


def _ready(monkeypatch, page):
    event = {"name": "Dom Dolla - New Year's Day", "date": "2027-01-01", "event_id": "abc", "status": "active"}
    monkeypatch.setattr(speakeasy, "ensure_footfall", lambda p, org=None: speakeasy.FOOTFALL_ORG)
    monkeypatch.setattr(speakeasy, "load_events", lambda p, night=None, venue=None: [event])
    monkeypatch.setattr(speakeasy, "choose_event", lambda events, venue, night, allow_closed=False: events[0])
    monkeypatch.setattr(speakeasy, "open_guest_list", lambda p, event, night: page.url)
    monkeypatch.setattr(speakeasy, "_require_guest_list", lambda p, event: None)
    monkeypatch.setattr(speakeasy, "fill_guest_modal", lambda *a, **k: None)
    monkeypatch.setattr(speakeasy, "_wait", lambda *a, **k: None)


GUEST = {"first_name": "Samia", "last_name": "Allen", "email": "samia.1221884@gmail.com",
         "male_count": 0, "female_count": 2}


def test_find_guest_row_uses_search_box_and_clears_it():
    page = ListPage([ALYSSA, SAMIA])
    row = speakeasy.find_guest_row(page, "Samia", "Allen", "1a2d3380bb2154ab")
    assert row == SAMIA
    assert page.fills == ["Samia Allen", ""]
    assert page.clicks == []


def test_find_guest_row_scrolls_when_no_search_box():
    page = ListPage([ALYSSA, SAMIA], search=False)
    assert speakeasy.find_guest_row(page, "Samia", "Allen", "1a2d3380bb2154ab") == SAMIA
    assert speakeasy.find_guest_row(page, "Alyssa", "Sooley", "1a2d33d0f77dba85") == ALYSSA


def test_find_guest_row_rejects_same_name_with_other_ref():
    other = SAMIA.replace("1a2d3380bb2154ab", "ffffffffffffffff")
    page = ListPage([ALYSSA, other])
    assert speakeasy.find_guest_row(page, "Samia", "Allen", "1a2d3380bb2154ab") == ""


def test_save_of_late_alphabet_guest_is_verified(monkeypatch):
    page = ListPage([ALYSSA, SAMIA])
    _ready(monkeypatch, page)
    out = speakeasy._add_liv_on_page(page, "LIV Nightclub", date(2027, 1, 1), GUEST,
                                    ref="1a2d3380bb2154ab", before_submit=lambda: None)
    assert out["verified"] is True
    assert "Samia Allen" in out["row"]
    assert page.saved is True
    assert sum("Save Guest List" in c for c in page.clicks) == 1


def test_save_still_uncertain_when_guest_not_on_list(monkeypatch):
    page = ListPage([ALYSSA])
    _ready(monkeypatch, page)
    with pytest.raises(speakeasy.SubmissionUncertain):
        speakeasy._add_liv_on_page(page, "LIV Nightclub", date(2027, 1, 1), GUEST,
                                  ref="1a2d3380bb2154ab", before_submit=lambda: None)
    assert sum("Save Guest List" in c for c in page.clicks) == 1
