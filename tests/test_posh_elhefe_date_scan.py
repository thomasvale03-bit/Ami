"""El Hefe Jan 29 2027 orders (Dec 31 2026): Posh lookup failed and AMY
confirmed a guessed night (Dec 30)."""
import os
import unittest
from datetime import date, datetime, timezone
from unittest import mock

import main
import posh_lookup as pl
import posh_webhook as pw
import gmail_client

TARGET = "6b33e080836a8001e98ee359"


def page(eid, slug, start):
    return (f'<meta property="og:url" content="https://posh.vip/e/{slug}">'
            f'"eventId":"{eid}","startDate":"{start}"')


class ElHefeScanTests(unittest.TestCase):
    def test_far_future_child_found_by_date_scan(self):
        # Separately minted child ids (different random bytes), carousel without the target.
        pages = {}
        for day, eid in ((31, "6b33e080eaecf0e50f82cf72"),):
            pages[f"el-hefe-2026-12-{day}-9-0"] = page(eid, f"el-hefe-2026-12-{day}-9-0", "2026-12-30T20:00:00-07:00")
        for d in range(1, 29):
            pages[f"el-hefe-2027-1-{d}-9-0"] = page(f"6b33e080{d:016x}", f"el-hefe-2027-1-{d}-9-0", "2027-01-01T20:00:00-07:00")
        pages["el-hefe-2027-1-30-9-0"] = page(TARGET, "el-hefe-2027-1-30-9-0", "2027-01-29T20:00:00-07:00")
        calls = []

        def fetch(url):
            slug = url.rsplit("/", 1)[1]
            calls.append(slug)
            return pages.get(slug, "<html>not found</html>")

        pl.reset_cache()
        start = pl.real_start(TARGET, "EL HEFE", datetime(2026, 12, 31, 12, 53, tzinfo=timezone.utc),
                              fetch=fetch, sleep=lambda s: None,
                              event_start="2026-12-31T02:00:00.000Z", event_end=None)
        self.assertEqual(start, datetime.fromisoformat("2027-01-29T20:00:00-07:00"))
        self.assertLessEqual(len(calls), pl.MAX_FETCHES)
        night, how, _ = pw.resolve_night({
            "event_id": TARGET, "event_name": "EL HEFE", "event_start": "2026-12-31T02:00:00.000Z",
            "date_purchased": "2026-12-31T12:53:00.000Z"}, lookup=lambda *a, **k: start)
        self.assertEqual((night, how), (date(2027, 1, 29), "posh_page"))


class UnverifiedNightTests(unittest.TestCase):
    def payload(self, **kw):
        p = {"event_id": TARGET, "event_name": "EL HEFE", "event_start": "2026-12-31T02:00:00.000Z",
             "date_purchased": "2026-12-31T08:06:00.000Z", "order_number": "301137397",
             "account_email": "guest@example.com", "account_first_name": "A", "account_last_name": "B"}
        p.update(kw)
        return p

    def test_andreya_event_start_fallback_is_review(self):
        night, how, _ = pw.resolve_night(self.payload(), lookup=lambda *a, **k: None)
        self.assertEqual(how, pw.UNVERIFIED_RULE)
        self.assertTrue(pw.needs_review(pw.to_signup_text(self.payload(), night, how)))

    def test_series_guess_still_review(self):
        _, how, _ = pw.resolve_night(self.payload(date_purchased="2026-12-31T12:53:00.000Z"),
                                     lookup=lambda *a, **k: None)
        self.assertEqual(how, pw.REVIEW_RULE)

    def test_custom_field_date_kept(self):
        p = self.payload(custom_fields=[{"prompt": "What date?", "answer": "2027-01-29"}])
        _, how, _ = pw.resolve_night(p, lookup=lambda *a, **k: None)
        self.assertEqual(how, "custom_field")


class ScottsdaleHoldTests(unittest.TestCase):
    def body(self, how):
        p = {"event_id": TARGET, "event_name": "EL HEFE", "event_start": "2026-12-31T02:00:00.000Z",
             "date_purchased": "2026-12-31T12:53:00.000Z", "order_number": "301140729",
             "account_email": "guest@example.com", "account_first_name": "Nnenna", "account_last_name": "Aliche",
             "items": [{"name": "Female | Guest List"}]}
        return pw.to_signup_text(p, date(2026, 12, 30), how, brand="playmaker")

    def run_handle(self, body):
        sent = []
        env = {"AMY_GUEST_CONFIRMATION": "true", "POSH_CONSENT_ON_FILE": "true", "AMY_QUEUE_ENABLED": "true"}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(gmail_client, "get_plain_text_body", return_value=({}, body)), \
             mock.patch.object(gmail_client, "get_subject", return_value="NEW POSH SIGNUP"), \
             mock.patch.object(gmail_client, "posh_order_already_handled", return_value=False), \
             mock.patch.object(gmail_client, "already_sent", return_value=False), \
             mock.patch.object(main, "handle_scottsdale_request", side_effect=lambda *a: sent.append(a) or "sent") as h, \
             mock.patch.object(main.job_tracker, "get", return_value=None), \
             mock.patch.object(main.job_tracker, "record") as rec:
            out = main.handle_message(mock.MagicMock(), "m-hefe", dry_run=False, labels={})
        return out, h, rec

    def test_guessed_night_is_held_without_confirmation(self):
        for how in (pw.REVIEW_RULE, pw.UNVERIFIED_RULE):
            out, h, rec = self.run_handle(self.body(how))
            h.assert_not_called()
            self.assertEqual(out, gmail_client.EXCEPTION_LABEL)
            self.assertEqual(rec.call_args.kwargs.get("status"), "needs_review")

    def test_verified_night_still_confirmed(self):
        out, h, rec = self.run_handle(self.body("posh_page"))
        h.assert_called_once()


if __name__ == "__main__":
    unittest.main()
