"""Per-device metric collectors for lab topology timeline.

One collect cycle (``collect_all_topologies``) polls every node of each topology with
``metrics_collection_enabled=True`` and writes to ``np_timeseries``:

- chassis (IxOS/KCOS REST): cpu/mem, per-port ownership, link speed, bps, PCPU cpu/mem;
- Arista/SONiC switches: cpu/mem, per-interface bps and (Arista) input-discard deltas;
- OCS: crossconnect diffs as ``patch_*`` / ``link_*`` events only (no samples).

Driven by ``manage.py run_metric_collector`` (systemd/compose, 60 s) or
``collect_topology_metrics``. ``CollectorState`` carries counter baselines between ticks;
only byte-counter baselines survive a process restart. ``seed_*`` helpers write synthetic
rows for demos and are not used in ``idle``/``live`` mode unless
``LABVAULT_COLLECTOR_SWITCH_DISCARDS_SEEDED`` is set.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from django.db import close_old_connections
from django.utils import timezone

from connect.drivers import get_driver as get_switch_driver
from connect.keysight_drivers import get_driver as get_chassis_driver
from connect.lab_metrics import (
    EventWriteBuffer,
    bulk_write_metrics,
    close_open_events,
    open_resource_event,
    upsert_hourly_rollups,
)
from connect.models import KeysightChassis, LabMetricSample, LabTopology, LabTopologyNode
from connect.topology_resource_catalog import (
    build_switch_counter_aliases,
    chassis_port_metric_label,
    node_resource_key,
    port_resource_key,
    pcpu_mgmt_ip_from_port,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Collector runtime configuration (mode / allowlist) and node collectability.
# These make first-deploy behavior deterministic without manual intervention.
# ---------------------------------------------------------------------------

def collector_mode() -> str:
    """'idle' (healthy no-op), 'live' (poll gear), or legacy 'seeded' (rejected on customer SKU)."""
    try:
        from connect.runtime_settings import get_setting
        mode = str(get_setting('collector_mode') or 'idle').strip().lower()
    except Exception:
        mode = (os.environ.get('LABVAULT_COLLECTOR_MODE') or 'idle').strip().lower()
    if mode == 'seeded':
        # Customer SKU: never synthesize demo rows
        return 'idle'
    if mode in ('idle', 'live'):
        return mode
    return 'idle'


def collector_topology_allowlist() -> Optional[Set[int]]:
    """None = all enabled topologies; empty set = none."""
    try:
        from connect.runtime_settings import get_setting
        val = get_setting('collector_topologies')
        if val is None:
            raw = (os.environ.get('LABVAULT_COLLECTOR_TOPOLOGY_IDS') or '').strip()
            if not raw:
                return None
            ids: Set[int] = set()
            for part in raw.replace(';', ',').replace(' ', ',').split(','):
                if part.strip().isdigit():
                    ids.add(int(part.strip()))
            return ids or None
        return {int(x) for x in val}
    except Exception:
        raw = (os.environ.get('LABVAULT_COLLECTOR_TOPOLOGY_IDS') or '').strip()
        if not raw:
            return None
        ids = {int(p) for p in raw.replace(';', ',').replace(' ', ',').split(',') if p.strip().isdigit()}
        return ids or None


def chassis_metrics_scope() -> str:
    try:
        from connect.runtime_settings import get_setting
        scope = str(get_setting('chassis_metrics_scope') or 'topologies').strip().lower()
    except Exception:
        scope = 'topologies'
    return scope if scope in ('topologies', 'all_chassis', 'selected_chassis', 'disabled') else 'topologies'


def chassis_metrics_selection() -> Set[int]:
    try:
        from connect.runtime_settings import get_setting
        return {int(x) for x in (get_setting('chassis_metrics_selection') or [])}
    except Exception:
        return set()


def collector_max_workers() -> int:
    try:
        from connect.runtime_settings import get_setting
        return max(1, int(get_setting('collector_max_workers') or 8))
    except Exception:
        return 8


def collector_node_timeout_seconds() -> int:
    try:
        from connect.runtime_settings import get_setting
        val = get_setting('collector_node_timeout_seconds')
        if val is None:
            interval = int(get_setting('collector_interval_seconds') or 60)
            return max(15, min(120, interval // 2))
        return max(15, min(300, int(val)))
    except Exception:
        return 120


def coverage_reason_for_chassis(chassis_id: int) -> str:
    if collector_mode() == 'idle':
        return 'collector_idle'
    scope = chassis_metrics_scope()
    if scope == 'disabled':
        return 'scope_disabled'
    if chassis_id in target_chassis_ids():
        return ''
    if scope == 'selected_chassis':
        return 'not_selected'
    if scope == 'all_chassis':
        return ''
    return 'not_in_selected_topologies'


def collector_switch_discards_seeded() -> bool:
    """When set, synthesize Arista input-discard timeseries (no SSH) for the demo."""
    return (os.environ.get('LABVAULT_COLLECTOR_SWITCH_DISCARDS_SEEDED') or '').strip().lower() in (
        '1', 'true', 'yes', 'on',
    )


def collector_node_types() -> Optional[Set[str]]:
    """None = all node types; empty set = none."""
    try:
        from connect.runtime_settings import get_setting
        val = get_setting('collector_node_types')
        if val is None:
            raw = (os.environ.get('LABVAULT_COLLECTOR_NODE_TYPES') or '').strip()
            if not raw:
                return None
            return {x.strip().lower() for x in raw.replace(';', ',').split(',') if x.strip()} or None
        return {str(x).strip().lower() for x in val}
    except Exception:
        raw = (os.environ.get('LABVAULT_COLLECTOR_NODE_TYPES') or '').strip()
        if not raw:
            return None
        return {x.strip().lower() for x in raw.replace(';', ',').split(',') if x.strip()} or None


def topology_node_mgmt_ip(node: LabTopologyNode) -> str:
    """Management IP from node extra, then the linked Device row."""
    extra = node.extra or {}
    for key in ('device_ip', 'mgmt_ipv4', 'mgmt_display'):
        val = str(extra.get(key) or '').strip()
        if val:
            return val
    device = getattr(node, 'device', None)
    if device is not None:
        return (device.ip_address or '').strip()
    return ''


def resolve_topology_chassis(node: LabTopologyNode) -> Optional[KeysightChassis]:
    """Resolve a topology node to a KeysightChassis after dataset import.

    Export extras often keep a source-DB ``chassis_id`` that does not exist
    here, or omit it entirely when the same IP is also a Device row.
    """
    extra = node.extra or {}
    chassis_id = extra.get('chassis_id')
    if chassis_id:
        chassis = KeysightChassis.objects.filter(pk=chassis_id).first()
        if chassis:
            return chassis
    ip = topology_node_mgmt_ip(node)
    if ip:
        return KeysightChassis.objects.filter(ip_address=ip).first()
    return None


def bind_topology_chassis(node: LabTopologyNode, chassis: KeysightChassis) -> None:
    """Persist the live chassis PK so later ticks and Insights stay bound."""
    extra = dict(node.extra or {})
    changed = False
    if extra.get('chassis_id') != chassis.pk:
        extra['chassis_id'] = chassis.pk
        changed = True
    if chassis.chassis_type and extra.get('chassis_type') != chassis.chassis_type:
        extra['chassis_type'] = chassis.chassis_type
        changed = True
    ip = (chassis.ip_address or '').strip()
    if ip and extra.get('device_ip') != ip:
        extra['device_ip'] = ip
        changed = True
    if not changed:
        return
    node.extra = extra
    node.save(update_fields=['extra'])


def node_is_collectable(node: LabTopologyNode) -> bool:
    """True when a node resolves to a real chassis/device the collector can poll.

    Reachability/credentials are not checked here — only that the topology node
    is linked to something concrete (so empty imported LLDP nodes are skipped).
    """
    extra = node.extra or {}
    if node.node_type == 'chassis' or extra.get('chassis_id'):
        return resolve_topology_chassis(node) is not None
    if node.node_type == 'ocs':
        return node.device_id is not None
    if node.node_type == 'switch':
        if not node.device_id or not node.device:
            return False
        vendor = (node.device.vendor_type or '').lower()
        return vendor in ('arista', 'sonic')
    return False


def topology_has_collectable_nodes(topo_id: int) -> bool:
    """True when at least one node passes :func:`node_is_collectable` (no network I/O)."""
    nodes = LabTopologyNode.objects.filter(topology_id=topo_id).select_related('device')
    return any(node_is_collectable(n) for n in nodes)


def _rkey_seed(resource_key: str) -> int:
    return sum(ord(c) for c in (resource_key or 'x'))


def _seeded_value(metric: str, seed: int, tick: int) -> float:
    """Deterministic, plausible synthetic value so demo charts look alive."""
    phase = (seed % 17) / 17.0 * (2 * math.pi)
    wave = (math.sin((tick / 6.0) + phase) + 1.0) / 2.0  # 0..1
    if metric == 'cpu_pct':
        # Packet-CPU load: spread 20..95 so some boards read "hot" (>75%).
        return round(20.0 + wave * 75.0, 2)
    if metric == 'mem_pct':
        return round(30.0 + wave * 50.0, 2)      # 30..80 %
    if metric in ('bps_in', 'bps_out'):
        return round((2.0 + wave * 30.0) * 1e9, 2)  # 2..32 Gbps
    if metric == 'port_ownership':
        return 1.0 if (seed + tick) % 3 else 0.0
    if metric == 'link_speed_gbps':
        return 100.0
    if metric == 'input_discards':
        # Occasional small per-interval drops (mostly zero) for switch panels.
        return round(wave * 12.0) if (seed + tick) % 4 == 0 else 0.0
    return round(wave * 100.0, 2)


def seed_topology_metrics(
    topo_id: int,
    *,
    backfill_points: int = 24,
    spacing_seconds: int = 300,
    now: Optional[datetime] = None,
    max_ports_per_device: int = 8,
    max_switch_ports: int = 6,
    max_total_ports: int = 160,
) -> int:
    """Write synthetic LabMetricSample rows for a topology (seeded/demo mode).

    Seeds ports PER device (not a single global cap) so EVERY chassis shows on
    the PCPU board. Keysight ports get per-port cpu_pct/mem_pct (packet-CPU load),
    plus link_speed_gbps and traffic. A per-chassis PCPU management-IP map is
    written to the cache that ``attach_mgmt_ips_to_catalog`` reads, so even
    chassis whose port labels do not encode a card.port (e.g. ``port_1``) still
    group into a board. Never touches the network.
    """
    from collections import defaultdict

    from connect.cache_utils import cache_set
    from connect.topology_resource_catalog import (
        PORT_PCPU_MGMT_CACHE_TTL,
        PROFILE_ARISTA_SWITCH,
        PROFILE_KEYSIGHT_CHASSIS,
        PROFILE_SONIC_SWITCH,
        build_resource_catalog,
        infer_pcpu_mgmt_ip_from_label,
        invalidate_resource_catalog_cache,
    )

    now = now or timezone.now()
    catalog = build_resource_catalog(topo_id, live_ports=False)
    if not catalog:
        return 0

    device_targets: List[Tuple[str, List[str]]] = []
    parent_profile: Dict[str, str] = {}
    ports_by_parent: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for rkey, entry in catalog.items():
        profile = entry.get('profile')
        if profile in (PROFILE_KEYSIGHT_CHASSIS, PROFILE_ARISTA_SWITCH, PROFILE_SONIC_SWITCH):
            device_targets.append((rkey, ['cpu_pct', 'mem_pct']))
            parent_profile[rkey] = profile
        elif profile in ('keysight_port', 'switch_port', 'ocs_port'):
            parent = entry.get('parent')
            if parent:
                ports_by_parent[parent].append((rkey, entry.get('label') or '', profile))

    port_targets: List[Tuple[str, List[str]]] = []
    pcpu_cache_by_node: Dict[int, Dict[str, str]] = defaultdict(dict)
    total_ports = 0
    for parent, plist in ports_by_parent.items():
        if total_ports >= max_total_ports:
            break
        prof = parent_profile.get(parent)
        if prof == PROFILE_KEYSIGHT_CHASSIS:
            cap, metrics = max_ports_per_device, [
                'bps_in', 'bps_out', 'port_ownership',
                'cpu_pct', 'mem_pct', 'link_speed_gbps',
            ]
        elif prof in (PROFILE_ARISTA_SWITCH, PROFILE_SONIC_SWITCH):
            cap, metrics = max_switch_ports, ['bps_in', 'bps_out', 'input_discards']
        else:
            cap, metrics = max_switch_ports, ['bps_in', 'bps_out', 'port_ownership']
        try:
            node_pk = int(parent.split('_', 1)[1])
        except (IndexError, ValueError):
            node_pk = None
        count = 0
        for idx, (prkey, label, _pprofile) in enumerate(plist):
            if count >= cap or total_ports >= max_total_ports:
                break
            port_targets.append((prkey, metrics))
            count += 1
            total_ports += 1
            if prof == PROFILE_KEYSIGHT_CHASSIS and node_pk is not None:
                mgmt = infer_pcpu_mgmt_ip_from_label(label) or f'10.0.{(node_pk % 250) + 1}.{idx + 1}'
                pcpu_cache_by_node[node_pk][prkey] = mgmt

    # Publish per-chassis PCPU mgmt-IP maps so the insights catalog attributes
    # each board to its chassis (read by attach_mgmt_ips_to_catalog).
    for node_pk, node_map in pcpu_cache_by_node.items():
        if node_map:
            cache_set(f'pcpu_mgmt_ip:{topo_id}:{node_pk}', node_map, PORT_PCPU_MGMT_CACHE_TTL)
    if pcpu_cache_by_node:
        invalidate_resource_catalog_cache(topo_id)

    targets = device_targets + port_targets
    if not targets:
        return 0

    backfill_points = max(1, backfill_points)
    samples: List[LabMetricSample] = []
    for i in range(backfill_points):
        ts = now - timedelta(seconds=spacing_seconds * (backfill_points - 1 - i))
        for rkey, metrics in targets:
            seed = _rkey_seed(rkey)
            for metric in metrics:
                samples.append(LabMetricSample(
                    topology_id=topo_id,
                    resource_key=rkey,
                    metric=metric,
                    value=_seeded_value(metric, seed, i),
                    sampled_at=ts,
                ))

    written = bulk_write_metrics(samples)
    try:
        upsert_hourly_rollups(topo_id, samples)
    except Exception:
        logger.warning('seed rollup upsert failed topo=%s', topo_id, exc_info=True)
    return written


def _arista_switch_discard_ports(topo_id: int, max_ports_per_switch: int = 8) -> List[Tuple[str, str, str]]:
    """Return (port_rkey, port_label, switch_rkey) for Arista switch ports in the catalog."""
    from collections import defaultdict

    from connect.topology_resource_catalog import (
        PROFILE_ARISTA_SWITCH,
        build_resource_catalog,
    )

    catalog = build_resource_catalog(topo_id, live_ports=False)
    arista_parents = {k for k, v in catalog.items() if v.get('profile') == PROFILE_ARISTA_SWITCH}
    by_parent: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for rkey, entry in catalog.items():
        if entry.get('profile') == 'switch_port' and entry.get('parent') in arista_parents:
            by_parent[entry['parent']].append((rkey, entry.get('label') or ''))
    out: List[Tuple[str, str, str]] = []
    for parent, plist in by_parent.items():
        for prkey, label in plist[:max_ports_per_switch]:
            out.append((prkey, label, parent))
    return out


def seed_switch_discards(
    topo_id: int,
    *,
    now: Optional[datetime] = None,
    backfill_points: int = 1,
    spacing_seconds: int = 300,
    state: Optional['CollectorState'] = None,
) -> int:
    """Synthesize Arista input-discard timeseries for the demo (no SSH).

    Writes per-interval ``input_discards`` deltas across every Arista switch port
    so the Lab Pulse explicit (per-port) table and combined (per-DUT ``dut_drops``)
    view populate. Maintains a running counter with occasional resets and emits
    marker events (``input_discard`` bursts, ``counter_reset``) for the timeline.
    """
    from connect.lab_metrics import bulk_write_events
    from connect.models import LabResourceEvent

    now = now or timezone.now()
    targets = _arista_switch_discard_ports(topo_id)
    if not targets:
        return 0

    samples: List[LabMetricSample] = []
    events: List[LabResourceEvent] = []
    base_tick = int(now.timestamp() // max(spacing_seconds, 1))

    for prkey, label, _parent in targets:
        seed = _rkey_seed(prkey)
        ckey = f'{prkey}::disc'
        if state is not None:
            with state._lock:
                cum = float((state.if_counters.get(ckey) or {}).get('c', 0.0))
        else:
            cum = 0.0
        for i in range(backfill_points):
            # Global tick index so consecutive live cycles keep varying.
            tick = (base_tick - (backfill_points - 1 - i)) if backfill_points > 1 else base_tick
            ts = now - timedelta(seconds=spacing_seconds * (backfill_points - 1 - i))
            phase = (seed % 13) / 13.0 * (2 * math.pi)
            wave = (math.sin(tick / 4.0 + phase) + 1.0) / 2.0
            if (seed + tick) % 20 == 0:
                # Counter reset (ifCounters cleared) — marker, no delta this interval.
                cum = 0.0
                events.append(LabResourceEvent(
                    topology_id=topo_id, resource_key=prkey, event_type='counter_reset',
                    started_at=ts, ended_at=ts,
                    payload={'iface': label, 'reason': 'ifCounters cleared'},
                ))
                continue
            if (seed + tick) % 5 == 0:
                continue  # quiet interval (no drops)
            delta = float(round(wave * wave * 400))  # bursty 0..400 drops / interval
            if delta <= 0:
                continue
            cum += delta
            samples.append(LabMetricSample(
                topology_id=topo_id, resource_key=prkey, metric='input_discards',
                value=delta, sampled_at=ts,
            ))
            if delta >= 200:  # notable burst → timeline marker
                events.append(LabResourceEvent(
                    topology_id=topo_id, resource_key=prkey, event_type='input_discard',
                    started_at=ts, ended_at=ts,
                    payload={'iface': label, 'delta': delta, 'counter': cum},
                ))
        if state is not None:
            with state._lock:
                state.if_counters[ckey] = {'c': cum}

    written = bulk_write_metrics(samples)
    if written:
        try:
            upsert_hourly_rollups(topo_id, samples)
        except Exception:
            logger.warning('switch discard rollup upsert failed topo=%s', topo_id, exc_info=True)
    if events:
        try:
            bulk_write_events(events)
        except Exception:
            logger.warning('switch discard events write failed topo=%s', topo_id, exc_info=True)
    return written


# Survive collector restarts — without this every reboot writes 0 bps until the next poll.
_IF_COUNTER_CACHE_KEY = 'collector:if_counters:v1'
_IF_COUNTER_CACHE_TTL = 86400
_IF_COUNTER_FILE_NAME = 'collector_if_counters.json'


def _if_counter_blob_path() -> Path:
    from django.conf import settings

    var_dir = Path(settings.BASE_DIR) / 'var'
    var_dir.mkdir(parents=True, exist_ok=True)
    return var_dir / _IF_COUNTER_FILE_NAME


def _read_if_counter_blob() -> Optional[dict]:
    """Load baselines from Django cache, falling back to var/ JSON on disk."""
    from connect.cache_utils import cache_get

    blob = cache_get(_IF_COUNTER_CACHE_KEY)
    if isinstance(blob, dict) and isinstance(blob.get('counters'), dict) and blob['counters']:
        return blob
    path = _if_counter_blob_path()
    if not path.is_file():
        return None
    try:
        with path.open(encoding='utf-8') as fh:
            loaded = json.load(fh)
        return loaded if isinstance(loaded, dict) else None
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning('if_counters file read failed: %s', exc)
        return None


def _write_if_counter_blob(blob: dict) -> None:
    """Persist baselines to cache and var/ JSON (LocMem does not survive process exit)."""
    from connect.cache_utils import cache_set

    cache_set(_IF_COUNTER_CACHE_KEY, blob, _IF_COUNTER_CACHE_TTL)
    path = _if_counter_blob_path()
    tmp = path.with_suffix('.json.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as fh:
            json.dump(blob, fh)
        tmp.replace(path)
    except OSError as exc:
        logger.warning('if_counters file write failed: %s', exc)


class CollectorState:
    """In-memory state between collector runs (daemon loop)."""

    def __init__(self):
        self.port_owners: Dict[str, str] = {}
        self.port_link_state: Dict[str, bool] = {}
        self.if_counters: Dict[str, Dict[str, Any]] = {}
        self.if_counter_ts: Dict[str, datetime] = {}
        self.ocs_xconns: Dict[int, Dict[str, dict]] = {}
        self.chassis_drivers: Dict[int, Any] = {}
        self._portstats_locks: Dict[int, threading.Lock] = {}
        self.event_buffer = EventWriteBuffer()
        self._lock = threading.Lock()

    def _lock_for_portstats(self, chassis_id: int) -> threading.Lock:
        """Return a per-chassis mutex to serialize /portstats calls.

        IxOS can respond with HTTP 409 when the same chassis gets concurrent
        /portstats requests (e.g. when a chassis appears in multiple topology
        nodes collected in parallel).
        """
        with self._lock:
            lock = self._portstats_locks.get(chassis_id)
            if lock is None:
                lock = threading.Lock()
                self._portstats_locks[chassis_id] = lock
            return lock

    def load_if_counters(self) -> None:
        """Restore byte-counter baselines from cache or disk (daemon restart / one-shot)."""
        from django.utils.dateparse import parse_datetime

        blob = _read_if_counter_blob()
        if not isinstance(blob, dict):
            return
        counters = blob.get('counters')
        ts_map = blob.get('ts')
        with self._lock:
            if isinstance(counters, dict):
                self.if_counters.update(counters)
            if isinstance(ts_map, dict):
                for prkey, raw_ts in ts_map.items():
                    if not raw_ts:
                        continue
                    dt = parse_datetime(str(raw_ts))
                    if dt is None:
                        continue
                    if timezone.is_naive(dt):
                        dt = timezone.make_aware(dt, timezone.get_current_timezone())
                    self.if_counter_ts[prkey] = dt

    def persist_if_counters(self) -> None:
        """Persist byte-counter baselines for the next collector run."""
        with self._lock:
            ts_map = {
                prkey: ts.isoformat()
                for prkey, ts in self.if_counter_ts.items()
                if ts is not None
            }
            _write_if_counter_blob(
                {'counters': dict(self.if_counters), 'ts': ts_map},
            )


def _counter_delta(prev: float, cur: float) -> float:
    """Non-negative delta; if counter decreased assume clear/reset."""
    if cur < prev:
        return max(0.0, cur)
    return max(0.0, cur - prev)


def _mem_pct(health: dict) -> float:
    total = float(health.get('memory_total') or 0)
    used = float(health.get('memory_used') or 0)
    if health.get('memory_percent') is not None:
        return float(health['memory_percent'])
    return round(used / total * 100, 2) if total else 0.0


def _chassis_port_label(port: dict) -> str:
    return chassis_port_metric_label(port)


def _parse_port_bitrate(stat: dict) -> Tuple[float, float]:
    """Best-effort parse of IxOS /portstats row → (bps_in, bps_out)."""
    rx_byte_keys = ('rxBytesRate', 'rxByteRate', 'receiveBytesRate')
    tx_byte_keys = ('txBytesRate', 'txByteRate', 'transmitBytesRate')
    rx_bit_keys = ('rxBitRate', 'rxRate', 'receiveBitRate', 'rxBitrate')
    tx_bit_keys = ('txBitRate', 'txRate', 'transmitBitRate', 'txBitrate')

    def _pick(keys: tuple[str, ...], byte_keys: frozenset[str]) -> Tuple[float, bool]:
        for k in keys:
            if k in stat and stat[k] is not None:
                return float(stat[k]), k in byte_keys
        return 0.0, False

    rx_byte_set = frozenset(rx_byte_keys)
    tx_byte_set = frozenset(tx_byte_keys)
    rx, rx_bytes = _pick(rx_byte_keys + rx_bit_keys, rx_byte_set)
    tx, tx_bytes = _pick(tx_byte_keys + tx_bit_keys, tx_byte_set)
    if rx_bytes:
        rx *= 8.0
    if tx_bytes:
        tx *= 8.0
    return rx, tx


def _port_memory_kb(port: dict) -> Optional[float]:
    """IxOS /ports ``portMemory`` field (kilobytes allocated to the port NP)."""
    raw = port.get('port_memory_kb')
    if raw is None:
        raw = port.get('portMemory')
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _ixos_port_mem_pct(port: dict, max_mem_kb: float) -> Optional[float]:
    mem_kb = _port_memory_kb(port)
    if mem_kb is None or not max_mem_kb:
        return None
    return round(mem_kb / max_mem_kb * 100.0, 2)


def _parse_port_util_pct(stat: dict) -> Tuple[Optional[float], Optional[float]]:
    """Parse optional per-port CPU/memory % from IxOS/KCOS portstats rows."""
    cpu_keys = (
        'cpuUsagePercent', 'cpuPercent', 'cpu_utilization', 'processorLoad',
        'portCpuPercent', 'portCpuUsage',
    )
    mem_keys = (
        'memoryUsagePercent', 'memPercent', 'memory_percent', 'memUsagePercent',
        'portMemPercent', 'portMemoryUsage',
    )
    cpu = None
    mem = None
    for k in cpu_keys:
        if k in stat and stat[k] is not None:
            try:
                cpu = float(stat[k])
            except (TypeError, ValueError):
                pass
            break
    for k in mem_keys:
        if k in stat and stat[k] is not None:
            try:
                mem = float(stat[k])
            except (TypeError, ValueError):
                pass
            break
    return cpu, mem


def _index_port_stats(
    stats_raw: list,
) -> Tuple[Dict[Any, dict], Dict[Tuple[Any, Any], dict], Dict[Any, dict]]:
    """Index /portstats rows by stat id, (card, port), and parent port id.

    AresONE returns cumulative byte counters keyed by ``parentId`` → ``/ports`` id
    (not cardNumber/portNumber). XGS often expose ``rxBitRate`` on the row.
    """
    by_id: Dict[Any, dict] = {}
    by_card_port: Dict[Tuple[Any, Any], dict] = {}
    by_parent_id: Dict[Any, dict] = {}
    by_label: Dict[str, dict] = {}

    for s in stats_raw:
        if not isinstance(s, dict):
            continue
        pid = s.get('id')
        if pid is not None:
            by_id[pid] = s

        # AresONE-style: throughput counters keyed by ``parentId`` that points
        # back to the /ports row identifier. Drivers vary on exact field names.
        parent_id = (
            s.get('parentId')
            if 'parentId' in s
            else None
        )
        parent_id = parent_id or s.get('parent_id') or s.get('parentid') or s.get('portId') or s.get('port_id')
        if parent_id is not None:
            by_parent_id[parent_id] = s

        cn = s.get('cardNumber', s.get('card_number'))
        pn = s.get('portNumber', s.get('port_number'))
        if cn is None:
            cn = s.get('card')
        if pn is None:
            pn = s.get('port')
        if cn is not None and pn is not None:
            by_card_port[(cn, pn)] = s

        # Label-based fallback: different IxOS builds expose port identifiers
        # under different names. We keep the last row for a label.
        raw_lbl = (
            s.get('portDisplay')
            or s.get('port_display')
            or s.get('portLabel')
            or s.get('port_label')
            or s.get('label')
            or s.get('portName')
            or s.get('port_name')
            or s.get('name')
        )
        if raw_lbl:
            by_label[str(raw_lbl).strip()] = s
        # Also derive a canonical card.port label if we have both parts.
        if cn is not None and pn is not None:
            by_label[f'{cn}.{pn}'] = s
    return by_id, by_card_port, by_parent_id, by_label


def _lookup_port_stat(
    port: dict,
    by_id: Dict[Any, dict],
    by_card_port: Dict[Tuple[Any, Any], dict],
    by_parent_id: Optional[Dict[Any, dict]] = None,
    by_label: Optional[Dict[str, dict]] = None,
    *,
    port_label: str = '',
) -> Optional[dict]:
    def _id_variants(v: Any) -> set[Any]:
        if v is None:
            return set()
        out: set[Any] = {v, str(v)}
        try:
            out.add(int(v))
        except (TypeError, ValueError):
            pass
        return out

    # IxOS often keys AresONE /portstats rows by "parentId" pointing to the
    # /ports row ID. Different drivers may return "id" as int or string, and
    # sometimes use different field names on the /ports payload — accept common
    # variants to keep throughput extraction from going silent.
    pid_candidates = [
        port.get('id'),
        port.get('port_id'),
        port.get('portId'),
        port.get('portid'),
    ]
    for pid in pid_candidates:
        for v in _id_variants(pid):
            if v in by_id:
                return by_id[v]
            if by_parent_id and v in by_parent_id:
                return by_parent_id[v]

    cn_candidates = [port.get('card_number'), port.get('cardNumber')]
    pn_candidates = [port.get('port_number'), port.get('portNumber')]
    for cn in cn_candidates:
        for pn in pn_candidates:
            if cn is None or pn is None:
                continue
            for vcn in _id_variants(cn):
                for vpn in _id_variants(pn):
                    hit = by_card_port.get((vcn, vpn))
                    if hit is not None:
                        return hit

    if by_label and port_label:
        key = str(port_label).strip()
        if key in by_label:
            return by_label[key]
    return None


def _parse_port_byte_counters(stat: dict) -> Tuple[Optional[float], Optional[float]]:
    """Cumulative byte counters from IxOS /portstats (AresONE-style)."""
    rx_keys = ('bytesReceived', 'bytes_received', 'rxBytes', 'rx_bytes')
    tx_keys = ('bytesSent', 'bytes_sent', 'txBytes', 'tx_bytes')
    rx = tx = None
    for k in rx_keys:
        if k in stat and stat[k] is not None:
            try:
                rx = float(stat[k])
            except (TypeError, ValueError):
                pass
            break
    for k in tx_keys:
        if k in stat and stat[k] is not None:
            try:
                tx = float(stat[k])
            except (TypeError, ValueError):
                pass
            break
    return rx, tx


# Upper bound when negotiated speed is unknown (800 Gbps). Not a 1 Gbps write cap.
_MAX_SANE_PORT_BPS = 800e9


def _bps_ceiling(link_speed_gbps: float | None = None) -> float:
    """Reject rates above LABVAULT_PORT_BPS_MARGIN times negotiated speed (default 1.25).

    Unknown speed uses the 800 Gbps ceiling so 10/100/400 Gbps samples are kept.
    """
    try:
        margin = float(os.environ.get('LABVAULT_PORT_BPS_MARGIN', '1.25'))
    except (TypeError, ValueError):
        margin = 1.25
    margin = max(1.0, margin)
    try:
        speed = float(link_speed_gbps or 0)
    except (TypeError, ValueError):
        speed = 0.0
    if speed > 0:
        return speed * 1e9 * margin
    return _MAX_SANE_PORT_BPS


def _bps_from_byte_counter_delta(
    *,
    prkey: str,
    bytes_in: float,
    bytes_out: float,
    now: datetime,
    state: CollectorState,
    link_speed_gbps: float | None = None,
) -> Tuple[float, float, bool]:
    """Derive bps from successive cumulative byte counter samples.

    Returns (bps_in, bps_out, measured). ``measured`` is False on the first
    sample, after a counter reset, or when the delta is implausible — callers
    should not persist 0 bps in those cases (it overwrites good history).
    """
    with state._lock:
        prev = state.if_counters.get(prkey)
        prev_ts = state.if_counter_ts.get(prkey)
    bps_in = bps_out = 0.0
    measured = False
    if prev and prev_ts:
        prev_in = float(prev.get('bytes_in', 0))
        prev_out = float(prev.get('bytes_out', 0))
        # Counter reset or collector restart with stale baseline — re-seed, no spike.
        if bytes_in < prev_in or bytes_out < prev_out:
            with state._lock:
                state.if_counters[prkey] = {'bytes_in': bytes_in, 'bytes_out': bytes_out}
                state.if_counter_ts[prkey] = now
            return 0.0, 0.0, False
        elapsed = (now - prev_ts).total_seconds()
        if elapsed <= 0:
            return 0.0, 0.0, False
        bps_in = max(0.0, (bytes_in - prev_in) * 8.0 / elapsed)
        bps_out = max(0.0, (bytes_out - prev_out) * 8.0 / elapsed)
        ceiling = _bps_ceiling(link_speed_gbps)
        if bps_in > ceiling or bps_out > ceiling:
            with state._lock:
                state.if_counters[prkey] = {'bytes_in': bytes_in, 'bytes_out': bytes_out}
                state.if_counter_ts[prkey] = now
            return 0.0, 0.0, False
        measured = True
    with state._lock:
        state.if_counters[prkey] = {'bytes_in': bytes_in, 'bytes_out': bytes_out}
        state.if_counter_ts[prkey] = now
    return bps_in, bps_out, measured


def _port_throughput_bps(
    stat: dict,
    *,
    prkey: str,
    now: datetime,
    state: CollectorState,
    link_speed_gbps: float | None = None,
) -> Tuple[float, float, bool]:
    """Instant bit rates when present; else delta from cumulative byte counters.

    AresONE /portstats exposes cumulative ``bytesReceived``/``bytesSent``; prefer
    the delta path whenever byte counters exist so we never treat totals as bps.
    Implausible samples are not measured, so callers do not persist a fake zero.
    """
    # Prefer explicit bit-rate fields when present (some IxOS/AresONE builds
    # expose rate-shaped fields where cumulative-delta would stay "not
    # measured" forever).
    rx_bit_keys = ('rxBitRate', 'rxRate', 'receiveBitRate', 'rxBitrate')
    tx_bit_keys = ('txBitRate', 'txRate', 'transmitBitRate', 'txBitrate')
    has_rx_rate = any(k in stat and stat[k] is not None for k in rx_bit_keys)
    has_tx_rate = any(k in stat and stat[k] is not None for k in tx_bit_keys)
    if has_rx_rate or has_tx_rate:
        rx, tx = _parse_port_bitrate(stat)
        ceiling = _bps_ceiling(link_speed_gbps)
        if rx < 0 or tx < 0 or rx > ceiling or tx > ceiling:
            return 0.0, 0.0, False
        return rx, tx, True

    bytes_in, bytes_out = _parse_port_byte_counters(stat)
    if bytes_in is not None or bytes_out is not None:
        return _bps_from_byte_counter_delta(
            prkey=prkey,
            bytes_in=float(bytes_in or 0),
            bytes_out=float(bytes_out or 0),
            now=now,
            state=state,
            link_speed_gbps=link_speed_gbps,
        )
    rx, tx = _parse_port_bitrate(stat)
    ceiling = _bps_ceiling(link_speed_gbps)
    if rx < 0 or tx < 0 or rx > ceiling or tx > ceiling:
        return 0.0, 0.0, False
    return rx, tx, True


KNOWN_LINE_RATES_GBPS = (1.0, 10.0, 25.0, 40.0, 50.0, 100.0, 200.0, 400.0, 800.0)


def _known_line_rate_gbps(gbps: float) -> float:
    if gbps <= 0:
        return 0.0
    for known in KNOWN_LINE_RATES_GBPS:
        if abs(gbps - known) < 0.51:
            return known
    return 0.0


def _parse_speed_gbps(speed_raw: Any) -> float:
    """Parse IxOS speed into a known line rate in Gbps, else 0 (unknown).

    Accepts G/M suffixes, Mbps integers, and bps integers. Unknown values
    leave the 800-Gbps safety ceiling in place rather than inventing a rate.
    """
    if speed_raw is None:
        return 0.0
    s = str(speed_raw).upper().replace(' ', '')
    if not s:
        return 0.0
    m = re.search(r'([\d.]+)\s*G', s)
    if m:
        known = _known_line_rate_gbps(float(m.group(1)))
        if known:
            return known
    m = re.search(r'([\d.]+)\s*M', s)
    if m:
        known = _known_line_rate_gbps(float(m.group(1)) / 1000.0)
        if known:
            return known
    try:
        val = float(re.sub(r'[^\d.]', '', s) or 0)
    except ValueError:
        return 0.0
    if val <= 0:
        return 0.0
    known = _known_line_rate_gbps(val)
    if known:
        return known
    if val >= 1_000_000_000:
        known = _known_line_rate_gbps(val / 1e9)
        if known:
            return known
    if val >= 1000:
        known = _known_line_rate_gbps(val / 1000.0)
        if known:
            return known
    return 0.0


def _port_is_link_up(port: dict) -> Optional[bool]:
    link = port.get('link_state') or port.get('link') or port.get('pcsLinkStatus') or ''
    s = str(link).upper()
    if s in ('UP', 'LINK_UP', '1', 'TRUE', 'LINKED'):
        return True
    if s in ('DOWN', 'LINK_DOWN', '0', 'FALSE', 'NOTLINKED', 'UNKNOWN'):
        if s == 'UNKNOWN':
            return None
        return False
    return None


def _get_chassis_driver_cached(chassis: KeysightChassis, state: CollectorState):
    with state._lock:
        cached = state.chassis_drivers.get(chassis.pk)
        if cached is not None:
            return cached
    try:
        driver = get_chassis_driver(chassis)
    except Exception:
        raise
    with state._lock:
        state.chassis_drivers[chassis.pk] = driver
    return driver


def _emit_port_event(state: CollectorState, *args, **kwargs) -> None:
    """Thread-safe event emission via buffer."""
    state.event_buffer.open_event(*args, **kwargs)


def _close_port_event(state: CollectorState, *args, **kwargs) -> None:
    state.event_buffer.close_events(*args, **kwargs)


def collect_chassis(
    topo_id: int,
    node: LabTopologyNode,
    chassis: KeysightChassis,
    state: CollectorState,
    *,
    sampled_at: Optional[datetime] = None,
) -> int:
    """IxOS/KCOS chassis: CPU/mem, port ownership, link state, throughput."""
    node_id = node.pk
    rkey = node_resource_key(node)
    samples: List[LabMetricSample] = []
    diag_enabled = (os.environ.get('LABVAULT_THROUGHPUT_DIAG') or '').strip().lower() in (
        '1', 'true', 'yes', 'on',
    )
    diag_chassis_id = (os.environ.get('LABVAULT_THROUGHPUT_DIAG_CHASSIS_ID') or '').strip()
    want_diag_this_chassis = diag_enabled and (not diag_chassis_id or str(chassis.pk) == diag_chassis_id)

    try:
        driver = _get_chassis_driver_cached(chassis, state)
    except Exception as e:
        logger.warning('chassis driver topo=%s node=%s: %s', topo_id, node_id, e)
        return 0

    chassis_cpu = 0.0
    chassis_mem_pct = 0.0
    health_res = driver.get_health()
    if health_res.success and isinstance(health_res.data, dict):
        h = health_res.data
        chassis_cpu = float(h.get('cpu_utilization') or 0)
        chassis_mem_pct = _mem_pct(h)
    ports_res = driver.get_ports()
    ports: List[dict] = []
    if ports_res.success and isinstance(ports_res.data, list):
        from connect.keysight_drivers.ixos import fill_inferred_pcpu_mgmt_ips

        ports = fill_inferred_pcpu_mgmt_ips(list(ports_res.data))

    stats_raw: List[dict] = []
    if hasattr(driver, 'get_port_stats'):
        with state._lock_for_portstats(chassis.pk):
            ps = driver.get_port_stats()
        if want_diag_this_chassis:
            logger.warning(
                'throughput_diag_portstats_result chassis=%s chassis_type=%s topo=%s node=%s '
                'driver=%s success=%s data_type=%s error=%s',
                chassis.pk,
                getattr(chassis, 'chassis_type', '') or '',
                topo_id,
                node.pk,
                type(driver).__name__,
                getattr(ps, 'success', None),
                type(getattr(ps, 'data', None)).__name__,
                getattr(ps, 'error', None),
            )
        if ps is not None and getattr(ps, 'success', False):
            raw = ps.data
            if want_diag_this_chassis:
                if isinstance(raw, dict):
                    logger.warning(
                        'throughput_diag_portstats_shape chassis=%s topo=%s node=%s raw_type=dict keys=%s',
                        chassis.pk, topo_id, node.pk, list(raw.keys())[:30],
                    )
                elif isinstance(raw, list):
                    logger.warning(
                        'throughput_diag_portstats_shape chassis=%s topo=%s node=%s raw_type=list len=%s row0_keys=%s',
                        chassis.pk,
                        topo_id,
                        node.pk,
                        len(raw),
                        list(raw[0].keys())[:30] if raw and isinstance(raw[0], dict) else [],
                    )
                else:
                    logger.warning(
                        'throughput_diag_portstats_shape chassis=%s topo=%s node=%s raw_type=%s',
                        chassis.pk,
                        topo_id,
                        node.pk,
                        type(raw).__name__,
                    )
            if isinstance(raw, list):
                stats_raw = raw
            elif isinstance(raw, dict):
                stats_raw = raw.get('ports') or raw.get('portStats') or []

    by_id, by_card_port, by_parent_id, by_label = _index_port_stats(stats_raw)
    stat_found = 0
    stat_missing = 0
    throughput_computed = 0
    measured_true = 0
    if want_diag_this_chassis:
        stat0_keys = list(stats_raw[0].keys())[:20] if stats_raw else []
        logger.warning(
            'throughput_diag_init chassis=%s topo=%s node=%s stats_raw_count=%s by_id=%s by_parent=%s '
            'by_card_port=%s by_label=%s stat0_keys=%s',
            chassis.pk,
            topo_id,
            node.pk,
            len(stats_raw),
            len(by_id),
            len(by_parent_id),
            len(by_card_port),
            len(by_label),
            stat0_keys,
        )
    # Stamp traffic when this chassis's /portstats call has finished, not at cycle start.
    now = sampled_at or timezone.now()
    if health_res.success and isinstance(health_res.data, dict):
        samples.append(LabMetricSample(
            topology_id=topo_id, resource_key=rkey, metric='cpu_pct',
            value=chassis_cpu, sampled_at=now,
        ))
        samples.append(LabMetricSample(
            topology_id=topo_id, resource_key=rkey, metric='mem_pct',
            value=chassis_mem_pct, sampled_at=now,
        ))
    pcpu_health: Dict[str, dict] = {}
    if hasattr(driver, 'get_pcpu_health_by_mgmt_ip'):
        ph = driver.get_pcpu_health_by_mgmt_ip()
        if ph.success and isinstance(ph.data, dict):
            pcpu_health = ph.data

    from connect.topology_resource_catalog import chassis_port_metric_label, _legacy_chassis_port_metric_label
    chassis_type = getattr(chassis, 'chassis_type', '') or ''
    for port in ports:
        if isinstance(port, dict):
            port['chassis_type'] = chassis_type
        label = chassis_port_metric_label(port, chassis_type=chassis_type)
        legacy = _legacy_chassis_port_metric_label(port) if isinstance(port, dict) else ''
        prkey = port_resource_key(node_id, label)
        if legacy and legacy != label:
            legacy_key = port_resource_key(node_id, legacy)
            with state._lock:
                state.if_counters.pop(legacy_key, None)
                state.if_counter_ts.pop(legacy_key, None)
        owner = (port.get('owner') or 'Free').strip() or 'Free'

        with state._lock:
            prev_owner = state.port_owners.get(prkey, 'Free')
            prev_link = state.port_link_state.get(prkey)

        owned = 1.0 if owner != 'Free' else 0.0
        samples.append(LabMetricSample(
            topology_id=topo_id, resource_key=prkey, metric='port_ownership',
            value=owned, sampled_at=now,
        ))

        speed_gbps = _parse_speed_gbps(port.get('speed') or port.get('link_speed'))
        link_up = _port_is_link_up(port)
        if link_up is False:
            samples.append(LabMetricSample(
                topology_id=topo_id, resource_key=prkey, metric='link_speed_gbps',
                value=0.0, sampled_at=now,
            ))
        elif speed_gbps:
            samples.append(LabMetricSample(
                topology_id=topo_id, resource_key=prkey, metric='link_speed_gbps',
                value=speed_gbps, sampled_at=now,
            ))

        if owner != 'Free' and prev_owner == 'Free':
            _emit_port_event(
                state, topo_id, prkey, 'port_owned', started_at=now,
                payload={'owner': owner, 'label': label},
            )
        elif owner == 'Free' and prev_owner != 'Free':
            _close_port_event(state, topo_id, prkey, 'port_owned', ended_at=now)
            _emit_port_event(
                state, topo_id, prkey, 'port_released', started_at=now,
                payload={'previous_owner': prev_owner, 'label': label},
            )

        if link_up is True and prev_link is not True:
            _emit_port_event(state, topo_id, prkey, 'link_up', started_at=now, payload={'label': label})
        elif link_up is False and prev_link is not False:
            _close_port_event(state, topo_id, prkey, 'link_up', ended_at=now)
            _emit_port_event(state, topo_id, prkey, 'link_down', started_at=now, payload={'label': label})

        with state._lock:
            state.port_owners[prkey] = owner
            if link_up is not None:
                state.port_link_state[prkey] = link_up

        stat = _lookup_port_stat(
            port,
            by_id,
            by_card_port,
            by_parent_id,
            by_label=by_label,
            port_label=label,
        )
        rx, tx = (0.0, 0.0)
        cpu_p, mem_p = None, None
        mgmt_ip = pcpu_mgmt_ip_from_port(port, chassis_type=chassis_type)
        pcpu = pcpu_health.get(mgmt_ip) if mgmt_ip else None
        if isinstance(pcpu, dict):
            if pcpu.get('cpu_pct') is not None:
                cpu_p = float(pcpu['cpu_pct'])
            if pcpu.get('mem_pct') is not None:
                mem_p = float(pcpu['mem_pct'])
        tput_measured = False
        if stat:
            stat_found += 1
            rx, tx, tput_measured = _port_throughput_bps(
                stat, prkey=prkey, now=now, state=state, link_speed_gbps=speed_gbps,
            )
            throughput_computed += 1
            stat_cpu, stat_mem = _parse_port_util_pct(stat)
            if cpu_p is None:
                cpu_p = stat_cpu
            if mem_p is None:
                mem_p = stat_mem
            if tput_measured:
                measured_true += 1
        # IxOS has no per-port CPU in /portstats; use chassis mgmt until PCPU path exists.
        if cpu_p is None and chassis_cpu:
            cpu_p = chassis_cpu
        if mem_p is None and chassis_mem_pct:
            mem_p = chassis_mem_pct
        if cpu_p is not None:
            samples.append(LabMetricSample(
                topology_id=topo_id, resource_key=prkey, metric='cpu_pct',
                value=round(cpu_p, 2), sampled_at=now,
            ))
        if mem_p is not None:
            samples.append(LabMetricSample(
                topology_id=topo_id, resource_key=prkey, metric='mem_pct',
                value=round(mem_p, 2), sampled_at=now,
            ))
        # Record throughput when we have a real measurement. Skip the first baseline
        # sample and counter-reset re-seeds (0 bps) so Lab Pulse keeps the last good
        # rate instead of showing 0/0 after every collector restart.
        if stat is not None and tput_measured:
            from connect.topology_resource_catalog import chassis_port_resource_key
            canon = chassis_port_resource_key(chassis.pk, label)
            for key in (prkey, canon):
                samples.append(LabMetricSample(
                    topology_id=topo_id, resource_key=key, metric='bps_in',
                    value=rx, sampled_at=now,
                ))
                samples.append(LabMetricSample(
                    topology_id=topo_id, resource_key=key, metric='bps_out',
                    value=tx, sampled_at=now,
                ))

    pcpu_index: Dict[str, str] = {}
    owner_index: Dict[str, str] = {}
    for port in ports:
        if not isinstance(port, dict):
            continue
        label = chassis_port_metric_label(port, chassis_type=chassis_type)
        if not label:
            continue
        prkey = port_resource_key(node_id, label)
        mgmt_ip = pcpu_mgmt_ip_from_port(port, chassis_type=chassis_type)
        if mgmt_ip:
            pcpu_index[prkey] = mgmt_ip
        owner = (port.get('owner') or 'Free').strip() or 'Free'
        if owner != 'Free':
            owner_index[prkey] = owner
    if hasattr(driver, 'get_pcpu_apps_by_mgmt_ip'):
        try:
            pa = driver.get_pcpu_apps_by_mgmt_ip()
            if pa.success and isinstance(pa.data, dict) and pa.data:
                from connect.cache_utils import cache_get, cache_set
                from connect.pcpu_versions import PCPU_APPS_CACHE_TTL

                cache_set(f'pcpu_apps:{topo_id}:{node_id}', pa.data, PCPU_APPS_CACHE_TTL)
                merged_apps = dict(cache_get(f'pcpu_apps:{topo_id}') or {})
                merged_apps.update(pa.data)
                cache_set(f'pcpu_apps:{topo_id}', merged_apps, PCPU_APPS_CACHE_TTL)
        except Exception as exc:
            logger.debug('PCPU app versions topo=%s node=%s: %s', topo_id, node_id, exc)

    if pcpu_index or owner_index:
        from connect.cache_utils import cache_get, cache_set

        if pcpu_index:
            from connect.topology_resource_catalog import PORT_PCPU_MGMT_CACHE_TTL

            cache_set(f'pcpu_mgmt_ip:{topo_id}:{node_id}', pcpu_index, PORT_PCPU_MGMT_CACHE_TTL)
            topo_key = f'port_mgmt_ip:{topo_id}'
            prefix = f'node_{node_id}__'
            merged = {
                k: v for k, v in (cache_get(topo_key) or {}).items()
                if not str(k).startswith(prefix)
            }
            merged.update(pcpu_index)
            cache_set(topo_key, merged, PORT_PCPU_MGMT_CACHE_TTL)
        if owner_index:
            cache_set(f'port_owner_names:{topo_id}:{node_id}', owner_index, 600)
            topo_owners = dict(cache_get(f'port_owner_names:{topo_id}') or {})
            topo_owners.update(owner_index)
            cache_set(f'port_owner_names:{topo_id}', topo_owners, 600)

    if want_diag_this_chassis:
        logger.warning(
            'throughput_diag chassis=%s topo=%s node=%s stat_found=%s '
            'throughput_computed=%s measured_true=%s',
            chassis.pk, topo_id, node.pk, stat_found, throughput_computed, measured_true,
        )

    written = bulk_write_metrics(samples)
    if written:
        upsert_hourly_rollups(topo_id, samples)
    return written


def collect_switch(
    topo_id: int,
    node: LabTopologyNode,
    state: CollectorState,
    *,
    sampled_at: Optional[datetime] = None,
) -> int:
    """Arista/SONiC switch: device CPU/mem + per-interface counter deltas."""
    if not node.device:
        return 0
    now = sampled_at or timezone.now()
    node_id = node.pk
    rkey = node_resource_key(node)
    samples: List[LabMetricSample] = []

    try:
        driver = get_switch_driver(node.device)
    except Exception as e:
        logger.warning('switch driver topo=%s node=%s: %s', topo_id, node_id, e)
        return 0

    health_res = driver.get_health()
    if health_res.success and isinstance(health_res.data, dict):
        h = health_res.data
        samples.append(LabMetricSample(
            topology_id=topo_id, resource_key=rkey, metric='cpu_pct',
            value=float(h.get('cpu_utilization') or 0), sampled_at=now,
        ))
        samples.append(LabMetricSample(
            topology_id=topo_id, resource_key=rkey, metric='mem_pct',
            value=_mem_pct(h), sampled_at=now,
        ))

    counters_res = driver.get_interface_counters()
    if not counters_res.success or not isinstance(counters_res.data, list):
        written = bulk_write_metrics(samples)
        if written:
            upsert_hourly_rollups(topo_id, samples)
        return written

    counter_aliases = build_switch_counter_aliases(node)
    vendor = (node.device.vendor_type or '').lower()
    track_discards = vendor == 'arista'

    def _append_bps_samples(resource_key: str, bps_in: float, bps_out: float) -> None:
        samples.append(LabMetricSample(
            topology_id=topo_id, resource_key=resource_key, metric='bps_in',
            value=round(bps_in, 2), sampled_at=now,
        ))
        samples.append(LabMetricSample(
            topology_id=topo_id, resource_key=resource_key, metric='bps_out',
            value=round(bps_out, 2), sampled_at=now,
        ))

    def _append_discard_samples(resource_key: str, delta: float, iface: str) -> None:
        if delta <= 0:
            return
        samples.append(LabMetricSample(
            topology_id=topo_id, resource_key=resource_key, metric='input_discards',
            value=round(delta, 0), sampled_at=now,
        ))
        _emit_port_event(
            state, topo_id, resource_key, 'input_discard',
            started_at=now, payload={'delta': round(delta, 0), 'iface': iface},
        )

    for c in counters_res.data:
        if not isinstance(c, dict):
            continue
        name = (c.get('name') or '').strip()
        if not name:
            continue
        prkey = port_resource_key(node_id, name)
        with state._lock:
            prev = state.if_counters.get(prkey)
            prev_ts = state.if_counter_ts.get(prkey)
        bytes_in = float(c.get('bytes_in') or 0)
        bytes_out = float(c.get('bytes_out') or 0)
        if prev and prev_ts:
            elapsed = max((now - prev_ts).total_seconds(), 1.0)
            bps_in = max(0.0, (bytes_in - float(prev.get('bytes_in', 0))) * 8 / elapsed)
            bps_out = max(0.0, (bytes_out - float(prev.get('bytes_out', 0))) * 8 / elapsed)
            _append_bps_samples(prkey, bps_in, bps_out)
            for label in counter_aliases.get(name) or []:
                _append_bps_samples(port_resource_key(node_id, label), bps_in, bps_out)
            if track_discards and 'input_discards' in c:
                cur_disc = float(c.get('input_discards') or 0)
                delta = _counter_delta(float(prev.get('input_discards', cur_disc)), cur_disc)
                _append_discard_samples(prkey, delta, name)
                for label in counter_aliases.get(name) or []:
                    _append_discard_samples(port_resource_key(node_id, label), delta, name)
        with state._lock:
            prev_row = dict(state.if_counters.get(prkey) or {})
            prev_row['bytes_in'] = bytes_in
            prev_row['bytes_out'] = bytes_out
            if track_discards and 'input_discards' in c:
                prev_row['input_discards'] = float(c.get('input_discards') or 0)
            state.if_counters[prkey] = prev_row
            state.if_counter_ts[prkey] = now

    written = bulk_write_metrics(samples)
    if written:
        upsert_hourly_rollups(topo_id, samples)
    return written


def _normalize_ocs_xconns(rows: List[dict]) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        name = str(row.get('name') or row.get('n') or '').strip()
        if not name:
            continue
        out[name] = {
            'port_a': str(row.get('port_a') or ''),
            'port_b': str(row.get('port_b') or ''),
            'group': str(row.get('group') or ''),
        }
    return out


def _parse_ocs_row(row: dict) -> Optional[Tuple[str, str, str]]:
    """Return (name, port_a, port_b) from raw crossconnect row."""
    name = str(row.get('name') or row.get('connid') or '').strip()
    h1 = row.get('half1') or {}
    if not isinstance(h1, dict):
        return None
    c1 = str(h1.get('conn') or '')
    m = re.match(r'([^>]+)>([^>]+)', c1)
    if not m:
        return None
    return name or c1, m.group(1).strip(), m.group(2).strip()


def collect_ocs(
    topo_id: int,
    node: LabTopologyNode,
    state: CollectorState,
    *,
    sampled_at: Optional[datetime] = None,
) -> int:
    """OCS photonic switch: diff crossconnects → patch events."""
    if not node.device:
        return 0
    now = sampled_at or timezone.now()
    node_id = node.pk

    try:
        driver = get_switch_driver(node.device)
    except Exception as e:
        logger.warning('ocs driver topo=%s node=%s: %s', topo_id, node_id, e)
        return 0

    parsed: Dict[str, dict] = {}
    if hasattr(driver, 'get_ocs_crossconnects'):
        res = driver.get_ocs_crossconnects()
        if res.success and isinstance(res.data, list):
            parsed = _normalize_ocs_xconns(res.data)
    elif hasattr(driver, 'fetch_crossconnect_list'):
        raw = driver.fetch_crossconnect_list()
        for row in raw or []:
            t = _parse_ocs_row(row)
            if t:
                name, pa, pb = t
                parsed[name] = {'port_a': pa, 'port_b': pb, 'group': ''}

    with state._lock:
        prev = dict(state.ocs_xconns.get(node_id, {}))

    for name, xc in parsed.items():
        prkey = port_resource_key(node_id, xc['port_a'])
        if name not in prev:
            _emit_port_event(
                state, topo_id, prkey, 'patch_add', started_at=now,
                payload={'name': name, 'port_a': xc['port_a'], 'port_b': xc['port_b']},
            )
            _emit_port_event(state, topo_id, prkey, 'link_up', started_at=now, payload={'name': name})
        elif xc['port_b'] != prev[name].get('port_b'):
            _close_port_event(state, topo_id, prkey, 'patch_add', ended_at=now)
            _emit_port_event(
                state, topo_id, prkey, 'patch_move', started_at=now,
                payload={
                    'name': name,
                    'port_a': xc['port_a'],
                    'port_b': xc['port_b'],
                    'previous_port_b': prev[name].get('port_b'),
                },
            )

    for name in prev:
        if name not in parsed:
            pa = prev[name].get('port_a', '')
            prkey = port_resource_key(node_id, pa) if pa else node_resource_key(node)
            _close_port_event(state, topo_id, prkey, 'patch_add', ended_at=now)
            _emit_port_event(
                state, topo_id, prkey, 'patch_remove', started_at=now,
                payload={'name': name, 'port_a': pa, 'port_b': prev[name].get('port_b')},
            )
            _close_port_event(state, topo_id, prkey, 'link_up', ended_at=now)
            _emit_port_event(state, topo_id, prkey, 'link_down', started_at=now, payload={'name': name})

    with state._lock:
        state.ocs_xconns[node_id] = parsed
    return 0


def collect_topology_node(
    topo_id: int,
    node: LabTopologyNode,
    state: CollectorState,
    *,
    sampled_at: Optional[datetime] = None,
) -> int:
    """Dispatch collector for a single topology node."""
    extra = node.extra or {}
    chassis_id = extra.get('chassis_id')
    total = 0

    if node.node_type == 'chassis' or chassis_id:
        chassis = resolve_topology_chassis(node)
        if chassis:
            bind_topology_chassis(node, chassis)
            total += collect_chassis(topo_id, node, chassis, state, sampled_at=sampled_at)
        return total

    if node.node_type == 'ocs' and node.device:
        collect_ocs(topo_id, node, state, sampled_at=sampled_at)
        return 0

    if node.node_type == 'switch' and node.device:
        vendor = (node.device.vendor_type or '').lower()
        if vendor in ('arista', 'sonic'):
            total += collect_switch(topo_id, node, state, sampled_at=sampled_at)
        else:
            from connect.driver_registry import discover_plugin_manifests
            manifest = discover_plugin_manifests().get(vendor)
            if manifest and manifest.collector_hook:
                try:
                    mod_name, _, fn_name = manifest.collector_hook.partition(':')
                    mod = __import__(mod_name, fromlist=[fn_name or 'collect'])
                    fn = getattr(mod, fn_name or 'collect', None)
                    if callable(fn):
                        fn(topo_id, node, state, sampled_at=sampled_at)
                except Exception:
                    logger.exception('plugin collector %s failed', vendor)
    return total


MAX_COLLECT_WORKERS = 8
NODE_COLLECT_TIMEOUT = 120


def _collect_topology_node_safe(topo_id, node, state, *, sampled_at):
    """Thread worker: close Django DB connections so Postgres is not leaked."""
    close_old_connections()
    try:
        return collect_topology_node(topo_id, node, state, sampled_at=sampled_at)
    finally:
        close_old_connections()


def target_chassis_ids() -> Set[int]:
    """Deduplicated chassis IDs for this collector cycle."""
    scope = chassis_metrics_scope()
    if scope == 'disabled' or collector_mode() == 'idle':
        return set()
    qs = KeysightChassis.objects.exclude(status='maintenance')
    if scope == 'all_chassis':
        return set(qs.values_list('pk', flat=True))
    if scope == 'selected_chassis':
        selected = chassis_metrics_selection()
        if not selected:
            return set()
        return set(qs.filter(pk__in=selected).values_list('pk', flat=True))
    # topologies: chassis nodes in enabled topologies (respect allowlist)
    topo_qs = LabTopology.objects.filter(metrics_collection_enabled=True)
    allow = collector_topology_allowlist()
    if allow is not None:
        topo_qs = topo_qs.filter(pk__in=allow)
    ids = set()
    for extra in LabTopologyNode.objects.filter(
        topology_id__in=topo_qs.values('pk'), node_type='chassis',
    ).values_list('extra', flat=True):
        try:
            ids.add(int((extra or {}).get('chassis_id')))
        except (TypeError, ValueError):
            continue
    return set(qs.filter(pk__in=ids).values_list('pk', flat=True))


def collect_all_topologies(
    topology_id: Optional[int] = None,
    *,
    state: Optional[CollectorState] = None,
    workers: int = MAX_COLLECT_WORKERS,
) -> int:
    """One live/seeded collect cycle.

    Chassis /portstats is fetched at most once per chassis per cycle.
    """
    own_state = state is None
    if own_state:
        state = CollectorState()
        state.load_if_counters()

    topo_qs = LabTopology.objects.filter(metrics_collection_enabled=True)
    if topology_id:
        topo_qs = topo_qs.filter(pk=topology_id)
    allow = collector_topology_allowlist()
    if allow is not None:
        topo_qs = topo_qs.filter(pk__in=allow)
    mode = collector_mode()
    total = 0
    now = timezone.now()
    try:
        workers = collector_max_workers()
        timeout = collector_node_timeout_seconds()
    except Exception:
        workers = max(1, int(workers or MAX_COLLECT_WORKERS))
        timeout = NODE_COLLECT_TIMEOUT

    if mode == 'seeded':
        for topo in topo_qs:
            total += seed_topology_metrics(topo.pk, backfill_points=1, now=now)
        if own_state:
            state.persist_if_counters()
        return total
    if mode == 'idle':
        if own_state:
            state.persist_if_counters()
        return 0

    node_types = collector_node_types()
    seed_discards = collector_switch_discards_seeded()
    collected_chassis: Set[int] = set()
    wanted = target_chassis_ids()
    for topo in topo_qs:
        if seed_discards:
            has_recent = LabMetricSample.objects.using('np_timeseries').filter(
                topology_id=topo.pk, metric='input_discards',
                sampled_at__gte=now - timedelta(hours=1),
            ).exists()
            total += seed_switch_discards(
                topo.pk, now=now,
                backfill_points=1 if has_recent else 24,
                state=state,
            )
        nodes = list(
            LabTopologyNode.objects.filter(topology_id=topo.pk).select_related('device')
        )
        if node_types is not None:
            nodes = [n for n in nodes if (n.node_type or '').lower() in node_types]
        # Skip chassis already collected this cycle, or outside the active scope.
        filtered = []
        for node in nodes:
            extra = node.extra or {}
            try:
                cid = int(extra.get('chassis_id') or 0)
            except (TypeError, ValueError):
                cid = 0
            is_chassis = (node.node_type == 'chassis') or bool(cid)
            if is_chassis:
                if not cid or cid not in wanted or cid in collected_chassis:
                    continue
            filtered.append(node)
        if not filtered:
            continue
        with ThreadPoolExecutor(max_workers=min(workers, len(filtered))) as pool:
            futures = {
                pool.submit(
                    _collect_topology_node_safe, topo.pk, node, state, sampled_at=None,
                ): node
                for node in filtered
            }
            for fut in as_completed(futures):
                node = futures[fut]
                try:
                    total += fut.result(timeout=timeout)
                    extra = node.extra or {}
                    try:
                        collected_chassis.add(int(extra.get('chassis_id')))
                    except (TypeError, ValueError):
                        pass
                except Exception as e:
                    logger.warning(
                        'collector skip topo=%s node=%s: %s',
                        topo.pk, node.pk, e, exc_info=True,
                    )
        state.event_buffer.flush()

    # Chassis in scope but not present as a topology node.
    wanted = target_chassis_ids()
    missing = wanted - collected_chassis
    if missing:
        class _Shim:
            def __init__(self, chassis_id):
                self.pk = 0
                self.extra = {'chassis_id': chassis_id}

        for cid in sorted(missing):
            ch = KeysightChassis.objects.filter(pk=cid).first()
            if not ch:
                continue
            try:
                total += collect_chassis(0, _Shim(cid), ch, state, sampled_at=now)
                collected_chassis.add(cid)
            except Exception as e:
                logger.warning('collector skip chassis=%s: %s', cid, e, exc_info=True)
        state.event_buffer.flush()
    close_old_connections()
    if own_state:
        state.persist_if_counters()
    return total
