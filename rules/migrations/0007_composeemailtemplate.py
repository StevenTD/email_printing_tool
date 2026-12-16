from django.db import migrations, models


DEFAULT_BODY = """Good day, {receiver_name}!

Please see attached document regarding {subject}.

Thank you!
Regards,
{department}"""


def create_default_compose_template(apps, schema_editor):
    template_model = apps.get_model("rules", "ComposeEmailTemplate")
    template_model.objects.get_or_create(
        key=1,
        defaults={
            "enabled": True,
            "body": DEFAULT_BODY,
        },
    )


class Migration(migrations.Migration):

    dependencies = [
        ("rules", "0006_emailfootersetting"),
    ]

    operations = [
        migrations.CreateModel(
            name="ComposeEmailTemplate",
            fields=[
                (
                    "key",
                    models.PositiveSmallIntegerField(
                        default=1,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("enabled", models.BooleanField(default=True)),
                ("body", models.TextField(blank=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "default compose email template",
                "verbose_name_plural": "default compose email templates",
            },
        ),
        migrations.RunPython(
            create_default_compose_template,
            migrations.RunPython.noop,
        ),
    ]
