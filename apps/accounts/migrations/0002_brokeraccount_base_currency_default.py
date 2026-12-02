from django.db import migrations, models

import apps.accounts.models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="brokeraccount",
            name="base_currency",
            field=models.CharField(default=apps.accounts.models.default_account_currency, max_length=8),
        ),
    ]
