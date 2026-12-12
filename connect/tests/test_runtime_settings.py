"""Registry precedence, validation, revision, and staff API permissions."""
from __future__ import annotations

from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from connect.models import LabvaultGlobalPrefs, RuntimeSetting
from connect.runtime_settings import (
    SETTING_SPECS,
    current_revision,
    get_setting,
    save_settings,
    validate_candidate,
    validate_value,
)


class RegistryValidationTests(TestCase):
    def test_every_spec_has_required_metadata(self):
        required = {'type', 'group', 'label', 'service', 'reload', 'risk'}
        for key, spec in SETTING_SPECS.items():
            self.assertTrue(required.issubset(spec), key)

    def test_probe_budget_must_be_below_interval(self):
        with self.assertRaises(ValidationError):
            validate_candidate({
                'heartbeat_interval_seconds': 15,
                'ixos_probe_budget_seconds': 20,
            })

    def test_low_water_below_high_water(self):
        with self.assertRaises(ValidationError):
            validate_candidate({'retention_low_water_pct': 100})

    def test_exactly_one_retention_mode(self):
        with self.assertRaises(ValidationError):
            validate_candidate({'retention_mode': 'days', 'retention_days': None})
        cleaned, _ = validate_candidate({'retention_mode': 'days', 'retention_days': 14, 'retention_disk_budget_gib': None})
        self.assertEqual(cleaned['retention_mode'], 'days')

    def test_rest_health_gate_forced_true(self):
        self.assertTrue(validate_value('rest_health_gate', False))


class PrecedenceTests(TestCase):
    @override_settings(WORKER_MODE_ENV='idle')
    def test_no_row_uses_deployment_env(self):
        RuntimeSetting.objects.all().delete()
        self.assertEqual(get_setting('collector_mode'), 'idle')

    @override_settings(WORKER_MODE_ENV='idle')
    def test_saved_override_wins(self):
        save_settings({'collector_mode': 'live'}, expected_revision=current_revision(), reason='test')
        self.assertEqual(get_setting('collector_mode'), 'live')

    def test_stale_revision_does_not_write(self):
        rev = current_revision()
        save_settings({'heartbeat_max_workers': 4}, expected_revision=rev, reason='first')
        with self.assertRaises(ValidationError):
            save_settings({'heartbeat_max_workers': 5}, expected_revision=rev, reason='stale')
        self.assertEqual(get_setting('heartbeat_max_workers'), 4)


