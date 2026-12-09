from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scorecard', '0002_benchmark_closes'),
    ]

    operations = [
        migrations.CreateModel(
            name='ScBenchmarkSync',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('trigger', models.CharField(default='manual', max_length=20)),
                ('status', models.CharField(default='RUNNING', max_length=10)),
                ('started_at', models.DateTimeField(auto_now_add=True)),
                ('finished_at', models.DateTimeField(null=True)),
                ('stored', models.IntegerField(default=0)),
                ('source', models.CharField(blank=True, max_length=80)),
                ('first_date', models.DateField(null=True)),
                ('last_date', models.DateField(null=True)),
                ('error', models.TextField(blank=True)),
            ],
            options={
                'db_table': 'sc_benchmark_syncs',
            },
        ),
    ]
