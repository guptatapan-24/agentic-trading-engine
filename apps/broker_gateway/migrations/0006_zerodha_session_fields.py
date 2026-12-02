from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("broker_gateway", "0005_session_market_data_type"),
    ]

    operations = [
        # Existing rows are IBKR sessions.
        migrations.AddField(
            model_name="brokergatewaysession",
            name="broker",
            field=models.CharField(
                choices=[("IBKR", "Interactive Brokers"), ("ZERODHA", "Zerodha")],
                db_default="IBKR", default="IBKR", max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="brokergatewaysession",
            name="initial_capital",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=20, null=True),
        ),
        migrations.AddField(
            model_name="brokergatewaysession",
            name="zerodha_user_id",
            field=models.CharField(blank=True, db_default="", default="", max_length=64),
        ),
        migrations.AddField(
            model_name="brokergatewaysession",
            name="encrypted_kite_access_token",
            field=models.TextField(blank=True, db_default="", default=""),
        ),
        migrations.AddField(
            model_name="brokergatewaysession",
            name="zerodha_token_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
