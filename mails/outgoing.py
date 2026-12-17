import mimetypes
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid, parseaddr
from pathlib import PurePosixPath

from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError
from django.db.models import Q
from django.utils import timezone

from core.models import AppConfiguration, AuditLog, WorkerLog
from .forms import MAX_OUTGOING_ATTACHMENT_BYTES
from .footers import EmailFooterError, apply_email_footer
from .models import EmailContact, ReceivedEmail


class OutgoingEmailError(Exception):
    pass


def build_outgoing_message(
    configuration,
    *,
    to_addresses,
    cc_addresses,
    bcc_addresses,
    subject,
    body,
    html_body=None,
    attachments=(),
    forwarded_attachments=(),
    in_reply_to="",
    references=(),
    user=None,
):
    sender_address = parseaddr(configuration.imap_email)[1]
    if not sender_address:
        raise OutgoingEmailError("The configured Gmail sender address is invalid.")

    message = EmailMessage()
    message["From"] = formataddr(
        (configuration.office_name, sender_address),
        charset="utf-8",
    )
    message["To"] = ", ".join(
        formataddr((display_name, address), charset="utf-8")
        for display_name, address in to_addresses
    )
    if cc_addresses:
        message["Cc"] = ", ".join(
            formataddr((display_name, address), charset="utf-8")
            for display_name, address in cc_addresses
        )
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain="mailprint.local")
    if in_reply_to:
        if not re.fullmatch(r"<[^<>\s]+>", in_reply_to):
            raise OutgoingEmailError("The reply-to email Message-ID is invalid.")
        reference_ids = list(references)
        if any(not re.fullmatch(r"<[^<>\s]+>", item) for item in reference_ids):
            raise OutgoingEmailError("The email thread References header is invalid.")
        if in_reply_to not in reference_ids:
            reference_ids.append(in_reply_to)
        while len(reference_ids) > 1 and len(" ".join(reference_ids)) > 900:
            reference_ids.pop(0)
        message["In-Reply-To"] = in_reply_to
        message["References"] = " ".join(reference_ids)
    body, body_html = apply_email_footer(body, html_body, configuration, user)
    message.set_content(body, charset="utf-8")
    if body_html is not None:
        message.add_alternative(body_html, subtype="html", charset="utf-8")

    for uploaded_file in attachments:
        filename = PurePosixPath(
            uploaded_file.name.replace("\\", "/")
        ).name
        filename = re.sub(r"[\x00-\x1f\x7f]", "", filename).strip() or "attachment"
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        maintype, subtype = content_type.split("/", 1)
        message.add_attachment(
            uploaded_file.read(),
            maintype=maintype,
            subtype=subtype,
            filename=filename,
        )

    for attachment in forwarded_attachments:
        if not attachment.file:
            continue
        filename = PurePosixPath(
            attachment.filename.replace("\\", "/")
        ).name
        filename = re.sub(r"[\x00-\x1f\x7f]", "", filename).strip() or "attachment"
        content_type = attachment.content_type
        if not re.fullmatch(
            r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+",
            content_type or "",
        ):
            content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        maintype, subtype = content_type.split("/", 1)
        with attachment.file.open("rb") as source:
            message.add_attachment(
                source.read(),
                maintype=maintype,
                subtype=subtype,
                filename=filename,
            )

    envelope_recipients = [
        address
        for recipients in (to_addresses, cc_addresses, bcc_addresses)
        for _, address in recipients
    ]
    return message, sender_address, envelope_recipients


def remember_email_contacts(recipients):
    now = timezone.now()
    for display_name, address in recipients:
        normalized_address = address.casefold()
        try:
            contact, created = EmailContact.objects.get_or_create(
                address=normalized_address,
                defaults={
                    "display_name": display_name,
                    "last_used_at": now,
                },
            )
        except IntegrityError:
            contact = EmailContact.objects.get(address=normalized_address)
            created = False
        if not created:
            if display_name and contact.display_name != display_name:
                contact.display_name = display_name
            contact.last_used_at = now
            contact.save(update_fields=["display_name", "last_used_at"])


def send_outgoing_email(
    *,
    to_addresses,
    cc_addresses,
    bcc_addresses,
    subject,
    body,
    html_body=None,
    attachments=(),
    forwarded_attachments=(),
    in_reply_to="",
    references=(),
    user=None,
):
    configuration, _ = AppConfiguration.objects.get_or_create(key=1)
    if not configuration.imap_email or not configuration.smtp_app_password_encrypted:
        raise OutgoingEmailError(
            "Run 'python manage.py configure_mail' to configure Gmail SMTP credentials."
        )
    total_attachment_bytes = sum(uploaded_file.size for uploaded_file in attachments)
    try:
        total_attachment_bytes += sum(
            max(attachment.size_bytes, attachment.file.size)
            for attachment in forwarded_attachments
            if attachment.file
        )
    except (OSError, ValueError) as exc:
        raise OutgoingEmailError(
            f"Could not read an original attachment for forwarding: {exc}"
        ) from exc
    if total_attachment_bytes > MAX_OUTGOING_ATTACHMENT_BYTES:
        raise OutgoingEmailError("Attachments must total 17 MiB or less per email.")

    try:
        message, sender_address, envelope_recipients = build_outgoing_message(
            configuration,
            to_addresses=to_addresses,
            cc_addresses=cc_addresses,
            bcc_addresses=bcc_addresses,
            subject=subject,
            body=body,
            html_body=html_body,
            attachments=attachments,
            forwarded_attachments=forwarded_attachments,
            in_reply_to=in_reply_to,
            references=references,
            user=user,
        )
    except (EmailFooterError, OSError, UnicodeError, ValueError) as exc:
        raise OutgoingEmailError(f"Could not prepare email for sending: {exc}") from exc
    try:
        app_password = configuration.get_smtp_app_password()
        if not app_password:
            raise ImproperlyConfigured(
                "Run 'python manage.py configure_mail' to configure Gmail SMTP credentials."
            )
        with smtplib.SMTP_SSL(
            "smtp.gmail.com",
            465,
            context=ssl.create_default_context(),
            timeout=30,
        ) as smtp:
            smtp.login(sender_address, app_password)
            refused = smtp.send_message(
                message,
                from_addr=sender_address,
                to_addrs=envelope_recipients,
            )
            if refused:
                raise smtplib.SMTPRecipientsRefused(refused)
    except (
        ImproperlyConfigured,
        OSError,
        smtplib.SMTPException,
        UnicodeError,
        ValueError,
    ) as exc:
        WorkerLog.objects.create(
            level=WorkerLog.Level.ERROR,
            component="smtp",
            message=f"Direct email send failed: {exc}",
        )
        if isinstance(exc, ImproperlyConfigured):
            raise OutgoingEmailError(str(exc)) from exc
        if isinstance(exc, smtplib.SMTPRecipientsRefused):
            refused_addresses = ", ".join(exc.recipients)
            error = (
                "Gmail refused these recipients: "
                f"{refused_addresses}. Some other recipients may already have received the email."
            )
        else:
            error = f"Could not send email through Gmail: {exc}"
        raise OutgoingEmailError(error) from exc

    remember_email_contacts(
        [
            *to_addresses,
            *cc_addresses,
            *bcc_addresses,
        ]
    )
    AuditLog.objects.create(
        user=user,
        action="direct_email_sent",
        object_type="Email",
        object_id=str(message["Message-ID"]),
        details={
            "subject": subject,
            "to_count": len(to_addresses),
            "cc_count": len(cc_addresses),
            "bcc_count": len(bcc_addresses),
            "attachment_count": len(attachments) + len(forwarded_attachments),
        },
    )
    return message["Message-ID"]


def search_email_contacts(query):
    query = query.strip()
    if len(query) < 2:
        return []
    contacts = list(EmailContact.objects.filter(
        Q(address__icontains=query) | Q(display_name__icontains=query)
    ).order_by("-last_used_at", "address")[:10])
    contact_names = {
        contact.address.casefold(): contact.display_name
        for contact in contacts
    }
    unnamed_addresses = {
        contact.address.casefold()
        for contact in contacts
        if not contact.display_name
    }
    if unnamed_addresses:
        sender_filter = Q()
        for address in unnamed_addresses:
            sender_filter |= Q(sender__icontains=address)
        sender_headers = ReceivedEmail.objects.filter(
            sender_filter,
        ).values_list("sender", flat=True)
        for sender_header in sender_headers.iterator():
            display_name, sender_address = parseaddr(sender_header)
            sender_address = sender_address.casefold()
            if display_name.strip() and sender_address in unnamed_addresses:
                contact_names[sender_address] = display_name.strip()
                unnamed_addresses.remove(sender_address)
                if not unnamed_addresses:
                    break
    return [
        {
            "address": contact.address,
            "display_name": contact_names[contact.address.casefold()],
        }
        for contact in contacts
    ]
