"""XS confirmations drop the XS guest list terms box and, when every night is XS,
the Before you go box (Tom, Dec 31 2026 3:43 PM Arizona). Playmaker and
GuestlistGo, first and updated sends, HTML and plain text. Mixed trips keep
Before you go; other venues are unchanged.
"""
import worker_emails as we

GG = {"hold_brand": "guestlistgo", "source": "guestlistgo"}
ARRIVE = "Arrive early and bring a valid, government-issued 21+ photo ID."


def bk(venue, d, system="urvenue"):
    return {"venue": venue, "date": d, "order_id": "UV-1234ABCD" if system == "urvenue" else "abc123",
            "system": system, "event": "Marc Stout", "event_time": "10:30pm",
            "party": {"female_count": 2, "male_count": 1}}


def render(bookings, raw=None, update=False):
    ds = sorted(b["date"] for b in bookings)
    req = {"first_name": "Sample", "last_name": "Guest", "email": "guest@example.invalid",
           "start_date": ds[0], "end_date": ds[-1], "female_count": 2, "male_count": 1}
    return we.guest_email(req, bookings, update=update, raw=raw)


def no_terms(p):
    assert "XS GUEST LIST TERMS" not in p["html"] and "XS guest list terms" not in p["text"]


def test_xs_only_drops_terms_and_before_you_go():
    for bs in ([bk("XS Nightclub", "2027-01-02")],
               [bk("XS Nightclub", "2027-01-01"), bk("XS Nightclub", "2027-01-02")]):
        for raw in (None, GG):
            for update in (False, True):
                p = render(bs, raw, update)
                no_terms(p)
                assert "Before you go" not in p["html"] and "<!-- Before you go -->" not in p["html"]
                assert ARRIVE not in p["text"]
                # everything else stays
                assert "Accessing Your Reservation" in p["html"] and "Accessing Your Reservation" in p["text"]
                assert "All guest list spots are subject to capacity." in p["text"]
                assert "Your Nights" in p["html"] or "YOUR NIGHTS" in p["html"]
                assert "Questions?" in p["text"]


def test_mixed_trip_drops_xs_terms_but_keeps_before_you_go():
    for other in (bk("Hakkasan Nightclub", "2027-01-01", "tao"),
                  bk("LIV Nightclub", "2027-01-01", "speakeasy"),
                  bk("Encore Beach Club", "2027-01-02")):
        for raw in (None, GG):
            p = render([other, bk("XS Nightclub", "2027-01-02")], raw, update=True)
            no_terms(p)
            assert "Before you go" in p["html"]
            assert ARRIVE in p["text"]


def test_non_xs_emails_keep_before_you_go():
    for b in (bk("Encore Beach Club", "2027-01-02"), bk("Hakkasan Nightclub", "2027-01-01", "tao"),
              bk("LIV Nightclub", "2027-01-01", "speakeasy")):
        for raw in (None, GG):
            p = render([b], raw)
            assert "Before you go" in p["html"]
            assert ARRIVE in p["text"]
