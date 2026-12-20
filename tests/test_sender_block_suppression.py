"""Zoho 550 5.4.6 "Unusual sending activity" is a sender-side block, never a
permanent recipient rejection, and stored 5.4.6 suppressions are purged on load."""
import json
import os
import smtplib
import unittest

import email_suppression as es


ZOHO_546 = ("(550, b'5.4.6 Unusual sending activity detected. "
            "<a href=https://www.zoho.com/mail/help/usage-policy.html>Learn more.</a>')")
ZOHO_546_OLD = "(550, b'5.4.6 Unusual sending activity detected. Please try after sometime.')"

TONIGHT = [
    "nicole.rv03@gmail.com",
    "ashlymlm@hotmail.com",
    "quakeroats93@gmail.com",
    "jej_2@icloud.com",
    "artistmylea@gmail.com",
    "tuihana.e@gmail.clm",
]


class SenderBlockNotHard(unittest.TestCase):
    def test_zoho_546_exceptions_are_not_hard(self):
        for text in (ZOHO_546, ZOHO_546_OLD):
            exc = smtplib.SMTPDataError(550, text.encode())
            self.assertFalse(es.is_hard_reject(exc), text)
            self.assertFalse(es.is_hard_reject(Exception(f"SMTPDataError: {text}")), text)
        self.assertFalse(es.is_hard_reject(550, "5.4.6 Unusual sending activity detected"))
        self.assertFalse(es.is_hard_reject("550 5.4.6 unusual sending activity"))

    def test_real_recipient_rejects_stay_hard(self):
        refused = smtplib.SMTPRecipientsRefused({"bad@example.com": (550, b"5.1.1 User unknown")})
        self.assertTrue(es.is_hard_reject(refused))
        self.assertTrue(es.is_hard_reject(550, "5.1.1 User unknown"))
        self.assertTrue(es.is_hard_reject(smtplib.SMTPDataError(550, b"5.7.1 Message rejected")))
        self.assertTrue(es.is_hard_reject(Exception("550 5.1.1 The email account does not exist")))


class StorePurge(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "suppressed_emails.json")
        self._old = os.environ.get("AMY_CACHE_DIR")
        os.environ["AMY_CACHE_DIR"] = self.dir
        es.reset_for_tests()

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AMY_CACHE_DIR", None)
        else:
            os.environ["AMY_CACHE_DIR"] = self._old
        es.reset_for_tests()

    def _write(self, data):
        with open(self.path, "w") as fh:
            json.dump(data, fh)
        es.reset_for_tests()

    def test_load_purges_546_entries_and_persists(self):
        data = {a: {"email": a, "reason": "rejected", "error": f"SMTPDataError: {ZOHO_546}",
                    "source": "zoho"} for a in TONIGHT}
        data["real.bounce@example.com"] = {"email": "real.bounce@example.com", "reason": "bounced",
                                           "error": "mailer-daemon", "source": "mailer-daemon"}
        data["unknown@example.com"] = {"email": "unknown@example.com", "reason": "rejected",
                                       "error": "SMTPRecipientsRefused: 550 5.1.1 User unknown",
                                       "source": "zoho"}
        self._write(data)
        for a in TONIGHT:
            self.assertFalse(es.is_suppressed(a), a)
        self.assertTrue(es.is_suppressed("real.bounce@example.com"))
        self.assertTrue(es.is_suppressed("unknown@example.com"))
        self.assertTrue(es.is_suppressed("kadiance_olson@hotmail.com"))
        with open(self.path) as fh:
            saved = json.load(fh)
        for a in TONIGHT:
            self.assertNotIn(a, saved)
        self.assertIn("real.bounce@example.com", saved)
        self.assertIn("unknown@example.com", saved)

    def test_record_refuses_sender_block(self):
        self._write({})
        self.assertIsNone(es.record("guest@example.com", reason="rejected",
                                    error=f"SMTPDataError: {ZOHO_546}", source="zoho"))
        self.assertFalse(es.is_suppressed("guest@example.com"))
        es.record("bad@example.com", reason="rejected", error="550 5.1.1 User unknown", source="zoho")
        self.assertTrue(es.is_suppressed("bad@example.com"))


if __name__ == "__main__":
    unittest.main()
