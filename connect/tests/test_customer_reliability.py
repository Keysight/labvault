"""Customer-reliability regressions: heartbeat truth, port identity, retention, Compose.

Pure helpers use SimpleTestCase. Database tests declare both routers.
"""
from __future__ import annotations

import fcntl
import os
import time
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase
from django.utils import timezone

from connect.keysight_drivers.ixos import DriverResult, IxOSDriver, _api_key_cache
from connect.metric_collectors import CollectorState, _port_throughput_bps
from connect.models import KeysightChassis, LabMetricRollup, LabMetricSample, LabTopologyNode
from connect.tests.timeline_test_helpers import create_chassis_node, create_topology

ROOT = Path(__file__).resolve().parents[2]


class PortIdentityTests(SimpleTestCase):
    def test_xgs12_card_ports_do_not_share_a_display_or_metric_key(self):
        from connect.topology_resource_catalog import chassis_port_metric_label

        driver = IxOSDriver('192.0.2.10', chassis_type='xgs12')
        raw_1 = {'cardNumber': 3, 'portNumber': 1}
        raw_13 = {'cardNumber': 3, 'portNumber': 13}
        self.assertEqual(driver._port_display_name(raw_1), '3.1')
        self.assertEqual(driver._port_display_name(raw_13), '3.13')
        label_1 = chassis_port_metric_label(
            {'card_number': 3, 'port_number': 1, 'port_display': '3.1'},
            chassis_type='xgs12',
        )
        label_13 = chassis_port_metric_label(
            {'card_number': 3, 'port_number': 13, 'port_display': '3.1'},
            chassis_type='xgs12',
        )
        self.assertEqual(label_1, '3.1')
        self.assertEqual(label_13, '3.13')
        self.assertNotEqual(label_1, label_13)

    def test_aresone_canonical_key_is_physical_card_port(self):
        from connect.topology_resource_catalog import chassis_port_metric_label, read_labels_for_ports

        driver = IxOSDriver('192.0.2.11', chassis_type='aresone')
        self.assertEqual(driver._port_display_name({'cardNumber': 1, 'portNumber': 11}), '2.1')
        self.assertEqual(
            chassis_port_metric_label(
                {'card_number': 1, 'port_number': 11, 'port_display': '2.1'},
                chassis_type='aresone',
            ),
            '1.11',
        )
        labels = read_labels_for_ports(
            [{'card_number': 1, 'port_number': 11, 'port_display': '2.1'}],
            chassis_type='aresone',
        )
        self.assertEqual(labels[0][0], '1.11')
        self.assertIn('1.2.1', labels[0])

    def test_legacy_alias_is_dropped_when_it_collides(self):
        from connect.topology_resource_catalog import read_labels_for_ports

        ports = [
            {'card_number': 3, 'port_number': 1, 'port_display': '3.1'},
            {'card_number': 3, 'port_number': 13, 'port_display': '3.1'},
        ]
        labels = read_labels_for_ports(ports, chassis_type='xgs12')
        self.assertEqual(labels[0], ['3.1'])
        self.assertEqual(labels[1], ['3.13'])


class ThroughputTests(SimpleTestCase):
    def test_four_hundred_gig_delta_is_kept(self):
        state = CollectorState()
        prkey = 'node_1__3.1'
        now = timezone.now()
        rx, _tx, measured = _port_throughput_bps(
            {'bytesReceived': 0, 'bytesSent': 0},
            prkey=prkey, now=now, state=state, link_speed_gbps=400,
        )
        self.assertFalse(measured)
        later = now + timedelta(seconds=10)
        rx, _tx, measured = _port_throughput_bps(
            {'bytesReceived': 500_000_000_000, 'bytesSent': 0},
            prkey=prkey, now=later, state=state, link_speed_gbps=400,
        )
        self.assertTrue(measured)
        self.assertAlmostEqual(rx, 400e9)

    def test_genuine_zero_rate_is_measured_and_implausible_is_not(self):
        state = CollectorState()
        now = timezone.now()
        rx, tx, measured = _port_throughput_bps(
            {'rxBitRate': 0, 'txBitRate': 0},
            prkey='node_1__1.1', now=now, state=state, link_speed_gbps=100,
        )
        self.assertTrue(measured)
        self.assertEqual(rx, 0.0)
        self.assertEqual(tx, 0.0)
        rx, _tx, measured = _port_throughput_bps(
            {'rxBitRate': 900e9, 'txBitRate': 0},
            prkey='node_1__1.2', now=now, state=state,
        )
        self.assertFalse(measured)

    def test_non_positive_elapsed_does_not_invent_a_rate(self):
        state = CollectorState()
        prkey = 'node_1__1.3'
        now = timezone.now()
        _port_throughput_bps(
            {'bytesReceived': 1_000_000, 'bytesSent': 0},
            prkey=prkey, now=now, state=state, link_speed_gbps=10,
        )
        rx, _tx, measured = _port_throughput_bps(
            {'bytesReceived': 2_000_000, 'bytesSent': 0},
            prkey=prkey, now=now, state=state, link_speed_gbps=10,
        )
        self.assertFalse(measured)
        self.assertEqual(rx, 0.0)


class IxosProbeTests(SimpleTestCase):
    def test_session_cache_key_ignores_ipv6_brackets(self):
        _api_key_cache.clear()
        first = IxOSDriver('2001:db8::10')
        _api_key_cache[first._cache_key] = 'cached-key'
        second = IxOSDriver('[2001:db8::10]')
        self.assertEqual(second.api_key, 'cached-key')
        self.assertEqual(first._cache_key, second._cache_key)

    def test_probe_requires_chassis_endpoint(self):
        driver = IxOSDriver('192.0.2.20', chassis_type='xgs12')
        with patch.object(driver, '_authenticate', return_value=True), \
                patch.object(driver, '_get', return_value=DriverResult(error='HTTP 502')):
            self.assertEqual(driver.probe(), 'rest_failed')
        with patch.object(driver, '_authenticate', return_value=True), \
                patch.object(driver, '_get', return_value=DriverResult(success=True, data={})):
            self.assertEqual(driver.probe(), 'ok')

    def test_credential_failure_does_not_try_the_next_alias(self):
        from connect.keysight_drivers import probe_ixos_bounded

        chassis = MagicMock()
        chassis.pk = 7
        chassis.chassis_type = 'xgs12'
        chassis.username = 'u'
        chassis.password = 'p'
        chassis.hostname = 'ixia'
        chassis.connect_targets = ['192.0.2.10', '192.0.2.11']
        chassis.connect_address = '192.0.2.10'
        with patch('connect.reachability.tcp_connect', return_value=True), \
                patch.object(IxOSDriver, 'probe', side_effect=['auth_failed', 'ok']) as probed:
            _driver, status = probe_ixos_bounded(chassis, time.monotonic() + 30)
        self.assertEqual(status, 'auth_failed')
        self.assertEqual(probed.call_count, 1)

    def test_single_target_get_driver_does_not_probe(self):
        from connect.keysight_drivers import get_driver

        chassis = MagicMock()
        chassis.pk = 8
        chassis.chassis_type = 'xgs12'
        chassis.username = 'u'
        chassis.password = 'p'
        chassis.hostname = 'ixia'
        chassis.connect_targets = ['192.0.2.30']
        chassis.connect_address = '192.0.2.30'
        with patch.object(IxOSDriver, 'probe') as probed:
            driver = get_driver(chassis)
        self.assertIsInstance(driver, IxOSDriver)
        probed.assert_not_called()


class HeartbeatHealthTests(SimpleTestCase):
    def test_tcp_up_rest_down_is_not_live_ready_and_sla_is_degraded(self):
        from connect.fleet_heartbeat import chassis_rest_ready, live_uptime_pct

        hb = {
            'heartbeat_ok': False,
            'halt_suspect': True,
            'rest_ok': False,
            'icmp': True,
            'open_ports': [443],
            'api_probe': 'rest_failed',
        }
        self.assertFalse(chassis_rest_ready(hb, inventory_online=True))
        self.assertEqual(live_uptime_pct(hb, has_snapshots=False), 50.0)

    def test_absent_heartbeat_is_not_live_ready(self):
        from connect.fleet_heartbeat import chassis_rest_ready

        self.assertFalse(chassis_rest_ready({}, inventory_online=True))
        self.assertFalse(chassis_rest_ready(None, inventory_online=True))

    def test_rest_ok_recent_probe_is_fully_up(self):
        from connect.fleet_heartbeat import chassis_rest_ready, live_uptime_pct

        hb = {
            'heartbeat_ok': True,
            'halt_suspect': False,
            'rest_ok': True,
            'api_probe': 'ok',
            'icmp': True,
            'open_ports': [443],
        }
        self.assertTrue(chassis_rest_ready(hb))
        self.assertEqual(live_uptime_pct(hb, has_snapshots=False), 100.0)


class HeartbeatProbeTests(TestCase):
    databases = {'default', 'np_timeseries'}

    def test_tcp_up_rest_down_does_not_set_last_probe_ok(self):
        from connect.fleet_heartbeat import probe_chassis_live

        chassis = KeysightChassis.objects.create(
            ip_address='192.0.2.40', hostname='ixia-a', chassis_type='xgs12', status='online',
        )
        reach = {'alive': True, 'icmp': True, 'open_ports': [443], 'host': '192.0.2.40'}
        with patch('connect.reachability.probe_hosts', return_value=reach), \
                patch(
                    'connect.keysight_drivers.probe_ixos_bounded',
                    return_value=(MagicMock(), 'rest_failed'),
                ):
            entry = probe_chassis_live(chassis)
        self.assertFalse(entry['last_probe_ok'])
        self.assertFalse(entry['rest_ok'])
        self.assertTrue(entry['reach_ok'])
        self.assertEqual(entry['api_probe'], 'rest_failed')
        self.assertNotIn('_driver', entry)

    def test_unfinished_chassis_keeps_its_previous_timestamp(self):
        from connect.fleet_heartbeat import load_store, save_store, tick_live

        fast = KeysightChassis.objects.create(
            ip_address='192.0.2.41', hostname='fast', chassis_type='xgs12', status='online',
        )
        slow = KeysightChassis.objects.create(
            ip_address='192.0.2.42', hostname='slow', chassis_type='xgs12', status='online',
        )
        old = (timezone.now() - timedelta(hours=2)).isoformat()
        save_store({'chassis': {str(slow.pk): {
            'last_probe_ok': True,
            'last_heartbeat_at': old,
            'rest_ok': True,
            'api_probe': 'ok',
        }}})

        def fake(ch):
            if ch.pk == slow.pk:
                raise RuntimeError('still probing')
            return {
                'last_probe_ok': True,
                'rest_ok': True,
                'api_probe': 'ok',
                'hostname': ch.hostname,
            }

        with patch('connect.fleet_heartbeat.probe_chassis_live', side_effect=fake):
            tick_live(KeysightChassis.objects.filter(pk__in=[fast.pk, slow.pk]))
        store = load_store()
        self.assertEqual(store['chassis'][str(slow.pk)]['last_heartbeat_at'], old)
        self.assertTrue(store['chassis'][str(fast.pk)]['last_probe_ok'])
        self.assertNotEqual(store['chassis'][str(fast.pk)]['last_heartbeat_at'], old)


class TelemetryJoinTests(TestCase):
    databases = {'default', 'np_timeseries'}

    def test_summary_and_telemetry_share_the_newest_canonical_sample(self):
        from connect.fleet_api_views import enrich_fleet_port_samples

        topo = create_topology('telemetry-join')
        node = create_chassis_node(topo)
        chassis = KeysightChassis.objects.get(pk=node.extra['chassis_id'])
        now = timezone.now()
        LabMetricSample.objects.using('np_timeseries').create(
            topology_id=topo.pk,
            resource_key=f'node_{node.pk}__1.1',
            metric='bps_in',
            value=10e9,
            sampled_at=now - timedelta(minutes=5),
        )
        LabMetricSample.objects.using('np_timeseries').create(
            topology_id=topo.pk,
            resource_key=f'node_{node.pk}__1.1',
            metric='bps_in',
            value=100e9,
            sampled_at=now,
        )
        ports = [{
            'chassis_id': chassis.pk,
            'slot': 1,
            'port': 1,
            'chassis_type': 'xgs12',
            'port_display': '1.1',
            'bps_in': 0,
            'bps_out': 0,
            'sample_age_s': None,
        }]
        coverage = enrich_fleet_port_samples(ports)
        self.assertEqual(ports[0]['bps_in'], 100e9)
        self.assertIsNotNone(ports[0]['sample_age_s'])
        self.assertEqual(coverage['with_samples'], 1)

    def test_missing_sample_is_not_rewritten_as_fresh_zero(self):
        from connect.fleet_api_views import enrich_fleet_port_samples

        topo = create_topology('telemetry-missing')
        node = create_chassis_node(topo, hostname='ixia-missing')
        chassis = KeysightChassis.objects.get(pk=node.extra['chassis_id'])
        ports = [{
            'chassis_id': chassis.pk,
            'slot': 9,
            'port': 9,
            'chassis_type': 'xgs12',
            'bps_in': None,
            'bps_out': None,
            'sample_age_s': 0,
        }]
        enrich_fleet_port_samples(ports)
        self.assertIsNone(ports[0]['sample_age_s'])
        self.assertIsNone(ports[0]['bps_in'])


class RetentionTests(TestCase):
    databases = {'default', 'np_timeseries'}

    def test_batched_prune_keeps_fresh_raw_and_midage_rollups(self):
        now = timezone.now()
        LabMetricSample.objects.using('np_timeseries').bulk_create([
            LabMetricSample(
                topology_id=1, resource_key=f'node_1__1.{i}', metric='bps_in',
                value=1, sampled_at=now - timedelta(days=10),
            )
            for i in range(5)
        ])
        LabMetricSample.objects.using('np_timeseries').create(
            topology_id=1, resource_key='node_1__1.9', metric='bps_in',
            value=2, sampled_at=now,
        )
        LabMetricRollup.objects.using('np_timeseries').create(
            topology_id=1, resource_key='node_1__1.1', metric='bps_in',
            bucket_start=now - timedelta(days=10),
            avg_value=1, max_value=1, min_value=1, sample_count=1,
        )
        call_command('cleanup_np_timeseries', batch=2)
        self.assertEqual(LabMetricSample.objects.using('np_timeseries').count(), 1)
        self.assertEqual(LabMetricRollup.objects.using('np_timeseries').count(), 1)

    def test_second_prune_is_skipped_while_the_lock_is_held(self):
        path = ROOT / 'var' / 'test-metrics-prune.lock'
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, 'a+')
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(handle.close)
        with patch.dict(os.environ, {'LABVAULT_METRICS_PRUNE_LOCK': str(path)}):
            out = StringIO()
            call_command('cleanup_np_timeseries', stdout=out)
        self.assertIn('already running', out.getvalue())


class ScaleBaselineTests(TestCase):
    databases = {'default', 'np_timeseries'}

    def test_nine_hundred_ports_cleanup_and_lookup_stay_bounded(self):
        from connect.fleet_api_views import enrich_fleet_port_samples

        topo = create_topology('scale')
        node = create_chassis_node(topo, hostname='ixia-scale')
        chassis = KeysightChassis.objects.get(pk=node.extra['chassis_id'])
        now = timezone.now()
        rows = []
        ports = []
        for n in range(21 * 43):
            card, port = divmod(n, 43)
            label = f'{card + 1}.{port + 1}'
            rows.append(LabMetricSample(
                topology_id=topo.pk,
                resource_key=f'node_{node.pk}__{label}',
                metric='bps_in',
                value=float(n),
                sampled_at=now,
            ))
            if n < 43:
                ports.append({
                    'chassis_id': chassis.pk,
                    'slot': card + 1,
                    'port': port + 1,
                    'chassis_type': 'xgs12',
                    'bps_in': None,
                    'bps_out': None,
                    'sample_age_s': None,
                })
        LabMetricSample.objects.using('np_timeseries').bulk_create(rows, batch_size=200)
        started = time.monotonic()
        call_command('cleanup_np_timeseries', batch=200)
        coverage = enrich_fleet_port_samples(ports)
        elapsed = time.monotonic() - started
        self.assertEqual(LabMetricSample.objects.using('np_timeseries').count(), 21 * 43)
        self.assertEqual(coverage['with_samples'], len(ports))
        self.assertLess(elapsed, 60.0)


class ComposeContractTests(SimpleTestCase):
    def test_compose_schedules_retention_loop(self):
        path = ROOT / 'deploy/compose/docker-compose.yml'
        if not path.exists():
            self.skipTest('compose stack not in this tree')
        compose = path.read_text()
        self.assertIn('\n  retention:', compose)
        self.assertIn('cleanup_np_timeseries', compose)
        self.assertIn('--loop', compose)

    def test_migration_0004_does_not_recreate_runtime_setting(self):
        text = (ROOT / 'connect/migrations/0004_fleet_pulse_runtime.py').read_text()
        self.assertNotIn("CreateModel(\n            name='RuntimeSetting'", text)
        self.assertIn("name='runtimesetting'", text)
        self.assertIn("CreateModel(\n            name='RetentionRun'", text)

class LockoutClassifierTests(SimpleTestCase):
    def test_excessive_attempts_body_is_lockout_for_240s(self):
        from connect.keysight_drivers.ixos import classify_auth_http
        kind, cooldown = classify_auth_http(403, 'excessiveAttempts', None)
        self.assertEqual(kind, 'lockout')
        self.assertEqual(cooldown, 240)

    def test_retry_after_wins(self):
        from connect.keysight_drivers.ixos import classify_auth_http
        kind, cooldown = classify_auth_http(403, 'nope', '90')
        self.assertEqual(kind, 'lockout')
        self.assertEqual(cooldown, 90)


class ParseSpeedTests(SimpleTestCase):
    def test_known_line_rates(self):
        from connect.metric_collectors import _parse_speed_gbps
        self.assertEqual(_parse_speed_gbps('400GE'), 400.0)
        self.assertEqual(_parse_speed_gbps(400000), 400.0)
        self.assertEqual(_parse_speed_gbps(400000000000), 400.0)
        self.assertEqual(_parse_speed_gbps('100G'), 100.0)
        self.assertEqual(_parse_speed_gbps(''), 0.0)
        self.assertEqual(_parse_speed_gbps('nonsense'), 0.0)


class ChassisScopeTests(TestCase):
    databases = {'default', 'np_timeseries'}

    def test_target_set_for_each_scope(self):
        from connect.metric_collectors import target_chassis_ids
        from connect.runtime_settings import current_revision, save_settings
        from connect.models import KeysightChassis
        a = KeysightChassis.objects.create(ip_address='192.0.2.1', hostname='a', chassis_type='xgs12')
        b = KeysightChassis.objects.create(ip_address='192.0.2.2', hostname='b', chassis_type='xgs12')
        save_settings({'collector_mode': 'live', 'chassis_metrics_scope': 'disabled'}, expected_revision=current_revision(), reason='t')
        self.assertEqual(target_chassis_ids(), set())
        save_settings({'chassis_metrics_scope': 'all_chassis'}, expected_revision=current_revision(), reason='t')
        self.assertEqual(target_chassis_ids(), {a.pk, b.pk})
        save_settings(
            {'chassis_metrics_scope': 'selected_chassis', 'chassis_metrics_selection': [a.pk, 99999]},
            expected_revision=current_revision(), reason='t',
        )
        self.assertEqual(target_chassis_ids(), {a.pk})
        save_settings(
            {'chassis_metrics_scope': 'selected_chassis', 'chassis_metrics_selection': []},
            expected_revision=current_revision(), reason='t',
        )
        self.assertEqual(target_chassis_ids(), set())


class FleetHttpApiTests(TestCase):
    databases = {'default', 'np_timeseries'}

    def setUp(self):
        self.user = User.objects.create_user('fleethttp', password='x', is_staff=True)
        self.client = Client()
        self.client.force_login(self.user)

    def test_health_online_count_uses_operational_status_not_inventory(self):
        from connect.cache_utils import cache_set
        from connect.fleet_heartbeat import HEARTBEAT_CACHE_KEY, HEARTBEAT_CACHE_TTL
        from connect.models import KeysightChassis

        ch = KeysightChassis.objects.create(
            ip_address='192.0.2.80', hostname='stale-online', chassis_type='xgs12', status='online',
        )
        cache_set(HEARTBEAT_CACHE_KEY, {'chassis': {str(ch.pk): {
            'last_probe_ok': False,
            'rest_ok': False,
            'api_probe': 'auth_failed',
            'operational_status': 'auth_failed',
        }}}, HEARTBEAT_CACHE_TTL)
        r = self.client.get('/api/fleet/health.json')
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body['counts']['online'], 0)
        row = next(x for x in body['chassis'] if x['chassis_id'] == ch.pk)
        self.assertEqual(row['inventory_status'], 'online')
        self.assertEqual(row['operational_status'], 'auth_failed')

        s = self.client.get('/api/fleet/summary.json')
        self.assertEqual(s.status_code, 200)
        self.assertEqual(s.json().get('chassis_online'), 0)

    def test_telemetry_disabled_scope_marks_not_collected(self):
        from connect.models import KeysightChassis
        from connect.runtime_settings import current_revision, save_settings

        KeysightChassis.objects.create(ip_address='192.0.2.81', hostname='scope-off', chassis_type='xgs12')
        save_settings(
            {'collector_mode': 'live', 'chassis_metrics_scope': 'disabled'},
            expected_revision=current_revision(),
            reason='t',
        )
        r = self.client.get('/api/fleet/ports/telemetry.json')
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body.get('scope'), 'disabled')
        for port in body.get('ports') or []:
            self.assertEqual(port.get('coverage'), 'not_collected')
            self.assertTrue(port.get('coverage_reason'))
