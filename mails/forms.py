from email.utils import getaddresses

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import EmailValidator

from rules.models import AcknowledgementTemplate


MAX_OUTGOING_ATTACHMENT_BYTES = 17 * 1024 * 1024


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    widget = MultipleFileInput

    def clean(self, data, initial=None):
        if isinstance(data, (list, tuple)):
            return [super().clean(item, initial) for item in data]
        if not data:
            return []
        return [super().clean(data, initial)]


class ComposeEmailForm(forms.Form):
    to = forms.CharField(
        label="To",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "list": "email-contact-suggestions",
                "placeholder": "name@example.com, another@example.com",
            }
        ),
    )
    cc = forms.CharField(
        required=False,
        label="Cc",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "list": "email-contact-suggestions",
                "placeholder": "name@example.com, another@example.com",
            }
        ),
    )
    bcc = forms.CharField(
        required=False,
        label="Bcc",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "list": "email-contact-suggestions",
                "placeholder": "name@example.com, another@example.com",
            }
        ),
    )
    subject = forms.CharField(
        max_length=998,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    body = forms.CharField(
        label="Message",
        widget=forms.Textarea(
            attrs={"class": "form-control", "rows": 12, "spellcheck": "true"}
        ),
    )
    attachments = MultipleFileField(
        required=False,
        widget=MultipleFileInput(
            attrs={"class": "form-control", "multiple": True}
        ),
        help_text="Attach files up to 17 MiB total per email.",
    )

    def clean_subject(self):
        subject = self.cleaned_data["subject"]
        if "\r" in subject or "\n" in subject:
            raise ValidationError("Subject must be on a single line.")
        subject = subject.strip()
        if not subject:
            raise ValidationError("Enter a subject.")
        return subject

    def _clean_address_list(self, field_name):
        raw_value = self.cleaned_data.get(field_name, "").strip()
        if "\r" in raw_value or "\n" in raw_value:
            raise ValidationError("Enter email addresses separated by commas.")
        parsed_addresses = getaddresses([raw_value]) if raw_value else []
        addresses = []
        validator = EmailValidator()
        for display_name, address in parsed_addresses:
            address = address.strip()
            if not address:
                if display_name.strip():
                    raise ValidationError("Enter a valid email address.")
                continue
            try:
                validator(address)
            except ValidationError as exc:
                raise ValidationError(
                    f"{address!r} is not a valid email address."
                ) from exc
            addresses.append((display_name.strip(), address))
        if field_name == "to" and not addresses:
            raise ValidationError("Enter at least one recipient.")
        unique_addresses = []
        seen_addresses = set()
        for display_name, address in addresses:
            address_key = address.casefold()
            if address_key not in seen_addresses:
                seen_addresses.add(address_key)
                unique_addresses.append((display_name, address))
        return unique_addresses

    def clean_to(self):
        return self._clean_address_list("to")

    def clean_cc(self):
        return self._clean_address_list("cc")

    def clean_bcc(self):
        return self._clean_address_list("bcc")

    def clean(self):
        cleaned_data = super().clean()
        recipients = []
        for field_name in ("to", "cc", "bcc"):
            recipients.extend(cleaned_data.get(field_name, []))
        seen_addresses = set()
        for _, address in recipients:
            address_key = address.casefold()
            if address_key in seen_addresses:
                raise ValidationError(
                    "The same address cannot appear in more than one recipient field."
                )
            seen_addresses.add(address_key)

        attachments = cleaned_data.get("attachments", [])
        total_size = sum(attachment.size for attachment in attachments)
        if total_size > MAX_OUTGOING_ATTACHMENT_BYTES:
            self.add_error(
                "attachments",
                "Attachments must total 17 MiB or less per email.",
            )
        return cleaned_data


class AcknowledgementSendForm(forms.Form):
    template = forms.ModelChoiceField(
        queryset=AcknowledgementTemplate.objects.none(),
        label="Acknowledgement template",
    )
    reply_all = forms.BooleanField(
        required=False,
        label="Reply All",
        help_text=(
            "Include the original To and Cc recipients. Bcc recipients are never included."
        ),
    )
    confirm_duplicate = forms.BooleanField(
        required=False,
        label="I confirm sending another acknowledgement",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        templates = AcknowledgementTemplate.objects.filter(
            enabled=True,
            is_tracking_template=False,
        ).order_by("name")
        self.fields["template"].queryset = templates
        if not self.is_bound:
            default_template = templates.filter(is_default=True).first() or templates.first()
            if default_template:
                self.initial["template"] = default_template
        self.fields["template"].widget.attrs["class"] = "form-select"
        self.fields["reply_all"].widget.attrs["class"] = "form-check-input"
        self.fields["confirm_duplicate"].widget.attrs["class"] = "form-check-input"


class EdatsAcknowledgementSendForm(AcknowledgementSendForm):
    tracking_number = forms.CharField(
        max_length=100,
        label="EDATS tracking number",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "autocomplete": "off",
                "placeholder": "P.AKLAN2026-10184",
            }
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        templates = AcknowledgementTemplate.objects.filter(
            enabled=True,
            is_tracking_template=True,
        ).order_by("name")
        self.fields["template"].queryset = templates
        self.fields["template"].label = "EDATS acknowledgement template"
        if not self.is_bound:
            default_template = templates.first()
            if default_template:
                self.initial["template"] = default_template


class EdatsCreateForm(forms.Form):
    subject = forms.CharField(
        max_length=1000,
        label="Subject",
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    sender = forms.CharField(
        max_length=255,
        label="Sender",
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    document_category = forms.ChoiceField(
        choices=(("general", "General"), ("frontline", "Frontline")),
        label="Document category",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    classification = forms.ChoiceField(
        required=True,
        label="Classification",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    assigned_departments = forms.MultipleChoiceField(
        required=False,
        label="Department routing / assigned departments",
        widget=forms.CheckboxSelectMultiple(
            attrs={"class": "form-check-input"},
        ),
    )
    is_urgent = forms.BooleanField(
        required=False,
        label="Mark as urgent",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def __init__(
        self,
        *args,
        classification_choices=(),
        department_choices=(),
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.fields["classification"].choices = [
            ("", "Select a classification"),
            *classification_choices,
        ]
        self.fields["assigned_departments"].choices = department_choices
