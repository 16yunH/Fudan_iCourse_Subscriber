import hashlib
import re
import smtplib
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import Mock, patch

from src.api import emailer
from src.data.database import Database
from src.runtime.email_delivery import send_pending_summaries


def lecture(name, course="Test course"):
    return {
        "sub_id": name,
        "course_title": course,
        "sub_title": name,
        "date": "2026-12-01",
        "summary": f"### Lecture notes\n\n{name}\n\n$x_{name}$",
    }


def plain_text(payload):
    message = BytesParser(policy=policy.default).parsebytes(payload)
    return "\n".join(
        part.get_content() for part in message.walk()
        if part.get_content_type() == "text/plain"
    )


class SizeLimitedSMTP:
    def __init__(self, limit):
        self.limit = limit
        self.attempts = []
        self.delivered = []
        self.sent_at = []
        self.fail_on = set()
        self.quit_error = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.quit()
        return False

    def quit(self):
        if self.quit_error:
            raise smtplib.SMTPServerDisconnected("Connection closed after DATA")

    def close(self):
        pass

    def login(self, sender, password):
        pass

    def sendmail(self, sender, receiver, payload):
        payload = payload.encode("utf-8") if isinstance(payload, str) else payload
        self.attempts.append(payload)
        if len(payload) > self.limit:
            raise smtplib.SMTPSenderRefused(552, b"Message too large", sender)
        if any(marker in plain_text(payload) for marker in self.fail_on):
            raise smtplib.SMTPDataError(451, b"Temporary delivery failure")
        self.delivered.append(payload)
        self.sent_at.append(emailer.time.monotonic())
        return {}


class EmailDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.smtp = SizeLimitedSMTP(350_000)
        self.mailer = emailer.Emailer()
        self.mailer.sender = "sender@example.test"
        self.mailer.password = "synthetic-password"
        self.mailer.receiver = "receiver@example.test"
        self.mailer.max_message_bytes = self.smtp.limit
        self.smtp_factory = self.enterContext(patch.object(emailer.smtplib, "SMTP_SSL", return_value=self.smtp))
        self.enterContext(patch.object(emailer.time, "sleep"))
        self.enterContext(patch.object(emailer, "_prefetch_latex_images"))
        self.enterContext(patch.object(emailer, "_fetch_latex_image", side_effect=self.image))

    @staticmethod
    def image(url, dpi=300):
        # Distinct, large image payloads reproduce CID MIME growth without networking.
        data = b"\x89PNG\r\n\x1a\n" + hashlib.sha256(url.encode()).digest() * 6400
        return 100, 100, data

    def test_large_digest_is_delivered_without_exceeding_server_limit(self):
        items = [lecture("FIRST"), lecture("SECOND")]
        self.assertTrue(self.mailer.send(items))
        self.assertEqual(len(self.smtp.delivered), 2)
        self.assertTrue(all(len(payload) <= self.smtp.limit for payload in self.smtp.delivered))
        for marker in ("FIRST", "SECOND"):
            self.assertEqual(sum(marker in plain_text(payload) for payload in self.smtp.delivered), 1)

    def test_server_size_rejection_splits_without_retrying_identical_payload(self):
        self.mailer.max_message_bytes = 1_000_000
        self.assertTrue(self.mailer.send([lecture("FIRST"), lecture("SECOND")]))
        self.assertEqual(len(self.smtp.delivered), 2)
        self.assertEqual(len(self.smtp.attempts), 3)

    def test_split_digest_reuses_authenticated_session(self):
        connections = 0

        def connect(*args, **kwargs):
            nonlocal connections
            connections += 1
            if connections > 1:
                raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
            return self.smtp

        self.smtp_factory.side_effect = connect
        self.assertTrue(self.mailer.send([lecture("FIRST"), lecture("SECOND")]))
        self.assertEqual(connections, 1)
        self.assertEqual(len(self.smtp.delivered), 2)

    def test_successive_messages_are_paced(self):
        clock = [100.0]
        self.enterContext(patch.object(emailer.time, "monotonic", side_effect=lambda: clock[0]))
        self.enterContext(patch.object(emailer.time, "sleep", side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay)))
        self.assertTrue(self.mailer.send([lecture("FIRST"), lecture("SECOND")]))
        self.assertGreaterEqual(self.smtp.sent_at[1] - self.smtp.sent_at[0], 5.0)

    def test_connection_outage_stops_remaining_batches(self):
        self.smtp_factory.side_effect = smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
        self.assertFalse(self.mailer.send([lecture("FIRST"), lecture("SECOND")]))
        self.assertEqual(self.smtp_factory.call_count, 3)
        self.assertEqual(self.smtp.delivered, [])

    def test_repeated_formulas_share_an_attachment_and_remain_readable(self):
        items = [lecture("FIRST"), lecture("SECOND")]
        for item in items:
            item["summary"] = item["sub_id"] + " $x$"
        self.assertTrue(self.mailer.send(items))
        self.assertEqual(len(self.smtp.delivered), 1)
        message = BytesParser(policy=policy.default).parsebytes(self.smtp.delivered[0])
        images = [part for part in message.walk() if part.get_content_maintype() == "image"]
        self.assertEqual(len(images), 1)
        html = next(part.get_content() for part in message.walk() if part.get_content_type() == "text/html")
        references = re.findall(r"cid:([a-z0-9-]+)", html)
        self.assertEqual(len(references), 2)
        self.assertEqual(set(references), {str(images[0]["Content-ID"]).strip("<>")})

    def test_oversized_single_lecture_keeps_complete_markdown(self):
        item = lecture("FIRST")
        self.mailer.max_message_bytes = 40_000
        self.assertTrue(self.mailer.send([item]))
        self.assertEqual(len(self.smtp.attempts), 1)
        self.assertLessEqual(len(self.smtp.delivered[0]), self.mailer.max_message_bytes)
        message = BytesParser(policy=policy.default).parsebytes(self.smtp.delivered[0])
        attachment = next(message.iter_attachments())
        self.assertEqual(attachment.get_filename(), "lecture-notes.md")
        self.assertEqual(attachment.get_payload(decode=True).decode("utf-8"), item["summary"])

    def test_partial_delivery_is_persisted_and_only_failed_notes_are_retried(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        db = Database(str(Path(directory) / "notes.db"))
        self.addCleanup(db.conn.close)
        db.upsert_course("course", "Test course", "Synthetic teacher")
        for item in [lecture("FIRST"), lecture("SECOND")]:
            db.insert_lecture(item["sub_id"], "course", item["sub_title"], item["date"])
            db.update_summary(item["sub_id"], item["summary"], "synthetic-model")
            db.mark_processed(item["sub_id"])
        self.smtp.fail_on.add("SECOND")
        reporter = Mock()
        self.assertFalse(send_pending_summaries(self.mailer, db, reporter))
        self.assertIsNotNone(db.get_lecture("FIRST")["emailed_at"])
        self.assertIsNone(db.get_lecture("SECOND")["emailed_at"])
        self.assertEqual([row["sub_id"] for row in db.get_unsent_lectures()], ["SECOND"])
        self.smtp.fail_on.clear()
        self.assertTrue(send_pending_summaries(self.mailer, db, reporter))
        self.assertEqual(db.get_unsent_lectures(), [])
        for marker in ("FIRST", "SECOND"):
            self.assertEqual(sum(marker in plain_text(payload) for payload in self.smtp.delivered), 1)

    def test_connection_close_after_acceptance_does_not_resend(self):
        self.smtp.quit_error = True
        on_sent = Mock()
        item = lecture("FIRST")
        self.assertTrue(self.mailer.send([item], on_sent=on_sent))
        self.assertEqual(len(self.smtp.attempts), 1)
        on_sent.assert_called_once_with([item])

    def test_persistence_failure_does_not_retry_smtp(self):
        on_sent = Mock(side_effect=RuntimeError("Synthetic database failure"))
        with self.assertRaisesRegex(RuntimeError, "Synthetic database failure"):
            self.mailer.send([lecture("FIRST")], on_sent=on_sent)
        self.assertEqual(len(self.smtp.attempts), 1)


if __name__ == "__main__":
    unittest.main()
