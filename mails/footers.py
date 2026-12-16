import html
import re

from core.models import get_user_department
from rules.models import EmailFooterSetting

from .rendering import email_html_to_text, sanitize_email_display_html


EMAIL_FOOTER_VARIABLES = {
    "office_name",
    "sender_email",
    "user_name",
    "user_department",
}


class EmailFooterError(Exception):
    pass


def validate_email_footer_html(body_html):
    for field_name in re.findall(r"\{([A-Za-z_][A-Za-z_0-9]*)\}", body_html):
        if field_name not in EMAIL_FOOTER_VARIABLES:
            raise EmailFooterError(
                f"Unsupported email footer variable: {field_name}"
            )


def _footer_variables(configuration, user):
    user_name = ""
    if user is not None:
        user_name = user.get_full_name().strip() or user.get_username()
    return {
        "office_name": configuration.office_name,
        "sender_email": configuration.imap_email,
        "user_name": user_name,
        "user_department": get_user_department(user),
    }


def render_email_footer_html(configuration, user=None):
    setting = EmailFooterSetting.objects.filter(pk=1, enabled=True).first()
    if setting is None or not setting.body_html.strip():
        return ""

    validate_email_footer_html(setting.body_html)
    variables = _footer_variables(configuration, user)
    rendered = re.sub(
        r"\{([A-Za-z_][A-Za-z_0-9]*)\}",
        lambda match: html.escape(variables[match.group(1)], quote=True),
        setting.body_html,
    )
    return sanitize_email_display_html(rendered)


def apply_email_footer(text_body, html_body, configuration, user=None):
    rendered = render_email_footer_html(configuration, user)
    if not rendered:
        return text_body, html_body

    plain_footer = email_html_to_text(rendered)
    original_text_body = text_body
    if plain_footer:
        text_body = f"{text_body.rstrip()}\n\n{plain_footer}"

    if html_body is None:
        html_body = (
            '<div style="white-space: pre-wrap">'
            f"{html.escape(original_text_body)}"
            "</div>"
        )
    html_body = f'{html_body}<div><br></div><div class="mailprint-email-footer">{rendered}</div>'
    return text_body, html_body
