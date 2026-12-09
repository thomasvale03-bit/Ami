"""Website newsletter sign-ups: subscribe() dedupe, /newsletter/subscribe, guest-list checkbox."""
import json
import os
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

import newsletter
import posh_webhook as pw
from tests.test_newsletter import MemStore
from tests.test_website_form import payload

ORIGIN = "https://playmakerentertainment.com"


class SubscribeTests(unittest.TestCase):
    def test_subscribe_dedupes_and_validates(self):
        st = MemStore()
        self.assertEqual(newsletter.subscribe(st, "New@X.com", "New Guy"), "subscribed")
        self.assertEqual(st.recs["new@x.com"]["status"], "opted_in")
        self.assertEqual(newsletter.subscribe(st, "new@x.com"), "already")
        self.assertEqual(len(st.recs), 1)
        for bad in ("", "nope", "a@b", "a b@c.com", "a@b.com, c@d.com"):
            self.assertEqual(newsletter.subscribe(st, bad), "invalid", bad)

    def test_opt_out_rules(self):
        st = MemStore()
        st.record("gone@x.com", "", "opted_out", "link")
        self.assertEqual(newsletter.subscribe(st, "gone@x.com", respect_opt_out=True), "opted_out")
        self.assertEqual(st.recs["gone@x.com"]["status"], "opted_out")
        self.assertEqual(newsletter.subscribe(st, "gone@x.com"), "subscribed")  # explicit email box
        self.assertEqual(st.recs["gone@x.com"]["status"], "opted_in")


class HttpTests(unittest.TestCase):
    def setUp(self):
        pw._web_times.clear()
        self.env = mock.patch.dict(os.environ, {"WEBSITE_FORM_ENABLED": "1"})
        self.env.start()
        self.store = MemStore()
        intake = mock.MagicMock(dry_run=True, intake_email="i@example.com", _seen=set())
        intake._lock = threading.Lock()
        self.srv = pw.serve(intake, port=0, host="127.0.0.1", store=self.store)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.env.stop()

    def post(self, path, body, origin=ORIGIN):
        h = {"Content-Type": "application/json"}
        if origin:
            h["Origin"] = origin
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers=h)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read()), r.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}"), e.headers

    def test_subscribe_endpoint(self):
        code, body, hd = self.post("/newsletter/subscribe", {"email": "Fan@Example.com", "name": "Fan"})
        self.assertEqual((code, body["ok"], body["result"]), (200, True, "subscribed"))
        self.assertEqual(hd["Access-Control-Allow-Origin"], ORIGIN)
        self.assertEqual(self.store.recs["fan@example.com"]["source"], "website_signup")
        code, body, _ = self.post("/newsletter/subscribe", {"email": "fan@example.com"})
        self.assertEqual((code, body["result"]), (200, "already"))
        self.assertEqual(len(self.store.recs), 1)

    def test_subscribe_rejects(self):
        self.assertEqual(self.post("/newsletter/subscribe", {"email": "bad"})[0], 400)
        self.assertEqual(self.post("/newsletter/subscribe", {"email": "a@b.com"}, origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/newsletter/subscribe", {"email": "a@b.com"}, origin=None)[0], 403)
        code, body, _ = self.post("/newsletter/subscribe", {"email": "bot@b.com", "company": "x"})
        self.assertEqual(code, 200)
        self.assertNotIn("bot@b.com", self.store.recs)

    def test_subscribe_rate_limited(self):
        codes = [self.post("/newsletter/subscribe", {"email": f"u{i}@b.com"})[0] for i in range(12)]
        self.assertEqual(codes[:10], [200] * 10)
        self.assertEqual(codes[10], 429)

    def test_preflight(self):
        req = urllib.request.Request(self.base + "/newsletter/subscribe", method="OPTIONS",
                                     headers={"Origin": ORIGIN})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 204)

    def test_guest_list_checkbox(self):
        p = payload(source="playmaker", ref="nl-1", email="Guest@Example.com", newsletter=True)
        code, body, _ = self.post("/webhooks/website", p)
        self.assertEqual(code, 200)
        self.assertEqual(self.store.recs["guest@example.com"]["status"], "opted_in")
        self.assertEqual(self.store.recs["guest@example.com"]["source"], "website_guestlist")

    def test_guest_list_unchecked_or_missing_does_not_subscribe(self):
        for i, extra in enumerate(({}, {"newsletter": False})):
            code, _, _ = self.post("/webhooks/website", payload(source="playmaker", ref=f"nl-u{i}", email="no@example.com", **extra))
            self.assertEqual(code, 200)
        self.assertEqual(self.store.recs, {})

    def test_guest_list_checkbox_respects_unsubscribe(self):
        self.store.record("gone@example.com", "", "opted_out", "link")
        self.post("/webhooks/website", payload(source="playmaker", ref="nl-2", email="gone@example.com", newsletter=True))
        self.assertEqual(self.store.recs["gone@example.com"]["status"], "opted_out")


if __name__ == "__main__":
    unittest.main()
