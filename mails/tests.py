import json
import tempfile
from datetime import date, datetime, timezone
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils.datastructures import MultiValueDict
from django.urls import reverse

from core.models import AppConfiguration, AuditLog, UserProfile, WorkerLog
from core.access import OPERATOR_GROUP_NAME
from .acknowledgements import (
    DuplicateAcknowledgementError,
    AcknowledgementSendError,
    build_reply_message,
    send_acknowledgement,
)
from .fetcher import MailFetcher, store_message
from .forms import ComposeEmailForm
from .edats import (
    EdatsLookupError,
    create_edats_document,
    fetch_edats_document,
    fetch_edats_create_options,
    search_edats_documents,
    subjects_match,
)
from .models import Acknowledgement, EmailAttachment, EmailContact, ReceivedEmail
from .outgoing import (
    OutgoingEmailError,
    build_outgoing_message,
    send_outgoing_email,
)
from .rendering import (
    build_email_display_document,
    sanitize_email_display_html,
)
from rules.models import (
    AcknowledgementTemplate,
    ComposeEmailTemplate,
    EmailFooterSetting,
)
from printing.models import PrintJob, PrintLog


def make_raw_message(
    message_id="<received-001@example.test>",
    attachment_filename="report.pdf",
    cc=None,
    bcc=None,
    in_reply_to=None,
    references=None,
):
    message = EmailMessage()
    message["Message-ID"] = message_id
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
    if references:
        message["References"] = references
    message["From"] = "Sender <sender@example.test>"
    message["To"] = "recipient@example.test"
    if cc:
        message["Cc"] = cc
    if bcc:
        message["Bcc"] = bcc
    message["Subject"] = "A test message"
    message["Date"] = "Wed, 12 Mar 2025 09:00:00 +0000"
    message.set_content("The email body.")
    message.add_attachment(
        b"%PDF-1.7 sample",
        maintype="application",
        subtype="pdf",
        filename=attachment_filename,
    )
    return message.as_bytes()


class ReceivedEmailUniquenessTests(TestCase):
    def create_email(self, *, message_id, uid):
        return ReceivedEmail.objects.create(
            message_id=message_id,
            imap_folder="INBOX",
            imap_uidvalidity=123,
            imap_uid=uid,
        )

    def test_duplicate_imap_uid_is_rejected(self):
        self.create_email(message_id="<first@example.test>", uid=42)

        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create_email(message_id="<second@example.test>", uid=42)

    def test_duplicate_message_id_in_same_folder_is_rejected(self):
        self.create_email(message_id="<same@example.test>", uid=42)

        with self.assertRaises(IntegrityError), transaction.atomic():
            self.create_email(message_id="<same@example.test>", uid=43)


class MailStorageTests(TestCase):
    def test_links_received_reply_to_known_conversation_root(self):
        root = ReceivedEmail.objects.create(
            message_id="<root@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=987,
            imap_uid=76,
        )
        raw_message = make_raw_message(
            message_id="<reply@example.test>",
            in_reply_to="<root@example.test>",
            references="<root@example.test>",
        )

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                reply, created = store_message(
                    raw_message,
                    folder="INBOX",
                    uid=77,
                    uidvalidity=987,
                    max_attachment_bytes=1024,
                )

        self.assertTrue(created)
        self.assertEqual(reply.conversation_root_id, root.pk)
        self.assertEqual(reply.attachments.count(), 1)

    def test_stores_email_and_attachments_and_deduplicates(self):
        raw_message = make_raw_message()
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                email, created = store_message(
                    raw_message,
                    folder="INBOX",
                    uid=77,
                    uidvalidity=987,
                    max_attachment_bytes=1024,
                )
                duplicate, duplicate_created = store_message(
                    raw_message,
                    folder="INBOX",
                    uid=77,
                    uidvalidity=987,
                    max_attachment_bytes=1024,
                )

                self.assertTrue(created)
                self.assertFalse(duplicate_created)
                self.assertEqual(email.pk, duplicate.pk)
                self.assertEqual(email.sender, "Sender <sender@example.test>")
                self.assertEqual(email.recipients, ["recipient@example.test"])
                self.assertIn("The email body.", email.body_text)
                self.assertTrue(email.raw_email_file.name.startswith("mail/2025/03/"))
                self.assertIn("received-001_example.test-", email.raw_email_file.name)
                attachment = email.attachments.get()
                self.assertEqual(attachment.filename, "report.pdf")
                self.assertTrue(attachment.printable)
                self.assertEqual(attachment.size_bytes, len(b"%PDF-1.7 sample"))
                self.assertTrue(attachment.file.name.startswith("mail/2025/03/"))
                self.assertEqual(ReceivedEmail.objects.count(), 1)

    def test_long_message_id_and_attachment_name_fit_file_field_paths(self):
        long_message_id = f"<{'a' * 200}@example.test>"
        long_attachment_name = f"{'report' * 60}.pdf"
        raw_message = make_raw_message(long_message_id, long_attachment_name)

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                email, created = store_message(
                    raw_message,
                    folder="INBOX",
                    uid=79,
                    uidvalidity=987,
                    max_attachment_bytes=1024,
                )

        self.assertTrue(created)
        self.assertLessEqual(
            len(email.raw_email_file.name),
            ReceivedEmail._meta.get_field("raw_email_file").max_length,
        )
        attachment = email.attachments.get()
        self.assertEqual(attachment.filename, long_attachment_name)
        self.assertLessEqual(
            len(attachment.file.name),
            EmailAttachment._meta.get_field("file").max_length,
        )

    def test_stores_to_cc_and_bcc_separately(self):
        raw_message = make_raw_message(
            cc="Copy Recipient <cc@example.test>",
            bcc="Hidden Recipient <bcc@example.test>",
        )

        email, created = store_message(
            raw_message,
            folder="INBOX",
            uid=80,
            uidvalidity=987,
            max_attachment_bytes=1024,
        )

        self.assertTrue(created)
        self.assertEqual(email.to_recipients, ["recipient@example.test"])
        self.assertEqual(email.cc_recipients, ["cc@example.test"])
        self.assertEqual(email.bcc_recipients, ["bcc@example.test"])
        self.assertEqual(
            email.recipients,
            ["recipient@example.test", "cc@example.test", "bcc@example.test"],
        )

    def test_oversized_attachment_is_listed_without_saving_its_content(self):
        raw_message = make_raw_message()
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                email, _ = store_message(
                    raw_message,
                    folder="INBOX",
                    uid=78,
                    uidvalidity=987,
                    max_attachment_bytes=2,
                )

                attachment = email.attachments.get()
                self.assertEqual(attachment.size_bytes, len(b"%PDF-1.7 sample"))
                self.assertTrue(attachment.printable)
                self.assertFalse(attachment.file)
                self.assertIn("exceeds", attachment.conversion_error)


class EmailDisplayRenderingTests(TestCase):
    def test_repairs_malformed_font_family_without_dropping_following_styles(self):
        body_html = (
            '<p><span style="font-family: &quot; font-size: 9pt; '
            'color: rgb(12, 100, 192); line-height: 16px;">Signature</span></p>'
        )

        rendered = sanitize_email_display_html(body_html)

        self.assertIn("font-size: 9pt;", rendered)
        self.assertIn("color: rgb(12, 100, 192);", rendered)
        self.assertIn("line-height: 16px;", rendered)
        self.assertNotIn("font-family: &quot;", rendered)

    def test_preview_expands_zero_width_signature_tables(self):
        body_html = '<table style="width: 0px"><tr><td>Signature</td></tr></table>'

        document = build_email_display_document(body_html, "")

        self.assertIn(
            'table[style*="width: 0px"] { width: auto !important; }',
            document,
        )


class MailFetcherTests(TestCase):
    def test_checks_newest_uids_first_and_continues_after_existing_email_error(self):
        older_email = ReceivedEmail.objects.create(
            imap_folder="INBOX",
            imap_uidvalidity=987,
            imap_uid=10,
            subject="Older email",
            status=ReceivedEmail.Status.NEW,
        )
        newer_email = ReceivedEmail.objects.create(
            imap_folder="INBOX",
            imap_uidvalidity=987,
            imap_uid=20,
            subject="Newer email",
            status=ReceivedEmail.Status.NEW,
        )

        class FakeIMAP:
            def __init__(self):
                self.marked_seen = []

            def login(self, username, password):
                return "OK", [b"logged in"]

            def select(self, folder):
                return "OK", [b"2"]

            def response(self, name):
                return name, [b"987"]

            def uid(self, command, *args):
                if command == "SEARCH":
                    return "OK", [b"10 20"]
                if command == "STORE":
                    self.marked_seen.append(args[0])
                    return "OK", [args[0].encode("ascii")]
                raise AssertionError(f"Unexpected IMAP command: {command}")

            def logout(self):
                return "BYE", [b"logged out"]

        fake_imap = FakeIMAP()
        configuration = AppConfiguration(
            imap_email="mailbox@example.test",
            imap_folder="INBOX",
            imap_sent_folder="",
        )
        status_messages = []
        attempted_uids = []

        def process_email(email):
            attempted_uids.append(email.imap_uid)
            if email.imap_uid == older_email.imap_uid:
                raise RuntimeError("Could not process older email.")

        with patch.object(
            AppConfiguration,
            "get_imap_app_password",
            return_value="app-password",
        ), patch(
            "mails.fetcher.process_incoming_email",
            side_effect=process_email,
        ):
            summary = MailFetcher(
                configuration,
                connection_factory=lambda *args, **kwargs: fake_imap,
                status_callback=status_messages.append,
            ).fetch_messages()

        self.assertEqual(attempted_uids, [newer_email.imap_uid, older_email.imap_uid])
        self.assertEqual(fake_imap.marked_seen, ["20"])
        self.assertEqual(summary.errors, 1)
        self.assertIn("Checking inbox messages: 1 of 2 (UID 20).", status_messages)
        self.assertIn("Checking inbox messages: 2 of 2 (UID 10).", status_messages)
        self.assertTrue(
            WorkerLog.objects.filter(
                component="imap",
                message__contains="UID 10: Could not process older email.",
            ).exists()
        )

    def test_imports_manual_gmail_reply_and_advances_sent_cursor(self):
        email = ReceivedEmail.objects.create(
            message_id="<original@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=987,
            imap_uid=501,
            subject="Original message",
        )
        reply = EmailMessage()
        reply["Message-ID"] = "<manual-reply@example.test>"
        reply["In-Reply-To"] = email.message_id
        reply["From"] = "mailbox@example.test"
        reply["To"] = "sender@example.test"
        reply["Subject"] = "Re: Original message"
        reply["Date"] = "Wed, 12 Mar 2025 09:30:00 +0000"
        reply.set_content("I have received your email.")
        reply.add_alternative(
            "<html><body><p><strong>I have received your email.</strong></p></body></html>",
            subtype="html",
        )
        reply.add_attachment(
            b"%PDF-1.7 previous reply attachment",
            maintype="application",
            subtype="pdf",
            filename="previous-reply.pdf",
        )
        raw_reply = reply.as_bytes()
        unrelated = EmailMessage()
        unrelated["Message-ID"] = "<unrelated@example.test>"
        unrelated["Subject"] = "Not a reply"
        unrelated.set_content("This message should not be downloaded in full.")
        raw_unrelated = unrelated.as_bytes()

        class FakeIMAP:
            def __init__(self):
                self.folder = ""
                self.calls = []

            def login(self, username, password):
                return "OK", [b"logged in"]

            def select(self, folder):
                self.folder = folder
                return "OK", [b"1"]

            def response(self, name):
                return name, [b"987"]

            def uid(self, command, *args):
                self.calls.append((self.folder, command, *args))
                if command == "SEARCH" and self.folder == '"INBOX"':
                    return "OK", [b""]
                if command == "SEARCH":
                    if args[1:] == ("ALL",):
                        return "OK", [b"90 91"]
                    return "OK", [b""]
                if command == "FETCH":
                    if "HEADER.FIELDS" in args[1]:
                        return "OK", [
                            (b"1 (UID 90 BODY[HEADER.FIELDS])", raw_unrelated),
                            (b"2 (UID 91 BODY[HEADER.FIELDS])", raw_reply),
                            b")",
                        ]
                    return "OK", [(b"91 (BODY[])", raw_reply), b")"]
                raise AssertionError(f"Unexpected IMAP command: {command}")

            def logout(self):
                return "BYE", [b"logged out"]

        fake_imap = FakeIMAP()
        configuration = AppConfiguration.objects.create(
            imap_email="mailbox@example.test",
            imap_folder="INBOX",
        )
        status_messages = []
        with tempfile.TemporaryDirectory() as media_root, override_settings(
            MEDIA_ROOT=media_root
        ):
            with patch.object(
                AppConfiguration,
                "get_imap_app_password",
                return_value="app-password",
            ):
                summary = MailFetcher(
                    configuration,
                    connection_factory=lambda *args, **kwargs: fake_imap,
                    status_callback=status_messages.append,
                ).fetch_messages()
                second_summary = MailFetcher(
                    configuration,
                    connection_factory=lambda *args, **kwargs: fake_imap,
                ).fetch_messages()

            email.refresh_from_db()
            imported_reply = email.acknowledgements.get()
            saved_attachment = imported_reply.attachments.get()
            with saved_attachment.file.open("rb") as source:
                self.assertEqual(source.read(), b"%PDF-1.7 previous reply attachment")

        configuration.refresh_from_db()
        self.assertEqual(summary.replies, 1)
        self.assertEqual(imported_reply.source, Acknowledgement.Source.GMAIL)
        self.assertEqual(imported_reply.status, Acknowledgement.Status.SENT)
        self.assertEqual(imported_reply.sender, "mailbox@example.test")
        self.assertEqual(imported_reply.body.strip(), "I have received your email.")
        self.assertIn("<strong>I have received your email.</strong>", imported_reply.body_html)
        self.assertTrue(email.acknowledged)
        self.assertEqual(configuration.imap_sent_last_uid, 91)
        self.assertEqual(second_summary.replies, 0)
        self.assertEqual(email.acknowledgements.count(), 1)
        self.assertEqual(email.attachments.count(), 1)
        self.assertEqual(saved_attachment.filename, "previous-reply.pdf")
        self.assertEqual(saved_attachment.acknowledgement_id, imported_reply.pk)
        self.assertIn(
            ('"[Gmail]/Sent Mail"', "SEARCH", None, "ALL"),
            fake_imap.calls,
        )
        sent_search_index = fake_imap.calls.index(
            ('"[Gmail]/Sent Mail"', "SEARCH", None, "ALL")
        )
        inbox_search_index = fake_imap.calls.index(
            ('"INBOX"', "SEARCH", None, "UNSEEN")
        )
        self.assertLess(sent_search_index, inbox_search_index)
        header_fetches = [
            call
            for call in fake_imap.calls
            if call[1] == "FETCH" and "HEADER.FIELDS" in call[3]
        ]
        body_fetches = [
            call[2]
            for call in fake_imap.calls
            if call[1] == "FETCH" and call[3] == "(BODY.PEEK[])"
        ]
        self.assertEqual(len(header_fetches), 1)
        self.assertEqual(header_fetches[0][2], "90,91")
        self.assertEqual(body_fetches, ["91"])
        self.assertIn(
            "Fetching headers for Gmail Sent messages 1-2 of 2.",
            status_messages,
        )
        self.assertIn(
            ('"[Gmail]/Sent Mail"', "SEARCH", None, "UID", "92:*"),
            fake_imap.calls,
        )

    def test_searches_unseen_peeks_at_content_and_marks_stored_message_seen(self):
        raw_message = make_raw_message()

        class FakeIMAP:
            def __init__(self):
                self.calls = []

            def login(self, username, password):
                self.calls.append(("login", username, password))
                return "OK", [b"logged in"]

            def select(self, folder):
                self.calls.append(("select", folder))
                return "OK", [b"1"]

            def response(self, name):
                return name, [b"987"]

            def uid(self, command, *args):
                self.calls.append((command, *args))
                if command == "SEARCH":
                    return "OK", [b"77"]
                if command == "FETCH":
                    return "OK", [(b"77 (BODY[])", raw_message), b")"]
                if command == "STORE":
                    return "OK", [b"77"]
                raise AssertionError(f"Unexpected IMAP command: {command}")

            def logout(self):
                return "BYE", [b"logged out"]

        fake_imap = FakeIMAP()
        configuration = AppConfiguration(
            imap_email="mailbox@example.test",
            imap_folder="INBOX",
            imap_sent_folder="",
        )
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root), patch.object(
                AppConfiguration,
                "get_imap_app_password",
                return_value="app-password",
            ):
                summary = MailFetcher(
                    configuration,
                    connection_factory=lambda *args, **kwargs: fake_imap,
                ).fetch_messages()

        self.assertEqual(summary.stored, 1)
        self.assertEqual(summary.errors, 0)
        self.assertIn(("SEARCH", None, "UNSEEN"), fake_imap.calls)
        self.assertIn(("FETCH", "77", "(BODY.PEEK[])"), fake_imap.calls)
        self.assertIn(("STORE", "77", "+FLAGS", r"(\Seen)"), fake_imap.calls)
        stored_email = ReceivedEmail.objects.get()
        self.assertEqual(stored_email.status, ReceivedEmail.Status.HELD)
        self.assertEqual(ReceivedEmail.objects.count(), 1)

    def test_searches_unseen_messages_since_configured_date(self):
        class FakeIMAP:
            def __init__(self):
                self.calls = []

            def login(self, username, password):
                return "OK", [b"logged in"]

            def select(self, folder):
                return "OK", [b"0"]

            def response(self, name):
                return name, [b"987"]

            def uid(self, command, *args):
                self.calls.append((command, *args))
                if command == "SEARCH":
                    return "OK", [b""]
                raise AssertionError(f"Unexpected IMAP command: {command}")

            def logout(self):
                return "BYE", [b"logged out"]

        fake_imap = FakeIMAP()
        configuration = AppConfiguration(
            imap_email="mailbox@example.test",
            imap_folder="INBOX",
        )
        with patch.object(
            AppConfiguration,
            "get_imap_app_password",
            return_value="app-password",
        ):
            summary = MailFetcher(
                configuration,
                connection_factory=lambda *args, **kwargs: fake_imap,
                fetch_since_date=date(2025, 3, 12),
            ).fetch_messages()

        self.assertEqual(summary.discovered, 0)
        self.assertIn(
            ("SEARCH", None, "UNSEEN", "SINCE", "12-Mar-2025"),
            fake_imap.calls,
        )

    def test_searches_seen_and_unseen_since_configured_date_when_enabled(self):
        class FakeIMAP:
            def __init__(self):
                self.calls = []

            def login(self, username, password):
                return "OK", [b"logged in"]

            def select(self, folder):
                return "OK", [b"0"]

            def response(self, name):
                return name, [b"987"]

            def uid(self, command, *args):
                self.calls.append((command, *args))
                if command == "SEARCH":
                    return "OK", [b""]
                raise AssertionError(f"Unexpected IMAP command: {command}")

            def logout(self):
                return "BYE", [b"logged out"]

        fake_imap = FakeIMAP()
        configuration = AppConfiguration(
            imap_email="mailbox@example.test",
            imap_folder="INBOX",
        )
        with patch.object(
            AppConfiguration,
            "get_imap_app_password",
            return_value="app-password",
        ):
            summary = MailFetcher(
                configuration,
                connection_factory=lambda *args, **kwargs: fake_imap,
                fetch_since_date=date(2025, 3, 12),
                fetch_seen_emails=True,
            ).fetch_messages()

        self.assertEqual(summary.discovered, 0)
        self.assertIn(
            ("SEARCH", None, "ALL", "SINCE", "12-Mar-2025"),
            fake_imap.calls,
        )


class MailInboxViewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="operator",
            password="test-pass",
        )
        operator_group, _ = Group.objects.get_or_create(name=OPERATOR_GROUP_NAME)
        self.user.groups.add(operator_group)
        self.client.force_login(self.user)
        self.email = ReceivedEmail.objects.create(
            message_id="<view-test@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=333,
            imap_uid=501,
            sender="Sender <sender@example.test>",
            recipients=["operator@example.test"],
            subject="Quarterly report",
            body_text="See the report.",
            body_html='<script>unsafe()</script><p onclick="bad()">Hello</p>',
        )

    def test_inbox_filters_by_status_and_search(self):
        held = ReceivedEmail.objects.create(
            message_id="<held@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=333,
            imap_uid=502,
            sender="held@example.test",
            subject="Held note",
            status=ReceivedEmail.Status.HELD,
        )

        response = self.client.get(
            reverse("mails:inbox"),
            {"status": "held", "q": "Held"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, held.subject)
        self.assertNotContains(response, self.email.subject)

    def test_inbox_auto_refresh_keeps_the_current_page(self):
        for index in range(25):
            ReceivedEmail.objects.create(
                message_id=f"<page-{index}@example.test>",
                imap_folder="INBOX",
                imap_uidvalidity=333,
                imap_uid=600 + index,
                subject=f"Page email {index}",
            )

        inbox_response = self.client.get(reverse("mails:inbox"), {"page": 2})

        self.assertContains(
            inbox_response,
            f'hx-get="{reverse("mails:inbox_rows")}?page=2"',
        )

        refresh_response = self.client.get(
            reverse("mails:inbox_rows"),
            {"page": 2},
        )
        self.assertContains(refresh_response, self.email.subject)
        self.assertNotContains(refresh_response, "Page email 24")

    def test_inbox_marks_successfully_replied_emails(self):
        replied = ReceivedEmail.objects.create(
            message_id="<replied@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=333,
            imap_uid=502,
            subject="Replied email",
        )
        failed = ReceivedEmail.objects.create(
            message_id="<failed-reply@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=333,
            imap_uid=503,
            subject="Failed reply",
        )
        Acknowledgement.objects.create(
            email=replied,
            recipient="sender@example.test",
            body="Thanks.",
            status=Acknowledgement.Status.SENT,
        )
        Acknowledgement.objects.create(
            email=failed,
            recipient="sender@example.test",
            body="Thanks.",
            status=Acknowledgement.Status.FAILED,
        )

        response = self.client.get(reverse("mails:inbox"))

        self.assertEqual(response.status_code, 200)
        rows = response.content.decode()
        replied_row = rows.split(f'id="email-row-{replied.pk}"', 1)[1].split("</tr>", 1)[0]
        failed_row = rows.split(f'id="email-row-{failed.pk}"', 1)[1].split("</tr>", 1)[0]
        self.assertIn("Replied", replied_row)
        self.assertNotIn("Replied", failed_row)

        replied_filter = self.client.get(
            reverse("mails:inbox"),
            {"reply_status": "replied"},
        )
        self.assertContains(replied_filter, replied.subject)
        self.assertNotContains(replied_filter, failed.subject)
        self.assertNotContains(replied_filter, self.email.subject)

        not_replied_filter = self.client.get(
            reverse("mails:inbox"),
            {"reply_status": "not_replied"},
        )
        self.assertContains(not_replied_filter, failed.subject)
        self.assertContains(not_replied_filter, self.email.subject)
        self.assertNotContains(not_replied_filter, replied.subject)

    def test_inbox_reply_chips_identify_cc_and_reply_subjects(self):
        AppConfiguration.objects.create(imap_email="Mailbox@example.test")
        cc_reply = ReceivedEmail.objects.create(
            message_id="<cc-reply@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=333,
            imap_uid=504,
            to_recipients=["other@example.test"],
            cc_recipients=["mailbox@EXAMPLE.test"],
            subject="Re: Quarterly report",
        )
        to_reply = ReceivedEmail.objects.create(
            message_id="<to-reply@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=333,
            imap_uid=505,
            to_recipients=["mailbox@example.test"],
            cc_recipients=["other@example.test"],
            subject="RE[2]: Quarterly report",
        )
        regular = ReceivedEmail.objects.create(
            message_id="<regular@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=333,
            imap_uid=506,
            to_recipients=["mailbox@example.test"],
            subject="Quarterly report",
        )

        response = self.client.get(reverse("mails:inbox"))
        rows = response.content.decode()
        cc_reply_row = rows.split(
            f'id="email-row-{cc_reply.pk}"', 1
        )[1].split("</tr>", 1)[0]
        to_reply_row = rows.split(
            f'id="email-row-{to_reply.pk}"', 1
        )[1].split("</tr>", 1)[0]
        regular_row = rows.split(
            f'id="email-row-{regular.pk}"', 1
        )[1].split("</tr>", 1)[0]

        self.assertIn('class="badge text-bg-info">CC</span>', cc_reply_row)
        self.assertIn('class="badge text-bg-primary">RE</span>', cc_reply_row)
        self.assertIn(
            'class="badge text-bg-secondary">Not replied</span>',
            cc_reply_row,
        )
        self.assertNotIn(">CC</span>", to_reply_row)
        self.assertIn(">RE</span>", to_reply_row)
        self.assertNotIn(">CC</span>", regular_row)
        self.assertNotIn(">RE</span>", regular_row)

        refresh_response = self.client.get(reverse("mails:inbox_rows"))
        refreshed_rows = refresh_response.content.decode()
        self.assertIn('class="badge text-bg-info">CC</span>', refreshed_rows)

    def test_email_detail_sanitizes_body_html(self):
        response = self.client.get(reverse("mails:detail", args=[self.email.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertIn("<p>Hello</p>", response.context["email_body_srcdoc"])
        self.assertContains(response, 'sandbox=""')
        self.assertIn("script-src 'none'", response.context["email_body_srcdoc"])
        self.assertNotContains(response, "<script>")
        self.assertNotContains(response, "onclick")
        self.assertNotContains(response, "invalid.test")

    def test_email_detail_renders_inline_cid_image_from_raw_message(self):
        message = EmailMessage()
        message["Message-ID"] = self.email.message_id
        message["From"] = self.email.sender
        message["Subject"] = self.email.subject
        message.set_content(
            '<html><body><p>Logo below</p>'
            '<img src="cid:logo@example.test" alt="Office logo"></body></html>',
            subtype="html",
        )
        message.add_related(
            b"inline-image-bytes",
            maintype="image",
            subtype="png",
            cid="<logo@example.test>",
            filename="logo.png",
            disposition="inline",
        )
        self.email.body_html = (
            '<html><body><p>Logo below</p>'
            '<img src="cid:logo@example.test" alt="Office logo"></body></html>'
        )
        self.email.raw_email_file.save(
            "inline-image.eml",
            ContentFile(message.as_bytes()),
            save=True,
        )

        response = self.client.get(reverse("mails:detail", args=[self.email.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "src=\"data:image/png;base64,aW5saW5lLWltYWdlLWJ5dGVz\"",
            response.context["email_body_srcdoc"],
        )
        self.assertNotIn("cid:logo@example.test", response.context["email_body_srcdoc"])

    def test_client_email_print_returns_pdf_without_queueing_job(self):
        with patch(
            "mails.views.render_email_to_pdf",
            return_value=b"%PDF-1.7 email",
        ) as render_pdf:
            response = self.client.get(
                reverse("mails:client_print_email", args=[self.email.pk]),
                {"include_replies": "1"},
            )
            payload = b"".join(response.streaming_content)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("inline;", response["Content-Disposition"])
        self.assertIn("allow-modals", response["Content-Security-Policy"])
        self.assertEqual(payload, b"%PDF-1.7 email")
        render_pdf.assert_called_once_with(
            self.email,
            include_replies=True,
            user=self.user,
        )
        self.assertFalse(PrintJob.objects.exists())
        self.email.refresh_from_db()
        self.assertEqual(self.email.status, ReceivedEmail.Status.NEW)

    def test_client_combined_print_places_email_before_current_attachments(self):
        reply = Acknowledgement.objects.create(
            email=self.email,
            recipient="sender@example.test",
            body="Earlier reply",
            status=Acknowledgement.Status.SENT,
        )
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                current_attachments = []
                for filename in ("first.pdf", "second.pdf"):
                    attachment = EmailAttachment.objects.create(
                        email=self.email,
                        filename=filename,
                        content_type="application/pdf",
                        printable=True,
                    )
                    attachment.file.save(
                        filename,
                        ContentFile(b"%PDF-1.7 source"),
                        save=True,
                    )
                    current_attachments.append(attachment)

                html_attachments = []
                for filename, content_type in (
                    ("footer.html", "text/html"),
                    ("signature.htm", "application/octet-stream"),
                ):
                    attachment = EmailAttachment.objects.create(
                        email=self.email,
                        filename=filename,
                        content_type=content_type,
                        printable=True,
                    )
                    attachment.file.save(
                        filename,
                        ContentFile(b"<html><body>Inline footer</body></html>"),
                        save=True,
                    )
                    html_attachments.append(attachment)

                historical_attachment = EmailAttachment.objects.create(
                    email=self.email,
                    acknowledgement=reply,
                    filename="past.pdf",
                    content_type="application/pdf",
                    printable=True,
                )
                historical_attachment.file.save(
                    "past.pdf",
                    ContentFile(b"%PDF-1.7 past"),
                    save=True,
                )

                merged_paths = []

                def merge_pdf_paths(pdf_paths, output_path):
                    merged_paths.extend(pdf_paths)
                    Path(output_path).write_bytes(b"%PDF-1.7 combined")
                    return Path(output_path)

                with patch(
                    "mails.views.render_email_to_pdf",
                    return_value=b"%PDF-1.7 email",
                ) as render_pdf, patch(
                    "mails.views.convert_attachment_to_pdf",
                    side_effect=lambda attachment, directory: (
                        Path(directory) / f"{attachment.pk}.pdf"
                    ),
                ) as convert_attachment, patch(
                    "mails.views.merge_pdf_files",
                    side_effect=merge_pdf_paths,
                ):
                    response = self.client.get(
                        reverse(
                            "mails:client_print_email_with_attachments",
                            args=[self.email.pk],
                        ),
                        {"include_replies": "1"},
                    )
                    payload = b"".join(response.streaming_content)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload, b"%PDF-1.7 combined")
        self.assertEqual(merged_paths[0].name, "email.pdf")
        render_pdf.assert_called_once_with(
            self.email,
            include_replies=True,
            user=self.user,
        )
        self.assertEqual(
            [call.args[0].pk for call in convert_attachment.call_args_list],
            [attachment.pk for attachment in current_attachments],
        )
        converted_ids = [
            call.args[0].pk for call in convert_attachment.call_args_list
        ]
        self.assertNotIn(historical_attachment.pk, converted_ids)
        for attachment in html_attachments:
            self.assertNotIn(attachment.pk, converted_ids)
        self.assertFalse(PrintJob.objects.exists())

    def test_client_combined_print_skips_inline_cid_images(self):
        message = EmailMessage()
        message["Message-ID"] = "<inline-footer@example.test>"
        message["From"] = "Sender <sender@example.test>"
        message["To"] = "operator@example.test"
        message["Subject"] = "Inline footer image"
        message.set_content(
            '<html><body><p>Message</p>'
            '<img src="cid:footer-logo@example.test"></body></html>',
            subtype="html",
        )
        message.add_related(
            b"inline-footer-image",
            maintype="image",
            subtype="png",
            cid="<footer-logo@example.test>",
            filename="footer-logo.png",
            disposition="inline",
        )
        message.add_attachment(
            b"%PDF-1.7 report",
            maintype="application",
            subtype="pdf",
            filename="report.pdf",
        )

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                email, created = store_message(
                    message.as_bytes(),
                    folder="INBOX",
                    uid=502,
                    uidvalidity=333,
                    max_attachment_bytes=1024,
                )
                self.assertTrue(created)
                inline_image = email.attachments.get(filename="footer-logo.png")
                report = email.attachments.get(filename="report.pdf")

                detail_response = self.client.get(
                    reverse("mails:detail", args=[email.pk])
                )
                self.assertEqual(
                    [
                        attachment.pk
                        for attachment in detail_response.context["current_attachments"]
                    ],
                    [report.pk],
                )

                def merge_pdf_paths(pdf_paths, output_path):
                    Path(output_path).write_bytes(b"%PDF-1.7 combined")
                    return Path(output_path)

                with patch(
                    "mails.views.render_email_to_pdf",
                    return_value=b"%PDF-1.7 email",
                ), patch(
                    "mails.views.convert_attachment_to_pdf",
                    side_effect=lambda attachment, directory: (
                        Path(directory) / f"{attachment.pk}.pdf"
                    ),
                ) as convert_attachment, patch(
                    "mails.views.merge_pdf_files",
                    side_effect=merge_pdf_paths,
                ):
                    response = self.client.get(
                        reverse(
                            "mails:client_print_email_with_attachments",
                            args=[email.pk],
                        )
                    )
                    payload = b"".join(response.streaming_content)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload, b"%PDF-1.7 combined")
        self.assertEqual(
            [call.args[0].pk for call in convert_attachment.call_args_list],
            [report.pk],
        )
        self.assertNotEqual(inline_image.pk, report.pk)

    def test_client_print_attachment_converts_and_returns_inline_pdf(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                attachment = EmailAttachment.objects.create(
                    email=self.email,
                    filename="report.pdf",
                    content_type="application/pdf",
                    printable=True,
                )
                attachment.file.save(
                    "report.pdf",
                    ContentFile(b"%PDF-1.7 attachment"),
                    save=True,
                )
                response = self.client.get(
                    reverse(
                        "mails:client_print_attachment",
                        args=[attachment.pk],
                    )
                )
                payload = b"".join(response.streaming_content)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("inline;", response["Content-Disposition"])
        self.assertEqual(payload, b"%PDF-1.7 attachment")
        self.assertFalse(PrintJob.objects.exists())

    def test_email_detail_offers_client_print_actions(self):
        attachment = EmailAttachment.objects.create(
            email=self.email,
            filename="report.pdf",
            content_type="application/pdf",
            printable=True,
            file="mail/report.pdf",
        )

        response = self.client.get(reverse("mails:detail", args=[self.email.pk]))

        self.assertContains(response, "Print email on this device")
        self.assertContains(response, "Print email + attachments on this device")
        self.assertContains(response, "Print on this device")
        self.assertContains(
            response,
            reverse("mails:client_print_attachment", args=[attachment.pk]),
        )

    def test_email_detail_preserves_html_css_and_renders_html_in_plain_text(self):
        self.email.body_html = (
            "<html><head><style>.notice { color: #123456; }</style></head>"
            '<body><p class="notice" style="font-weight: bold">Formatted message</p>'
            "<script>unsafe()</script></body></html>"
        )
        self.email.body_text = ""
        self.email.save(update_fields=["body_html", "body_text"])

        response = self.client.get(reverse("mails:detail", args=[self.email.pk]))
        srcdoc = response.context["email_body_srcdoc"]

        self.assertEqual(response.status_code, 200)
        self.assertIn("<style>.notice { color: #123456; }</style>", srcdoc)
        self.assertIn('class="notice"', srcdoc)
        self.assertIn('style="font-weight: bold;"', srcdoc)
        self.assertIn("Formatted message", srcdoc)
        self.assertNotIn("<script>", srcdoc)

        self.email.body_html = ""
        self.email.body_text = "<p><strong>Rendered from text</strong></p>"
        self.email.save(update_fields=["body_html", "body_text"])
        text_html_response = self.client.get(
            reverse("mails:detail", args=[self.email.pk])
        )
        self.assertIn(
            "<p><strong>Rendered from text</strong></p>",
            text_html_response.context["email_body_srcdoc"],
        )

    def test_email_detail_displays_sent_reply_body(self):
        Acknowledgement.objects.create(
            email=self.email,
            source=Acknowledgement.Source.GMAIL,
            recipient="sender@example.test",
            sender="firstbox@example.test",
            subject="Re: Quarterly report",
            body="Earlier reply.",
            sent_at=datetime(2025, 3, 12, 9, tzinfo=timezone.utc),
            status=Acknowledgement.Status.SENT,
        )
        Acknowledgement.objects.create(
            email=self.email,
            source=Acknowledgement.Source.GMAIL,
            recipient="sender@example.test",
            sender="mailbox@example.test",
            subject="Re: Quarterly report",
            body="I have received your email.",
            body_html=(
                '<p onclick="bad()"><strong>I have received your email.</strong></p>'
                "<script>unsafe()</script>"
            ),
            message_id="<reply@example.test>",
            sent_at=datetime(2025, 3, 12, 10, tzinfo=timezone.utc),
            status=Acknowledgement.Status.SENT,
        )

        response = self.client.get(reverse("mails:detail", args=[self.email.pk]))
        response_body = response.content.decode()

        self.assertContains(response, "Conversation")
        self.assertContains(response, "mailbox@example.test")
        self.assertContains(response, "Gmail Sent")
        self.assertContains(
            response,
            "<p><strong>I have received your email.</strong></p>",
            html=True,
        )
        self.assertContains(response, "Reply 1")
        self.assertContains(response, "Reply 2")
        self.assertLess(
            response_body.index("Earlier reply."),
            response_body.index("I have received your email."),
        )
        self.assertNotContains(response, "<script>")
        self.assertNotContains(response, "onclick")
        self.assertNotContains(response, "<pre")

    def test_print_action_queues_job(self):
        response = self.client.post(
            reverse("mails:action", args=[self.email.pk, "print"])
        )

        self.email.refresh_from_db()
        job = PrintJob.objects.get(email=self.email)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.email.status, ReceivedEmail.Status.QUEUED)
        self.assertEqual(job.status, PrintJob.Status.QUEUED)
        self.assertFalse(job.print_replies)
        self.assertTrue(AuditLog.objects.filter(action="email_print").exists())

    def test_print_action_can_include_sent_replies(self):
        Acknowledgement.objects.create(
            email=self.email,
            recipient="sender@example.test",
            sender="mailbox@example.test",
            body="Thanks for your message.",
            status=Acknowledgement.Status.SENT,
        )

        detail = self.client.get(reverse("mails:detail", args=[self.email.pk]))
        response = self.client.post(
            reverse("mails:action", args=[self.email.pk, "print"]),
            {"include_replies": "1"},
        )

        self.assertContains(detail, "Include sent replies")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(PrintJob.objects.get(email=self.email).print_replies)

    def test_operator_can_queue_printable_attachments_without_email_body(self):
        self.email.status = ReceivedEmail.Status.PRINTED
        self.email.save(update_fields=["status"])
        attachment = EmailAttachment.objects.create(
            email=self.email,
            filename="sample.pdf",
            content_type="application/pdf",
            printable=True,
            file="mail/sample.pdf",
        )

        detail = self.client.get(reverse("mails:detail", args=[self.email.pk]))
        response = self.client.post(
            reverse("mails:action", args=[self.email.pk, "print_attachments"])
        )

        job = PrintJob.objects.get(email=self.email)
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Print attachments only")
        self.assertEqual(response.status_code, 302)
        self.assertFalse(job.print_email_body)
        self.assertTrue(job.print_attachments)
        self.assertTrue(job.explicit_reprint)
        self.assertFalse(job.automatic)
        self.assertTrue(AuditLog.objects.filter(action="email_print_attachments").exists())
        self.assertEqual(attachment.email_id, self.email.pk)

    def test_print_attachments_action_rejects_emails_without_printable_files(self):
        response = self.client.post(
            reverse("mails:action", args=[self.email.pk, "print_attachments"])
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(PrintJob.objects.exists())

    def test_mark_printed_records_manual_history_without_printing(self):
        admin = get_user_model().objects.create_user(
            username="mail-admin",
            password="test-pass",
            is_staff=True,
        )
        self.client.force_login(admin)
        response = self.client.post(
            reverse("mails:action", args=[self.email.pk, "mark_printed"])
        )

        self.email.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.email.status, ReceivedEmail.Status.PRINTED)
        self.assertEqual(
            PrintLog.objects.get(email=self.email).result,
            PrintLog.Result.MANUAL,
        )

    def test_operator_cannot_change_email_status_without_printing(self):
        response = self.client.post(
            reverse("mails:action", args=[self.email.pk, "mark_printed"])
        )

        self.assertEqual(response.status_code, 403)
        self.email.refresh_from_db()
        self.assertEqual(self.email.status, ReceivedEmail.Status.NEW)

    def test_attachment_download_requires_login_and_returns_file(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                attachment = EmailAttachment.objects.create(
                    email=self.email,
                    filename="evidence.txt",
                    content_type="text/plain",
                    size_bytes=7,
                )
                attachment.file.save(
                    "evidence.txt",
                    ContentFile(b"evidence"),
                    save=True,
                )

                response = self.client.get(
                    reverse("mails:download_attachment", args=[attachment.pk])
                )
                payload = b"".join(response.streaming_content)

                self.assertEqual(response.status_code, 200)
                self.assertIn("attachment;", response["Content-Disposition"])
                self.assertEqual(payload, b"evidence")

    def test_compose_page_and_contact_search_are_available_to_operators(self):
        EmailContact.objects.create(
            address="records@example.test",
        )
        ReceivedEmail.objects.create(
            imap_folder="INBOX",
            imap_uidvalidity=333,
            imap_uid=777,
            sender="Records Office <records@example.test>",
        )

        compose = self.client.get(reverse("mails:compose"))
        suggestions = self.client.get(
            reverse("mails:email_contact_search"),
            {"q": "records"},
        )

        self.assertEqual(compose.status_code, 200)
        self.assertContains(compose, "Compose email")
        self.assertContains(compose, "Send email")
        self.assertEqual(suggestions.status_code, 200)
        self.assertEqual(
            suggestions.json()["results"],
            [
                {
                    "address": "records@example.test",
                    "display_name": "Records Office",
                }
            ],
        )

    def test_compose_live_preview_renders_the_enabled_footer(self):
        AppConfiguration.objects.create(
            key=1,
            imap_email="mailbox@example.test",
            office_name="PENRO Aklan",
        )
        EmailFooterSetting.objects.create(
            enabled=True,
            body_html="<p>Regards, {office_name} - {user_name}</p>",
        )

        response = self.client.get(reverse("mails:compose"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Live email preview")
        self.assertContains(response, "Footer included")
        self.assertIn(
            "<p>Regards, PENRO Aklan - operator</p>",
            response.context["footer_preview_html"],
        )
        self.assertIn(
            "{receiver_name}",
            response.context["compose_template_body"],
        )

    @patch("mails.views.send_outgoing_email")
    def test_compose_send_renders_default_message_placeholders(self, send_email):
        AppConfiguration.objects.create(
            key=1,
            imap_email="mailbox@example.test",
            office_name="PENRO Aklan",
        )
        ComposeEmailTemplate.objects.filter(pk=1).update(
            enabled=True,
            body=(
                "Good day, {receiver_name}! About {subject} for {receiver_email}. "
                "Sent by {sender} from {department}."
            ),
        )
        UserProfile.objects.create(user=self.user, department="Records Unit")

        response = self.client.post(
            reverse("mails:compose"),
            {
                "to": (
                    "Juan Dela Cruz <juan@example.test>, "
                    "Maria Santos <maria@example.test>"
                ),
                "cc": "",
                "bcc": "",
                "subject": "Quarterly report",
                "body": (
                    "Good day, {receiver_name}! About {subject} for {receiver_email}. "
                    "Sent by {sender} from {department}."
                ),
            },
        )

        self.assertEqual(response.status_code, 302)
        send_email.assert_called_once()
        self.assertEqual(
            send_email.call_args.kwargs["body"],
            (
                "Good day, Juan Dela Cruz and Maria Santos! About Quarterly report "
                "for juan@example.test, maria@example.test. "
                "Sent by PENRO Aklan from Records Unit."
            ),
        )

    @patch("mails.views.send_outgoing_email")
    def test_compose_autofill_uses_saved_recipient_display_name(self, send_email):
        AppConfiguration.objects.create(
            key=1,
            imap_email="mailbox@example.test",
            office_name="PENRO Aklan",
        )
        ComposeEmailTemplate.objects.filter(pk=1).update(
            enabled=True,
            body="Good day, {receiver_name}! About {subject}.",
        )
        EmailContact.objects.create(
            address="juan@example.test",
            display_name="Juan Dela Cruz",
        )

        response = self.client.post(
            reverse("mails:compose"),
            {
                "to": "juan@example.test",
                "subject": "Quarterly report",
                "body": "Good day, Juan! About Quarterly report.",
                "compose_template_autofill": "true",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            send_email.call_args.kwargs["body"],
            "Good day, Juan Dela Cruz! About Quarterly report.",
        )

    @patch("mails.views.send_outgoing_email")
    def test_compose_post_sends_and_redirects(self, send_email):
        response = self.client.post(
            reverse("mails:compose"),
            {
                "to": "Recipient Name <recipient@example.test>",
                "cc": "copy@example.test",
                "bcc": "hidden@example.test",
                "subject": "A message",
                "body": "Hello there.",
            },
        )

        self.assertRedirects(response, reverse("mails:compose"))
        send_email.assert_called_once_with(
            to_addresses=[("Recipient Name", "recipient@example.test")],
            cc_addresses=[("", "copy@example.test")],
            bcc_addresses=[("", "hidden@example.test")],
            subject="A message",
            body="Hello there.",
            html_body=None,
            attachments=[],
            forwarded_attachments=[],
            in_reply_to="",
            references=(),
            user=self.user,
        )

    def test_reply_all_prefills_thread_recipients_and_original_quote(self):
        AppConfiguration.objects.create(
            key=1,
            imap_email="mailbox@example.test",
            office_name="PENRO Aklan",
        )
        self.email.sender = "Sender Name <sender@example.test>"
        self.email.to_recipients = [
            "mailbox@example.test",
            "colleague@example.test",
            "sender@example.test",
        ]
        self.email.cc_recipients = [
            "copy@example.test",
            "mailbox@example.test",
            "colleague@example.test",
        ]
        self.email.bcc_recipients = ["hidden@example.test"]
        self.email.save()

        response = self.client.get(
            reverse("mails:reply_all", args=[self.email.pk])
        )

        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertEqual(
            form["to"].value(),
            "Sender Name <sender@example.test>, colleague@example.test",
        )
        self.assertEqual(form["cc"].value(), "copy@example.test")
        self.assertEqual(form["subject"].value(), "Re: Quarterly report")
        self.assertIn("> See the report.", form["body"].value())
        self.assertNotIn("hidden@example.test", form["to"].value())
        self.assertNotIn("hidden@example.test", form["cc"].value())

    @patch("mails.views.send_outgoing_email")
    def test_reply_send_passes_gmail_thread_headers(self, send_email):
        AppConfiguration.objects.create(
            key=1,
            imap_email="mailbox@example.test",
            office_name="PENRO Aklan",
        )
        raw_message = EmailMessage()
        raw_message["Message-ID"] = self.email.message_id
        raw_message["References"] = "<root@example.test>"
        self.email.raw_email_file.save(
            "reply-source.eml",
            ContentFile(raw_message.as_bytes()),
            save=True,
        )

        response = self.client.post(
            reverse("mails:reply", args=[self.email.pk]),
            {
                "to": "sender@example.test",
                "cc": "",
                "bcc": "",
                "subject": "Re: Quarterly report",
                "body": "Thanks for the report.\n\nOn the original date, Sender wrote:\n> Original line\n> Another line",
                "compose_template_autofill": "false",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            send_email.call_args.kwargs["in_reply_to"],
            self.email.message_id,
        )
        self.assertEqual(
            send_email.call_args.kwargs["references"],
            ["<root@example.test>", self.email.message_id],
        )
        self.assertEqual(
            send_email.call_args.kwargs["subject"],
            "Re: Quarterly report",
        )
        reply_html = send_email.call_args.kwargs["html_body"]
        self.assertIn('<blockquote type="cite"', reply_html)
        self.assertIn("Original line\nAnother line", reply_html)
        self.assertNotIn("&gt; Original line", reply_html)

    def test_email_detail_has_reply_and_forward_actions(self):
        response = self.client.get(reverse("mails:detail", args=[self.email.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Reply all")
        self.assertContains(response, "Forward")

    def test_detail_separates_current_and_previous_reply_attachments(self):
        reply = Acknowledgement.objects.create(
            email=self.email,
            recipient="sender@example.test",
            body="Earlier reply",
            status=Acknowledgement.Status.SENT,
            source=Acknowledgement.Source.GMAIL,
        )
        earlier_message = ReceivedEmail.objects.create(
            message_id="<earlier-received@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=333,
            imap_uid=502,
            conversation_root=self.email,
            sender="Earlier sender <earlier@example.test>",
            subject="Earlier conversation message",
        )
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                current = EmailAttachment.objects.create(
                    email=self.email,
                    filename="current.pdf",
                    content_type="application/pdf",
                    printable=True,
                )
                current.file.save("current.pdf", ContentFile(b"%PDF-current"), save=True)
                previous = EmailAttachment.objects.create(
                    email=self.email,
                    acknowledgement=reply,
                    filename="previous.pdf",
                    content_type="application/pdf",
                    printable=True,
                )
                previous.file.save(
                    "previous.pdf",
                    ContentFile(b"%PDF-previous"),
                    save=True,
                )
                received_previous = EmailAttachment.objects.create(
                    email=earlier_message,
                    filename="sender-previous.pdf",
                    content_type="application/pdf",
                    printable=True,
                )
                received_previous.file.save(
                    "sender-previous.pdf",
                    ContentFile(b"%PDF-received-previous"),
                    save=True,
                )

                response = self.client.get(
                    reverse("mails:detail", args=[self.email.pk])
                )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Current message attachments")
        self.assertContains(response, "Earlier conversation attachments")
        self.assertContains(response, "current.pdf")
        self.assertContains(response, "previous.pdf")
        self.assertContains(response, "sender-previous.pdf")
        self.assertContains(response, "Earlier received message")
        self.assertContains(response, "never included in automatic printing")
        self.assertEqual(
            [attachment.pk for attachment in response.context["current_attachments"]],
            [current.pk],
        )
        self.assertEqual(
            [
                attachment.pk
                for historical_reply in response.context["historical_attachment_replies"]
                for attachment in historical_reply["available_attachments"]
            ],
            [previous.pk, received_previous.pk],
        )

    @patch("mails.views.send_outgoing_email")
    def test_forward_prefills_original_and_passes_saved_attachments(
        self,
        send_email,
    ):
        self.email.body_text = ""
        self.email.body_html = "<p>Only HTML body</p><script>ignore()</script>"
        self.email.save()
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                attachment = EmailAttachment.objects.create(
                    email=self.email,
                    filename="report.txt",
                    content_type="text/plain",
                    size_bytes=len(b"Original attachment"),
                )
                attachment.file.save(
                    "report.txt",
                    ContentFile(b"Original attachment"),
                    save=True,
                )

                response = self.client.get(
                    reverse("mails:forward", args=[self.email.pk])
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.context["form"]["subject"].value(),
                    "Fwd: Quarterly report",
                )
                self.assertIn(
                    "---------- Forwarded message ---------",
                    response.context["form"]["body"].value(),
                )
                self.assertIn(
                    "Only HTML body",
                    response.context["form"]["body"].value(),
                )
                self.assertNotIn(
                    "ignore()",
                    response.context["form"]["body"].value(),
                )
                self.assertEqual(
                    response.context["forwarded_attachment_names"],
                    ["report.txt"],
                )

                sent = self.client.post(
                    reverse("mails:forward", args=[self.email.pk]),
                    {
                        "to": "forward-recipient@example.test",
                        "cc": "",
                        "bcc": "",
                        "subject": "Fwd: Quarterly report",
                        "body": "See forwarded message.",
                        "compose_template_autofill": "false",
                    },
                )

                self.assertEqual(sent.status_code, 302)
                self.assertEqual(
                    send_email.call_args.kwargs["forwarded_attachments"],
                    [attachment],
                )
                self.assertEqual(
                    send_email.call_args.kwargs["in_reply_to"],
                    "",
                )

    def test_contact_search_returns_no_results_for_short_queries(self):
        EmailContact.objects.create(address="records@example.test")
        response = self.client.get(
            reverse("mails:email_contact_search"),
            {"q": "r"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"results": []})


class OutgoingEmailTests(TestCase):
    def setUp(self):
        self.configuration = AppConfiguration.objects.create(
            imap_email="mailbox@example.test",
            smtp_app_password_encrypted="configured",
            office_name="PENRO Aklan",
        )

    def test_build_outgoing_message_supports_cc_bcc_and_file_attachments(self):
        attachment = SimpleUploadedFile(
            "report.txt",
            b"Report contents",
            content_type="text/plain",
        )
        message, sender, envelope_recipients = build_outgoing_message(
            self.configuration,
            to_addresses=[("Primary Recipient", "to@example.test")],
            cc_addresses=[("", "cc@example.test")],
            bcc_addresses=[("", "bcc@example.test")],
            subject="Quarterly report",
            body="See attached.",
            attachments=[attachment],
        )

        self.assertEqual(sender, "mailbox@example.test")
        self.assertEqual(
            envelope_recipients,
            ["to@example.test", "cc@example.test", "bcc@example.test"],
        )
        self.assertEqual(message["To"], "Primary Recipient <to@example.test>")
        self.assertEqual(message["Cc"], "cc@example.test")
        self.assertIsNone(message.get("Bcc"))
        attached_parts = list(message.iter_attachments())
        self.assertEqual(len(attached_parts), 1)
        self.assertEqual(attached_parts[0].get_filename(), "report.txt")
        self.assertEqual(attached_parts[0].get_content(), "Report contents")

    def test_build_outgoing_message_adds_enabled_html_footer_and_plain_text(self):
        EmailFooterSetting.objects.create(
            enabled=True,
            body_html="<p>Regards, {office_name}</p>",
        )

        message, _, _ = build_outgoing_message(
            self.configuration,
            to_addresses=[("", "to@example.test")],
            cc_addresses=[],
            bcc_addresses=[],
            subject="Quarterly report",
            body="See attached.",
        )

        text_part = message.get_body(preferencelist=("plain",))
        self.assertIn(
            "See attached.\n\nRegards, PENRO Aklan",
            text_part.get_content(),
        )
        html_part = message.get_body(preferencelist=("html",))
        self.assertIsNotNone(html_part)
        self.assertIn("Regards, PENRO Aklan", html_part.get_content())

    def test_build_outgoing_message_preserves_thread_and_forwards_saved_attachment(self):
        source_email = ReceivedEmail.objects.create(
            message_id="<forward-source@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=912,
            imap_uid=1902,
        )
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                attachment = EmailAttachment.objects.create(
                    email=source_email,
                    filename="original.txt",
                    content_type="text/plain",
                    size_bytes=len(b"Original file"),
                )
                attachment.file.save(
                    "original.txt",
                    ContentFile(b"Original file"),
                    save=True,
                )

                message, _, _ = build_outgoing_message(
                    self.configuration,
                    to_addresses=[("", "recipient@example.test")],
                    cc_addresses=[],
                    bcc_addresses=[],
                    subject="Re: Original subject",
                    body="Reply body",
                    forwarded_attachments=[attachment],
                    in_reply_to="<forward-source@example.test>",
                    references=[
                        "<root@example.test>",
                        "<forward-source@example.test>",
                    ],
                )

                self.assertEqual(
                    message["In-Reply-To"],
                    "<forward-source@example.test>",
                )
                self.assertEqual(
                    message["References"],
                    "<root@example.test> <forward-source@example.test>",
                )
                attached_parts = list(message.iter_attachments())
                self.assertEqual(len(attached_parts), 1)
                self.assertEqual(attached_parts[0].get_filename(), "original.txt")
                self.assertEqual(attached_parts[0].get_content(), "Original file")

    def test_send_outgoing_email_uses_gmail_smtp_and_remembers_recipients(self):
        attachments = [
            SimpleUploadedFile(
                "report.txt",
                b"Report contents",
                content_type="text/plain",
            )
        ]
        user = get_user_model().objects.create_user(username="composer")
        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch("mails.outgoing.smtplib.SMTP_SSL") as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.return_value = {}
            message_id = send_outgoing_email(
                to_addresses=[("Recipient", "to@example.test")],
                cc_addresses=[("", "cc@example.test")],
                bcc_addresses=[("Hidden", "bcc@example.test")],
                subject="Quarterly report",
                body="See attached.",
                attachments=attachments,
                user=user,
            )

        smtp_ssl.assert_called_once()
        smtp.login.assert_called_once_with("mailbox@example.test", "app-password")
        smtp.send_message.assert_called_once()
        sent_message = smtp.send_message.call_args.args[0]
        self.assertEqual(sent_message["Cc"], "cc@example.test")
        self.assertIsNone(sent_message.get("Bcc"))
        self.assertEqual(
            smtp.send_message.call_args.kwargs["to_addrs"],
            ["to@example.test", "cc@example.test", "bcc@example.test"],
        )
        self.assertEqual(
            {contact.address for contact in EmailContact.objects.all()},
            {"to@example.test", "cc@example.test", "bcc@example.test"},
        )
        self.assertEqual(
            AuditLog.objects.get(action="direct_email_sent").object_id,
            message_id,
        )

    def test_send_outgoing_email_records_smtp_failures(self):
        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch("mails.outgoing.smtplib.SMTP_SSL") as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.side_effect = OSError("SMTP unavailable")
            with self.assertRaisesMessage(OutgoingEmailError, "SMTP unavailable"):
                send_outgoing_email(
                    to_addresses=[("", "to@example.test")],
                    cc_addresses=[],
                    bcc_addresses=[],
                    subject="Quarterly report",
                    body="See attached.",
                )

        self.assertFalse(EmailContact.objects.exists())
        self.assertTrue(
            WorkerLog.objects.filter(
                component="smtp",
                message__contains="SMTP unavailable",
            ).exists()
        )

    def test_compose_form_validates_address_lists_and_duplicate_recipients(self):
        form = ComposeEmailForm(
            data={
                "to": "Recipient <to@example.test>",
                "cc": "copy@example.test",
                "bcc": "to@example.test",
                "subject": "Quarterly report",
                "body": "See attached.",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn(
            "The same address cannot appear in more than one recipient field.",
            form.non_field_errors(),
        )

        valid_form = ComposeEmailForm(
            data={
                "to": "Recipient <to@example.test>",
                "cc": "copy@example.test",
                "bcc": "",
                "subject": "Quarterly report",
                "body": "See attached.",
            }
        )
        self.assertTrue(valid_form.is_valid(), valid_form.errors)
        self.assertEqual(
            valid_form.cleaned_data["to"],
            [("Recipient", "to@example.test")],
        )

        multi_recipient_form = ComposeEmailForm(
            data={
                "to": "First Recipient <first@example.test>, second@example.test",
                "cc": "Copy One <copy-one@example.test>, copy-two@example.test",
                "bcc": "Hidden One <hidden-one@example.test>, hidden-two@example.test",
                "subject": "Quarterly report",
                "body": "See attached.",
            }
        )
        self.assertTrue(multi_recipient_form.is_valid(), multi_recipient_form.errors)
        self.assertEqual(
            multi_recipient_form.cleaned_data["to"],
            [
                ("First Recipient", "first@example.test"),
                ("", "second@example.test"),
            ],
        )
        self.assertEqual(len(multi_recipient_form.cleaned_data["cc"]), 2)
        self.assertEqual(len(multi_recipient_form.cleaned_data["bcc"]), 2)

        message, _, envelope_recipients = build_outgoing_message(
            self.configuration,
            to_addresses=multi_recipient_form.cleaned_data["to"],
            cc_addresses=multi_recipient_form.cleaned_data["cc"],
            bcc_addresses=multi_recipient_form.cleaned_data["bcc"],
            subject="Quarterly report",
            body="See attached.",
        )
        self.assertIn("second@example.test", str(message["To"]))
        self.assertIn("copy-two@example.test", str(message["Cc"]))
        self.assertIsNone(message.get("Bcc"))
        self.assertEqual(len(envelope_recipients), 6)

    def test_compose_form_accepts_multiple_attachments(self):
        form = ComposeEmailForm(
            data={
                "to": "to@example.test",
                "cc": "",
                "bcc": "",
                "subject": "Quarterly report",
                "body": "See attached.",
            },
            files=MultiValueDict(
                {
                    "attachments": [
                        SimpleUploadedFile("one.txt", b"one"),
                        SimpleUploadedFile("two.txt", b"two"),
                    ]
                }
            ),
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(len(form.cleaned_data["attachments"]), 2)


class AcknowledgementTests(TestCase):
    def setUp(self):
        self.email = ReceivedEmail.objects.create(
            message_id="<received-ack@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=912,
            imap_uid=1901,
            sender="Sender Name <sender@example.test>",
            subject="Quarterly report",
            body_text="Report attached.",
        )
        self.template = AcknowledgementTemplate.objects.create(
            name="Received",
            body="Hello {sender_name}, received {subject} for {office_name}.",
            is_default=True,
        )
        self.configuration = AppConfiguration.objects.create(
            imap_email="mailbox@example.test",
            office_name="Main Office",
        )

    def test_reply_uses_original_thread_headers_and_renders_variables(self):
        raw_message = EmailMessage()
        raw_message["Message-ID"] = self.email.message_id
        raw_message["References"] = "<root@example.test>"
        raw_message["From"] = self.email.sender
        raw_message["Subject"] = self.email.subject
        self.email.raw_email_file.save(
            "incoming.eml",
            ContentFile(raw_message.as_bytes()),
            save=True,
        )

        message, recipient, body = build_reply_message(
            self.email,
            self.template,
            self.configuration,
        )

        self.assertEqual(
            str(message["From"]),
            "Main Office <mailbox@example.test>",
        )
        self.assertEqual(recipient, "sender@example.test")
        self.assertEqual(message["In-Reply-To"], self.email.message_id)
        self.assertEqual(
            message["References"],
            "<root@example.test> <received-ack@example.test>",
        )
        self.assertIn("Hello Sender Name, received Quarterly report for Main Office.", body)

    def test_acknowledgement_appends_footer_to_html_and_plain_text(self):
        EmailFooterSetting.objects.create(
            enabled=True,
            body_html="<p>Regards, {office_name}</p>",
        )

        message, _, body = build_reply_message(
            self.email,
            self.template,
            self.configuration,
            html_body_template="<p>Hello {sender_name}</p>",
        )

        self.assertIn("Regards, Main Office", body)
        html_part = message.get_body(preferencelist=("html",))
        self.assertIn("Hello Sender Name", html_part.get_content())
        self.assertIn("Regards, Main Office", html_part.get_content())

    def test_reply_all_includes_original_to_and_cc_but_not_mailbox_or_bcc(self):
        self.email.to_recipients = [
            "colleague@example.test",
            "mailbox@example.test",
            "SENDER@example.test",
        ]
        self.email.cc_recipients = [
            "cc@example.test",
            "COLLEAGUE@example.test",
            "mailbox@example.test",
        ]
        self.email.bcc_recipients = ["hidden@example.test"]

        message, recipients, _ = build_reply_message(
            self.email,
            self.template,
            self.configuration,
            reply_all=True,
        )

        self.assertEqual(
            str(message["To"]),
            "sender@example.test, colleague@example.test",
        )
        self.assertEqual(str(message["Cc"]), "cc@example.test")
        self.assertIsNone(message.get("Bcc"))
        self.assertEqual(
            recipients,
            "sender@example.test, colleague@example.test, cc@example.test",
        )

    def test_user_department_is_available_to_acknowledgement_templates(self):
        user = get_user_model().objects.create_user(
            username="operator",
            password="test-pass",
        )
        UserProfile.objects.create(user=user, department="Records Unit")
        self.template.body = "Handled by {user_department}."

        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch("mails.acknowledgements.smtplib.SMTP_SSL") as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.return_value = {}
            acknowledgement = send_acknowledgement(
                self.email,
                self.template,
                user=user,
            )

        self.assertEqual(acknowledgement.body, "Handled by Records Unit.")
        self.assertFalse(acknowledgement.is_edats)

    def test_duplicate_acknowledgement_requires_explicit_confirmation(self):
        user = get_user_model().objects.create_user(
            username="operator",
            password="test-pass",
        )
        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch("mails.acknowledgements.smtplib.SMTP_SSL") as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.return_value = {}
            first = send_acknowledgement(self.email, self.template, user=user)
            with self.assertRaises(DuplicateAcknowledgementError):
                send_acknowledgement(self.email, self.template, user=user)
            second = send_acknowledgement(
                self.email,
                self.template,
                user=user,
                confirm_duplicate=True,
            )

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, Acknowledgement.Status.SENT)
        self.assertEqual(second.status, Acknowledgement.Status.SENT)
        self.assertEqual(first.sender, self.configuration.imap_email)
        self.assertEqual(second.sender, self.configuration.imap_email)
        self.assertEqual(smtp.send_message.call_count, 2)
        self.email.refresh_from_db()
        self.assertTrue(self.email.acknowledged)
        self.assertIsNotNone(self.email.acknowledged_at)

    def test_smtp_failure_is_logged_and_preserved_in_acknowledgement_history(self):
        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch(
            "mails.acknowledgements.smtplib.SMTP_SSL"
        ) as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.side_effect = OSError("SMTP unavailable")
            with self.assertRaises(AcknowledgementSendError):
                send_acknowledgement(self.email, self.template)

        acknowledgement = Acknowledgement.objects.get(email=self.email)
        self.assertEqual(acknowledgement.status, Acknowledgement.Status.FAILED)
        self.assertIn("SMTP unavailable", acknowledgement.error_message)
        self.assertTrue(
            WorkerLog.objects.filter(component="smtp", email=self.email).exists()
        )

    def test_compose_view_requires_a_preview_and_duplicate_confirmation(self):
        user = get_user_model().objects.create_user(
            username="operator",
            password="test-pass",
        )
        operator_group, _ = Group.objects.get_or_create(name=OPERATOR_GROUP_NAME)
        user.groups.add(operator_group)
        self.client.force_login(user)
        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch("mails.acknowledgements.smtplib.SMTP_SSL") as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.return_value = {}
            preview = self.client.post(
                reverse("mails:acknowledgement", args=[self.email.pk]),
                {"template": self.template.pk, "action": "preview"},
            )
            token = preview.context["preview_token"]
            self.assertEqual(preview.context["preview_recipient"], "sender@example.test")
            self.assertEqual(preview.context["preview_subject"], "Re: Quarterly report")
            rejected_send = self.client.post(
                reverse("mails:acknowledgement", args=[self.email.pk]),
                {"template": self.template.pk, "action": "send"},
            )
            self.assertEqual(rejected_send.status_code, 200)
            self.assertFalse(Acknowledgement.objects.exists())

            first_send = self.client.post(
                reverse("mails:acknowledgement", args=[self.email.pk]),
                {
                    "template": self.template.pk,
                    "action": "send",
                    "preview_token": token,
                },
            )
            self.assertEqual(first_send.status_code, 302)

            second_preview = self.client.post(
                reverse("mails:acknowledgement", args=[self.email.pk]),
                {"template": self.template.pk, "action": "preview"},
            )
            second_token = second_preview.context["preview_token"]
            needs_confirmation = self.client.post(
                reverse("mails:acknowledgement", args=[self.email.pk]),
                {
                    "template": self.template.pk,
                    "action": "send",
                    "preview_token": second_token,
                },
            )
            self.assertTrue(
                needs_confirmation.context["duplicate_confirmation_required"]
            )
            second_send = self.client.post(
                reverse("mails:acknowledgement", args=[self.email.pk]),
                {
                    "template": self.template.pk,
                    "action": "send",
                    "preview_token": second_token,
                    "confirm_duplicate": "on",
                },
            )

        self.assertEqual(second_send.status_code, 302)
        self.assertEqual(Acknowledgement.objects.filter(status="sent").count(), 2)

    def test_compose_view_defaults_reply_all_from_configuration_and_binds_preview(self):
        user = get_user_model().objects.create_user(
            username="reply-all-operator",
            password="test-pass",
        )
        operator_group, _ = Group.objects.get_or_create(name=OPERATOR_GROUP_NAME)
        user.groups.add(operator_group)
        self.client.force_login(user)
        url = reverse("mails:acknowledgement", args=[self.email.pk])

        default_form = self.client.get(url)
        self.assertFalse(default_form.context["form"]["reply_all"].value())
        self.configuration.reply_all_default = True
        self.configuration.save(update_fields=["reply_all_default"])
        configured_form = self.client.get(url)
        self.assertTrue(configured_form.context["form"]["reply_all"].value())

        self.email.to_recipients = [
            "colleague@example.test",
            "mailbox@example.test",
        ]
        self.email.cc_recipients = ["cc@example.test"]
        self.email.bcc_recipients = ["hidden@example.test"]
        self.email.save(
            update_fields=["to_recipients", "cc_recipients", "bcc_recipients"]
        )

        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch("mails.acknowledgements.smtplib.SMTP_SSL") as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.return_value = {}
            preview = self.client.post(
                url,
                {
                    "template": self.template.pk,
                    "reply_all": "on",
                    "action": "preview",
                },
            )
            self.assertEqual(
                preview.context["preview_recipient"],
                "sender@example.test, colleague@example.test",
            )
            self.assertEqual(preview.context["preview_cc"], "cc@example.test")

            changed_recipients = self.client.post(
                url,
                {
                    "template": self.template.pk,
                    "action": "send",
                    "preview_token": preview.context["preview_token"],
                },
            )
            self.assertTrue(changed_recipients.context["previewed"])
            self.assertFalse(Acknowledgement.objects.exists())

            fresh_preview = self.client.post(
                url,
                {
                    "template": self.template.pk,
                    "reply_all": "on",
                    "action": "preview",
                },
            )
            sent = self.client.post(
                url,
                {
                    "template": self.template.pk,
                    "reply_all": "on",
                    "action": "send",
                    "preview_token": fresh_preview.context["preview_token"],
                },
            )

        self.assertEqual(sent.status_code, 302)
        acknowledgement = Acknowledgement.objects.get(email=self.email)
        self.assertEqual(
            acknowledgement.recipient,
            "sender@example.test, colleague@example.test, cc@example.test",
        )
        sent_message = smtp.send_message.call_args.args[0]
        self.assertEqual(
            str(sent_message["To"]),
            "sender@example.test, colleague@example.test",
        )
        self.assertEqual(str(sent_message["Cc"]), "cc@example.test")
        self.assertIsNone(sent_message.get("Bcc"))

    def test_compose_view_previews_and_sends_html_template(self):
        self.template.body_html = "<p>Hello <strong>{sender_name}</strong></p>"
        self.template.save(update_fields=["body_html"])
        user = get_user_model().objects.create_user(
            username="operator",
            password="test-pass",
        )
        operator_group, _ = Group.objects.get_or_create(name=OPERATOR_GROUP_NAME)
        user.groups.add(operator_group)
        self.client.force_login(user)

        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch("mails.acknowledgements.smtplib.SMTP_SSL") as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.return_value = {}
            preview = self.client.post(
                reverse("mails:acknowledgement", args=[self.email.pk]),
                {"template": self.template.pk, "action": "preview"},
            )
            self.assertIn(
                "<strong>Sender Name</strong>",
                preview.context["preview_html_srcdoc"],
            )
            token = preview.context["preview_token"]

            self.template.body_html = "<p>Updated for {sender_name}</p>"
            self.template.save(update_fields=["body_html"])
            stale_send = self.client.post(
                reverse("mails:acknowledgement", args=[self.email.pk]),
                {
                    "template": self.template.pk,
                    "action": "send",
                    "preview_token": token,
                },
            )
            self.assertEqual(stale_send.status_code, 200)
            self.assertFalse(Acknowledgement.objects.exists())
            self.assertIn(
                "Updated for Sender Name",
                stale_send.context["preview_html_srcdoc"],
            )

            send = self.client.post(
                reverse("mails:acknowledgement", args=[self.email.pk]),
                {
                    "template": self.template.pk,
                    "action": "send",
                    "preview_token": stale_send.context["preview_token"],
                },
            )

        self.assertEqual(send.status_code, 302)
        acknowledgement = Acknowledgement.objects.get(email=self.email)
        self.assertIn("Updated for Sender Name", acknowledgement.body_html)
        self.assertIn("<p>", acknowledgement.body_html)


class EdatsAcknowledgementTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="edats-operator",
            password="test-pass",
        )
        operator_group, _ = Group.objects.get_or_create(name=OPERATOR_GROUP_NAME)
        self.user.groups.add(operator_group)
        self.client.force_login(self.user)
        self.email = ReceivedEmail.objects.create(
            message_id="<edats-email@example.test>",
            imap_folder="INBOX",
            imap_uidvalidity=913,
            imap_uid=1902,
            sender="Sender Name <sender@example.test>",
            subject="Quarterly report",
        )
        self.template = AcknowledgementTemplate.objects.get(
            is_tracking_template=True,
        )
        self.configuration = AppConfiguration.objects.create(
            imap_email="mailbox@example.test",
            office_name="PENRO Aklan",
        )
        self.edats_document = {
            "tracking_number": "P.AKLAN2026-10184",
            "subject": "Quarterly report",
            "sender": "ICT/Records Unit",
            "tracking_base_url": "https://tracking.penroaklan.com.ph",
            "tracking_url": (
                "https://tracking.penroaklan.com.ph/track/P.AKLAN2026-10184/"
                "?sender_name=ICT%2FRecords+Unit"
            ),
        }

    @override_settings(EDATS_API_TOKEN="test-token")
    def test_fetch_edats_document_uses_token_and_returns_tracking_data(self):
        response = BytesIO(
            json.dumps(
                {
                    "tracking_number": "P.AKLAN2026-10184",
                    "subject": "Quarterly report",
                    "sender": "ICT/Records Unit",
                }
            ).encode("utf-8")
        )
        with patch("mails.edats.urlopen", return_value=response) as urlopen_mock:
            document = fetch_edats_document("P.AKLAN2026-10184")

        request = urlopen_mock.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Token test-token")
        self.assertTrue(
            request.full_url.endswith(
                "/document/tracking/P.AKLAN2026-10184"
            )
        )
        self.assertEqual(document["sender"], "ICT/Records Unit")
        self.assertEqual(
            document["tracking_base_url"],
            "https://tracking.penroaklan.com.ph",
        )
        self.assertEqual(
            document["tracking_url"],
            self.edats_document["tracking_url"],
        )

    def test_edats_lookup_requires_token_configuration(self):
        with override_settings(EDATS_API_TOKEN=""):
            with self.assertRaisesMessage(
                EdatsLookupError,
                "EDATS_API_TOKEN is not configured",
            ):
                fetch_edats_document("P.AKLAN2026-10184")

    @override_settings(
        EDATS_API_BASE_URL="https://tracking.example.test/api/e_dats",
        EDATS_API_TOKEN="test-token",
    )
    def test_create_options_use_token_auth_for_classifications_and_departments(self):
        responses = [
            BytesIO(
                json.dumps([{"id": 3, "name": "Urgent", "days": 1}]).encode()
            ),
            BytesIO(
                json.dumps(
                    [
                        {
                            "id": 7,
                            "name": "Records Unit",
                            "office": {"name": "PENRO Aklan"},
                        }
                    ]
                ).encode()
            ),
        ]
        with patch("mails.edats.urlopen", side_effect=responses) as urlopen_mock:
            options = fetch_edats_create_options()

        self.assertEqual(options["classification_choices"], [("3", "Urgent")])
        self.assertEqual(
            options["department_choices"],
            [("7", "Records Unit (PENRO Aklan)")],
        )
        self.assertEqual(urlopen_mock.call_count, 2)
        requests = [call.args[0] for call in urlopen_mock.call_args_list]
        self.assertTrue(requests[0].full_url.endswith("/classification"))
        self.assertTrue(requests[1].full_url.endswith("/api/penro/department"))
        self.assertTrue(
            all(
                request.get_header("Authorization") == "Token test-token"
                for request in requests
            )
        )

    @override_settings(
        EDATS_API_BASE_URL="https://tracking.example.test/api/e_dats",
        EDATS_API_TOKEN="test-token",
    )
    def test_create_document_posts_json_with_token_auth(self):
        response_body = json.dumps(
            {"tracking_number": "P.AKLAN2026-10185", "sender": "Edited sender"}
        ).encode()
        payload = {
            "subject": "Quarterly report",
            "sender": "Edited sender",
            "document_type": "incoming",
            "document_category": "general",
            "classification": 3,
            "assigned_departments": [7],
            "is_urgent": True,
        }
        with patch(
            "mails.edats.urlopen",
            return_value=BytesIO(response_body),
        ) as urlopen_mock:
            document = create_edats_document(payload)

        request = urlopen_mock.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://tracking.example.test/api/e_dats/document",
        )
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Token test-token")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), payload)
        self.assertEqual(document["tracking_number"], "P.AKLAN2026-10185")

    @override_settings(
        EDATS_API_TOKEN="test-token",
        EDATS_DOCUMENT_SEARCH_URL=(
            "https://irs.penroaklan.com.ph/api/e_dats/document-paginated"
        ),
    )
    def test_search_uses_five_item_pages_and_formats_receiver_and_date(self):
        response = BytesIO(
            json.dumps(
                {
                    "count": 11,
                    "next": "https://irs.penroaklan.com.ph/api/e_dats/document-paginated?page=3",
                    "previous": "https://irs.penroaklan.com.ph/api/e_dats/document-paginated?page=1",
                    "results": [
                        {
                            "tracking_number": "P.AKLAN2026-10184",
                            "subject": "Quarterly report",
                            "sender": "ICT/Records Unit",
                            "to_department": 7,
                            "to_user": 21,
                            "created_at": "2026-11-24T10:00:00Z",
                        }
                    ],
                }
            ).encode("utf-8")
        )
        with patch("mails.edats.urlopen", return_value=response) as urlopen_mock:
            results = search_edats_documents("Quarterly report", page=2)

        request = urlopen_mock.call_args.args[0]
        query = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(query["page"], ["2"])
        self.assertEqual(query["page_size"], ["5"])
        self.assertEqual(query["search"], ["Quarterly report"])
        self.assertEqual(request.get_header("Authorization"), "Token test-token")
        self.assertEqual(results["page_size"], 5)
        self.assertTrue(results["has_next"])
        self.assertTrue(results["has_previous"])
        self.assertEqual(
            results["results"][0]["receiver"],
            "Department ID 7 · User ID 21",
        )
        self.assertEqual(results["results"][0]["sender"], "ICT/Records Unit")
        self.assertIn("Nov 24, 2026", results["results"][0]["created_at"])

    def test_subject_comparison_ignores_case_and_extra_whitespace(self):
        self.assertTrue(subjects_match("  QUARTERLY\n report ", "Quarterly report"))
        self.assertFalse(subjects_match("Quarterly report revised", "Quarterly report"))

    @patch("mails.views.fetch_edats_document")
    def test_subject_mismatch_warns_but_allows_tracking_and_sending(self, lookup):
        lookup.return_value = {
            **self.edats_document,
            "subject": "Different subject",
        }

        url = reverse("mails:edats_acknowledgement", args=[self.email.pk])
        post_data = {
            "tracking_number": self.edats_document["tracking_number"],
            "template": self.template.pk,
        }
        preview = self.client.post(url, {**post_data, "action": "preview"})

        self.assertEqual(preview.status_code, 200)
        self.assertTrue(preview.context["previewed"])
        self.assertFalse(preview.context["edats_subject_matches"])
        self.assertContains(preview, "alert-warning")
        self.assertContains(preview, "These subjects differ")
        self.email.refresh_from_db()
        self.assertEqual(
            self.email.edats_tracking_number,
            self.edats_document["tracking_number"],
        )

        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch("mails.acknowledgements.smtplib.SMTP_SSL") as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.return_value = {}
            sent = self.client.post(
                url,
                {
                    **post_data,
                    "action": "send",
                    "preview_token": preview.context["preview_token"],
                },
            )

        self.assertEqual(sent.status_code, 302)
        self.assertEqual(
            Acknowledgement.objects.get(email=self.email).status,
            Acknowledgement.Status.SENT,
        )

    @patch("mails.views.fetch_edats_document")
    def test_tracking_can_be_verified_without_reply_headers(self, lookup):
        lookup.return_value = self.edats_document
        self.email.message_id = ""
        self.email.save(update_fields=["message_id"])

        response = self.client.post(
            reverse("mails:edats_acknowledgement", args=[self.email.pk]),
            {
                "tracking_number": self.edats_document["tracking_number"],
                "template": self.template.pk,
                "action": "verify",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.email.refresh_from_db()
        self.assertEqual(
            self.email.edats_tracking_number,
            self.edats_document["tracking_number"],
        )

    def test_email_detail_has_edats_acknowledgement_action(self):
        response = self.client.get(reverse("mails:detail", args=[self.email.pk]))

        self.assertContains(response, "Send EDATS acknowledgement")
        self.assertContains(response, "Create EDATS tracking")
        self.assertContains(
            response,
            reverse("mails:edats_acknowledgement", args=[self.email.pk]),
        )

    @patch("mails.views.fetch_edats_create_options")
    def test_create_edats_page_prefills_email_and_shows_dynamic_options(
        self,
        fetch_options,
    ):
        fetch_options.return_value = {
            "classification_choices": [("3", "Urgent")],
            "department_choices": [("7", "Records Unit")],
        }

        response = self.client.get(
            reverse("mails:edats_create", args=[self.email.pk]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"]["subject"].value(), self.email.subject)
        self.assertEqual(response.context["form"]["sender"].value(), self.email.sender)
        self.assertContains(response, "Incoming")
        self.assertContains(response, "Urgent")
        self.assertContains(response, "Records Unit")

    @patch("mails.views.create_edats_document")
    @patch("mails.views.fetch_edats_create_options")
    def test_create_edats_posts_fields_and_links_returned_tracking_number(
        self,
        fetch_options,
        create_document,
    ):
        fetch_options.return_value = {
            "classification_choices": [("3", "Urgent")],
            "department_choices": [("7", "Records Unit"), ("8", "Field Office")],
        }
        create_document.return_value = {
            "tracking_number": "P.AKLAN2026-10185",
            "sender": "Edited sender",
        }

        response = self.client.post(
            reverse("mails:edats_create", args=[self.email.pk]),
            {
                "subject": "Edited subject",
                "sender": "Edited sender",
                "document_category": "frontline",
                "classification": "3",
                "assigned_departments": ["7", "8"],
                "is_urgent": "on",
            },
        )

        self.assertRedirects(response, reverse("mails:detail", args=[self.email.pk]))
        create_document.assert_called_once_with(
            {
                "subject": "Edited subject",
                "sender": "Edited sender",
                "document_type": "incoming",
                "document_category": "frontline",
                "classification": 3,
                "assigned_departments": [7, 8],
                "is_urgent": True,
            }
        )
        self.email.refresh_from_db()
        self.assertEqual(self.email.edats_tracking_number, "P.AKLAN2026-10185")
        self.assertEqual(self.email.edats_sender_name, "Edited sender")
        log = AuditLog.objects.get(action="email_edats_document_created")
        self.assertEqual(log.object_id, str(self.email.pk))
        self.assertEqual(
            log.details["assigned_departments"],
            [7, 8],
        )

    @patch("mails.views.fetch_edats_create_options")
    def test_create_edats_does_not_create_duplicate_for_linked_email(
        self,
        fetch_options,
    ):
        self.email.edats_tracking_number = "P.AKLAN2026-10184"
        self.email.save(update_fields=["edats_tracking_number"])

        response = self.client.get(
            reverse("mails:edats_create", args=[self.email.pk]),
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            reverse("mails:detail", args=[self.email.pk]),
        )
        fetch_options.assert_not_called()

    @patch("mails.views.search_edats_documents")
    def test_search_page_displays_results_and_selection_prefills_number(self, search):
        search.return_value = {
            "count": 6,
            "page": 1,
            "page_size": 5,
            "page_count": 2,
            "has_next": True,
            "has_previous": False,
            "results": [
                {
                    "tracking_number": "P.AKLAN2026-10184",
                    "subject": "Quarterly report",
                    "sender": "ICT/Records Unit",
                    "receiver": "Department ID 7",
                    "created_at": "Nov 24, 2026, 06:00 PM",
                }
            ],
        }
        url = reverse("mails:edats_acknowledgement", args=[self.email.pk])

        response = self.client.get(
            url,
            {"search": "Quarterly report", "page": "1"},
        )

        self.assertEqual(response.status_code, 200)
        search.assert_called_once_with("Quarterly report", page=1)
        self.assertContains(response, "ICT/Records Unit")
        self.assertContains(response, "Department ID 7")
        self.assertContains(response, "Nov 24, 2026, 06:00 PM")
        self.assertContains(response, "Next")
        select_url = response.context["search_results"]["results"][0]["select_url"]

        self.assertIn("tracking_number=P.AKLAN2026-10184", select_url)
        selected = self.client.get(
            url,
            {
                "search": "Quarterly report",
                "page": "1",
                "tracking_number": "P.AKLAN2026-10184",
            },
        )

        self.assertEqual(
            selected.context["form"]["tracking_number"].value(),
            "P.AKLAN2026-10184",
        )

    @patch("mails.views.fetch_edats_document")
    def test_tracking_preview_sends_html_reply_after_subject_verification(self, lookup):
        lookup.return_value = self.edats_document
        self.email.to_recipients = [
            "colleague@example.test",
            "mailbox@example.test",
        ]
        self.email.cc_recipients = ["cc@example.test"]
        self.email.bcc_recipients = ["hidden@example.test"]
        self.email.save(
            update_fields=["to_recipients", "cc_recipients", "bcc_recipients"]
        )
        url = reverse("mails:edats_acknowledgement", args=[self.email.pk])
        post_data = {
            "tracking_number": self.edats_document["tracking_number"],
            "template": self.template.pk,
            "reply_all": "on",
        }

        preview = self.client.post(
            url,
            {**post_data, "action": "preview"},
        )
        self.assertEqual(preview.status_code, 200)
        self.assertTrue(preview.context["previewed"])
        self.email.refresh_from_db()
        self.assertEqual(
            self.email.edats_tracking_number,
            self.edats_document["tracking_number"],
        )

        with patch.object(
            AppConfiguration,
            "get_smtp_app_password",
            return_value="app-password",
        ), patch("mails.acknowledgements.smtplib.SMTP_SSL") as smtp_ssl:
            smtp = smtp_ssl.return_value.__enter__.return_value
            smtp.send_message.return_value = {}
            sent = self.client.post(
                url,
                {
                    **post_data,
                    "action": "send",
                    "preview_token": preview.context["preview_token"],
                },
            )

        self.assertEqual(sent.status_code, 302)
        acknowledgement = Acknowledgement.objects.get(email=self.email)
        self.assertEqual(acknowledgement.status, Acknowledgement.Status.SENT)
        self.assertTrue(acknowledgement.is_edats)
        self.assertIn(self.edats_document["tracking_url"], acknowledgement.body_html)
        self.assertIn("Track this document", acknowledgement.body_html)
        sent_message = smtp.send_message.call_args.args[0]
        self.assertEqual(
            sent_message.get_body(preferencelist=("html",)).get_content(),
            acknowledgement.body_html,
        )
        self.assertEqual(
            str(sent_message["To"]),
            "sender@example.test, colleague@example.test",
        )
        self.assertEqual(str(sent_message["Cc"]), "cc@example.test")
        self.assertIsNone(sent_message.get("Bcc"))
