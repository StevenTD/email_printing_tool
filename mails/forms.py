from django import forms

from rules.models import AcknowledgementTemplate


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
