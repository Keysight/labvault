"""Typed Fleet & Pulse runtime settings.

Precedence (never seed values in a schema migration):
1. A validated saved operator override (RuntimeSetting / retention columns).
2. Deployment input (service env / SKU-specific compose flags).
3. SKU default from SETTING_SPECS.

Workers snapshot settings at cycle start. Cadence changes take effect at the
next eligible start. Transient DB failures keep the last validated snapshot.
"""
from __future__ import annotations

import copy
import hashlib
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from django.conf import settings as dj_settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

SCHEMA_VERSION = 1

# Keep the customer helper name so existing imports continue to work.
SCHEMA: dict[str, dict[str, Any]] = {}


def is_demo_sku() -> bool:
    if bool(getattr(dj_settings, 'LABVAULT_DEMO_MODE', False)):
        return True
    if _env('LABVAULT_DEMO_MODE').lower() in ('1', 'true', 'yes', 'on'):
        return True
    return False


def _env(name: str, default: str = '') -> str:
    return str(os.environ.get(name, default) or '').strip()


def _worker_mode_fallback() -> str:
    env_mode = (
        getattr(dj_settings, 'WORKER_MODE_ENV', None)
        or _env('LABVAULT_WORKER_MODE')
        or _env('LABVAULT_COLLECTOR_MODE')
        or _env('LABVAULT_HEARTBEAT_MODE')
    ).strip().lower()
    if env_mode in ('idle', 'live'):
        return env_mode
    sku = str(getattr(dj_settings, 'LABVAULT_WORKER_DEFAULT_MODE', '') or '').strip().lower()
    if sku in ('idle', 'live'):
        return sku
    return 'live' if is_demo_sku() else 'idle'


def _collector_interval_default() -> int:
    raw = _env('LABVAULT_COLLECTOR_INTERVAL_SECONDS')
    if raw.isdigit():
        return max(30, min(3600, int(raw)))
    return 300 if is_demo_sku() else 60


def _heartbeat_interval_default() -> int:
    raw = _env('LABVAULT_HEARTBEAT_INTERVAL_SECONDS')
    if raw.isdigit():
        return max(15, min(900, int(raw)))
    return 120


def _metrics_backend() -> str:
    cfg = (dj_settings.DATABASES or {}).get('np_timeseries') or {}
    engine = str(cfg.get('ENGINE') or '')
    return 'postgresql' if 'postgresql' in engine or 'postgres' in engine else 'sqlite'


def _collector_workers_default() -> int:
    return 8 if _metrics_backend() == 'postgresql' else 4


def _collector_workers_max() -> int:
    return 16 if _metrics_backend() == 'postgresql' else 4


def _parse_int_list(raw: str) -> list[int]:
    out: list[int] = []
    for part in raw.replace(';', ',').replace(' ', ',').split(','):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def _parse_str_list(raw: str) -> list[str]:
    return [p.strip() for p in raw.replace(';', ',').split(',') if p.strip()]


SETTING_SPECS: dict[str, dict[str, Any]] = {
    'heartbeat_mode': {
        'type': 'enum', 'choices': ['idle', 'live'], 'default': 'idle',
        'group': 'basic', 'label': 'Heartbeat mode', 'unit': '',
        'service': 'heartbeat', 'reload': 'dynamic', 'risk': 'basic',
        'doctor': True, 'env': ['LABVAULT_HEARTBEAT_MODE', 'LABVAULT_WORKER_MODE'],
        'help': 'idle skips probing; live probes the fleet.',
    },
    'heartbeat_interval_seconds': {
        'type': 'int', 'minimum': 15, 'maximum': 900, 'default': 120,
        'group': 'basic', 'label': 'Heartbeat interval', 'unit': 's',
        'service': 'heartbeat', 'reload': 'next_cycle', 'risk': 'basic',
        'doctor': True, 'env': ['LABVAULT_HEARTBEAT_INTERVAL_SECONDS'],
    },
    'heartbeat_max_workers': {
        'type': 'int', 'minimum': 1, 'maximum': 32, 'default': 12,
        'group': 'capacity', 'label': 'Heartbeat workers', 'unit': '',
        'service': 'heartbeat', 'reload': 'next_cycle', 'risk': 'capacity',
        'doctor': True, 'env': ['LABVAULT_HEARTBEAT_MAX_WORKERS'],
    },
    'heartbeat_port_refresh_per_tick': {
        'type': 'int', 'minimum': 0, 'maximum': 32, 'default': 8,
        'group': 'capacity', 'label': 'Port refresh per tick', 'unit': '',
        'service': 'heartbeat', 'reload': 'dynamic', 'risk': 'capacity',
        'doctor': True, 'env': ['LABVAULT_HEARTBEAT_PORT_REFRESH_PER_TICK'],
    },
    'ixos_probe_budget_seconds': {
        'type': 'int', 'minimum': 3, 'maximum': 60, 'default': 20,
        'group': 'advanced', 'label': 'IxOS probe budget', 'unit': 's',
        'service': 'heartbeat', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': True, 'env': ['LABVAULT_IXOS_PROBE_BUDGET_SECONDS'],
    },
    'auth_lockout_cooldown_seconds': {
        'type': 'int', 'minimum': 60, 'maximum': 900, 'default': 120,
        'group': 'advanced', 'label': 'Auth lockout cooldown', 'unit': 's',
        'service': 'heartbeat', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': False, 'env': ['LABVAULT_AUTH_LOCKOUT_COOLDOWN_SECONDS'],
    },
    'dns_suffixes': {
        'type': 'str_list', 'default': [],
        'group': 'advanced', 'label': 'DNS suffixes', 'unit': '',
        'service': 'heartbeat', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': False, 'env': ['LABVAULT_DNS_SUFFIXES'],
    },
    'rest_health_gate': {
        'type': 'bool', 'default': True, 'readonly': True,
        'group': 'protected', 'label': 'REST health gate', 'unit': '',
        'service': 'heartbeat', 'reload': 'readonly', 'risk': 'protected',
        'doctor': False,
        'help': 'Always on. Inventory status never counts as REST-ready.',
    },
    'collector_mode': {
        'type': 'enum', 'choices': ['idle', 'live'], 'default': 'idle',
        'group': 'basic', 'label': 'Collector mode', 'unit': '',
        'service': 'collector', 'reload': 'dynamic', 'risk': 'basic',
        'doctor': True, 'env': ['LABVAULT_COLLECTOR_MODE', 'LABVAULT_WORKER_MODE'],
    },
    'collector_interval_seconds': {
        'type': 'int', 'minimum': 30, 'maximum': 3600, 'default': 60,
        'group': 'basic', 'label': 'Sampling interval', 'unit': 's',
        'service': 'collector', 'reload': 'next_cycle', 'risk': 'basic',
        'doctor': True, 'env': ['LABVAULT_COLLECTOR_INTERVAL_SECONDS'],
    },
    'collector_max_workers': {
        'type': 'int', 'minimum': 1, 'maximum': 16, 'default': 8,
        'group': 'capacity', 'label': 'Collector workers', 'unit': '',
        'service': 'collector', 'reload': 'next_cycle', 'risk': 'capacity',
        'doctor': True, 'env': ['LABVAULT_COLLECTOR_MAX_WORKERS'],
    },
    'collector_node_timeout_seconds': {
        'type': 'int', 'minimum': 15, 'maximum': 300, 'default': None,
        'group': 'advanced', 'label': 'Node timeout', 'unit': 's',
        'service': 'collector', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': True, 'env': ['LABVAULT_COLLECTOR_NODE_TIMEOUT_SECONDS'],
        'help': 'Unset resolves to min(120, interval // 2), at least 15s.',
    },
    'chassis_metrics_scope': {
        'type': 'enum',
        'choices': ['topologies', 'all_chassis', 'selected_chassis', 'disabled'],
        'default': 'topologies',
        'group': 'basic', 'label': 'Chassis metrics scope', 'unit': '',
        'service': 'collector', 'reload': 'next_cycle', 'risk': 'basic',
        'doctor': True,
    },
    'chassis_metrics_selection': {
        'type': 'int_list', 'default': [],
        'group': 'basic', 'label': 'Selected chassis', 'unit': '',
        'service': 'collector', 'reload': 'next_cycle', 'risk': 'basic',
        'doctor': False,
        'help': 'Used only when scope is selected_chassis. Empty means none.',
    },
    'collector_topologies': {
        'type': 'int_list', 'default': None,
        'group': 'basic', 'label': 'Collector topologies', 'unit': '',
        'service': 'collector', 'reload': 'dynamic', 'risk': 'basic',
        'doctor': False, 'env': ['LABVAULT_COLLECTOR_TOPOLOGY_IDS'],
        'help': 'None means all enabled topologies. Empty explicit list means none.',
    },
    'collector_node_types': {
        'type': 'str_list', 'default': None,
        'group': 'advanced', 'label': 'Collector node types', 'unit': '',
        'service': 'collector', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': False, 'env': ['LABVAULT_COLLECTOR_NODE_TYPES'],
    },
    'keysight_refresh_interval_seconds': {
        'type': 'int', 'minimum': 30, 'maximum': 900, 'default': 120,
        'group': 'capacity', 'label': 'Keysight refresh interval', 'unit': 's',
        'service': 'refresh', 'reload': 'dynamic', 'risk': 'capacity',
        'doctor': True, 'env': ['LABVAULT_KEYSIGHT_REFRESH_INTERVAL_SECONDS'],
    },
    'port_bps_margin': {
        'type': 'float', 'minimum': 1.0, 'maximum': 2.0, 'default': 1.25,
        'group': 'advanced', 'label': 'Port bps margin', 'unit': '',
        'service': 'collector', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': True, 'env': ['LABVAULT_PORT_BPS_MARGIN'],
    },
    'default_chart_bucket': {
        'type': 'enum', 'choices': ['auto', '5m', '15m', '1h'], 'default': 'auto',
        'group': 'basic', 'label': 'Chart bucket', 'unit': '',
        'service': 'presentation', 'reload': 'dynamic', 'risk': 'basic',
        'doctor': False,
        'help': 'Presentation only. Does not increase polling.',
    },
    'retention_mode': {
        'type': 'enum', 'choices': ['days', 'disk', ''], 'default': '',
        'group': 'retention', 'label': 'Retention mode', 'unit': '',
        'service': 'retention', 'reload': 'dynamic', 'risk': 'basic',
        'doctor': False,
        'help': 'Empty preserves deployment 7-day raw / 31-day history cutoffs.',
    },
    'retention_days': {
        'type': 'int', 'minimum': 1, 'maximum': 365, 'default': None,
        'group': 'retention', 'label': 'Retention days', 'unit': 'd',
        'service': 'retention', 'reload': 'dynamic', 'risk': 'basic',
        'doctor': False,
    },
    'retention_disk_budget_gib': {
        'type': 'int', 'minimum': 1, 'maximum': 10240, 'default': None,
        'group': 'retention', 'label': 'Live-data budget', 'unit': 'GiB',
        'service': 'retention', 'reload': 'dynamic', 'risk': 'basic',
        'doctor': False,
    },
    'retention_min_recent_hours': {
        'type': 'int', 'minimum': 1, 'maximum': 168, 'default': 24,
        'group': 'retention', 'label': 'Minimum recent history', 'unit': 'h',
        'service': 'retention', 'reload': 'dynamic', 'risk': 'capacity',
        'doctor': True,
    },
    'retention_low_water_pct': {
        'type': 'int', 'minimum': 70, 'maximum': 95, 'default': 85,
        'group': 'retention', 'label': 'Disk low-water', 'unit': '%',
        'service': 'retention', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': True,
    },
    'retention_check_interval_seconds': {
        'type': 'int', 'minimum': 900, 'maximum': 86400, 'default': 86400,
        'group': 'retention', 'label': 'Retention check interval', 'unit': 's',
        'service': 'retention', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': True, 'env': ['LABVAULT_METRICS_PRUNE_INTERVAL_SECONDS'],
    },
    'retention_batch_rows': {
        'type': 'int', 'minimum': 500, 'maximum': 20000, 'default': 5000,
        'group': 'retention', 'label': 'Retention batch rows', 'unit': '',
        'service': 'retention', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': True, 'env': ['LABVAULT_METRICS_PRUNE_BATCH'],
    },
    'retention_sqlite_incremental_vacuum': {
        'type': 'bool', 'default': False,
        'group': 'retention', 'label': 'SQLite incremental vacuum', 'unit': '',
        'service': 'retention', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': False,
    },
    'doctor_enabled': {
        'type': 'bool', 'default': True,
        'group': 'basic', 'label': 'Capacity Doctor', 'unit': '',
        'service': 'doctor', 'reload': 'dynamic', 'risk': 'basic',
        'doctor': False,
    },
    'capacity_sampler_interval_seconds': {
        'type': 'int', 'minimum': 60, 'maximum': 3600, 'default': 300,
        'group': 'advanced', 'label': 'Capacity sampler interval', 'unit': 's',
        'service': 'sampler', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': False,
    },
    'capacity_snapshot_retention_days': {
        'type': 'int', 'minimum': 7, 'maximum': 180, 'default': 30,
        'group': 'advanced', 'label': 'Capacity snapshot retention', 'unit': 'd',
        'service': 'sampler', 'reload': 'dynamic', 'risk': 'advanced',
        'doctor': False,
    },
    'metrics_volume_reserve': {
        'type': 'int', 'minimum': None, 'maximum': None, 'default': None,
        'group': 'protected', 'label': 'Metrics volume reserve', 'unit': 'GiB',
        'service': 'retention', 'reload': 'readonly', 'risk': 'protected',
        'doctor': False, 'readonly': True,
        'help': 'Computed as max(10 GiB, 15% of filesystem). Unknown when volume headroom is not measured.',
    },
}

for _key, _spec in SETTING_SPECS.items():
    SCHEMA[_key] = {
        'type': _spec['type'],
        'choices': _spec.get('choices'),
        'default': _spec.get('default'),
        'minimum': _spec.get('minimum'),
        'maximum': _spec.get('maximum'),
    }


def _unwrap(value: Any) -> Any:
    if isinstance(value, dict) and 'value' in value and len(value) <= 2:
        return value['value']
    return value


def _coerce(key: str, value: Any) -> Any:
    spec = SETTING_SPECS[key]
    kind = spec['type']
    if value is None:
        return None
    if kind == 'enum':
        val = str(value).strip().lower() if not isinstance(value, str) else value.strip()
        if key in ('heartbeat_mode', 'collector_mode') and val == 'seeded':
            return 'idle'
        return val
    if kind == 'int':
        return int(value)
    if kind == 'float':
        return float(value)
    if kind == 'bool':
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ('1', 'true', 'yes', 'on')
    if kind == 'int_list':
        if value is None:
            return None
        if isinstance(value, (list, tuple)):
            return [int(v) for v in value]
        return _parse_int_list(str(value))
    if kind == 'str_list':
        if value is None:
            return None
        if isinstance(value, (list, tuple)):
            return [str(v).strip() for v in value if str(v).strip()]
        return _parse_str_list(str(value))
    return value


def _deployment_default(key: str) -> Any:
    spec = SETTING_SPECS[key]
    if key in ('heartbeat_mode', 'collector_mode'):
        return _worker_mode_fallback()
    if key == 'collector_interval_seconds':
        return _collector_interval_default()
    if key == 'heartbeat_interval_seconds':
        return _heartbeat_interval_default()
    if key == 'heartbeat_max_workers':
        raw = _env('LABVAULT_HEARTBEAT_MAX_WORKERS', '12')
        try:
            return max(1, min(32, int(raw)))
        except ValueError:
            return 12
    if key == 'heartbeat_port_refresh_per_tick':
        raw = _env('LABVAULT_HEARTBEAT_PORT_REFRESH_PER_TICK', '8')
        try:
            return max(0, min(32, int(raw)))
        except ValueError:
            return 8
    if key == 'collector_max_workers':
        raw = _env('LABVAULT_COLLECTOR_MAX_WORKERS')
        if raw.isdigit():
            return max(1, min(_collector_workers_max(), int(raw)))
        return _collector_workers_default()
    if key == 'collector_topologies':
        raw = _env('LABVAULT_COLLECTOR_TOPOLOGY_IDS')
        return _parse_int_list(raw) if raw else None
    if key == 'collector_node_types':
        raw = _env('LABVAULT_COLLECTOR_NODE_TYPES')
        return _parse_str_list(raw) if raw else None
    if key == 'dns_suffixes':
        return _parse_str_list(_env('LABVAULT_DNS_SUFFIXES'))
    if key == 'port_bps_margin':
        raw = _env('LABVAULT_PORT_BPS_MARGIN', '1.25')
        try:
            return max(1.0, min(2.0, float(raw)))
        except ValueError:
            return 1.25
    if key == 'retention_check_interval_seconds':
        raw = _env('LABVAULT_METRICS_PRUNE_INTERVAL_SECONDS')
        if raw.isdigit():
            return max(900, min(86400, int(raw)))
        return 86400
    if key == 'retention_batch_rows':
        raw = _env('LABVAULT_METRICS_PRUNE_BATCH', '5000')
        try:
            return max(500, min(20000, int(raw)))
        except ValueError:
            return 5000
    if key == 'rest_health_gate':
        return True
    for env_name in spec.get('env') or []:
        raw = _env(env_name)
        if raw == '':
            continue
        try:
            return _coerce(key, raw)
        except (TypeError, ValueError):
            continue
    return copy.deepcopy(spec.get('default'))


def _load_overrides() -> dict[str, Any]:
    from connect.models import RuntimeSetting

    rows = {}
    for row in RuntimeSetting.objects.all():
        rows[row.key] = _unwrap(row.value_json)
    return rows


def _load_prefs():
    from connect.models import LabvaultGlobalPrefs

    prefs, _ = LabvaultGlobalPrefs.objects.get_or_create(singleton_key='default')
    return prefs


def validate_value(key: str, value: Any) -> Any:
    if key not in SETTING_SPECS:
        raise ValidationError({key: 'unknown setting'})
    spec = SETTING_SPECS[key]
    if spec.get('readonly'):
        return _deployment_default(key)
    coerced = _coerce(key, value)
    kind = spec['type']
    if coerced is None and spec.get('default') is None:
        return None
    if kind == 'enum':
        choices = spec.get('choices') or []
        if coerced not in choices:
            raise ValidationError({key: f'must be one of {choices}'})
    if kind in ('int', 'float') and coerced is not None:
        if spec.get('minimum') is not None and coerced < spec['minimum']:
            raise ValidationError({key: f'minimum is {spec["minimum"]}'})
        if spec.get('maximum') is not None and coerced > spec['maximum']:
            raise ValidationError({key: f'maximum is {spec["maximum"]}'})
    if kind == 'int' and key == 'collector_max_workers' and coerced is not None:
        cap = _collector_workers_max()
        if coerced > cap:
            raise ValidationError({key: f'maximum for this metrics backend is {cap}'})
    return coerced


def validate_candidate(values: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    errors: dict[str, str] = {}
    warnings: list[str] = []
    cleaned: dict[str, Any] = {}
    for key, spec in SETTING_SPECS.items():
        if key in values:
            try:
                cleaned[key] = validate_value(key, values[key])
            except ValidationError as exc:
                errors[key] = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
        else:
            cleaned[key] = values.get(key, _deployment_default(key) if key not in values else None)
    # Cross-field: probe budget vs heartbeat interval.
    hb_int = int(cleaned.get('heartbeat_interval_seconds') or _heartbeat_interval_default())
    probe = int(cleaned.get('ixos_probe_budget_seconds') or 20)
    if probe >= hb_int:
        errors['ixos_probe_budget_seconds'] = 'probe budget must stay below the heartbeat interval'
    col_int = int(cleaned.get('collector_interval_seconds') or _collector_interval_default())
    timeout = cleaned.get('collector_node_timeout_seconds')
    if timeout is None:
        timeout = max(15, min(120, col_int // 2))
        cleaned['collector_node_timeout_seconds'] = timeout
    if int(timeout) >= col_int:
        errors['collector_node_timeout_seconds'] = 'node timeout must leave cycle headroom'
    low = int(cleaned.get('retention_low_water_pct') or 85)
    if low >= 100:
        errors['retention_low_water_pct'] = 'low water must be below high water (100%)'
    mode = cleaned.get('retention_mode') or ''
    days = cleaned.get('retention_days')
    budget = cleaned.get('retention_disk_budget_gib')
    if mode == 'days':
        if days is None:
            errors['retention_days'] = 'required in days mode'
        if budget is not None:
            errors['retention_disk_budget_gib'] = 'must be empty in days mode'
    elif mode == 'disk':
        if budget is None:
            errors['retention_disk_budget_gib'] = 'required in disk mode'
        if days is not None:
            errors['retention_days'] = 'must be empty in disk mode'
    elif mode not in ('', None):
        errors['retention_mode'] = 'must be days, disk, or empty (deployment defaults)'
    if errors:
        raise ValidationError(errors)
    if cleaned.get('chassis_metrics_scope') == 'all_chassis':
        warnings.append('Widening scope to all chassis increases API load and rows/day.')
    return cleaned, warnings


@dataclass
class ResolvedSetting:
    key: str
    effective_value: Any
    stored_value: Any
    deployment_default: Any
    source: str
    version: int = 0
    spec: dict = field(default_factory=dict)


@dataclass
class SettingsSnapshot:
    revision: int
    values: dict[str, Any]
    sources: dict[str, str]
    captured_at: float
    stale: bool = False


_SNAPSHOT_LOCK = threading.Lock()
_LAST_SNAPSHOT: Optional[SettingsSnapshot] = None


def clear_snapshot() -> None:
    """Drop the process-local settings snapshot (tests and explicit reloads)."""
    global _LAST_SNAPSHOT
    with _SNAPSHOT_LOCK:
        _LAST_SNAPSHOT = None


def current_revision() -> int:
    try:
        prefs = _load_prefs()
        return int(prefs.config_revision or 1)
    except Exception:
        return 1


def resolve_all(*, allow_stale: bool = True) -> SettingsSnapshot:
    global _LAST_SNAPSHOT
    try:
        overrides = _load_overrides()
        prefs = _load_prefs()
        values: dict[str, Any] = {}
        sources: dict[str, str] = {}
        for key, spec in SETTING_SPECS.items():
            deploy = _deployment_default(key)
            stored = overrides.get(key, None) if key in overrides else None
            if key == 'retention_mode':
                stored = prefs.retention_mode or None
                deploy = ''
            elif key == 'retention_days':
                stored = prefs.retention_days
                deploy = None
            elif key == 'retention_disk_budget_gib':
                stored = prefs.retention_disk_budget_gib
                deploy = None
            elif key == 'retention_min_recent_hours':
                stored = prefs.retention_min_recent_hours
                deploy = 24
            elif key == 'retention_low_water_pct':
                stored = prefs.retention_low_water_pct
                deploy = 85
            elif key == 'rest_health_gate':
                stored = True
                deploy = True
            if spec.get('readonly'):
                if key == 'rest_health_gate':
                    values[key] = True
                elif key == 'metrics_volume_reserve':
                    try:
                        from connect.np_timeseries_retention import metrics_reserve_bytes, volume_headroom_bytes
                        _headroom, method = volume_headroom_bytes()
                        values[key] = None if method == 'unknown' else round(metrics_reserve_bytes() / (1024 ** 3), 1)
                    except Exception:
                        values[key] = None
                else:
                    values[key] = deploy
                sources[key] = 'protected'
                continue
            if stored is not None and not (key in ('retention_mode',) and stored == ''):
                try:
                    values[key] = validate_value(key, stored)
                    sources[key] = 'override'
                    continue
                except ValidationError:
                    pass
            values[key] = deploy
            sources[key] = 'deployment'
        # Unset collector timeout resolves from interval.
        if values.get('collector_node_timeout_seconds') is None:
            interval = int(values.get('collector_interval_seconds') or 60)
            values['collector_node_timeout_seconds'] = max(15, min(120, interval // 2))
            if sources.get('collector_node_timeout_seconds') != 'override':
                sources['collector_node_timeout_seconds'] = 'derived'
        if values.get('retention_mode') in ('', None):
            sources['retention_mode'] = 'deployment'
            sources.setdefault('retention_days', 'deployment')
            sources.setdefault('retention_disk_budget_gib', 'deployment')
        if sources.get('retention_check_interval_seconds') != 'override':
            if values.get('retention_mode') == 'disk' and not _env('LABVAULT_METRICS_PRUNE_INTERVAL_SECONDS'):
                values['retention_check_interval_seconds'] = 3600
        snap = SettingsSnapshot(
            revision=int(prefs.config_revision or 1),
            values=values,
            sources=sources,
            captured_at=time.monotonic(),
        )
        with _SNAPSHOT_LOCK:
            _LAST_SNAPSHOT = snap
        return snap
    except Exception:
        with _SNAPSHOT_LOCK:
            if allow_stale and _LAST_SNAPSHOT is not None:
                stale = copy.copy(_LAST_SNAPSHOT)
                stale.stale = True
                return stale
        raise


def get_setting(key: str) -> Any:
    """Public helper used by workers. Prefer override, else deployment, else SKU default."""
    if key not in SETTING_SPECS:
        return None
    snap = resolve_all()
    return snap.values.get(key)


def set_setting(key: str, value: Any, *, user=None, reason: str = '', source: str = 'api') -> Any:
    """Compatibility helper for single-key writes used by dataset import."""
    result = save_settings({key: value}, expected_revision=current_revision(), user=user, reason=reason, source=source)
    return result['values'].get(key)


def metrics_writes_paused() -> bool:
    try:
        return bool(_load_prefs().metrics_writes_paused)
    except Exception:
        return False


def save_settings(
    changes: dict[str, Any],
    *,
    reset_keys: Optional[list[str]] = None,
    expected_revision: int,
    user=None,
    reason: str = '',
    source: str = 'ui',
    correlation_id: str = '',
) -> dict[str, Any]:
    from connect.models import LabvaultGlobalPrefs, RuntimeSetting, RuntimeSettingAudit

    reset_keys = list(reset_keys or [])
    with transaction.atomic():
        prefs = LabvaultGlobalPrefs.objects.select_for_update().get_or_create(
            singleton_key='default',
        )[0]
        if int(prefs.config_revision or 1) != int(expected_revision):
            from django.db import IntegrityError  # noqa: F401
            err = ValidationError({'expected_revision': 'stale revision'})
            err.code = 'stale_revision'
            raise err
        current = resolve_all(allow_stale=False)
        candidate = dict(current.values)
        for key in reset_keys:
            if key in SETTING_SPECS and not SETTING_SPECS[key].get('readonly'):
                candidate[key] = _deployment_default(key)
                if key in (
                    'retention_mode', 'retention_days', 'retention_disk_budget_gib',
                    'retention_min_recent_hours', 'retention_low_water_pct',
                ):
                    if key == 'retention_mode':
                        candidate[key] = ''
                    elif key in ('retention_days', 'retention_disk_budget_gib'):
                        candidate[key] = None
                    elif key == 'retention_min_recent_hours':
                        candidate[key] = 24
                    elif key == 'retention_low_water_pct':
                        candidate[key] = 85
        for key, value in (changes or {}).items():
            if key not in SETTING_SPECS:
                raise ValidationError({key: 'unknown setting'})
            if SETTING_SPECS[key].get('readonly'):
                continue
            candidate[key] = value
        cleaned, warnings = validate_candidate(candidate)
        if cleaned.get('chassis_metrics_selection'):
            from connect.models import KeysightChassis
            alive = set(
                KeysightChassis.objects.filter(
                    pk__in=cleaned['chassis_metrics_selection']
                ).exclude(status='maintenance').values_list('pk', flat=True)
            )
            cleaned['chassis_metrics_selection'] = [
                i for i in cleaned['chassis_metrics_selection'] if i in alive
            ]
        audits = []
        for key, spec in SETTING_SPECS.items():
            if spec.get('readonly'):
                continue
            if key in (
                'retention_mode', 'retention_days', 'retention_disk_budget_gib',
                'retention_min_recent_hours', 'retention_low_water_pct',
            ):
                continue
            new_val = cleaned.get(key)
            resetting = key in reset_keys
            if resetting:
                RuntimeSetting.objects.filter(key=key).delete()
                audits.append(RuntimeSettingAudit(
                    key=key, old_value_json={'value': current.values.get(key)},
                    new_value_json=None, actor=user, source=source, reason=reason,
                    correlation_id=correlation_id, result='reset',
                    config_revision=int(prefs.config_revision or 1) + 1,
                ))
                continue
            if key not in (changes or {}) and key not in reset_keys:
                continue
            row, _ = RuntimeSetting.objects.get_or_create(
                key=key, defaults={'value_json': {'value': new_val}},
            )
            old = _unwrap(row.value_json)
            row.value_json = {'value': new_val}
            row.version = int(row.version or 1) + 1
            row.updated_by = user
            row.save(update_fields=['value_json', 'version', 'updated_by', 'updated_at'])
            audits.append(RuntimeSettingAudit(
                key=key, old_value_json={'value': old},
                new_value_json={'value': new_val}, actor=user, source=source,
                reason=reason, correlation_id=correlation_id, result='saved',
                config_revision=int(prefs.config_revision or 1) + 1,
            ))
        prefs.retention_mode = cleaned.get('retention_mode') or ''
        prefs.retention_days = cleaned.get('retention_days')
        prefs.retention_disk_budget_gib = cleaned.get('retention_disk_budget_gib')
        prefs.retention_min_recent_hours = int(cleaned.get('retention_min_recent_hours') or 24)
        prefs.retention_low_water_pct = int(cleaned.get('retention_low_water_pct') or 85)
        prefs.config_revision = int(prefs.config_revision or 1) + 1
        prefs.updated_by = user
        prefs.save(update_fields=[
            'retention_mode', 'retention_days', 'retention_disk_budget_gib',
            'retention_min_recent_hours', 'retention_low_water_pct',
            'config_revision', 'updated_by', 'updated_at',
        ])
        RuntimeSettingAudit.objects.bulk_create(audits)
        snap = resolve_all(allow_stale=False)
        return {
            'revision': snap.revision,
            'values': snap.values,
            'sources': snap.sources,
            'warnings': warnings,
            'audit_count': len(audits),
        }


def wait_for_next_cycle(interval_seconds: int, *, started_at: float, revision: int) -> int:
    """Sleep until the next eligible start. Skip missed starts. Recheck revision every 5s."""
    deadline = started_at + max(1, int(interval_seconds))
    while True:
        now = time.monotonic()
        if now >= deadline:
            return resolve_all().revision
        remaining = deadline - now
        time.sleep(min(5.0, remaining))
        snap = resolve_all()
        if snap.revision != revision:
            return snap.revision
        new_interval = int(snap.values.get('collector_interval_seconds') or interval_seconds)
        # Heartbeat/collector/retention all pass their own interval; a shorter
        # configured wait takes effect without a catch-up burst.
        if int(new_interval) < int(interval_seconds):
            shorter = started_at + max(1, int(new_interval))
            if time.monotonic() >= shorter:
                return snap.revision


def credential_revision(username: str, password: str) -> str:
    blob = f'{username or ""}\0{password or ""}'.encode('utf-8')
    return hashlib.sha256(blob).hexdigest()[:16]


def field_payload(snap: Optional[SettingsSnapshot] = None) -> list[dict[str, Any]]:
    snap = snap or resolve_all()
    out = []
    for key, spec in SETTING_SPECS.items():
        out.append({
            'key': key,
            'label': spec.get('label') or key,
            'group': spec.get('group'),
            'type': spec.get('type'),
            'unit': spec.get('unit') or '',
            'help': spec.get('help') or '',
            'choices': spec.get('choices'),
            'minimum': spec.get('minimum'),
            'maximum': spec.get('maximum'),
            'default': _deployment_default(key),
            'effective_value': snap.values.get(key),
            'stored_value': snap.values.get(key) if snap.sources.get(key) == 'override' else None,
            'deployment_default': _deployment_default(key),
            'source': snap.sources.get(key),
            'service': spec.get('service'),
            'reload': spec.get('reload'),
            'risk': spec.get('risk'),
            'readonly': bool(spec.get('readonly')),
            'doctor_eligible': bool(spec.get('doctor')),
        })
    return out


def estimate_impact(values: dict[str, Any]) -> dict[str, Any]:
    from connect.models import KeysightChassis, LabTopologyNode

    chassis_count = KeysightChassis.objects.exclude(status='maintenance').count()
    scope = values.get('chassis_metrics_scope') or 'topologies'
    if scope == 'disabled':
        target = 0
        reason = 'scope_disabled'
    elif scope == 'all_chassis':
        target = chassis_count
        reason = ''
    elif scope == 'selected_chassis':
        ids = set(int(x) for x in (values.get('chassis_metrics_selection') or []))
        target = KeysightChassis.objects.filter(pk__in=ids).exclude(status='maintenance').count()
        reason = 'not_selected' if target == 0 else ''
    else:
        node_ids = LabTopologyNode.objects.filter(node_type='chassis').values_list('extra', flat=True)
        cids = set()
        for extra in node_ids:
            try:
                cids.add(int((extra or {}).get('chassis_id')))
            except (TypeError, ValueError):
                continue
        target = KeysightChassis.objects.filter(pk__in=cids).exclude(status='maintenance').count()
        reason = 'not_in_selected_topologies' if target == 0 else ''
    interval = max(30, int(values.get('collector_interval_seconds') or 60))
    ports_guess = target * 16
    rows_per_cycle = ports_guess * 4
    cycles_per_day = 86400 / interval
    rows_day = int(rows_per_cycle * cycles_per_day)
    bytes_day = rows_day * 80
    api_per_min = round((target * 2) * (60 / interval), 2)
    workers = max(1, int(values.get('collector_max_workers') or 4))
    timeout = int(values.get('collector_node_timeout_seconds') or max(15, min(120, interval // 2)))
    est_cycle = min(interval, max(1.0, (target / workers) * min(8.0, timeout)))
    return {
        'chassis_count': chassis_count,
        'target_chassis': target,
        'estimated_ports': ports_guess,
        'api_calls_per_minute': api_per_min,
        'rows_per_day': rows_day,
        'bytes_per_day': bytes_day,
        'estimated_cycle_seconds': round(est_cycle, 2),
        'cycle_headroom_ok': est_cycle < 0.7 * interval,
        'uncovered_reason': reason,
        'refresh_minutes': round(
            (chassis_count / max(1, int(values.get('heartbeat_port_refresh_per_tick') or 8)))
            * (int(values.get('heartbeat_interval_seconds') or 120) / 60.0),
            2,
        ),
    }
