from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("gateway_service", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="paperaccount",
            name="margin_breakdown",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
