import re
from string import Formatter

from core.models import get_user_department


COMPOSE_TEMPLATE_VARIABLES = {
    "sender",
    "sender_email",
    "office_name",
    "receiver_name",
    "receiver_email",
    "subject",
    "department",
    "user_department",
}


class ComposeTemplateError(Exception):
    pass


def validate_compose_template(body):
    try:
        fields = Formatter().parse(body)
        for _, field_name, format_spec, conversion in fields:
            if field_name is None:
                continue
            if field_name not in COMPOSE_TEMPLATE_VARIABLES:
                raise ComposeTemplateError(
                    f"Unsupported compose template variable: {field_name}"
                )
            if format_spec or conversion:
                raise ComposeTemplateError(
                    "Compose template variables cannot use format modifiers."
                )
    except ValueError as exc:
        raise ComposeTemplateError(f"Invalid compose template: {exc}") from exc


def render_compose_template(
    body,
    configuration,
    user,
    *,
    receiver_name="",
    receiver_email="",
    subject="",
):
    office_name = (configuration.office_name or "").strip()
    department = get_user_department(user)
    variables = {
        "sender": office_name or configuration.imap_email,
        "sender_email": configuration.imap_email,
        "office_name": office_name,
        "receiver_name": receiver_name,
        "receiver_email": receiver_email,
        "subject": subject,
        "department": department,
        "user_department": department,
    }
    return re.sub(
        r"\{([A-Za-z_][A-Za-z_0-9]*)\}",
        lambda match: str(variables.get(match.group(1), match.group(0))),
        body,
    )
