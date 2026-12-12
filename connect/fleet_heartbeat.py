"""Fleet heartbeat store + probe helpers for the on-caller fleet APIs.

Seeded mode advances synthetic heartbeats without contacting hardware.
Live mode probes ICMP/TCP livelihood then Keysight drivers for health.

Two independent switches decide what a tick does:

* :func:`heartbeat_mode` — ``idle`` | ``live`` from the ``heartbeat_mode``
  ``RuntimeSetting`` (fallback ``LABVAULT_WORKER_MODE``, default ``idle``).
  ``idle`` makes :func:`run_heartbeat_tick` a no-op.
* :func:`seeded_mode` — ``LABVAULT_HEARTBEAT_MODE`` in ``seeded`` /
  ``synthetic`` / ``demo`` selects synthetic rows; unset / empty / ``live``
  means real probes.

Store: one dict in the Django file cache under ``fleet_heartbeat:v1`` (TTL
24 h) shaped ``{'updated_at', 'interval_seconds', 'mode', 'chassis':
{'<id>': entry}}``. ``fleet_heartbeat_payload`` classifies each entry into
``heartbeat_ok`` / ``halt_suspect`` / ``halt_reason`` at read time.

Live ticks also refresh ``keysight:chassis_data:<id>`` ports for a small
round-robin budget of API-healthy chassis (cursor key
``fleet_heartbeat:port_refresh_cursor``).

Run by ``manage.py run_fleet_heartbeat`` (loop, or ``--once``); ticks are
serialised across processes with an ``fcntl`` lock (``LABVAULT_HEARTBEAT_LOCK``).
"""
from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from typing import Any

from django.utils import timezone

from connect.cache_utils import cache_get, cache_set

logger = logging.getLogger(__name__)

HEARTBEAT_CACHE_KEY = 'fleet_heartbeat:v1'
HEARTBEAT_CACHE_TTL = 86400


def heartbeat_mode() -> str:
    """``'live'`` or ``'idle'`` from runtime settings; anything else is ``'idle'``."""
    try:
        from connect.runtime_settings import get_setting
        mode = str(get_setting('heartbeat_mode') or 'idle').strip().lower()
    except Exception:
        mode = (os.environ.get('LABVAULT_HEARTBEAT_MODE') or 'idle').strip().lower()
    return mode if mode in ('idle', 'live') else 'idle'


def heartbeat_interval_seconds() -> int:
    """Seconds between live ticks from the typed registry."""
    try:
        from connect.runtime_settings import get_setting
        return max(15, min(900, int(get_setting('heartbeat_interval_seconds') or 120)))
    except Exception:
        try:
            return max(15, int(os.environ.get('LABVAULT_HEARTBEAT_INTERVAL_SECONDS', '120')))
        except (TypeError, ValueError):
            return 120


def seeded_mode() -> bool:
    """Return True only when explicitly configured for theater/synthetic heartbeats.

    Default is live real telemetry (empty/unset/live → not seeded).
    """
    raw = (os.environ.get('LABVAULT_HEARTBEAT_MODE') or 'live').strip().lower()
    return raw in ('seeded', 'synthetic', 'demo')


def heartbeat_workers() -> int:
    """Probe thread-pool size from the typed registry (1–32, default 12)."""
    try:
        from connect.runtime_settings import get_setting
        return max(1, min(32, int(get_setting('heartbeat_max_workers') or 12)))
    except Exception:
        try:
            return max(1, min(32, int(os.environ.get('LABVAULT_HEARTBEAT_MAX_WORKERS', '12'))))
        except (TypeError, ValueError):
            return 12


def _empty_store() -> dict[str, Any]:
    return {
        'updated_at': timezone.now().isoformat(),
        'interval_seconds': heartbeat_interval_seconds(),
        'mode': 'seeded' if seeded_mode() else heartbeat_mode(),
        'chassis': {},
    }


def load_store() -> dict[str, Any]:
    """Return the cached heartbeat store, or a fresh empty one."""
    store = cache_get(HEARTBEAT_CACHE_KEY)
    if isinstance(store, dict) and isinstance(store.get('chassis'), dict):
        return store
    return _empty_store()


def save_store(store: dict[str, Any]) -> None:
    """Stamp ``updated_at`` / interval / mode and write the store to the cache."""
    store['updated_at'] = timezone.now().isoformat()
    store['interval_seconds'] = heartbeat_interval_seconds()
    store['mode'] = 'seeded' if seeded_mode() else heartbeat_mode()
    cache_set(HEARTBEAT_CACHE_KEY, store, HEARTBEAT_CACHE_TTL)


def _classify(entry: dict[str, Any], interval: int, now) -> dict[str, Any]:
    """Derive ``heartbeat_ok`` / ``halt_suspect`` / ``halt_reason`` from entry age.

    ok: last probe ok and age ≤ max(3×interval, 180 s). Halt reasons:
    ``no_heartbeat``, the probe's own reason (``probe_failed`` default), or
    ``missed_heartbeat`` when age > max(6×interval, 360 s).
    """
    last_raw = entry.get('last_heartbeat_at')
    age = None
    if last_raw:
        from django.utils.dateparse import parse_datetime
        last = parse_datetime(last_raw) if isinstance(last_raw, str) else last_raw
        if last is not None:
            if timezone.is_naive(last):
                last = timezone.make_aware(last)
            age = max(0.0, (now - last).total_seconds())
    probe_ok = bool(entry.get('last_probe_ok', False))
    # Live ticks can take > interval on large fleets; allow a wider freshness window.
    max_age = max(3 * interval, 180)
    heartbeat_ok = bool(probe_ok and age is not None and age <= max_age)
    halt_suspect = False
    halt_reason = ''
    if age is None:
        halt_suspect = True
        halt_reason = 'no_heartbeat'
    elif not probe_ok:
        halt_suspect = True
        halt_reason = entry.get('halt_reason') or 'probe_failed'
    elif age > max(6 * interval, 360):
        halt_suspect = True
        halt_reason = 'missed_heartbeat'
    out = dict(entry)
    out['heartbeat_age_s'] = round(age, 2) if age is not None else None
    out['heartbeat_ok'] = heartbeat_ok
    out['halt_suspect'] = halt_suspect
    out['halt_reason'] = halt_reason if halt_suspect else ''
    out['inventory_status'] = entry.get('inventory_status') or entry.get('status') or ''
    out['operational_status'] = operational_status_for(out)
    return out


def operational_status_for(entry: dict | None) -> str:
    """Current REST/auth truth. Never copies inventory ``online`` onto a failed probe."""
    if not isinstance(entry, dict) or not entry:
        return 'unknown'
    probe = str(entry.get('api_probe') or '')
    if probe in ('lockout', 'auth_failed', 'rest_failed', 'unreachable'):
        return probe
    if entry.get('heartbeat_ok') and (entry.get('rest_ok') or probe in ('ok', 'seeded')):
        return 'online'
    if entry.get('halt_reason') == 'missed_heartbeat' or (
        probe in ('ok', 'seeded') and not entry.get('heartbeat_ok')
    ):
        return 'stale'
    if entry.get('reach_ok') and not entry.get('rest_ok'):
        return probe or 'rest_failed'
    return probe or 'unknown'


def fleet_heartbeat_payload() -> dict[str, Any]:
    """JSON body for ``/api/fleet/heartbeat.json``: classified rows plus counts.

    Pure cache read; never probes hardware.
    """
    store = load_store()
    interval = int(store.get('interval_seconds') or heartbeat_interval_seconds())
    now = timezone.now()
    chassis_out = []
    for cid, entry in sorted(store.get('chassis', {}).items(), key=lambda x: str(x[0])):
        if not isinstance(entry, dict):
            continue
        row = _classify(entry, interval, now)
        row['chassis_id'] = int(cid) if str(cid).isdigit() else cid
        chassis_out.append(row)
    return {
        'ok': True,
        'source': 'labvault_fleet_heartbeat',
        'mode': 'seeded' if seeded_mode() else heartbeat_mode(),
        'interval_seconds': interval,
        'updated_at': store.get('updated_at'),
        'generated_at': now.isoformat(),
        'chassis': chassis_out,
        'counts': {
            'total': len(chassis_out),
            'heartbeat_ok': sum(1 for c in chassis_out if c.get('heartbeat_ok')),
            'halt_suspect': sum(1 for c in chassis_out if c.get('halt_suspect')),
            'icmp_ok': sum(1 for c in chassis_out if c.get('icmp')),
            'api_ok': sum(1 for c in chassis_out if c.get('api_probe') == 'ok'),
            'operational_online': sum(1 for c in chassis_out if c.get('operational_status') == 'online'),
        },
    }


def rest_health_gate_enabled() -> bool:
    """REST gating is non-disableable. TCP reachability is never live-ready alone."""
    return True


def chassis_rest_ready(hb: dict | None, *, inventory_online: bool = False) -> bool:
    """True only when a fresh probe actually completed IxOS/KCOS REST.

    With the gate on, a missing heartbeat is not live-ready even if the
    inventory row still says ``online``. With the gate off, the previous
    ``heartbeat_ok`` (or inventory status) decision is restored.
    """
    if not rest_health_gate_enabled():
        if isinstance(hb, dict) and hb:
            return bool(hb.get('heartbeat_ok'))
        return bool(inventory_online)
    if not isinstance(hb, dict) or not hb:
        return False
    if not hb.get('heartbeat_ok'):
        return False
    if hb.get('api_probe') == 'seeded':
        return True
    if 'rest_ok' in hb:
        return bool(hb.get('rest_ok'))
    return hb.get('api_probe') == 'ok'


def live_uptime_pct(hb: dict | None, *, has_snapshots: bool) -> float:
    """Live SLA tier: 100 REST-ready, 80 stale-but-ok, 50 reachability only, else snapshots or 0.

    TCP-up / REST-down is the 50 tier, not 100.
    """
    row = hb if isinstance(hb, dict) else {}
    if chassis_rest_ready(row) and not row.get('halt_suspect'):
        return 100.0
    if row.get('heartbeat_ok') and row.get('halt_suspect'):
        return 80.0
    if row.get('icmp') or row.get('open_ports'):
        return 50.0
    if has_snapshots:
        return 100.0
    return 0.0


def upsert_chassis_heartbeat(chassis_id: int, **fields) -> dict[str, Any]:
    """Merge ``fields`` into one chassis entry (read-modify-write of the whole store)."""
    fields.pop('_driver', None)
    store = load_store()
    key = str(chassis_id)
    entry = dict(store.get('chassis', {}).get(key) or {})
    entry.update(fields)
    if 'last_heartbeat_at' not in fields:
        entry['last_heartbeat_at'] = timezone.now().isoformat()
    store.setdefault('chassis', {})[key] = entry
    save_store(store)
    return entry


def _refresh_ports_cache(chassis, driver) -> None:
    """Best-effort port inventory refresh for fleet telemetry/ownership APIs.

    Writes the same cache key as keysight_views._set_cached without importing
    that module (keeps the heartbeat worker import-light).
    """
    try:
        if not hasattr(driver, 'get_ports'):
            return
        result = driver.get_ports()
        if not result or not getattr(result, 'success', False):
            return
        ports = result.data if isinstance(result.data, list) else []
        key = f'keysight:chassis_data:{chassis.pk}'
        cached = cache_get(key) or {}
        if not isinstance(cached, dict):
            cached = {}
        cached['ports'] = ports
        cached['total_ports'] = len(ports)
        cached['ports_up'] = sum(1 for p in ports if p.get('link_state') == 'up')
        cached['ports_free'] = sum(1 for p in ports if p.get('owner', 'Free') == 'Free')
        cached['hostname'] = chassis.hostname or cached.get('hostname') or ''
        cached['chassis_type'] = chassis.chassis_type
        cached['status'] = 'online'
        from connect.keysight_port_cache import cache_has_live_ixos_cards, cards_from_cached_ports
        if not cache_has_live_ixos_cards(cached):
            cached['cards'] = cards_from_cached_ports(ports)
            cached['_cards_from_ports'] = True
        cached['_cached_at'] = time.time()
        cache_set(key, cached, 600)
    except Exception as exc:
        logger.debug('port cache refresh failed chassis=%s: %s', getattr(chassis, 'pk', '?'), exc)


def _port_refresh_budget() -> int:
    """How many API-ok chassis get a get_ports() refresh each tick (round-robin)."""
    try:
        return max(0, min(32, int(os.environ.get('LABVAULT_HEARTBEAT_PORT_REFRESH_PER_TICK', '8'))))
    except (TypeError, ValueError):
        return 8


def probe_chassis_live(chassis) -> dict[str, Any]:
    """Probe a KeysightChassis for fleet heartbeat.

    Reachability (ICMP/TCP) and REST health are separate. ``last_probe_ok`` is
    set only after a successful driver probe (IxOS: session plus ``/chassis``).
    TCP-up / REST-down stays ``last_probe_ok`` false unless
    ``LABVAULT_REST_HEALTH_GATE=0``. The successful driver is returned on
    ``_driver`` for the port-cache refresh and is not written to the store.
    """
    from connect.keysight_drivers import KCOS_TYPES, get_driver, probe_ixos_bounded
    from connect.reachability import expand_probe_hosts, probe_hosts

    t0 = time.monotonic()
    try:
        from connect.runtime_settings import get_setting
        budget = float(get_setting('ixos_probe_budget_seconds') or 20)
    except Exception:
        try:
            budget = float(os.environ.get('LABVAULT_IXOS_PROBE_BUDGET_S', '20'))
        except (TypeError, ValueError):
            budget = 20.0
    deadline = time.monotonic() + max(1.0, budget)
    entry: dict[str, Any] = {
        'hostname': chassis.hostname or chassis.ip_address,
        'ip_address': chassis.ip_address,
        'chassis_type': chassis.chassis_type,
        'status': chassis.status,
        'inventory_status': chassis.status,
        'team_tags': getattr(chassis, 'team_tags', '') or '',
        'hardware_error_reported': bool(getattr(chassis, 'hardware_error_reported', False)),
        'cpu_pct': None,
        'mem_pct': None,
        'last_probe_ok': False,
        'probe_latency_ms': None,
        'halt_reason': '',
        'icmp': False,
        'open_ports': [],
        'api_probe': '',
        'reachability_host': '',
        'rest_ok': False,
        'reach_ok': False,
        'auth_state': '',
    }

    reach = probe_hosts(
        expand_probe_hosts(getattr(chassis, 'hostname', '') or '', chassis.ip_address or ''),
        (22, 443, 80),
        try_icmp=True,
        timeout_s=2.0,
    )
    entry['icmp'] = bool(reach.get('icmp'))
    entry['open_ports'] = list(reach.get('open_ports') or [])
    entry['reachability_host'] = reach.get('host') or ''
    entry['reach_ok'] = bool(reach.get('alive'))

    driver = None
    probe = 'unreachable'
    try:
        if (chassis.chassis_type or '') in KCOS_TYPES:
            driver = get_driver(chassis)
            probe = driver.probe() if hasattr(driver, 'probe') else 'ok'
        else:
            driver, probe = probe_ixos_bounded(chassis, deadline)
        entry['probe_latency_ms'] = round((time.monotonic() - t0) * 1000, 1)
        entry['api_probe'] = probe
        entry['auth_state'] = probe if probe in ('auth_failed', 'lockout') else ''
        if probe == 'ok':
            health = driver.get_health() if driver is not None and hasattr(driver, 'get_health') else None
            if health and getattr(health, 'success', False) and isinstance(health.data, dict):
                h = health.data
                entry['cpu_pct'] = h.get('cpu_utilization')
                mem_used = float(h.get('memory_used') or 0)
                mem_total = float(h.get('memory_total') or 0)
                if mem_total > 0:
                    entry['mem_pct'] = round(mem_used / mem_total * 100.0, 2)
            entry['last_probe_ok'] = True
            entry['rest_ok'] = True
            entry['auth_state'] = 'ok'
            entry['status'] = 'online'
            entry['_driver'] = driver
            return entry
        if reach.get('alive') and not rest_health_gate_enabled():
            entry['last_probe_ok'] = True
            entry['status'] = 'online'
            entry['halt_reason'] = ''
            return entry
        entry['last_probe_ok'] = False
        entry['rest_ok'] = False
        entry['halt_reason'] = f'probe_{probe}'
        return entry
    except Exception as exc:
        entry['probe_latency_ms'] = round((time.monotonic() - t0) * 1000, 1)
        entry['api_probe'] = f'exception:{type(exc).__name__}'
        entry['rest_ok'] = False
        if reach.get('alive') and not rest_health_gate_enabled():
            entry['last_probe_ok'] = True
            entry['status'] = 'online'
            return entry
        entry['halt_reason'] = f'exception:{type(exc).__name__}'
        logger.debug('heartbeat probe failed chassis=%s: %s', chassis.pk, exc)
    return entry


def tick_seeded(chassis_qs) -> int:
    """Advance synthetic heartbeats for all chassis in queryset."""
    import random

    n = 0
    now = timezone.now()
    for ch in chassis_qs:
        force_fail = (ch.pk % 17 == 0) and (int(now.timestamp()) // 60) % 7 == 0
        entry = {
            'hostname': ch.hostname or ch.ip_address,
            'ip_address': ch.ip_address,
            'chassis_type': ch.chassis_type,
            'status': 'offline' if force_fail else (ch.status or 'online'),
            'team_tags': getattr(ch, 'team_tags', '') or '',
            'hardware_error_reported': bool(getattr(ch, 'hardware_error_reported', False)),
            'cpu_pct': None if force_fail else round(random.uniform(8, 55), 2),
            'mem_pct': None if force_fail else round(random.uniform(20, 70), 2),
            'last_probe_ok': not force_fail,
            'probe_latency_ms': None if force_fail else round(random.uniform(12, 180), 1),
            'halt_reason': 'simulated_api_stall' if force_fail else '',
            'last_heartbeat_at': (now - timedelta(seconds=40 if force_fail else 0)).isoformat(),
            'source': 'seeded',
            'icmp': False,
            'open_ports': [],
            'api_probe': 'seeded',
            'rest_ok': not force_fail,
            'reach_ok': not force_fail,
        }
        upsert_chassis_heartbeat(ch.pk, **entry)
        n += 1
    return n


def tick_live(chassis_qs) -> int:
    """Probe chassis concurrently and publish each healthy row as it finishes.

    Unfinished chassis keep their previous ``last_heartbeat_at`` (they are not
    stamped fresh). The thread pool is not given a timeout that abandons I/O;
    each IxOS probe carries its own wall-clock budget. Port-cache refresh reuses
    the driver that just succeeded and runs after that chassis is published.
    """
    chassis_list = list(chassis_qs)
    if not chassis_list:
        return 0

    wanted = {str(ch.pk) for ch in chassis_list}
    store = load_store()
    chassis_map = {
        str(k): v for k, v in (store.get('chassis') or {}).items()
        if str(k) in wanted and isinstance(v, dict)
    }
    store['chassis'] = chassis_map
    save_store(store)
    drivers: dict[int, Any] = {}
    completed = 0

    def _one(ch):
        fields = probe_chassis_live(ch)
        driver = fields.pop('_driver', None)
        fields['source'] = 'live'
        fields['last_heartbeat_at'] = timezone.now().isoformat()
        return ch.pk, fields, driver

    workers = min(heartbeat_workers(), max(1, len(chassis_list)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_one, ch) for ch in chassis_list]
        for fut in as_completed(futures):
            try:
                cid, fields, driver = fut.result()
            except Exception as exc:
                logger.warning('live heartbeat worker failed: %s', exc)
                continue
            chassis_map[str(cid)] = fields
            if driver is not None and fields.get('api_probe') == 'ok':
                drivers[int(cid)] = driver
            store['chassis'] = chassis_map
            save_store(store)
            completed += 1

    # Round-robin port cache refresh reuses the driver from the probe above.
    budget = _port_refresh_budget()
    if budget > 0 and drivers:
        api_ok_ids = sorted(drivers)
        cursor = int(cache_get('fleet_heartbeat:port_refresh_cursor') or 0)
        selected = []
        for i in range(min(budget, len(api_ok_ids))):
            selected.append(api_ok_ids[(cursor + i) % len(api_ok_ids)])
        cache_set(
            'fleet_heartbeat:port_refresh_cursor',
            (cursor + len(selected)) % max(1, len(api_ok_ids)),
            HEARTBEAT_CACHE_TTL,
        )
        by_id = {ch.pk: ch for ch in chassis_list}
        for cid in selected:
            ch = by_id.get(cid)
            drv = drivers.get(cid)
            if not ch or drv is None:
                continue
            try:
                _refresh_ports_cache(ch, drv)
            except Exception as exc:
                logger.debug('port refresh skipped chassis=%s: %s', cid, exc)

    return completed


def _heartbeat_lock_path() -> str:
    """Prefer a labvault-writable lock path.

    Default used to be ``/tmp/labvault_fleet_heartbeat.lock``. Root
    ``docker compose exec`` recreates that file as root:root mode 0644, then
    the setpriv'd worker (uid labvault) fails every tick with EACCES and the
    store goes stale — every chassis shows ``missed_heartbeat``.
    """
    configured = (os.environ.get('LABVAULT_HEARTBEAT_LOCK') or '').strip()
    candidates = []
    if configured:
        candidates.append(configured)
    # Shared compose cache volume is always chowned to labvault by entrypoint.
    candidates.append('/app/var/django_cache/fleet_heartbeat.lock')
    candidates.append('/var/lib/labvault/fleet_heartbeat.lock')
    candidates.append('/tmp/labvault_fleet_heartbeat.lock')
    for path in candidates:
        parent = os.path.dirname(path) or '.'
        try:
            os.makedirs(parent, exist_ok=True)
            # Probe creatability without leaving a stale exclusive lock.
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
            os.close(fd)
            return path
        except OSError:
            continue
    return candidates[-1]


def run_heartbeat_tick() -> dict[str, Any]:
    """Run one heartbeat tick. Concurrent callers are serialized via a file lock."""
    if heartbeat_mode() == 'idle':
        return {'mode': 'idle', 'counts': {'total': 0, 'heartbeat_ok': 0, 'halt_suspect': 0}}
    import fcntl
    from connect.models import KeysightChassis

    lock_path = _heartbeat_lock_path()
    qs = KeysightChassis.objects.all().order_by('pk')
    with open(lock_path, 'w') as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        try:
            if seeded_mode():
                count = tick_seeded(qs)
            else:
                count = tick_live(qs)
        finally:
            fcntl.flock(lockf, fcntl.LOCK_UN)
    payload = fleet_heartbeat_payload()
    payload['tick_count'] = count
    return payload
