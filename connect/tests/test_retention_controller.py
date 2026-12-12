"""Days/disk exclusivity, oldest-first prune, floor, and dry-run."""
from __future__ import annotations

from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from connect.models import LabMetricSample, LabMetricRollup, LabvaultGlobalPrefs
from connect.np_timeseries_retention import build_plan, run_retention
from connect.runtime_settings import current_revision, save_settings


class RetentionControllerTests(TestCase):
    databases = {'default', 'np_timeseries'}

    def test_deployment_cutoffs_without_override(self):
        plan = build_plan(preview=True)
        self.assertEqual(plan.mode, 'deployment')
        self.assertIsNotNone(plan.raw_cutoff)

    def test_days_mode_oldest_first(self):
        now = timezone.now()
        LabMetricSample.objects.using('np_timeseries').bulk_create([
            LabMetricSample(topology_id=1, resource_key='a', metric='bps_in', value=1, sampled_at=now - timedelta(days=40)),
            LabMetricSample(topology_id=1, resource_key='b', metric='bps_in', value=1, sampled_at=now - timedelta(days=2)),
        ])
        save_settings(
            {'retention_mode': 'days', 'retention_days': 7, 'retention_disk_budget_gib': None},
            expected_revision=current_revision(),
            reason='test',
        )
        result = run_retention(dry_run=False)
        self.assertTrue(result['ok'])
        self.assertEqual(LabMetricSample.objects.using('np_timeseries').count(), 1)

    def test_floor_blocks_disk_mode(self):
        now = timezone.now()
        LabMetricSample.objects.using('np_timeseries').create(
            topology_id=1, resource_key='fresh', metric='bps_in', value=1, sampled_at=now,
        )
        save_settings(
            {
                'retention_mode': 'disk',
                'retention_disk_budget_gib': 1,
                'retention_days': None,
                'retention_min_recent_hours': 24,
            },
            expected_revision=current_revision(),
            reason='test',
        )
        result = run_retention(dry_run=False)
        self.assertTrue(result['ok'])
        self.assertEqual(LabMetricSample.objects.using('np_timeseries').count(), 1)

    def test_dry_run_does_not_delete(self):
        now = timezone.now()
        LabMetricSample.objects.using('np_timeseries').create(
            topology_id=1, resource_key='old', metric='bps_in', value=1, sampled_at=now - timedelta(days=40),
        )
        save_settings(
            {'retention_mode': 'days', 'retention_days': 1, 'retention_disk_budget_gib': None},
            expected_revision=current_revision(),
            reason='test',
        )
        result = run_retention(dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertEqual(LabMetricSample.objects.using('np_timeseries').count(), 1)

    def test_legacy_cleanup_command_still_runs(self):
        call_command('cleanup_np_timeseries', dry_run=True)
