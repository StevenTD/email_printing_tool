from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("rules", "0005_acknowledgementtemplate_body_html_and_more"),
    ]

    operations = [
        migrations.CreateModel(
            name="EmailFooterSetting",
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
                ("enabled", models.BooleanField(default=False)),
                ("body_html", models.TextField(blank=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "email footer setting",
                "verbose_name_plural": "email footer settings",
            },
        ),
    ]
