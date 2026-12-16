from email.utils import getaddresses

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import migrations, models


def populate_email_contacts(apps, schema_editor):
    database = schema_editor.connection.alias
    acknowledgement_model = apps.get_model("mails", "Acknowledgement")
    contact_model = apps.get_model("mails", "EmailContact")
    contacts = {}
    sent_recipients = acknowledgement_model.objects.using(database).filter(
        status="sent",
    ).values_list("recipient", flat=True)
    for recipient_header in sent_recipients.iterator():
        if not isinstance(recipient_header, str):
            continue
        for display_name, address in getaddresses([recipient_header]):
            address = address.strip().casefold()
            try:
                validate_email(address)
            except ValidationError:
                continue
            contacts.setdefault(
                address,
                {
                    "address": address,
                    "display_name": display_name.strip()[:255],
                },
            )
    contact_model.objects.using(database).bulk_create(
        [contact_model(**contact) for contact in contacts.values()],
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):

    dependencies = [
        ("mails", "0010_alter_acknowledgement_recipient"),
    ]

    operations = [
        migrations.CreateModel(
            name="EmailContact",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("address", models.EmailField(max_length=254, unique=True)),
                ("display_name", models.CharField(blank=True, max_length=255)),
                ("last_used_at", models.DateTimeField(auto_now=True, db_index=True)),
            ],
            options={
                "ordering": ["address"],
            },
        ),
        migrations.RunPython(
            populate_email_contacts,
            migrations.RunPython.noop,
        ),
    ]
