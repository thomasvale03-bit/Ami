"""When a requested nightclub is dark that weekday, fall through DEFAULT_ROUTING
instead of sending the night to manual. Lists not yet posted on a night the
venue does operate still retry (or go manual if other nights are already booked)."""
from datetime import date
from unittest.mock import Mock
import socket

import pytest

from rules_engine import scheduled_venues_for, venue_operates_that_night
import worker_emails

from tests.test_booking_worker import TOKEN, FakeTao, NOW, make, raw


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv('AMY_QUEUE_ENABLED', 'true')
    monkeypatch.setenv('AMY_QUEUE_API_TOKEN', TOKEN)
    monkeypatch.setenv('AMY_QUEUE_DIR', str(tmp_path / 'queue'))
    monkeypatch.setenv('AMY_JOBS_FILE', str(tmp_path / 'jobs.json'))
    monkeypatch.setenv('AMY_QUEUE_WORKER_CLAIMS', 'true')
    monkeypatch.setattr(socket, 'create_connection', Mock(side_effect=AssertionError('No network')))

# Tom (Nov 28 2026): rerouted guests hear exactly which list closed and where they are now.
NOTICE = "the guest list was already closed. But good news, we put you on a different guest list:"
OLD_NOTICE = "Oh No, You Did Not Meet this Venue's GuestList Cut off. But we signed you up for another amazing venue!"


class MapTao(FakeTao):
    """posted() / listing() vary by (venue, date). Dates may be date or iso str."""

    def __init__(self, open_nights):
        super().__init__(dayclubs=True)
        self.open_nights = {(v, _iso(n)) for v, n in open_nights}
        self.lookups = []

    def posted(self, venue, night):
        getattr(self, "lookups", []).append((venue, _iso(night)))
        return (venue, _iso(night)) in self.open_nights

    def listing(self, venue, night):
        if not self.posted(venue, night):
            return None
        return super().listing(venue, night)


def _iso(night):
    return night.isoformat() if hasattr(night, "isoformat") else str(night)


def test_scheduled_venues_and_operates():
    sunday = date(2026, 11, 15)
    wednesday = date(2026, 11, 25)
    friday = date(2026, 11, 13)
    assert scheduled_venues_for(sunday) == ["OMNIA Nightclub", "TAO Nightclub"]
    assert not venue_operates_that_night("JEWEL Nightclub", sunday)
    assert venue_operates_that_night("OMNIA Nightclub", sunday)
    assert venue_operates_that_night("TAO Nightclub", sunday)
    assert venue_operates_that_night("Hakkasan Nightclub", wednesday)
    assert venue_operates_that_night("Marquee Nightclub", wednesday)
    assert not venue_operates_that_night("JEWEL Nightclub", wednesday)
    # Friday/Saturday: main TAO clubs still count as operating.
    assert venue_operates_that_night("OMNIA Nightclub", friday)
    assert venue_operates_that_night("JEWEL Nightclub", friday)
    assert venue_operates_that_night("Hakkasan Nightclub", friday)


def test_jewel_sunday_falls_back_to_omnia_and_emails_notice(tmp_path):
    tao = MapTao({
        ("JEWEL Nightclub", "2026-11-13"),
        ("JEWEL Nightclub", "2026-11-14"),
        ("OMNIA Nightclub", "2026-11-15"),
        ("TAO Nightclub", "2026-11-15"),
    })
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("mak", raw(venues=["JEWEL Nightclub"], start_date="2026-11-13", end_date="2026-11-15"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    bookings = s.get("mak")["metadata"]["evidence"]["bookings"]
    assert [(b["venue"], b["date"]) for b in bookings] == [
        ("JEWEL Nightclub", "2026-11-13"),
        ("JEWEL Nightclub", "2026-11-14"),
        ("OMNIA Nightclub", "2026-11-15"),
    ]
    assert bookings[2].get("fallback") is True
    # OMNIA first, not TAO, even though both were posted.
    assert [ev for ev, _ in worker.tao.submits] == [
        "Guest List - JEWEL Nightclub",
        "Guest List - JEWEL Nightclub",
        "Guest List - OMNIA Nightclub",
    ]
    guest = api.sent[0]
    assert guest["to"] == "guest@example.invalid"
    assert NOTICE in guest["text"]
    assert guest["text"].split("Sunday November 15")[1].startswith(" - OMNIA Nightclub")
    assert "Oh no, we couldn't get you on JEWEL Nightclub, " + NOTICE + " OMNIA Nightclub." in guest["text"]
    assert guest["text"].count(NOTICE) == 1
    assert "Oh no, we couldn&#x27;t get you on JEWEL Nightclub" in guest["html"] or \
        "Oh no, we couldn't get you on JEWEL Nightclub" in guest["html"]
    assert "7025550100" not in guest["text"] and "jarvis" not in guest["to"]


def test_dark_sunday_uses_tao_when_omnia_not_posted(tmp_path):
    tao = MapTao({("TAO Nightclub", "2026-11-15")})
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("sun", raw(venues=["JEWEL Nightclub"], start_date="2026-11-15", end_date="2026-11-15"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    bookings = s.get("sun")["metadata"]["evidence"]["bookings"]
    assert bookings[0]["venue"] == "TAO Nightclub" and bookings[0]["date"] == "2026-11-15"
    assert bookings[0].get("fallback") is True
    assert NOTICE in api.sent[0]["text"]


def test_dark_night_retries_when_fallbacks_also_unposted_even_if_other_nights_booked(tmp_path):
    # Fri/Sat JEWEL operate and are posted; Sunday is dark and fallbacks are not up yet.
    tao = MapTao({
        ("JEWEL Nightclub", "2026-11-13"),
        ("JEWEL Nightclub", "2026-11-14"),
    })
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("j", raw(venues=["JEWEL Nightclub"], start_date="2026-11-13", end_date="2026-11-15"), NOW)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert "other nights already booked" not in (result.get("reason") or "")
    assert "DEFAULT_ROUTING" in (result.get("reason") or "")
    assert s.get("j")["state"] == "retry"
    # One hold-status email (Sunday on hold); the confirmation waits for the whole trip.
    assert len(api.sent) == 1 and "on hold" in api.sent[0]["subject"]
    assert "Sunday November 15 - JEWEL Nightclub" in api.sent[0]["text"]
    # Friday and Saturday were booked; Sunday was not submitted.
    assert len(worker.tao.submits) == 2
    ev = (s.get("j").get("metadata") or {}).get("progress") or {}
    assert ev.get("bookings", {}).get("JEWEL Nightclub|2026-11-13", {}).get("order_id")


def test_operating_venue_unposted_still_retries(tmp_path):
    # Wednesday Hakkasan is on DEFAULT_ROUTING; list not posted, nothing else posted.
    s, api, worker = make(tmp_path, tao=FakeTao(posted=False))
    s.enqueue("h", raw(venues=["Hakkasan Nightclub"], start_date="2026-11-25", end_date="2026-11-25"), NOW)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert "guest list not posted" in result["reason"]
    assert worker.tao.submits == []
    assert len(api.sent) == 1 and "on hold" in api.sent[0]["subject"]


def test_operating_venue_unposted_retries_when_other_nights_booked(tmp_path):
    # Hakkasan operates Wed and Thu. Wed is posted, Thu is not → retry, never park manual.
    tao = MapTao({("Hakkasan Nightclub", "2026-11-25")})
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("h", raw(venues=["Hakkasan Nightclub"], start_date="2026-11-25", end_date="2026-11-26"), NOW)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert "guest list not posted" in result["reason"]
    assert "other nights already booked" not in (result.get("reason") or "")
    # Thomas (Nov 19 2026): the booked night is confirmed now in ONE guest and
    # ONE team email that also says which night is still to come.
    assert [p["to"] for p in api.sent] == ["guest@example.invalid", "team@playmakerentertainment.com"]
    assert "Still to come: Thursday November 26 - Hakkasan Nightclub" in api.sent[0]["text"]
    assert "Waiting (list not posted yet" in api.sent[1]["text"]
    assert len(worker.tao.submits) == 1


def test_fallback_skips_previous_night_club(tmp_path):
    # Saturday already booked at OMNIA (same job). Sunday JEWEL is dark;
    # OMNIA and TAO are both posted, but OMNIA was last night so TAO is used.
    tao = MapTao({
        ("OMNIA Nightclub", "2026-11-15"),
        ("TAO Nightclub", "2026-11-15"),
    })
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("x", raw(venues=["JEWEL Nightclub"], start_date="2026-11-14", end_date="2026-11-15"), NOW)
    worker.ledger.put(
        "x|OMNIA Nightclub|2026-11-14",
        {"state": "booked",
         "record": {"verified": True, "venue": "OMNIA Nightclub", "date": "2026-11-14",
                    "order_id": "PRE-1", "party": {"male_count": 1, "female_count": 2},
                    "fallback": True},
         "meta": {"event": "Guest List - OMNIA Nightclub", "fallback": True, "fallback_from": "JEWEL Nightclub"}},
    )
    result = worker.run_once()
    assert result["status"] == "done", result
    bookings = s.get("x")["metadata"]["evidence"]["bookings"]
    assert [(b["venue"], b["date"]) for b in bookings] == [
        ("OMNIA Nightclub", "2026-11-14"),
        ("TAO Nightclub", "2026-11-15"),
    ]
    assert [ev for ev, _ in worker.tao.submits] == ["Guest List - TAO Nightclub"]


def test_worker_guest_email_notice_only_on_fallback_nights():
    req = {"first_name": "Makayla", "email": "a@b.c", "start_date": "2026-11-13",
           "end_date": "2026-11-15", "female_count": 2, "male_count": 1}
    bookings = [
        {"venue": "JEWEL Nightclub", "date": "2026-11-13", "event": "DJ Buza", "order_id": "A"},
        {"venue": "JEWEL Nightclub", "date": "2026-11-14", "event": "DJ Paradice", "order_id": "B"},
        {"venue": "OMNIA Nightclub", "date": "2026-11-15", "event": "DESEO: Latin Sundays",
         "order_id": "C", "fallback": True},
    ]
    payload = worker_emails.guest_email(req, bookings)
    assert payload["text"].count(OLD_NOTICE) == 1
    assert OLD_NOTICE in payload["text"].split("Sunday November 15", 1)[1]
    assert OLD_NOTICE not in payload["text"].split("Sunday November 15", 1)[0]
    assert "Oh No, You Did Not Meet" in payload["html"]
    assert "Sun, Nov 15" in payload["html"]


def test_closed_requested_falls_back_to_omnia(tmp_path):
    # Friday lists are up but JEWEL is closed; OMNIA is top priority fallback.
    class ClosedJewel(MapTao):
        def listing(self, venue, night):
            if venue == "JEWEL Nightclub":
                return None
            return super().listing(venue, night)

        def posted(self, venue, night):
            return True

    s, api, worker = make(tmp_path, tao=ClosedJewel({("OMNIA Nightclub", "2026-11-13")}))
    # posted() is overridden to True for all, listing None for JEWEL, super listing for others
    worker.tao.open_nights.add(("OMNIA Nightclub", "2026-11-13"))
    s.enqueue("f", raw(venues=["JEWEL Nightclub"], start_date="2026-11-13", end_date="2026-11-13"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    bookings = s.get("f")["metadata"]["evidence"]["bookings"]
    assert bookings[0]["venue"] == "OMNIA Nightclub" and bookings[0].get("fallback") is True
    assert NOTICE in api.sent[0]["text"]
    assert api.sent[0]["to"] == "guest@example.invalid"
    assert api.sent[1]["to"] == "team@playmakerentertainment.com"
    assert "Phone:" not in api.sent[1]["text"]


def test_access_code_falls_back(tmp_path):
    class CodeThenTao(FakeTao):
        def posted(self, venue, night):
            return True

        def listing(self, venue, night):
            base = super().listing(venue, night)
            if venue == "OMNIA Nightclub":
                return {**base, "access_code_required": True}
            return base

    s, api, worker = make(tmp_path, tao=CodeThenTao())
    s.enqueue("s", raw(venues=["OMNIA Nightclub"], start_date="2026-11-15", end_date="2026-11-15"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    bookings = s.get("s")["metadata"]["evidence"]["bookings"]
    assert bookings[0]["venue"] == "TAO Nightclub" and bookings[0].get("fallback") is True
    assert NOTICE in api.sent[0]["text"]


def test_jewel_after_nov_21_routes_to_fallback(tmp_path):
    # Sunday Nov 22, 2026: JEWEL is past the cutoff; OMNIA is posted.
    tao = MapTao({("OMNIA Nightclub", "2026-11-22")})
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("j", raw(venues=["JEWEL Nightclub"], start_date="2026-11-22", end_date="2026-11-22"), NOW)
    # Thomas (Nov 22 2026): a closed venue is never parked; JEWEL after
    # Nov 21 books the fallback chain (OMNIA first).
    result = worker.run_once()
    assert result["status"] == "done", result
    bookings = s.get("j")["metadata"]["evidence"]["bookings"]
    assert [(b["venue"], b["date"]) for b in bookings] == [("OMNIA Nightclub", "2026-11-22")]
    assert bookings[0].get("fallback") is True


def test_marquee_dayclub_added_when_open(tmp_path):
    tao = MapTao({
        ("Marquee Nightclub", "2026-11-25"),
        ("Marquee Dayclub", "2026-11-25"),
    })
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("m", raw(venues=["Marquee Nightclub"], start_date="2026-11-25", end_date="2026-11-25"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    bookings = s.get("m")["metadata"]["evidence"]["bookings"]
    venues = sorted((b["venue"], b["date"]) for b in bookings)
    assert venues == [
        ("Marquee Dayclub", "2026-11-25"),
        ("Marquee Nightclub", "2026-11-25"),
    ]
    assert "Marquee Dayclub" in api.sent[0]["text"]


def test_marquee_dayclub_skipped_when_not_posted(tmp_path):
    tao = MapTao({("Marquee Nightclub", "2026-11-25")})
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("m", raw(venues=["Marquee Nightclub"], start_date="2026-11-25", end_date="2026-11-25"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    bookings = s.get("m")["metadata"]["evidence"]["bookings"]
    assert [b["venue"] for b in bookings] == ["Marquee Nightclub"]


def test_lavo_requested_is_booked(tmp_path):
    tao = MapTao({("LAVO Party Brunch", "2026-11-14")})
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("l", raw(venues=["LAVO Party Brunch"], start_date="2026-11-14", end_date="2026-11-14"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert s.get("l")["metadata"]["evidence"]["bookings"][0]["venue"] == "LAVO Party Brunch"
    assert len(worker.tao.submits) == 1  # no nightclub fallback


def test_source_policy_manual_clubs_and_omnia_jewel_rules():
    import queue_service as q
    today = date(2026, 11, 13)  # Friday
    liv = raw(venues=["LIV"], start_date="2026-11-14", end_date="2026-11-14")
    # Nov 21 2026: LIV, XS and Encore left manual. Dec 11 2026: LIV is Speakeasy;
    # XS and Encore stay on urvenue. None of them are parked for review.
    assert q.source_policy("r", liv, today) == ""
    xs = raw(venues=["XS Nightclub"], start_date="2026-11-14", end_date="2026-11-14")
    assert q.source_policy("r", xs, today) == ""
    ebc = raw(venues=["EBC"], start_date="2026-11-14", end_date="2026-11-14")
    assert q.source_policy("r", ebc, today) == ""
    # Thomas (Nov 22 2026): same-day OMNIA Fri/Sat and JEWEL after Nov 21 are
    # closed nights the worker falls back from, never parked for review.
    omnia = raw(venues=["OMNIA Nightclub"], start_date="2026-11-13", end_date="2026-11-13")
    assert q.source_policy("r", omnia, today) == ""
    later = raw(venues=["OMNIA Nightclub"], start_date="2026-11-14", end_date="2026-11-14")
    assert q.source_policy("r", later, today) == ""
    jewel = raw(venues=["JEWEL Nightclub"], start_date="2026-11-22", end_date="2026-11-22")
    assert q.source_policy("r", jewel, today) == ""


def test_fallback_venues_put_omnia_first_and_skip_jewel_after_cutoff():
    from rules_engine import fallback_venues_for
    friday = fallback_venues_for(date(2026, 11, 13))
    assert friday[0] == "OMNIA Nightclub"
    assert "JEWEL Nightclub" in friday
    after = fallback_venues_for(date(2026, 11, 22))
    assert after[0] == "OMNIA Nightclub"
    assert "JEWEL Nightclub" not in after
    # No two nights in a row: OMNIA last night moves it to the end.
    after_omnia = fallback_venues_for(date(2026, 11, 15), previous_night_venue="OMNIA Nightclub")
    assert after_omnia[0] != "OMNIA Nightclub"
    assert after_omnia[-1] == "OMNIA Nightclub"



def test_dark_venue_skips_tao_lookup(tmp_path):
    """JEWEL is not open Sunday; do not look it up on TAO, book OMNIA instead."""
    tao = MapTao({("OMNIA Nightclub", "2026-11-15")})
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("s", raw(venues=["JEWEL Nightclub"], start_date="2026-11-15", end_date="2026-11-15"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert ("JEWEL Nightclub", "2026-11-15") not in worker.tao.lookups
    assert ("OMNIA Nightclub", "2026-11-15") in worker.tao.lookups
    bookings = s.get("s")["metadata"]["evidence"]["bookings"]
    assert bookings[0]["venue"] == "OMNIA Nightclub" and bookings[0].get("fallback") is True


def test_operating_unposted_still_retries_without_fallback(tmp_path):
    """Hakkasan operates Wednesday; an unposted list retries and does not jump to fallback."""
    tao = MapTao({("OMNIA Nightclub", "2026-11-25")})
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("h", raw(venues=["Hakkasan Nightclub"], start_date="2026-11-25", end_date="2026-11-25"), NOW)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert "guest list not posted" in result["reason"]
    assert worker.tao.submits == []
    assert ("Hakkasan Nightclub", "2026-11-25") in worker.tao.lookups


def test_lavo_on_a_dark_day_is_skipped_without_lookup(tmp_path):
    """LAVO is Saturday-only; Friday in a range is skipped with no TAO lookup."""
    tao = MapTao({
        ("LAVO Party Brunch", "2026-11-14"),
        ("Marquee Dayclub", "2026-11-13"),
        ("Marquee Dayclub", "2026-11-14"),
    })
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("l", raw(venues=["LAVO Party Brunch"], start_date="2026-11-13", end_date="2026-11-14"), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert ("LAVO Party Brunch", "2026-11-13") not in worker.tao.lookups
    venues = sorted((b["venue"], b["date"]) for b in s.get("l")["metadata"]["evidence"]["bookings"])
    assert ("LAVO Party Brunch", "2026-11-14") in venues
    assert ("LAVO Party Brunch", "2026-11-13") not in venues


# Tom (Dec 3 2026): an OPEN list that caps each submission (TAO max 10F / 10M) is not a
# closed list. Abigail Berry's 15F/15M Ritual Sundays order got an "On hold" email while TAO and
# OMNIA were both open. Make as many submissions on the list as the full party needs.
import booking_worker as bw


class CappedTao(MapTao):
    def __init__(self, open_nights, refuse=None, uncertain_on=None):
        super().__init__(open_nights)
        self.refuse = refuse or {}          # (venue, nth submit at that venue) -> reason
        self.uncertain_on = uncertain_on    # nth submit overall that raises SubmissionUncertain
        self.log = []

    def listing(self, venue, night):
        item = super().listing(venue, night)
        if item:
            item["capacity"] = {"female": 10, "male": 10}
            item["event"] = f"Guest List - {venue}"
        return item

    def submit(self, listing, guest, *, rehearse, screenshot_path, before_submit):
        venue = listing["event"].replace("Guest List - ", "")
        nth = 1 + sum(1 for v, _, _ in self.log if v == venue)
        self.log.append((venue, guest["female_count"], guest["male_count"]))
        if (venue, nth) in self.refuse:
            return {"verified": False, "reason": self.refuse[(venue, nth)]}
        if self.uncertain_on == len(self.log):
            before_submit()
            import tao_portal
            raise tao_portal.SubmissionUncertain("spinner")
        before_submit()
        n = len(self.log)
        return {"verified": True, "confirmation_id": f"ORDER-{n}",
                "confirmation_url": f"https://tickets.taogroup.com/orders/confirmation/order-{n}"}


def _big(**kw):
    return raw(venues=["TAO Nightclub"], start_date="2026-12-20", end_date="2026-12-20",
               female_count="15", male_count="15", **kw)


def test_split_party_chunks():
    cap = {"female": 10, "male": 10}
    assert bw._split_party({"female_count": 15, "male_count": 15}, cap) == [
        {"female_count": 10, "male_count": 10}, {"female_count": 5, "male_count": 5}]
    assert bw._split_party({"female_count": 25, "male_count": 3}, cap) == [
        {"female_count": 10, "male_count": 3}, {"female_count": 10, "male_count": 0},
        {"female_count": 5, "male_count": 0}]
    assert bw._split_party({"female_count": 10, "male_count": 10}, cap) == [{"female_count": 10, "male_count": 10}]
    assert bw._split_party({"female_count": 15, "male_count": 0}, None) == [{"female_count": 15, "male_count": 0}]
    assert len(bw._split_party({"female_count": 15, "male_count": 15}, {"female": 0, "male": 10})) == 1


def test_party_over_cap_is_split_on_the_same_list_one_confirmation_no_hold(tmp_path):
    s, api, worker = make(tmp_path, tao=CappedTao({("TAO Nightclub", "2026-12-20")}))
    s.enqueue("cap", _big(), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert worker.tao.log == [("TAO Nightclub", 10, 10), ("TAO Nightclub", 5, 5)]
    bookings = s.get("cap")["metadata"]["evidence"]["bookings"]
    assert len(bookings) == 1
    b = bookings[0]
    assert b["venue"] == "TAO Nightclub" and not b.get("fallback")
    assert b["party"] == {"female_count": 15, "male_count": 15}
    assert b["order_ids"] == ["ORDER-1", "ORDER-2"] and b["order_id"] == "ORDER-1"
    assert [x["party"] for x in b["splits"]] == [{"female_count": 10, "male_count": 10},
                                                 {"female_count": 5, "male_count": 5}]
    assert "remainder" not in b
    assert [m["to"] for m in api.sent] == ["guest@example.invalid", "team@playmakerentertainment.com"]
    guest, team = api.sent
    assert "on hold" not in guest["subject"].lower()
    assert "ORDER-1 + ORDER-2" in guest["text"]
    assert "30 guests" in guest["html"] or "30" in guest["html"]
    assert "vip" not in guest["text"].lower() and "skip" not in guest["text"].lower()
    assert "submitted in 2 parts" in team["text"] and "10F 10M (ORDER-1) + 5F 5M (ORDER-2)" in team["text"]


def test_second_submission_refused_sends_remainder_to_another_open_list(tmp_path):
    tao = CappedTao({("TAO Nightclub", "2026-12-20"), ("OMNIA Nightclub", "2026-12-20")},
                    refuse={("TAO Nightclub", 2): "Female Guest List quantity 5 is not available"})
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("cap2", _big(), NOW)
    result = worker.run_once()
    assert result["status"] == "done", result
    assert tao.log[:3] == [("TAO Nightclub", 10, 10), ("TAO Nightclub", 5, 5), ("OMNIA Nightclub", 5, 5)]
    bookings = {b["venue"]: b for b in s.get("cap2")["metadata"]["evidence"]["bookings"]}
    assert bookings["TAO Nightclub"]["party"] == {"female_count": 10, "male_count": 10}
    assert bookings["OMNIA Nightclub"]["party"] == {"female_count": 5, "male_count": 5}
    assert bookings["OMNIA Nightclub"]["split_of"] == "TAO Nightclub"
    assert not bookings["OMNIA Nightclub"].get("fallback")
    assert [m["to"] for m in api.sent] == ["guest@example.invalid", "team@playmakerentertainment.com"]
    guest, team = api.sent
    assert "split across" in guest["text"] and "couldn't get you on" not in guest["text"]
    assert "remainder of the party (5F 5M)" in team["text"]


def test_remainder_with_no_open_list_retries_without_hold_and_never_rebooks_first_part(tmp_path):
    tao = CappedTao({("TAO Nightclub", "2026-12-20")},
                    refuse={("TAO Nightclub", 2): "Female Guest List quantity 5 is not available"})
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("cap3", _big(), NOW)
    result = worker.run_once()
    assert result["status"] == "retry", result
    assert api.sent == []  # no hold email, no confirmation yet
    first_pass = len(tao.log)
    assert tao.log[0] == ("TAO Nightclub", 10, 10)
    # Next pass: the 10/10 is never resubmitted; only the remainder is attempted again.
    worker.run_once()
    assert ("TAO Nightclub", 10, 10) not in tao.log[first_pass:]


def test_unconfirmed_second_submission_is_never_resubmitted(tmp_path):
    tao = CappedTao({("TAO Nightclub", "2026-12-20")}, uncertain_on=2)
    s, api, worker = make(tmp_path, tao=tao)
    s.enqueue("cap4", _big(), NOW)
    result = worker.run_once()
    assert result["status"] in ("uncertain", "manual"), result
    count = len(tao.log)
    worker.run_once()
    assert len(tao.log) == count
    assert api.sent == []


def test_party_within_cap_is_one_submission(tmp_path):
    s, api, worker = make(tmp_path, tao=CappedTao({("TAO Nightclub", "2026-12-20")}))
    s.enqueue("ok", raw(venues=["TAO Nightclub"], start_date="2026-12-20", end_date="2026-12-20",
                        female_count="10", male_count="4"), NOW)
    assert worker.run_once()["status"] == "done"
    assert worker.tao.log == [("TAO Nightclub", 10, 4)]
    b = s.get("ok")["metadata"]["evidence"]["bookings"][0]
    assert "order_ids" not in b and "splits" not in b
