import hashlib
import html
import re
import shutil
import tempfile
from email.utils import formataddr, getaddresses, parseaddr
from io import BytesIO
from pathlib import Path
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core import signing
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db.models import Exists, F, OuterRef, Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.access import is_mailprint_admin, require_mailprint_operator
from core.models import AppConfiguration, AuditLog, get_user_department
from printing.conversion import (
    ConversionError,
    convert_attachment_to_pdf,
    merge_pdf_files,
    render_email_to_pdf,
)
from printing.models import PrintJob, PrintLog
from printing.pipeline import PrintPipelineError, create_print_job

from .acknowledgements import (
    AcknowledgementError,
    DuplicateAcknowledgementError,
    build_reply_message,
    get_email_reply_thread_headers,
    send_acknowledgement,
)
from .edats import (
    EdatsLookupError,
    build_public_tracking_url,
    create_edats_document,
    fetch_edats_create_options,
    fetch_edats_document,
    search_edats_documents,
    subjects_match,
)
from .fetcher import inline_attachment_indexes as get_inline_attachment_indexes
from .footers import EmailFooterError, render_email_footer_html
from .compose_templates import render_compose_template
from .forms import (
    AcknowledgementSendForm,
    ComposeEmailForm,
    EdatsAcknowledgementSendForm,
    EdatsCreateForm,
)
from .models import Acknowledgement, EmailAttachment, ReceivedEmail
from .outgoing import OutgoingEmailError, search_email_contacts, send_outgoing_email
from .rendering import (
    build_email_display_document,
    email_html_to_text,
    sanitize_email_html,
)
from rules.models import ComposeEmailTemplate


PAGE_SIZE = 25
MAX_EMAIL_CONTACT_SEARCH_LENGTH = 100
ACKNOWLEDGEMENT_PREVIEW_SALT = "mails.acknowledgement-preview"
EDATS_ACKNOWLEDGEMENT_PREVIEW_SALT = "mails.edats-acknowledgement-preview"
HTML_ATTACHMENT_TYPES = {"text/html", "application/xhtml+xml"}
HTML_ATTACHMENT_SUFFIXES = {".html", ".htm", ".xhtml"}


def _email_inline_attachment_indexes(email):
    if not email.raw_email_file:
        return set()
    with email.raw_email_file.open("rb") as source:
        return get_inline_attachment_indexes(source.read())


def _is_html_attachment(attachment):
    content_type = attachment.content_type.split(";", 1)[0].strip().casefold()
    return (
        content_type in HTML_ATTACHMENT_TYPES
        or Path(attachment.filename).suffix.casefold() in HTML_ATTACHMENT_SUFFIXES
    )


def _current_printable_attachments(email, inline_indexes=None):
    inline_indexes = inline_indexes or set()
    current_attachments = list(
        email.attachments.filter(
            acknowledgement__isnull=True,
        ).order_by("pk")
    )
    return [
        attachment
        for index, attachment in enumerate(current_attachments)
        if index not in inline_indexes
        and attachment.printable
        and attachment.file
        and not _is_html_attachment(attachment)
    ]


def _filtered_emails(request):
    emails = ReceivedEmail.objects.prefetch_related("attachments").annotate(
        has_reply=Exists(
            Acknowledgement.objects.filter(
                email_id=OuterRef("pk"),
                status=Acknowledgement.Status.SENT,
            )
        )
    )
    status = request.GET.get("status", "")
    valid_statuses = {value for value, _ in ReceivedEmail.Status.choices}
    if status in valid_statuses:
        emails = emails.filter(status=status)

    search = request.GET.get("q", "").strip()
    if search:
        emails = emails.filter(
            Q(sender__icontains=search)
            | Q(subject__icontains=search)
            | Q(message_id__icontains=search)
        )

    has_attachment = request.GET.get("has_attachment", "")
    if has_attachment == "yes":
        emails = emails.filter(attachments__isnull=False).distinct()
    elif has_attachment == "no":
        emails = emails.filter(attachments__isnull=True)

    reply_status = request.GET.get("reply_status", "")
    if reply_status == "replied":
        emails = emails.filter(Q(acknowledged=True) | Q(has_reply=True))
    elif reply_status == "not_replied":
        emails = emails.filter(acknowledged=False, has_reply=False)
    return emails.order_by("-date_received", "-id")


def _set_reply_indicators(page_obj):
    mailbox_email = (
        AppConfiguration.objects.filter(pk=1)
        .values_list("imap_email", flat=True)
        .first()
        or ""
    ).strip().casefold()

    for email in page_obj:
        to_recipients = {
            recipient.strip().casefold()
            for recipient in email.to_recipients
            if isinstance(recipient, str) and recipient.strip()
        }
        cc_recipients = {
            recipient.strip().casefold()
            for recipient in email.cc_recipients
            if isinstance(recipient, str) and recipient.strip()
        }
        email.is_cc = bool(
            mailbox_email
            and mailbox_email in cc_recipients
            and mailbox_email not in to_recipients
        )
        email.is_reply = bool(
            re.match(r"^\s*re(?:\[\d+\])?\s*:", email.subject, re.IGNORECASE)
        )


@login_required
def inbox(request):
    require_mailprint_operator(request.user)
    page_obj = Paginator(_filtered_emails(request), PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    _set_reply_indicators(page_obj)
    return render(
        request,
        "mails/inbox.html",
        {
            "page_obj": page_obj,
            "status_choices": ReceivedEmail.Status.choices,
            "filters": request.GET,
        },
    )


@login_required
def inbox_rows(request):
    require_mailprint_operator(request.user)
    page_obj = Paginator(_filtered_emails(request), PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    _set_reply_indicators(page_obj)
    return render(request, "mails/_inbox_rows.html", {"page_obj": page_obj})


def _compose_recipient_name(display_name, address):
    if display_name:
        return display_name
    for contact in search_email_contacts(address):
        if (
            contact["address"].casefold() == address.casefold()
            and contact["display_name"]
        ):
            return contact["display_name"]
    return re.sub(
        r"[\W_]+",
        " ",
        address.split("@", 1)[0],
        flags=re.UNICODE,
    ).strip().title()


def _join_recipient_names(names):
    if len(names) < 2:
        return names[0] if names else ""
    if len(names) == 2:
        return " and ".join(names)
    return f"{', '.join(names[:-1])}, and {names[-1]}"


def _parse_recipients(raw_recipients):
    if not isinstance(raw_recipients, (list, tuple)):
        return []
    headers = [value for value in raw_recipients if isinstance(value, str)]
    if any("\r" in value or "\n" in value for value in headers):
        return []
    return [
        (display_name.strip(), address)
        for display_name, address in getaddresses(headers)
        if address
    ]


def _format_recipients(recipients):
    return ", ".join(
        formataddr((display_name, address))
        for display_name, address in recipients
    )


def _reply_recipients(email, configuration, reply_all):
    sender_display_name, sender_address = parseaddr(email.sender)
    if not sender_address:
        raise AcknowledgementError("The sender address is missing or invalid.")

    to_addresses = [(sender_display_name, sender_address)]
    cc_addresses = []
    if not reply_all:
        return to_addresses, cc_addresses

    mailbox_address = parseaddr(configuration.imap_email)[1].casefold()
    to_keys = {sender_address.casefold()}
    cc_keys = set()
    for recipient in _parse_recipients(email.to_recipients):
        address_key = recipient[1].casefold()
        if address_key != mailbox_address and address_key not in to_keys:
            to_addresses.append(recipient)
            to_keys.add(address_key)
    for recipient in _parse_recipients(email.cc_recipients):
        address_key = recipient[1].casefold()
        if (
            address_key != mailbox_address
            and address_key not in to_keys
            and address_key not in cc_keys
        ):
            cc_addresses.append(recipient)
            cc_keys.add(address_key)
    return to_addresses, cc_addresses


def _email_date_label(email):
    return (
        timezone.localtime(email.date_received).strftime("%a, %b %d, %Y at %I:%M %p")
        if email.date_received
        else "Unknown date"
    )


def _original_message_body(email):
    if email.body_text:
        return email.body_text
    if email.body_html:
        return email_html_to_text(email.body_html) or "(No message body.)"
    return "(No message body.)"


def _quoted_reply(email):
    original_body = _original_message_body(email)
    quoted_body = "\n".join(f"> {line}" for line in original_body.splitlines())
    return (
        f"\n\nOn {_email_date_label(email)}, "
        f"{email.sender or 'the sender'} wrote:\n{quoted_body}"
    )


def _reply_body_html(body):
    segments = []
    current_type = None
    current_lines = []

    def flush_segment():
        if not current_lines:
            return
        content = html.escape("\n".join(current_lines))
        if current_type == "quote":
            segments.append(
                '<blockquote type="cite" '
                'style="border-left:2px solid #cccccc;margin:0 0 0 0.8ex;'
                'padding-left:1ex;color:#5f6368">'
                f'<div style="white-space:pre-wrap">{content}</div>'
                "</blockquote>"
            )
        else:
            segments.append(
                f'<div style="white-space:pre-wrap">{content}</div>'
            )

    for line in body.splitlines():
        quoted = line.lstrip().startswith(">")
        segment_type = "quote" if quoted else "text"
        if current_type is not None and current_type != segment_type:
            flush_segment()
            current_lines.clear()
        current_type = segment_type
        current_lines.append(
            re.sub(r"^\s*>\s?", "", line, count=1) if quoted else line
        )
    flush_segment()
    return "".join(segments)


def _forwarded_message(email):
    lines = [
        "---------- Forwarded message ---------",
        f"From: {email.sender or '(unknown sender)'}",
        f"Date: {_email_date_label(email)}",
        f"Subject: {email.subject or '(no subject)'}",
    ]
    to_addresses = _parse_recipients(email.to_recipients)
    cc_addresses = _parse_recipients(email.cc_recipients)
    if to_addresses:
        lines.append(f"To: {_format_recipients(to_addresses)}")
    if cc_addresses:
        lines.append(f"Cc: {_format_recipients(cc_addresses)}")
    lines.extend(["", _original_message_body(email)])
    return "\n\n" + "\n".join(lines)


def _prefixed_subject(subject, prefix):
    subject = subject or "(no subject)"
    if prefix == "Re" and re.match(r"^\s*re(?:\[\d+\])?\s*:", subject, re.IGNORECASE):
        return subject
    if prefix == "Fwd" and re.match(r"^\s*(?:fwd|fw)\s*:", subject, re.IGNORECASE):
        return subject
    return f"{prefix}: {subject}"


@login_required
def compose_email(request):
    return _compose_email(request)


@login_required
def reply_email(request, email_id):
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    return _compose_email(request, email=email, mode="reply")


@login_required
def reply_all_email(request, email_id):
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    return _compose_email(request, email=email, mode="reply_all")


@login_required
def forward_email(request, email_id):
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    return _compose_email(request, email=email, mode="forward")


def _compose_email(request, *, email=None, mode="new"):
    require_mailprint_operator(request.user)
    configuration, _ = AppConfiguration.objects.get_or_create(key=1)
    is_reply = mode in {"reply", "reply_all"}
    is_reply_all = mode == "reply_all"
    is_forward = mode == "forward"
    initial = {}
    reply_headers = {}
    forwarded_attachments = []
    unavailable_attachment_count = 0

    if is_reply:
        try:
            parent_message_id, references = get_email_reply_thread_headers(email)
            reply_to, reply_cc = _reply_recipients(
                email,
                configuration,
                is_reply_all,
            )
        except AcknowledgementError as exc:
            messages.error(request, str(exc))
            return redirect("mails:detail", email.pk)
        initial.update(
            {
                "to": _format_recipients(reply_to),
                "cc": _format_recipients(reply_cc),
                "subject": _prefixed_subject(email.subject, "Re"),
            }
        )
        reply_headers = {
            "in_reply_to": parent_message_id,
            "references": references,
        }
        body_suffix = _quoted_reply(email)
    elif is_forward:
        initial["subject"] = _prefixed_subject(email.subject, "Fwd")
        body_suffix = _forwarded_message(email)
        original_attachments = list(
            email.attachments.filter(acknowledgement__isnull=True)
        )
        forwarded_attachments = [
            attachment for attachment in original_attachments if attachment.file
        ]
        unavailable_attachment_count = (
            len(original_attachments) - len(forwarded_attachments)
        )
    else:
        body_suffix = ""

    compose_template = ComposeEmailTemplate.objects.filter(
        pk=1,
        enabled=True,
    ).first()
    default_body = compose_template.body if compose_template else ""
    default_body = f"{default_body}{body_suffix}"
    compose_template_body = default_body if compose_template else ""
    initial["body"] = default_body if compose_template else body_suffix
    if not email:
        initial["body"] = default_body

    office_name = (configuration.office_name or "").strip()
    department = get_user_department(request.user)
    compose_template_variables = {
        "sender": office_name or configuration.imap_email,
        "sender_email": configuration.imap_email,
        "office_name": office_name,
        "department": department,
        "user_department": department,
    }
    footer_preview_error = ""
    try:
        footer_preview_html = render_email_footer_html(configuration, request.user)
    except EmailFooterError as exc:
        footer_preview_html = ""
        footer_preview_error = str(exc)
    form = ComposeEmailForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        initial=initial,
    )
    if request.method == "POST" and form.is_valid():
        recipients = form.cleaned_data["to"]
        receiver_name = _join_recipient_names(
            [
                _compose_recipient_name(display_name, address)
                for display_name, address in recipients
            ]
        )
        receiver_email = ", ".join(address for _, address in recipients)
        body_source = form.cleaned_data["body"]
        if (
            compose_template
            and request.POST.get("compose_template_autofill") == "true"
        ):
            body_source = compose_template_body
        body = render_compose_template(
            body_source,
            configuration,
            request.user,
            receiver_name=receiver_name,
            receiver_email=receiver_email,
            subject=form.cleaned_data["subject"],
        )
        try:
            send_outgoing_email(
                to_addresses=form.cleaned_data["to"],
                cc_addresses=form.cleaned_data["cc"],
                bcc_addresses=form.cleaned_data["bcc"],
                subject=form.cleaned_data["subject"],
                body=body,
                html_body=_reply_body_html(body) if is_reply else None,
                attachments=form.cleaned_data["attachments"],
                forwarded_attachments=forwarded_attachments,
                in_reply_to=reply_headers.get("in_reply_to", ""),
                references=reply_headers.get("references", ()),
                user=request.user,
            )
        except OutgoingEmailError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(
                request,
                "Reply sent successfully."
                if is_reply
                else "Forwarded email sent successfully."
                if is_forward
                else "Email sent successfully.",
            )
            if email:
                return redirect("mails:detail", email.pk)
            return redirect("mails:compose")

    compose_title = (
        "Reply all" if is_reply_all
        else "Reply" if is_reply
        else "Forward email" if is_forward
        else "Compose email"
    )
    send_button_label = (
        "Send reply all" if is_reply_all
        else "Send reply" if is_reply
        else "Forward email" if is_forward
        else "Send email"
    )

    return render(
        request,
        "mails/compose.html",
        {
            "form": form,
            "email_contact_search_url": reverse("mails:email_contact_search"),
            "mailprint_configuration": configuration,
            "footer_preview_html": footer_preview_html,
            "footer_preview_error": footer_preview_error,
            "compose_template_body": compose_template_body,
            "compose_template_variables": compose_template_variables,
            "compose_mode": mode,
            "compose_title": compose_title,
            "send_button_label": send_button_label,
            "source_email": email,
            "forwarded_attachments": forwarded_attachments,
            "forwarded_attachment_names": [
                attachment.filename for attachment in forwarded_attachments
            ],
            "unavailable_attachment_count": unavailable_attachment_count,
        },
    )


@login_required
def email_contact_search(request):
    require_mailprint_operator(request.user)
    query = request.GET.get("q", "").strip()
    if len(query) > MAX_EMAIL_CONTACT_SEARCH_LENGTH:
        return JsonResponse(
            {"error": "Search text must be 100 characters or fewer."},
            status=400,
        )
    return JsonResponse({"results": search_email_contacts(query)})


@login_required
def email_detail(request, email_id):
    require_mailprint_operator(request.user)
    email = get_object_or_404(
        ReceivedEmail.objects.select_related("conversation_root").prefetch_related(
            "attachments",
            "print_logs",
        ),
        pk=email_id,
    )
    conversation_root = email.conversation_root or email
    conversation_email_ids = list(
        ReceivedEmail.objects.filter(
            Q(pk=conversation_root.pk)
            | Q(conversation_root_id=conversation_root.pk)
        ).values_list("pk", flat=True)
    )
    replies = list(
        Acknowledgement.objects.filter(
            email_id__in=conversation_email_ids,
        )
        .prefetch_related("attachments")
        .order_by(F("sent_at").asc(nulls_last=True), "pk")
    )
    historical_attachment_replies = []
    for reply in replies:
        reply.safe_body_html = sanitize_email_html(reply.body_html)
        reply.available_attachments = [
            attachment
            for attachment in reply.attachments.all()
            if attachment.file
        ]
        if reply.available_attachments:
            historical_attachment_replies.append(
                {
                    "sender": reply.sender,
                    "subject": reply.subject,
                    "sent_at": reply.sent_at,
                    "source_label": "Sent reply",
                    "available_attachments": reply.available_attachments,
                }
            )
    earlier_received_messages = (
        ReceivedEmail.objects.filter(
            Q(pk=conversation_root.pk)
            | Q(conversation_root_id=conversation_root.pk)
        )
        .exclude(pk=email.pk)
        .prefetch_related("attachments")
        .order_by("date_received", "pk")
    )
    for earlier_message in earlier_received_messages:
        available_attachments = [
            attachment
            for attachment in earlier_message.attachments.all()
            if attachment.acknowledgement_id is None and attachment.file
        ]
        if available_attachments:
            historical_attachment_replies.append(
                {
                    "sender": earlier_message.sender,
                    "subject": earlier_message.subject,
                    "sent_at": earlier_message.date_received,
                    "source_label": "Earlier received message",
                    "available_attachments": available_attachments,
                }
            )
    historical_attachment_replies.sort(
        key=lambda entry: entry["sent_at"].timestamp()
        if entry["sent_at"]
        else float("-inf")
    )
    inline_attachment_indexes = _email_inline_attachment_indexes(email)
    all_current_attachments = [
        attachment
        for attachment in email.attachments.all()
        if attachment.acknowledgement_id is None
    ]
    current_attachments = [
        attachment
        for index, attachment in enumerate(all_current_attachments)
        if index not in inline_attachment_indexes
    ]

    return render(
        request,
        "mails/detail.html",
        {
            "email": email,
            "conversation_replies": replies,
            "email_body_srcdoc": build_email_display_document(
                email.body_html,
                email.body_text,
                raw_email_file=email.raw_email_file,
            ),
            "has_sent_replies": email.acknowledgements.filter(
                status=Acknowledgement.Status.SENT,
            ).exists(),
            "current_attachments": current_attachments,
            "historical_attachment_replies": historical_attachment_replies,
            "has_printable_attachments": bool(
                _current_printable_attachments(email, inline_attachment_indexes)
            ),
            "edats_tracking_url": (
                build_public_tracking_url(
                    email.edats_tracking_number,
                    email.edats_sender_name,
                )
                if email.edats_tracking_number
                else ""
            ),
        },
    )


def _recipient_headers_sha256(message):
    headers = "\n".join(
        str(message.get(header, ""))
        for header in ("To", "Cc")
    )
    return hashlib.sha256(headers.encode("utf-8")).hexdigest()


def _acknowledgement_preview_token(
    email,
    template,
    body,
    body_html,
    reply_all,
    message,
):
    return signing.dumps(
        {
            "email_id": email.pk,
            "template_id": template.pk,
            "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "html_sha256": hashlib.sha256(body_html.encode("utf-8")).hexdigest(),
            "reply_all": reply_all,
            "recipients_sha256": _recipient_headers_sha256(message),
        },
        salt=ACKNOWLEDGEMENT_PREVIEW_SALT,
    )


def _acknowledgement_preview_matches(
    token,
    email,
    template,
    body,
    body_html,
    reply_all,
    message,
):
    try:
        payload = signing.loads(
            token,
            salt=ACKNOWLEDGEMENT_PREVIEW_SALT,
            max_age=15 * 60,
        )
    except signing.BadSignature:
        return False
    expected = {
        "email_id": email.pk,
        "template_id": template.pk,
        "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "html_sha256": hashlib.sha256(body_html.encode("utf-8")).hexdigest(),
        "reply_all": reply_all,
        "recipients_sha256": _recipient_headers_sha256(message),
    }
    return payload == expected


@login_required
def acknowledgement_compose(request, email_id):
    require_mailprint_operator(request.user)
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    configuration, _ = AppConfiguration.objects.get_or_create(key=1)
    form = AcknowledgementSendForm(
        request.POST or None,
        initial={"reply_all": configuration.reply_all_default},
    )
    previewed = False
    preview_body = ""
    preview_html_srcdoc = ""
    preview_recipient = ""
    preview_cc = ""
    preview_subject = ""
    preview_token = ""
    duplicate_confirmation_required = False

    if request.method == "POST" and form.is_valid():
        template = form.cleaned_data["template"]
        reply_all = form.cleaned_data["reply_all"]
        try:
            preview_message, _, preview_body = build_reply_message(
                email,
                template,
                configuration,
                user=request.user,
                html_body_template=template.body_html,
                reply_all=reply_all,
            )
            preview_recipient = str(preview_message["To"])
            preview_cc = str(preview_message.get("Cc", ""))
            preview_subject = str(preview_message["Subject"])
            preview_html = (
                preview_message.get_body(preferencelist=("html",)).get_content()
                if template.body_html
                else ""
            )
            if preview_html:
                preview_html_srcdoc = build_email_display_document(preview_html, "")
            action = request.POST.get("action")
            if action == "preview":
                previewed = True
                preview_token = _acknowledgement_preview_token(
                    email,
                    template,
                    preview_body,
                    preview_html,
                    reply_all,
                    preview_message,
                )
            elif action == "send":
                preview_token = request.POST.get("preview_token", "")
                if not _acknowledgement_preview_matches(
                    preview_token,
                    email,
                    template,
                    preview_body,
                    preview_html,
                    reply_all,
                    preview_message,
                ):
                    messages.error(
                        request,
                        "Preview expired or changed. Review the refreshed preview before sending.",
                    )
                    previewed = True
                    preview_token = _acknowledgement_preview_token(
                        email,
                        template,
                        preview_body,
                        preview_html,
                        reply_all,
                        preview_message,
                    )
                else:
                    already_sent = email.acknowledgements.filter(
                        status="sent"
                    ).exists()
                    if already_sent and not form.cleaned_data["confirm_duplicate"]:
                        previewed = True
                        duplicate_confirmation_required = True
                    else:
                        acknowledgement = send_acknowledgement(
                            email,
                            template,
                            user=request.user,
                            confirm_duplicate=form.cleaned_data["confirm_duplicate"],
                            html_body_template=template.body_html,
                            reply_all=reply_all,
                        )
                        messages.success(
                            request,
                            f"Acknowledgement sent to {acknowledgement.recipient}.",
                        )
                        return redirect("mails:detail", email_id=email.pk)
            else:
                messages.error(request, "Choose Preview before sending an acknowledgement.")
        except DuplicateAcknowledgementError as exc:
            messages.warning(request, str(exc))
            previewed = True
            preview_token = _acknowledgement_preview_token(
                email,
                template,
                preview_body,
                preview_html,
                reply_all,
                preview_message,
            )
            duplicate_confirmation_required = True
        except AcknowledgementError as exc:
            messages.error(request, str(exc))
            previewed = bool(request.POST.get("preview_token"))
            preview_token = request.POST.get("preview_token", "")

    return render(
        request,
        "mails/acknowledgement_compose.html",
        {
            "email": email,
            "form": form,
            "previewed": previewed,
            "preview_body": preview_body,
            "preview_html_srcdoc": preview_html_srcdoc,
            "preview_recipient": preview_recipient,
            "preview_cc": preview_cc,
            "preview_subject": preview_subject,
            "preview_token": preview_token,
            "duplicate_confirmation_required": duplicate_confirmation_required,
        },
    )


def _edats_preview_token(
    email,
    template,
    tracking_number,
    body,
    body_html,
    reply_all,
    message,
):
    return signing.dumps(
        {
            "email_id": email.pk,
            "template_id": template.pk,
            "tracking_number": tracking_number,
            "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "html_sha256": hashlib.sha256(body_html.encode("utf-8")).hexdigest(),
            "reply_all": reply_all,
            "recipients_sha256": _recipient_headers_sha256(message),
        },
        salt=EDATS_ACKNOWLEDGEMENT_PREVIEW_SALT,
    )


def _edats_preview_matches(
    token,
    email,
    template,
    tracking_number,
    body,
    body_html,
    reply_all,
    message,
):
    try:
        payload = signing.loads(
            token,
            salt=EDATS_ACKNOWLEDGEMENT_PREVIEW_SALT,
            max_age=15 * 60,
        )
    except signing.BadSignature:
        return False
    expected = {
        "email_id": email.pk,
        "template_id": template.pk,
        "tracking_number": tracking_number,
        "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "html_sha256": hashlib.sha256(body_html.encode("utf-8")).hexdigest(),
        "reply_all": reply_all,
        "recipients_sha256": _recipient_headers_sha256(message),
    }
    return payload == expected


def _edats_search_page_url(search_query, page, tracking_number=""):
    params = {"search": search_query, "page": page}
    if tracking_number:
        params["tracking_number"] = tracking_number
    return f"?{urlencode(params)}"


@login_required
def edats_create(request, email_id):
    require_mailprint_operator(request.user)
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    if email.edats_tracking_number:
        messages.info(
            request,
            f"This email is already linked to EDATS tracking "
            f"{email.edats_tracking_number}.",
        )
        return redirect("mails:detail", email_id=email.pk)

    options = {
        "classification_choices": [],
        "department_choices": [],
    }
    options_error = ""
    try:
        options = fetch_edats_create_options()
    except EdatsLookupError as exc:
        options_error = str(exc)
        messages.error(request, options_error)

    form = EdatsCreateForm(
        request.POST if request.method == "POST" else None,
        initial={
            "subject": email.subject,
            "sender": email.sender,
            "document_category": "general",
        },
        **options,
    )
    if request.method == "POST":
        if options_error:
            messages.error(
                request,
                "Could not load EDATS classifications and departments. "
                "Please try again before creating the tracking record.",
            )
        elif form.is_valid():
            cleaned_data = form.cleaned_data
            payload = {
                "subject": cleaned_data["subject"],
                "sender": cleaned_data["sender"],
                "document_type": "incoming",
                "document_category": cleaned_data["document_category"],
                "classification": int(cleaned_data["classification"]),
                "assigned_departments": [
                    int(department_id)
                    for department_id in cleaned_data["assigned_departments"]
                ],
                "is_urgent": cleaned_data["is_urgent"],
            }
            try:
                document = create_edats_document(payload)
                tracking_number = document["tracking_number"].strip()
                sender_name = document.get("sender") or cleaned_data["sender"]
                if not isinstance(sender_name, str) or not sender_name.strip():
                    raise EdatsLookupError(
                        "EDATS created the record but returned no sender name."
                    )
            except EdatsLookupError as exc:
                messages.error(request, str(exc))
            else:
                email.edats_tracking_number = tracking_number
                email.edats_sender_name = sender_name.strip()
                email.save(
                    update_fields=[
                        "edats_tracking_number",
                        "edats_sender_name",
                    ]
                )
                AuditLog.objects.create(
                    user=request.user,
                    action="email_edats_document_created",
                    object_type="ReceivedEmail",
                    object_id=str(email.pk),
                    details={
                        "tracking_number": tracking_number,
                        "subject": cleaned_data["subject"],
                        "sender": sender_name.strip(),
                        "document_type": "incoming",
                        "document_category": cleaned_data["document_category"],
                        "classification": payload["classification"],
                        "assigned_departments": payload["assigned_departments"],
                        "is_urgent": cleaned_data["is_urgent"],
                    },
                )
                messages.success(
                    request,
                    f"Created EDATS tracking record {tracking_number}.",
                )
                return redirect("mails:detail", email_id=email.pk)

    return render(
        request,
        "mails/edats_create.html",
        {
            "email": email,
            "form": form,
            "options_error": options_error,
        },
    )


@login_required
def edats_acknowledgement_compose(request, email_id):
    require_mailprint_operator(request.user)
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    configuration, _ = AppConfiguration.objects.get_or_create(key=1)
    if request.method == "POST":
        search_query = request.POST.get("edats_search", "").strip()
        search_page_value = request.POST.get("edats_search_page", "1")
        selected_tracking_number = ""
    else:
        search_query = request.GET.get("search", "").strip()
        search_page_value = request.GET.get("page", "1")
        selected_tracking_number = request.GET.get("tracking_number", "").strip()
    form = EdatsAcknowledgementSendForm(
        request.POST or None,
        initial={
            "reply_all": configuration.reply_all_default,
            "tracking_number": (
                selected_tracking_number or email.edats_tracking_number
            )
        },
    )
    previewed = False
    preview_body = ""
    preview_html_srcdoc = ""
    preview_recipient = ""
    preview_cc = ""
    preview_subject = ""
    preview_token = ""
    edats_document = None
    duplicate_confirmation_required = False
    search_page = 1
    search_results = None
    previous_search_url = ""
    next_search_url = ""

    if search_query:
        try:
            search_page = int(search_page_value)
            if search_page < 1:
                raise ValueError
        except (TypeError, ValueError):
            messages.warning(request, "Invalid EDATS search page; showing page 1.")
            search_page = 1

        try:
            search_results = search_edats_documents(
                search_query,
                page=search_page,
            )
            for result in search_results["results"]:
                result["select_url"] = _edats_search_page_url(
                    search_query,
                    search_page,
                    result["tracking_number"],
                ) + "#tracking-number-field"

            page_tracking_number = (
                selected_tracking_number
                if request.method == "GET"
                else request.POST.get("tracking_number", "").strip()
            )
            if search_results["has_previous"]:
                previous_search_url = _edats_search_page_url(
                    search_query,
                    search_page - 1,
                    page_tracking_number,
                )
            if search_results["has_next"]:
                next_search_url = _edats_search_page_url(
                    search_query,
                    search_page + 1,
                    page_tracking_number,
                )
        except EdatsLookupError as exc:
            messages.error(request, str(exc))

    if request.method == "POST" and form.is_valid():
        template = form.cleaned_data["template"]
        reply_all = form.cleaned_data["reply_all"]
        tracking_number = form.cleaned_data["tracking_number"].strip()
        action = request.POST.get("action")
        if action not in ("verify", "preview", "send"):
            messages.error(
                request,
                "Choose Verify, Preview, or Send acknowledgement.",
            )
        else:
            try:
                edats_document = fetch_edats_document(tracking_number)
                subject_matches = subjects_match(
                    email.subject,
                    edats_document["subject"],
                )
                if not subject_matches:
                    messages.warning(
                        request,
                        "The EDATS subject differs from this email. Review both subjects; you can continue if this is the correct document.",
                    )
                if (
                    email.edats_tracking_number != edats_document["tracking_number"]
                    or email.edats_sender_name != edats_document["sender"]
                ):
                    email.edats_tracking_number = edats_document["tracking_number"]
                    email.edats_sender_name = edats_document["sender"]
                    email.save(
                        update_fields=[
                            "edats_tracking_number",
                            "edats_sender_name",
                        ]
                    )
                    AuditLog.objects.create(
                        user=request.user,
                        action="email_edats_tracking_linked",
                        object_type="ReceivedEmail",
                        object_id=str(email.pk),
                        details={
                            "tracking_number": email.edats_tracking_number,
                            "edats_subject": edats_document["subject"],
                        },
                    )

                if action == "verify":
                    if subject_matches:
                        messages.success(
                            request,
                            f"Verified {tracking_number}; the EDATS subject matches this email.",
                        )
                else:
                    extra_variables = {
                        "tracking_number": edats_document["tracking_number"],
                        "tracking_base_url": edats_document["tracking_base_url"],
                        "tracking_url": edats_document["tracking_url"],
                        "edats_sender": edats_document["sender"],
                    }
                    preview_message, _, preview_body = build_reply_message(
                        email,
                        template,
                        configuration,
                        user=request.user,
                        extra_variables=extra_variables,
                        html_body_template=template.body_html,
                        reply_all=reply_all,
                    )
                    preview_recipient = str(preview_message["To"])
                    preview_cc = str(preview_message.get("Cc", ""))
                    preview_subject = str(preview_message["Subject"])
                    preview_html = preview_message.get_body(
                        preferencelist=("html",)
                    ).get_content()
                    preview_html_srcdoc = build_email_display_document(
                        preview_html,
                        "",
                    )
                    if action == "preview":
                        previewed = True
                        preview_token = _edats_preview_token(
                            email,
                            template,
                            tracking_number,
                            preview_body,
                            preview_html,
                            reply_all,
                            preview_message,
                        )
                    else:
                        preview_token = request.POST.get("preview_token", "")
                        if not _edats_preview_matches(
                            preview_token,
                            email,
                            template,
                            tracking_number,
                            preview_body,
                            preview_html,
                            reply_all,
                            preview_message,
                        ):
                            messages.error(
                                request,
                                "Preview expired or changed. Review the refreshed preview before sending.",
                            )
                            previewed = True
                            preview_token = _edats_preview_token(
                                email,
                                template,
                                tracking_number,
                                preview_body,
                                preview_html,
                                reply_all,
                                preview_message,
                            )
                        else:
                            already_sent = email.acknowledgements.filter(
                                status=Acknowledgement.Status.SENT
                            ).exists()
                            if (
                                already_sent
                                and not form.cleaned_data["confirm_duplicate"]
                            ):
                                previewed = True
                                duplicate_confirmation_required = True
                            else:
                                acknowledgement = send_acknowledgement(
                                    email,
                                    template,
                                    user=request.user,
                                    confirm_duplicate=form.cleaned_data[
                                        "confirm_duplicate"
                                    ],
                                    extra_variables=extra_variables,
                                    html_body_template=template.body_html,
                                    reply_all=reply_all,
                                )
                                messages.success(
                                    request,
                                    "EDATS acknowledgement sent to "
                                    f"{acknowledgement.recipient}.",
                                )
                                return redirect(
                                    "mails:detail",
                                    email_id=email.pk,
                                )
            except EdatsLookupError as exc:
                messages.error(request, str(exc))
            except (AcknowledgementError, ValueError) as exc:
                messages.error(request, str(exc))

    return render(
        request,
        "mails/edats_acknowledgement_compose.html",
        {
            "email": email,
            "form": form,
            "previewed": previewed,
            "preview_body": preview_body,
            "preview_html_srcdoc": preview_html_srcdoc,
            "preview_recipient": preview_recipient,
            "preview_cc": preview_cc,
            "preview_subject": preview_subject,
            "preview_token": preview_token,
            "edats_document": edats_document,
            "edats_subject_matches": bool(
                edats_document
                and subjects_match(email.subject, edats_document["subject"])
            ),
            "duplicate_confirmation_required": duplicate_confirmation_required,
            "search_query": search_query,
            "search_input": search_query or email.subject,
            "search_page": search_page,
            "search_results": search_results,
            "previous_search_url": previous_search_url,
            "next_search_url": next_search_url,
            "selected_from_search": bool(selected_tracking_number),
        },
    )


def _cancel_pending_jobs(email):
    email.print_jobs.filter(status=PrintJob.Status.QUEUED).update(
        status=PrintJob.Status.CANCELLED,
        completed_at=timezone.now(),
    )


def _apply_email_action(request, email, action):
    if email.print_jobs.filter(status=PrintJob.Status.PRINTING).exists():
        return "A print job is currently running for this email."

    if action in ("print", "reprint"):
        try:
            create_print_job(
                email,
                requested_by=request.user,
                explicit_reprint=action == "reprint",
                print_replies=request.POST.get("include_replies") == "1",
            )
        except PrintPipelineError as exc:
            return str(exc)
        return None

    if action == "print_attachments":
        if not _current_printable_attachments(email):
            return "This email has no saved printable attachments."
        try:
            create_print_job(
                email,
                requested_by=request.user,
                print_email_body=False,
                print_attachments=True,
                explicit_reprint=True,
            )
        except PrintPipelineError as exc:
            return str(exc)
        return None

    if action == "mark_printed":
        _cancel_pending_jobs(email)
        email.status = ReceivedEmail.Status.PRINTED
        email.error_message = ""
        email.save(update_fields=["status", "error_message"])
        PrintLog.objects.create(
            email=email,
            filename="",
            printer_name="",
            result=PrintLog.Result.MANUAL,
            details="Marked as printed without sending a print job.",
            user=request.user,
        )
        return None

    if action == "mark_printing":
        _cancel_pending_jobs(email)
        email.status = ReceivedEmail.Status.PRINTING
        email.save(update_fields=["status"])
        return None

    if action == "reset_status":
        _cancel_pending_jobs(email)
        email.status = ReceivedEmail.Status.NEW
        email.error_message = ""
        email.save(update_fields=["status", "error_message"])
        return None

    if action == "hold":
        _cancel_pending_jobs(email)
        email.status = ReceivedEmail.Status.HELD
        email.save(update_fields=["status"])
        return None

    if action in ("skip", "ignore"):
        _cancel_pending_jobs(email)
        email.status = ReceivedEmail.Status.SKIPPED
        email.save(update_fields=["status"])
        return None

    return f"Unsupported email action: {action}"


@login_required
@require_POST
def email_action(request, email_id, action):
    require_mailprint_operator(request.user)
    if not is_mailprint_admin(request.user) and action not in (
        "print",
        "reprint",
        "print_attachments",
    ):
        raise PermissionDenied
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    if action == "delete":
        if email.print_jobs.filter(status=PrintJob.Status.PRINTING).exists():
            messages.error(request, "A printing email cannot be deleted.")
            return redirect("mails:detail", email_id=email.pk)
        filenames = [
            field.name
            for field in (email.raw_email_file, email.body_pdf_file)
            if field
        ]
        filenames.extend(
            name for name in email.attachments.values_list("file", flat=True) if name
        )
        email_id_value = email.pk
        email.delete()
        for filename in filenames:
            default_storage.delete(filename)
        AuditLog.objects.create(
            user=request.user,
            action="email_deleted",
            object_type="ReceivedEmail",
            object_id=str(email_id_value),
        )
        messages.success(request, "Email and stored files deleted.")
        return redirect("mails:inbox")

    error = _apply_email_action(request, email, action)
    if error:
        messages.error(request, error)
    else:
        AuditLog.objects.create(
            user=request.user,
            action=f"email_{action}",
            object_type="ReceivedEmail",
            object_id=str(email.pk),
        )
        messages.success(request, "Email action completed.")
    return redirect("mails:detail", email_id=email.pk)


@login_required
@require_POST
def bulk_action(request):
    require_mailprint_operator(request.user)
    action = request.POST.get("action", "")
    if not is_mailprint_admin(request.user) and action not in ("print", "reprint"):
        raise PermissionDenied
    email_ids = request.POST.getlist("selected_ids")
    if not email_ids:
        messages.warning(request, "Select at least one email.")
        return redirect("mails:inbox")

    emails = ReceivedEmail.objects.filter(pk__in=email_ids)
    completed = 0
    errors = []
    for email in emails:
        error = _apply_email_action(request, email, action)
        if error:
            errors.append(f"{email.subject or email.pk}: {error}")
        else:
            completed += 1
            AuditLog.objects.create(
                user=request.user,
                action=f"email_{action}",
                object_type="ReceivedEmail",
                object_id=str(email.pk),
            )
    if completed:
        messages.success(request, f"Action applied to {completed} email(s).")
    for error in errors[:5]:
        messages.error(request, error)
    return redirect("mails:inbox")


def _email_file_response(field, filename, content_type, *, as_attachment):
    if not field:
        raise Http404("File is not available.")
    try:
        file_handle = field.open("rb")
    except (OSError, ValueError):
        raise Http404("File is not available.") from None
    response = FileResponse(
        file_handle,
        as_attachment=as_attachment,
        filename=filename,
        content_type=content_type,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    if not as_attachment:
        response["Content-Security-Policy"] = "sandbox; default-src 'none'"
        response["X-Frame-Options"] = "SAMEORIGIN"
    return response


@login_required
def download_attachment(request, attachment_id):
    require_mailprint_operator(request.user)
    attachment = get_object_or_404(EmailAttachment, pk=attachment_id)
    return _email_file_response(
        attachment.file,
        attachment.filename,
        "application/octet-stream",
        as_attachment=True,
    )


def _client_print_pdf_response(pdf_file, filename):
    response = FileResponse(
        pdf_file,
        as_attachment=False,
        filename=filename,
        content_type="application/pdf",
    )
    response["Cache-Control"] = "private, no-store"
    response["Content-Security-Policy"] = "sandbox allow-modals; default-src 'none'"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Frame-Options"] = "SAMEORIGIN"
    return response


@login_required
def client_print_email(request, email_id):
    require_mailprint_operator(request.user)
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    try:
        pdf = render_email_to_pdf(
            email,
            include_replies=request.GET.get("include_replies") == "1",
            user=request.user,
        )
    except ConversionError as exc:
        messages.error(request, f"Could not prepare the email PDF: {exc}")
        return redirect("mails:detail", email_id=email.pk)

    return _client_print_pdf_response(
        BytesIO(pdf),
        f"email-{email.pk}.pdf",
    )


@login_required
def client_print_email_with_attachments(request, email_id):
    require_mailprint_operator(request.user)
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    try:
        inline_indexes = _email_inline_attachment_indexes(email)
    except (OSError, ValueError) as exc:
        messages.error(request, f"Could not inspect inline email content: {exc}")
        return redirect("mails:detail", email_id=email.pk)
    attachments = _current_printable_attachments(email, inline_indexes)
    if not attachments:
        messages.error(
            request,
            "This email has no standalone saved printable attachments.",
        )
        return redirect("mails:detail", email_id=email.pk)

    pdf_file = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    try:
        with tempfile.TemporaryDirectory(prefix="mailprint-client-") as directory:
            directory_path = Path(directory)
            email_pdf_path = directory_path / "email.pdf"
            email_pdf_path.write_bytes(
                render_email_to_pdf(
                    email,
                    include_replies=request.GET.get("include_replies") == "1",
                    user=request.user,
                )
            )
            pdf_paths = [email_pdf_path]
            for attachment in attachments:
                attachment_directory = directory_path / f"attachment-{attachment.pk}"
                attachment_directory.mkdir()
                pdf_paths.append(
                    convert_attachment_to_pdf(attachment, attachment_directory)
                )
            combined_pdf_path = merge_pdf_files(
                pdf_paths,
                directory_path / "email-with-attachments.pdf",
            )
            with combined_pdf_path.open("rb") as source:
                shutil.copyfileobj(source, pdf_file)
    except (ConversionError, OSError, ValueError) as exc:
        pdf_file.close()
        messages.error(request, f"Could not prepare the combined PDF: {exc}")
        return redirect("mails:detail", email_id=email.pk)

    pdf_file.seek(0)
    return _client_print_pdf_response(
        pdf_file,
        f"email-{email.pk}-with-attachments.pdf",
    )


@login_required
def client_print_attachment(request, attachment_id):
    require_mailprint_operator(request.user)
    attachment = get_object_or_404(
        EmailAttachment,
        pk=attachment_id,
        printable=True,
    )
    if not attachment.file:
        raise Http404("Attachment file is not available.")

    pdf_file = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    try:
        with tempfile.TemporaryDirectory(prefix="mailprint-client-") as directory:
            pdf_path = convert_attachment_to_pdf(attachment, directory)
            with pdf_path.open("rb") as source:
                shutil.copyfileobj(source, pdf_file)
    except (ConversionError, OSError, ValueError) as exc:
        pdf_file.close()
        messages.error(request, f"Could not prepare the attachment PDF: {exc}")
        return redirect("mails:detail", email_id=attachment.email_id)

    pdf_file.seek(0)
    return _client_print_pdf_response(
        pdf_file,
        f"attachment-{attachment.pk}.pdf",
    )


@login_required
def preview_attachment(request, attachment_id):
    require_mailprint_operator(request.user)
    attachment = get_object_or_404(EmailAttachment, pk=attachment_id)
    content_type = attachment.content_type.lower()
    if content_type != "application/pdf" and not content_type.startswith("image/"):
        raise Http404("This attachment type cannot be previewed.")
    return _email_file_response(
        attachment.file,
        attachment.filename,
        content_type,
        as_attachment=False,
    )


@login_required
def download_raw_email(request, email_id):
    require_mailprint_operator(request.user)
    email = get_object_or_404(ReceivedEmail, pk=email_id)
    return _email_file_response(
        email.raw_email_file,
        "message.eml",
        "message/rfc822",
        as_attachment=True,
    )
