from django.db import migrations, models


MONEY = {"max_digits": 20, "decimal_places": 4}


class Migration(migrations.Migration):

    dependencies = [
        ("gateway_service", "0002_paperaccount_margin_breakdown"),
    ]

    operations = [
        migrations.CreateModel(
            name="MarginDriftSample",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(db_index=True)),
                ("context", models.CharField(max_length=16)),
                ("legs", models.JSONField(default=list)),
                ("market", models.JSONField(default=list)),
                ("kite_span", models.DecimalField(null=True, **MONEY)),
                ("kite_exposure", models.DecimalField(null=True, **MONEY)),
                ("kite_additional", models.DecimalField(null=True, **MONEY)),
                ("kite_total", models.DecimalField(**MONEY)),
                ("model_span", models.DecimalField(null=True, **MONEY)),
                ("model_exposure", models.DecimalField(null=True, **MONEY)),
                ("model_additional", models.DecimalField(null=True, **MONEY)),
                ("model_total", models.DecimalField(**MONEY)),
                ("gap", models.DecimalField(**MONEY)),
                ("gap_pct", models.DecimalField(decimal_places=4, max_digits=12, null=True)),
                ("exposure_bases", models.JSONField(default=list)),
                ("kite_orders", models.JSONField(default=list)),
            ],
        ),
    ]
