from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('connect', '0003_cli_appliance_control'),
    ]

    operations = [
        migrations.AddField(
            model_name='labvaultglobalprefs',
            name='config_revision',
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name='labvaultglobalprefs',
            name='retention_mode',
            field=models.CharField(blank=True, default='', max_length=8),
        ),
        migrations.AddField(
            model_name='labvaultglobalprefs',
            name='retention_days',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='labvaultglobalprefs',
            name='retention_disk_budget_gib',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='labvaultglobalprefs',
            name='retention_min_recent_hours',
            field=models.PositiveIntegerField(default=24),
        ),
        migrations.AddField(
            model_name='labvaultglobalprefs',
            name='retention_low_water_pct',
            field=models.PositiveIntegerField(default=85),
        ),
        migrations.AddField(
            model_name='labvaultglobalprefs',
            name='retention_hysteresis_active',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='labvaultglobalprefs',
            name='retention_floor_blocked',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='labvaultglobalprefs',
            name='metrics_writes_paused',
            field=models.BooleanField(default=False),
        ),
        migrations.AddConstraint(
            model_name='labvaultglobalprefs',
            constraint=models.CheckConstraint(
                check=(
                    models.Q(retention_mode='')
                    | (
                        models.Q(retention_mode='days')
                        & models.Q(retention_days__isnull=False)
                        & models.Q(retention_disk_budget_gib__isnull=True)
                    )
                    | (
                        models.Q(retention_mode='disk')
                        & models.Q(retention_disk_budget_gib__isnull=False)
                        & models.Q(retention_days__isnull=True)
                    )
                ),
                name='labvault_retention_mode_exclusive',
            ),
        ),
        migrations.AlterModelOptions(
            name='runtimesetting',
            options={
                'ordering': ['key'],
                'permissions': [
                    ('view_fleet_pulse_settings', 'Can view Fleet & Pulse runtime settings'),
                    ('change_fleet_pulse_settings', 'Can change runtime settings'),
                    ('change_retention_policy', 'Can change retention policy'),
                    ('run_destructive_retention', 'Can run destructive retention'),
                ],
            },
        ),
        migrations.CreateModel(
            name='RuntimeSettingAudit',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('key', models.CharField(db_index=True, max_length=64)),
                ('old_value_json', models.JSONField(blank=True, null=True)),
                ('new_value_json', models.JSONField(blank=True, null=True)),
                ('source', models.CharField(default='ui', max_length=32)),
                ('reason', models.CharField(blank=True, default='', max_length=512)),
                ('correlation_id', models.CharField(blank=True, default='', max_length=64)),
                ('result', models.CharField(default='saved', max_length=32)),
                ('config_revision', models.PositiveIntegerField(default=0)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('actor', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['-created_at']},
        ),
        migrations.CreateModel(
            name='ServiceRun',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('service', models.CharField(choices=[('heartbeat', 'Heartbeat'), ('collector', 'Collector'), ('refresh', 'Refresh'), ('retention', 'Retention')], db_index=True, max_length=24)),
                ('started_at', models.DateTimeField(db_index=True)),
                ('finished_at', models.DateTimeField(blank=True, null=True)),
                ('duration_ms', models.PositiveIntegerField(default=0)),
                ('status', models.CharField(default='running', max_length=16)),
                ('error', models.TextField(blank=True, default='')),
                ('items_total', models.PositiveIntegerField(default=0)),
                ('items_ok', models.PositiveIntegerField(default=0)),
                ('items_failed', models.PositiveIntegerField(default=0)),
                ('detail_json', models.JSONField(blank=True, default=dict)),
                ('config_revision', models.PositiveIntegerField(default=0)),
            ],
            options={'ordering': ['-started_at']},
        ),
        migrations.AddIndex(
            model_name='servicerun',
            index=models.Index(fields=['service', '-started_at'], name='connect_svcrun_svc_started'),
        ),
        migrations.CreateModel(
            name='RetentionRun',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('idempotency_key', models.CharField(blank=True, db_index=True, default='', max_length=64)),
                ('status', models.CharField(choices=[('queued', 'Queued'), ('running', 'Running'), ('succeeded', 'Succeeded'), ('failed', 'Failed'), ('stopped', 'Stopped')], default='queued', max_length=16)),
                ('trigger', models.CharField(default='scheduled', max_length=16)),
                ('config_revision', models.PositiveIntegerField(default=0)),
                ('policy_json', models.JSONField(blank=True, default=dict)),
                ('confirmation_token', models.CharField(blank=True, default='', max_length=64)),
                ('backup_sha256', models.CharField(blank=True, default='', max_length=64)),
                ('rows_deleted', models.PositiveIntegerField(default=0)),
                ('stop_reason', models.CharField(blank=True, default='', max_length=64)),
                ('error', models.TextField(blank=True, default='')),
                ('detail_json', models.JSONField(blank=True, default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('started_at', models.DateTimeField(blank=True, null=True)),
                ('finished_at', models.DateTimeField(blank=True, null=True)),
                ('actor', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['-created_at']},
        ),
    ]