"""Scottsdale venues (and unrecognized venues) never route to TAO Vegas."""
import os
import pathlib
import unittest
from unittest import mock

import assisted_jobs
import gmail_client
import main
import posh
import tao_portal
from config import rules
from templates import html_emails
from rules_engine import ActionNeeded, normalize_guest_request

FIX = pathlib.Path(__file__).parent / "fixtures"
FORM = (FIX / "new_form.txt").read_text()
POSH = (FIX / "posh_signup.txt").read_text()
CATALOG = {("JEWEL Nightclub", __import__("datetime").date(2026, 10, 30)): {"url": "https://tickets.taogroup.com/e/jewel"},
           ("Marquee Dayclub", __import__("datetime").date(2026, 10, 30)): {"url": "https://tickets.taogroup.com/e/mdc"}}


def raw(venues):
    return {"authorization": "YES", "submitted_at": "2026-10-01", "female_count": "1",
            "male_count": "1", "email": "a@b.com", "start_date": "2026-10-16",
            "end_date": "2026-10-16", "venues": venues, "source_message_id": "m"}


class RulesTests(unittest.TestCase):
    def test_is_scottsdale(self):
        for v in ("Almost Famous", "Riot House Scottsdale", "RIOT HOUSE", "Scottsdale Saturdays"):
            self.assertTrue(rules.is_scottsdale(v), v)
        for v in ("JEWEL Nightclub", "Marquee Dayclub", "Drai's", ""):
            self.assertFalse(rules.is_scottsdale(v), v)

    def test_normalize_rejects_scottsdale(self):
        for v in ("Almost Famous", "Riot House Scottsdale"):
            with self.assertRaises(ActionNeeded) as cm:
                normalize_guest_request(raw([v]))
            self.assertIn("Scottsdale", cm.exception.issue)

    def test_normalize_rejects_unknown_venue(self):
        with self.assertRaises(ActionNeeded):
            normalize_guest_request(raw(["Some Random Club"]))

    def test_known_venue_still_ok(self):
        self.assertEqual(normalize_guest_request(raw(["jewel"]))["requested_venues"], ["JEWEL Nightclub"])

    def test_posh_scottsdale_event_not_mapped_to_vegas(self):
        self.assertIsNone(posh.venue_from_event("Almost Famous Scottsdale | Guestlist"))
        self.assertIsNone(posh.venue_from_event("Riot House Marquee Night"))
        body = POSH.replace("Playmaker Tuesdays at OMNIA", "Almost Famous Saturday Guestlist")
        self.assertEqual(posh.parse_signup("m", body)["venues"], ["Almost Famous Saturday Guestlist"])


class HandleMessageTests(unittest.TestCase):
    def _handle(self, text, queue_on=False, already_handled=False, already_confirmed=False,
                needs_review=False, env=None):
        sent, notes, enqueued = [], [], []
        environ = {"AMY_CONCIERGE": "true", "AMY_GUEST_CONFIRMATION": "true",
                   "ASSISTED_SIGNUP": "true", "POSH_CONSENT_ON_FILE": "true",
                   "AMY_QUEUE_ENABLED": "true" if queue_on else ""}
        if env:
            environ.update(env)
        with mock.patch.dict(os.environ, environ, clear=False), \
             mock.patch.object(gmail_client, "get_plain_text_body", return_value=({}, text)), \
             mock.patch.object(gmail_client, "posh_order_already_handled", return_value=already_handled), \
             mock.patch.object(gmail_client, "already_sent", return_value=already_confirmed), \
             mock.patch.object(gmail_client, "website_ref_already_handled", return_value=False), \
             mock.patch.object(gmail_client, "send_once",
                               side_effect=lambda *a, **k: sent.append((a, k)) or True), \
             mock.patch.object(main.amyi, "notify", side_effect=lambda *a, **k: notes.append((a, k))), \
             mock.patch.object(assisted_jobs, "assisted_on", return_value=True), \
             mock.patch.object(tao_portal, "submit_registration") as submit, \
             mock.patch.object(tao_portal, "catalog_snapshot", return_value=CATALOG), \
             mock.patch.object(main, "send_assisted_jobs") as jobs, \
             mock.patch.object(main.posh_webhook, "needs_review", return_value=needs_review), \
             mock.patch.object(main.queue_service, "enqueue",
                               side_effect=lambda *a, **k: enqueued.append((a, k)) or {"state": "queued"}), \
             mock.patch.object(main, "datetime") as dt:
            dt.now.return_value = __import__("datetime").datetime(2026, 10, 1, 12, 0)
            out = main.handle_message(mock.MagicMock(), "m1", dry_run=False, labels={})
        return out, sent, notes, submit, jobs, enqueued

    def _assert_no_tao(self, out, sent, submit, jobs, expected_label=gmail_client.PROCESSED_LABEL):
        self.assertEqual(out, expected_label)
        submit.assert_not_called()
        jobs.assert_not_called()
        for a, k in sent:
            self.assertNotIn("JEWEL", str(a))
            self.assertNotIn("Marquee", str(a))

    def test_contact_form_riot_house(self):
        out, sent, notes, submit, jobs, enqueued = self._handle(
            FORM.replace("Requested venues: Omnia Nightclub", "Requested venues: Riot House Scottsdale"))
        self._assert_no_tao(out, sent, submit, jobs, gmail_client.PROCESSED_LABEL)
        self.assertEqual(len(sent), 2)  # guest confirmation + website team summary
        self.assertIn("You're on the list: Riot House", sent[0][0][3])
        self.assertEqual(notes, [])  # mark_job suppresses Grok Bot contact_form wake

    def test_posh_almost_famous(self):
        out, sent, notes, submit, jobs, enqueued = self._handle(
            POSH.replace("Playmaker Tuesdays at OMNIA", "Almost Famous Guestlist"))
        self._assert_no_tao(out, sent, submit, jobs, gmail_client.PROCESSED_LABEL)
        self.assertEqual(len(sent), 2)  # guest confirmation + team summary (always, incl. Posh AF/Riot House)
        self.assertIn("You're on the list: Almost Famous", sent[0][0][3])
        self.assertTrue(sent[1][0][3].startswith("Signed up: "))
        self.assertEqual(sent[1][0][2], rules.PLAYMAKER_EMAIL)
        self.assertEqual(enqueued, [])
        self.assertEqual(notes, [])
        blob = "\n".join(str(a) + str(k) for a, k in sent)
        self.assertNotIn("+16025550100", blob)
        self.assertNotRegex(blob, r"(?i)\bphone\b")
        self.assertNotIn("jarvis", blob.lower())
        self.assertNotIn("infojarvis", blob.lower())


    def test_posh_almost_famous_sends_in_queue_mode(self):
        """Queue mode must not swallow Riot House / Almost Famous confirmations."""
        out, sent, notes, submit, jobs, enqueued = self._handle(
            POSH.replace("Playmaker Tuesdays at OMNIA", "Almost Famous Guestlist"),
            queue_on=True)
        self._assert_no_tao(out, sent, submit, jobs, gmail_client.PROCESSED_LABEL)
        self.assertEqual(len(sent), 2)
        self.assertIn("You're on the list: Almost Famous", sent[0][0][3])
        self.assertIn("Posh order: 1001", sent[0][0][4])
        self.assertTrue(sent[1][0][3].startswith("Signed up: "))
        self.assertEqual(sent[1][0][2], "team@playmakerentertainment.com")
        self.assertEqual(enqueued, [])
        self.assertEqual(notes, [])

    def test_posh_riot_house_sends_in_queue_mode(self):
        out, sent, notes, submit, jobs, enqueued = self._handle(
            POSH.replace("Playmaker Tuesdays at OMNIA", "Riot House | Guest List"),
            queue_on=True)
        self._assert_no_tao(out, sent, submit, jobs, gmail_client.PROCESSED_LABEL)
        self.assertEqual(len(sent), 2)
        self.assertIn("You're on the list: Riot House", sent[0][0][3])
        self.assertTrue(sent[1][0][3].startswith("Signed up: "))
        # Dec 31 2026: Riot House (MrBlack) now enqueues for the PC other-venues worker.
        self.assertEqual(len(enqueued), 1)
        self.assertEqual(enqueued[0][0][1]["venues"], ["Riot House"])

    def test_posh_scottsdale_confirms_despite_recurring_date_review(self):
        """Wajhee-style recurring_guess_needs_review must not block the confirmation."""
        out, sent, notes, submit, jobs, enqueued = self._handle(
            POSH.replace("Playmaker Tuesdays at OMNIA", "Almost Famous"),
            queue_on=True, needs_review=True)
        self._assert_no_tao(out, sent, submit, jobs, gmail_client.PROCESSED_LABEL)
        self.assertEqual(len(sent), 2)
        self.assertIn("You're on the list: Almost Famous", sent[0][0][3])
        self.assertEqual(enqueued, [])

    def test_posh_order_deduped_to_one_confirmation(self):
        out, sent, notes, submit, jobs, enqueued = self._handle(
            POSH.replace("Playmaker Tuesdays at OMNIA", "Riot House | Guest List"),
            queue_on=True, already_handled=True)
        self.assertEqual(out, gmail_client.PROCESSED_LABEL)
        self.assertEqual(sent, [])
        self.assertEqual(enqueued, [])
        submit.assert_not_called()

    def test_posh_order_already_confirmed_in_sent_is_deduped(self):
        out, sent, notes, submit, jobs, enqueued = self._handle(
            POSH.replace("Playmaker Tuesdays at OMNIA", "Almost Famous Guestlist"),
            queue_on=True, already_confirmed=True)
        self.assertEqual(out, gmail_client.PROCESSED_LABEL)
        self.assertEqual(sent, [])
        self.assertEqual(enqueued, [])

    def test_vegas_posh_still_enqueues_in_queue_mode(self):
        out, sent, notes, submit, jobs, enqueued = self._handle(POSH, queue_on=True)
        self.assertEqual(out, gmail_client.PROCESSED_LABEL)
        self.assertEqual(sent, [])
        self.assertEqual(len(enqueued), 1)
        submit.assert_not_called()
        jobs.assert_not_called()

    def test_late_friday_signup_still_gets_confirmation(self):
        """Signups after the 7:43 PM door list still get a confirmation email."""
        out, sent, notes, submit, jobs, enqueued = self._handle(
            POSH.replace("Playmaker Tuesdays at OMNIA", "Riot House | Guest List"),
            queue_on=True)
        self.assertEqual(len(sent), 2)
        self.assertIn("You're on the list: Riot House", sent[0][0][3])
        # Door-list job is a separate scheduled send; this path must not emit one.
        for a, k in sent:
            self.assertNotIn("Guest List —", str(a[3]) if len(a) > 3 else "")

    def test_unknown_venue_goes_to_team_not_default(self):
        out, sent, notes, submit, jobs, enqueued = self._handle(
            FORM.replace("Requested venues: Omnia Nightclub", "Requested venues: Mystery Lounge"))
        self._assert_no_tao(out, sent, submit, jobs, gmail_client.EXCEPTION_LABEL)
        self.assertEqual(sent, [])  # needs-attention is suppressed in concierge mode

    def test_send_scottsdale_door_lists_friday_evening(self):
        sent = []
        svc = mock.MagicMock()
        svc.users().messages().list().execute.return_value = {"messages": []}
        friday_evening = __import__("datetime").datetime(2026, 10, 23, 19, 45, tzinfo=main.PHOENIX)
        with mock.patch.object(gmail_client, "already_sent", return_value=False),              mock.patch.object(main, "_send_branded_or_gmail",
                               side_effect=lambda s, mid, to, subj, txt, html, **kw: sent.append((to, subj, txt, html)) or True):
            count = main.send_scottsdale_door_lists(svc, "live", now=friday_evening)
        self.assertEqual(count, 2)
        self.assertEqual(sent[0][0], "team@playmakerentertainment.com")
        self.assertNotIn("jarvis", sent[0][0].lower())
        self.assertEqual(sent[0][1], "Riot House Guest List — Fri Oct 23")
        self.assertEqual(sent[1][1], "Almost Famous Guest List — Fri Oct 23")
        empty = "Totals: 0 parties, 0 guests (0F / 0M)"
        self.assertEqual(sent[0][2], empty)
        self.assertEqual(sent[1][2], empty)
        self.assertEqual(sent[0][3].count("<p"), 1)
        self.assertIn(empty, sent[0][3])
        self.assertNotIn("<pre", sent[0][3])

    def test_door_list_query_includes_sent_webhooks(self):
        q = main.scottsdale_door_list_query('"Almost Famous"')
        self.assertIn("newer_than:14d", q)
        self.assertIn('subject:"NEW POSH SIGNUP"', q)
        self.assertIn('"Almost Famous"', q)
        # Sent webhook mail is included; -in:sent is not applied to that branch.
        self.assertIn('OR (subject:"NEW POSH SIGNUP"', q)

    def test_send_scottsdale_door_lists_includes_sent_webhooks_and_dedupes(self):
        """Webhook self-mail (SENT+INBOX) is counted once per Posh order #."""
        wajhee = (
            "NEW POSH CLIENT\nCLIENT INFORMATION\nName: Wajhee Amer\n"
            "Email: wajhee.amer.24@gmail.com\nEVENT INFORMATION\n"
            "Event: Almost Famous\nEvent Date: 2026-11-14T02:00:00.000Z\n"
            "Ticket: Female Admission,Male Admission\nORDER INFORMATION\n"
            "Order Number: 40722378\nSOURCE: POSH WEBHOOK\n"
        )
        bodies = {"inbox-copy": wajhee, "sent-copy": wajhee}
        subjects = {
            "inbox-copy": "NEW POSH SIGNUP (webhook) #40722378 Almost Famous",
            "sent-copy": "NEW POSH SIGNUP (webhook) #40722378 Almost Famous",
        }
        current_mid = {"id": None}
        sent, queries = [], []

        def list_side_effect(*args, **kwargs):
            queries.append(kwargs.get("q") or "")
            listed = mock.MagicMock()
            if '"Almost Famous"' in (kwargs.get("q") or ""):
                listed.execute.return_value = {
                    "messages": [{"id": "inbox-copy"}, {"id": "sent-copy"}]
                }
            else:
                listed.execute.return_value = {"messages": []}
            return listed

        def get_body(service, mid):
            current_mid["id"] = mid
            return {}, bodies[mid]

        def get_subject(msg):
            return subjects[current_mid["id"]]

        svc = mock.MagicMock()
        svc.users().messages().list.side_effect = list_side_effect
        friday_evening = __import__("datetime").datetime(
            2026, 11, 13, 19, 45, tzinfo=main.PHOENIX
        )
        with mock.patch.object(gmail_client, "already_sent", return_value=False), \
             mock.patch.object(gmail_client, "get_plain_text_body", side_effect=get_body), \
             mock.patch.object(gmail_client, "get_subject", side_effect=get_subject), \
             mock.patch.object(main, "_send_branded_or_gmail",
                               side_effect=lambda s, mid, to, subj, txt, html, **kw: sent.append((to, subj, txt, html)) or True):
            count = main.send_scottsdale_door_lists(svc, "live", now=friday_evening)

        self.assertEqual(count, 2)
        self.assertTrue(any('subject:"NEW POSH SIGNUP"' in q for q in queries))
        self.assertEqual(sent[0][0], rules.PLAYMAKER_EMAIL)
        self.assertNotIn("jarvis", sent[0][0].lower())
        self.assertEqual(sent[0][1], "Riot House Guest List — Fri Nov 13")
        self.assertEqual(sent[0][2], "Totals: 0 parties, 0 guests (0F / 0M)")
        self.assertEqual(sent[1][1], "Almost Famous Guest List — Fri Nov 13")
        af, af_html = sent[1][2], sent[1][3]
        self.assertEqual(
            af,
            "Wajhee Amer \u2014 wajhee.amer.24@gmail.com \u2014 1F / 1M\n"
            "Totals: 1 party, 2 guests (1F / 1M)",
        )
        self.assertEqual(af.count("Wajhee Amer"), 1)
        self.assertIn("wajhee.amer.24@gmail.com", af)
        self.assertNotIn("#40722378", af)
        self.assertNotIn("40722378", af)
        self.assertNotIn("posh", af.lower())
        self.assertNotIn("via ", af.lower())
        self.assertNotIn("Female Admission", af)
        self.assertNotIn("10:00 PM", af)
        self.assertNotIn("Playmaker Entertainment", af)
        self.assertNotIn("confirmation", af.lower())
        self.assertNotIn("transfer", af.lower())
        paras = [p for p in af_html.split("</p>") if "<p" in p]
        self.assertEqual(len(paras), 2)
        self.assertIn("Wajhee Amer", paras[0])
        self.assertIn("wajhee.amer.24@gmail.com", paras[0])
        self.assertIn("Totals: 1 party, 2 guests (1F / 1M)", paras[1])
        self.assertNotIn("<pre", af_html)


class DoorShowBannerTests(unittest.TestCase):
    LINE = "Please show this email at the door for entry with no cover before midnight."
    DISCLAIMER = "Does not guarantee expedited check-in."

    def _assert_banner(self, html, text):
        self.assertIn(self.LINE, html)
        self.assertIn(self.DISCLAIMER, html)
        # Gold high-contrast banner wraps the door-show line.
        self.assertIn('bgcolor="#A50019"', html)
        idx = html.index(self.LINE)
        self.assertLess(html.rfind('bgcolor="#A50019"', 0, idx), idx)
        self.assertLess(idx, html.index(self.DISCLAIMER))
        self.assertIn(self.LINE.upper(), text)
        self.assertIn(self.DISCLAIMER, text)
        # Banner sits near the top, before venue details.
        self.assertLess(html.index("<!-- Show this email at the door -->"), html.index("<!-- Event details -->") if "<!-- Event details -->" in html else html.index("<!-- Riot House guestlist details -->"))

    def test_riot_house_confirmation_has_door_banner(self):
        subj, text, html = html_emails.scottsdale_confirmation_email(
            "Selamawit", "Riot House", ["2026-11-28", "2026-11-29"])
        self._assert_banner(html, text)
        self.assertIn("Selamawit", html)
        self.assertIn("Riot House", html)

    def test_almost_famous_confirmation_has_door_banner(self):
        subj, text, html = html_emails.scottsdale_confirmation_email(
            "Sample Guest", "Almost Famous", ["2026-11-28"])
        self._assert_banner(html, text)
        self.assertIn("Sample Guest", html)
        self.assertIn("Almost Famous", html)


    def test_almost_famous_and_riot_house_match_vegas_layout(self):
        """Scottsdale confirmations use the professional Vegas/Marquee layout."""
        _, af_text, af_html = html_emails.scottsdale_confirmation_email(
            "ayla", "Almost Famous", ["2026-11-28"])
        _, rh_text, rh_html = html_emails.scottsdale_confirmation_email(
            "ayla", "Riot House", ["2026-11-28"])
        for html, text, venue in (
            (af_html, af_text, "Almost Famous"),
            (rh_html, rh_text, "Riot House"),
        ):
            self.assertIn("Guest List Confirmed", html)
            self.assertIn("You're on the list, Ayla.", html)
            self.assertIn("You're on the list, Ayla.", text)
            self.assertIn("Your Nights", html)
            self.assertIn("Sat, Nov 28", html)
            self.assertIn(venue, html)
            self.assertIn("Old Town Scottsdale", html)
            self.assertIn("playmaker-lettering.png", html)
            self.assertNotIn("logo-email.jpg", html)
            self.assertIn('bgcolor="#000000"', html)
            self.assertIn('content="dark"', html)
            self.assertNotIn("electrifying", html.lower())
            self.assertNotIn("Hey ayla", html)
            self.assertNotIn("skip the line", html.lower())
            self.assertNotIn("skip-the-line", html.lower())
        self.assertIn("Almost Famous Saturdays", af_html)
        self.assertIn("Saturdays", af_html)
        self.assertIn("Guest List", rh_html)

    def test_mixed_case_first_name_is_preserved(self):
        _, text, html = html_emails.scottsdale_confirmation_email(
            "Sample Guest", "Almost Famous", ["2026-11-28"])
        self.assertIn("Sample Guest", html)
        self.assertIn("Sample Guest", text)
        self.assertNotIn("Sample guest", html)


    def test_name_and_group_appear_on_the_nights_card(self):
        for venue in ("Almost Famous", "Riot House"):
            _, text, html = html_emails.scottsdale_confirmation_email(
                "ayla", venue, ["2026-11-28"],
                last_name="smith", female_count=3, male_count=4, full_name="ayla smith")
            self.assertIn("Name on list", html)
            self.assertIn("Ayla Smith", html)
            self.assertIn("Your group", html)
            self.assertIn("Party of 7 — 4 guys, 3 girls", html)
            self.assertIn("Name on list: Ayla Smith", text)
            self.assertIn("Your group: Party of 7 — 4 guys, 3 girls", text)
            # Headline stays first-name only.
            self.assertIn("You're on the list, Ayla.", html)

    def test_party_breakdown_omits_zero_and_uses_singular(self):
        self.assertEqual(html_emails.party_breakdown(3, 4), "Party of 7 — 4 guys, 3 girls")
        self.assertEqual(html_emails.party_breakdown(1, 0), "Party of 1 — 1 girl")
        self.assertEqual(html_emails.party_breakdown(0, 1), "Party of 1 — 1 guy")
        self.assertEqual(html_emails.party_breakdown(1, 1), "Party of 2 — 1 guy, 1 girl")
        self.assertEqual(html_emails.party_breakdown(2, 0), "Party of 2 — 2 girls")
        self.assertEqual(html_emails.party_breakdown(0, 0), "")
        _, text, html = html_emails.scottsdale_confirmation_email(
            "Ayla", "Riot House", ["2026-11-28"], female_count=1, male_count=0)
        self.assertIn("Party of 1 — 1 girl", html)
        self.assertNotIn("guy", html.lower().split("your group", 1)[-1] if "Your group" in html else "")
        _, text, html = html_emails.scottsdale_confirmation_email(
            "Ayla", "Almost Famous", ["2026-11-28"])
        self.assertNotIn("Your group", html)
        self.assertNotIn("Party of", html)
        self.assertNotIn("Your group", text)

    def test_vegas_confirmation_does_not_get_the_banner(self):
        html = html_emails.render_confirmation(
            "Amy", [("Fri, Nov 27", "OMNIA Nightclub", None)], 8)
        self.assertNotIn(self.LINE, html)
        self.assertNotIn(self.DISCLAIMER, html)
        _, ev_text, ev_html = html_emails.scottsdale_confirmation_email(
            "Amy", "El Hefe", ["2026-11-28"])
        # Other Scottsdale venues (not Riot House / Almost Famous) stay unchanged.
        self.assertNotIn(self.LINE, ev_html)
        self.assertNotIn(self.LINE.upper(), ev_text)



if __name__ == "__main__":
    unittest.main()
