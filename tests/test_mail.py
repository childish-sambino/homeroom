"""Tests for homeroom.mail and homeroom.retry: the Gmail send (its multipart message, what is retried and what
never is) and the retry backoff. Synthetic data only, and nothing touches the network or the Keychain.

    python -m unittest discover -s tests -p 'test_mail.py' -v
"""

import email
import html
import re
import email.policy
import smtplib
import unittest
from unittest import mock

from homeroom import mail, retry

CFG = {"from": "a@example.com", "to": ["a@example.com", "b@example.com"]}


class FakeSMTP:
    """Stands in for smtplib.SMTP_SSL. `connect_errors` are raised by the first constructions; the class counts calls."""

    built, sendmails, closed = 0, 0, 0
    connect_errors = []
    login_error = None
    sendmail_error = None
    last_text = None

    def __init__(self, host, port, timeout=None, context=None):
        type(self).built += 1
        if type(self).connect_errors:
            raise type(self).connect_errors.pop(0)

    def login(self, user, password):
        if type(self).login_error:
            raise type(self).login_error

    def sendmail(self, sender, to, text):
        type(self).sendmails += 1
        type(self).last_text = text
        if type(self).sendmail_error:
            raise type(self).sendmail_error

    def close(self):
        type(self).closed += 1

    def quit(self):
        pass


class SendMailTest(unittest.TestCase):
    def setUp(self):
        class Smtp(FakeSMTP):
            built, sendmails, closed = 0, 0, 0
            connect_errors, login_error, sendmail_error, last_text = [], None, None, None

        self.smtp = Smtp
        self.naps = []
        patch = mock.patch.object(mail.keychain, "secret", return_value="pw")
        patch.start()
        self.addCleanup(patch.stop)

    def send(self, text="body", html_body="<p>body</p>"):
        mail.send_mail(CFG, "subject", text, html_body, sleep=self.naps.append, smtp_class=self.smtp)

    def test_the_message_is_multipart_alternative_with_a_text_and_an_html_part(self):
        self.send(text="Ann’s sign-in expired.\n", html_body="<p>Ann’s sign-in expired.</p>")
        wire = self.smtp.last_text
        wire.encode("ascii")  # smtplib encodes the string as ASCII, so a raw ’ in it would fail the send
        message = email.message_from_string(wire, policy=email.policy.default)
        self.assertEqual(message.get_content_type(), "multipart/alternative")
        self.assertEqual([part.get_content_type() for part in message.iter_parts()], ["text/plain", "text/html"])
        text, html_ = message.iter_parts()
        self.assertEqual(text.get_content(), "Ann’s sign-in expired.\n")
        self.assertEqual(html_.get_content(), "<p>Ann’s sign-in expired.</p>\n")
        self.assertEqual((message["Subject"], message["To"]), ("subject", "a@example.com, b@example.com"))

    def test_a_sendmail_failure_is_raised_after_one_attempt_and_never_retried(self):
        self.smtp.sendmail_error = smtplib.SMTPServerDisconnected("gone")
        with self.assertRaises(mail.MailAttempted):
            self.send()
        self.assertEqual((self.smtp.built, self.smtp.sendmails, self.naps), (1, 1, []))

    def test_a_refused_login_is_not_retried(self):
        self.smtp.login_error = smtplib.SMTPAuthenticationError(535, b"bad credentials")
        with self.assertRaises(mail.MailRejected):
            self.send()
        self.assertEqual((self.smtp.built, self.smtp.sendmails, self.smtp.closed, self.naps), (1, 0, 1, []))

    def test_a_missing_app_password_is_rejected_without_connecting(self):
        with mock.patch.object(mail.keychain, "secret", side_effect=mail.keychain.SecretError("none")):
            with self.assertRaises(mail.MailRejected):
                self.send()
        self.assertEqual(self.smtp.built, 0)

    def test_a_connection_that_never_completed_is_retried_until_it_does(self):
        self.smtp.connect_errors = [ConnectionRefusedError(), smtplib.SMTPServerDisconnected("gone")]
        with self.assertLogs("lookout.homeroom.retry", "INFO"):
            self.send()
        self.assertEqual((self.smtp.built, self.smtp.sendmails, len(self.naps)), (3, 1, 2))


class PageTest(unittest.TestCase):
    def test_the_headline_is_the_first_visible_text_and_appears_once_so_the_preview_doesnt_repeat_it(self):
        headline = "Ann played the most this week."
        page = mail.page_html(headline, "<table><tr><td>Week of Dec 12\u201318</td></tr></table>")
        body = page[page.index("<body"):]
        visible = html.unescape(" ".join(re.sub(r"<[^>]+>", " ", body).split()))
        self.assertTrue(visible.startswith(headline), visible)
        self.assertEqual(visible.count(headline), 1)
        self.assertNotIn("display:none", page)


class RetryTest(unittest.TestCase):
    def test_transient_failures_back_off_and_recover(self):
        calls, naps = [], []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise retry.Transient("HTTP 503", retry_after=7 if len(calls) == 2 else None)
            return "ok"

        with self.assertLogs("lookout.homeroom.retry", "INFO") as logged:
            result = retry.with_retries(flaky, "ann course", sleep=naps.append, jitter=lambda: 0)
        self.assertEqual((result, len(calls)), ("ok", 3))
        self.assertEqual(naps, [1.0, 7])  # 2**1 * 0.5, then Retry-After
        self.assertTrue(any("recovered on try 3" in line for line in logged.output))

    def test_gives_up_with_a_kid_error_after_the_last_try(self):
        def down():
            raise retry.Transient("URLError")

        with self.assertLogs("lookout.homeroom.retry", "WARNING"), self.assertRaises(retry.KidError):
            retry.with_retries(down, "ann course", attempts=2, sleep=lambda s: None)


if __name__ == "__main__":
    unittest.main()
