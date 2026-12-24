"""Verified venue operating schedule: dark nights skip TAO and go to fallback."""
from datetime import date

from config import rules
from rules_engine import fallback_venues_for, venue_operates_that_night


def test_verified_open_days_and_hours():
    sunday, monday, wednesday, friday, saturday = (
        date(2026, 11, 15), date(2026, 11, 16), date(2026, 11, 25),
        date(2026, 11, 13), date(2026, 11, 14),
    )
    assert rules.venue_open_on("OMNIA Nightclub", sunday) is True
    assert rules.venue_open_on("OMNIA Nightclub", monday) is False
    assert rules.venue_open_on("Hakkasan Nightclub", wednesday) is True
    assert rules.venue_open_on("Hakkasan Nightclub", sunday) is False
    assert rules.venue_open_on("JEWEL Nightclub", friday) is True
    assert rules.venue_open_on("JEWEL Nightclub", sunday) is False
    assert rules.venue_open_on("JEWEL Nightclub", date(2026, 11, 21)) is True
    assert rules.venue_open_on("JEWEL Nightclub", date(2026, 11, 22)) is False
    assert rules.venue_open_on("JEWEL Nightclub", date(2026, 11, 23)) is False  # Monday after last night
    assert rules.venue_open_on("Marquee Nightclub", monday) is True
    assert rules.venue_open_on("Marquee Nightclub", sunday) is False
    assert rules.venue_open_on("TAO Nightclub", sunday) is True
    assert rules.venue_open_on("TAO Nightclub", monday) is False
    # Thomas (Dec 24 2026): Marquee Dayclub days pending until he updates them (tbd).
    assert rules.venue_open_on("Marquee Dayclub", monday) is None
    assert rules.VENUE_SCHEDULE["Marquee Dayclub"]["status"] == "tbd"
    assert rules.VENUE_SCHEDULE["Marquee Dayclub"]["days"] == []
    assert rules.venue_open_on("LAVO Party Brunch", saturday) is True
    assert rules.venue_open_on("LAVO Party Brunch", friday) is False
    assert rules.venue_open_on("LAVO Party Brunch", date(2027, 4, 3)) is False  # out of Oct-Mar season
    assert rules.venue_open_on("Drai's", thursday := date(2026, 11, 19)) is True
    assert rules.venue_open_on("Drai's After Hours", monday) is False
    assert rules.VENUE_SCHEDULE["OMNIA Nightclub"]["doors"] == "10:30 PM"
    assert rules.VENUE_SCHEDULE["Marquee Dayclub"]["closes"] == "6:00 PM"
    assert rules.VENUE_SCHEDULE["LAVO Party Brunch"]["doors"] == "12:00 PM"
    assert rules.VENUE_SCHEDULE["Drai's After Hours"]["doors"] == "1:00 AM"


def test_tbd_venues_are_never_treated_as_closed():
    friday = date(2026, 11, 13)
    for name in ("Marquee Dayclub", "LIV Beach", "Encore Beach Club",
                 "TAO Beach Dayclub", "OMNIA Dayclub", "Palm Tree Beach Club",
                 "Liquid Pool Lounge"):
        entry = rules.venue_schedule(name)
        assert entry and entry["status"] == "tbd" and entry["days"] == []
        assert rules.venue_open_on(name, friday) is None


def test_operates_uses_schedule_and_tbd_keeps_heuristic():
    sunday = date(2026, 11, 15)
    monday = date(2026, 11, 16)
    assert venue_operates_that_night("Hakkasan Nightclub", sunday) is False
    assert venue_operates_that_night("Marquee Nightclub", monday) is True
    assert venue_operates_that_night("OMNIA Nightclub", monday) is False
    # XS verified Fri/Sat (Thomas, Dec 24 2026): Friday operates, Wednesday does not.
    assert venue_operates_that_night("XS Nightclub", date(2026, 11, 13)) is True
    assert venue_operates_that_night("XS Nightclub", date(2026, 11, 18)) is False


def test_fallback_list_skips_venues_that_do_not_operate():
    sunday = fallback_venues_for(date(2026, 11, 15))
    assert sunday[0] == "OMNIA Nightclub"
    assert "TAO Nightclub" in sunday
    assert "Hakkasan Nightclub" not in sunday
    assert "JEWEL Nightclub" not in sunday
    assert "Marquee Nightclub" not in sunday
    friday = fallback_venues_for(date(2026, 11, 13))
    assert "Hakkasan Nightclub" in friday
    assert "Marquee Nightclub" in friday


def test_xs_closed_on_sundays_other_days_still_tbd():
    # Thomas (Dec 1 2026): XS has no Sundays.
    # Thomas (Dec 24 2026): normal week XS is open Friday and Saturday only.
    sunday, friday, saturday = date(2026, 11, 15), date(2026, 11, 13), date(2026, 11, 14)
    entry = rules.venue_schedule("XS Nightclub")
    assert entry["status"] == "verified" and entry["days"] == ["Friday", "Saturday"]
    assert "Sunday" in entry["closed_days"]
    assert rules.venue_open_on("XS Nightclub", sunday) is False
    assert venue_operates_that_night("XS Nightclub", sunday) is False
    assert rules.venue_open_on("XS Nightclub", friday) is True
    assert rules.venue_open_on("XS Nightclub", saturday) is True
    for closed in (date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 19)):
        assert rules.venue_open_on("XS Nightclub", closed) is False
    fb = fallback_venues_for(sunday, skip={"XS Nightclub"})
    assert fb[0] == "OMNIA Nightclub"
    assert "TAO Nightclub" in fb and fb.index("TAO Nightclub") == 1


def test_normal_week_from_thomas_dec_24():
    """Thomas (Dec 24 2026, 2:39 PM Vegas) normal weekly schedule."""
    week = {  # Mon 2026-12-21 .. Sun 2026-12-27
        "Monday": date(2026, 12, 21), "Tuesday": date(2026, 12, 22),
        "Wednesday": date(2026, 12, 23), "Thursday": date(2026, 12, 24),
        "Friday": date(2026, 12, 25), "Saturday": date(2026, 12, 26),
        "Sunday": date(2026, 12, 27),
    }
    expected = {
        "OMNIA Nightclub": {"Tuesday", "Thursday", "Friday", "Saturday", "Sunday"},
        "Hakkasan Nightclub": {"Wednesday", "Thursday", "Friday", "Saturday"},
        "Marquee Nightclub": {"Monday", "Wednesday", "Friday", "Saturday"},
        "TAO Nightclub": {"Thursday", "Friday", "Saturday", "Sunday"},
        "Drai's After Hours": {"Thursday", "Friday", "Saturday", "Sunday"},
        "XS Nightclub": {"Friday", "Saturday"},
        "LIV Nightclub": {"Friday", "Saturday", "Sunday"},
        "ZOUK Nightclub": {"Friday", "Saturday"},
        "LAVO Party Brunch": {"Saturday"},
    }
    for venue, days in expected.items():
        assert rules.VENUE_SCHEDULE[venue]["status"] == "verified", venue
        for name, day in week.items():
            assert rules.venue_open_on(venue, day) is (name in days), (venue, name)
    # Aliases resolve to the same schedule key.
    for alias in ("ZOUK", "Zouk Nightclub", "ZOUK Nightclub", "zouk las vegas"):
        assert rules.normalize_venue_name(alias) == "ZOUK Nightclub"
        assert rules.venue_open_on(alias, week["Friday"]) is True
        assert rules.venue_open_on(alias, week["Thursday"]) is False
    for alias in ("XS", "LIV"):
        assert rules.venue_open_on(alias, week["Friday"]) is True
    assert rules.venue_open_on("LIV", week["Sunday"]) is True
    assert rules.venue_open_on("LIV", week["Thursday"]) is False
    mdc = rules.VENUE_SCHEDULE["Marquee Dayclub"]
    assert mdc["status"] == "tbd" and mdc["days"] == []
    assert mdc["doors"] == "11:00 AM" and mdc["closes"] == "6:00 PM"
    for day in week.values():
        assert rules.venue_open_on("Marquee Dayclub", day) is None


def test_fallback_order_approved_dec_24(monkeypatch, tmp_path):
    """Tom, Dec 24 2026 2:49 PM Vegas: day-by-day fallback order."""
    from rules_engine import fallback_venues_for
    # No night-rules overrides: pure normal-week schedule.
    monkeypatch.setenv("NIGHT_RULES_DIR", str(tmp_path))
    monkeypatch.setenv("LIV_NIGHT_RULES", str(tmp_path / "none-liv.json"))
    monkeypatch.setenv("XS_NIGHT_RULES", str(tmp_path / "none-xs.json"))
    want = {
        4: ["Marquee Nightclub"],
        5: ["OMNIA Nightclub"],
        6: ["Hakkasan Nightclub", "Marquee Nightclub"],
        7: ["OMNIA Nightclub", "Hakkasan Nightclub", "TAO Nightclub"],
        8: ["OMNIA Nightclub", "Hakkasan Nightclub", "Marquee Nightclub", "TAO Nightclub",
            "XS Nightclub", "LIV Nightclub"],
        9: ["OMNIA Nightclub", "Marquee Nightclub", "Hakkasan Nightclub", "TAO Nightclub",
            "LIV Nightclub", "XS Nightclub"],
        10: ["OMNIA Nightclub", "TAO Nightclub", "LIV Nightclub"],
    }
    for d, order in want.items():
        day = date(2027, 1, d)
        assert fallback_venues_for(day) == order, (day, fallback_venues_for(day))
        assert "JEWEL Nightclub" not in fallback_venues_for(day)
    # Same-day Friday/Saturday: OMNIA skipped (advance only), rest unchanged.
    fri, sat = date(2027, 1, 8), date(2027, 1, 9)
    assert fallback_venues_for(fri, today=fri) == want[8][1:]
    assert fallback_venues_for(sat, today=sat) == want[9][1:]
    # A night-rules closed / no-list night drops XS and LIV from the tail.
    (tmp_path / "xs-night-rules.json").write_text(
        '{"nights": {"XS Nightclub|2027-01-08": {"closed": true, "no_list": true}}}')
    (tmp_path / "liv-night-rules.json").write_text(
        '{"nights": {"LIV Nightclub|2027-01-08": {"closed": true, "no_list": true}}}')
    assert fallback_venues_for(fri) == want[8][:4]
