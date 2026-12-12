"""Bounded np_timeseries retention: days or estimated-live-bytes disk mode.

Days with no saved override keep the deployment two-tier cutoffs (7d raw / 31d
history). Disk mode deletes globally oldest-first across the five telemetry
models, never crossing the recent-history floor, and stops on live-byte target.
"""
from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

from django.db import connections, transaction
from django.utils import timezone

from connect.models import (
    LabMetricRollup,
    LabMetricSample,
    LabResourceEvent,
    LabvaultGlobalPrefs,
    NPResourceSample,
    PortUsageSample,
    RetentionRun,
)
from connect.runtime_settings import get_setting, resolve_all

logger = logging.getLogger(__name__)

TS_DB = 'np_timeseries'

TABLES = (
    ('NPResourceSample', NPResourceSample, 'timestamp', 0),
    ('PortUsageSample', PortUsageSample, 'started_at', 1),
    ('LabMetricSample', LabMetricSample, 'sampled_at', 2),
    ('LabMetricRollup', LabMetricRollup, 'bucket_start', 3),
    ('LabResourceEvent', LabResourceEvent, 'started_at', 4),
)


def _positive_int(raw, default: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _backend() -> str:
    engine = str(connections[TS_DB].settings_dict.get('ENGINE') or '')
    return 'postgresql' if 'postgres' in engine else 'sqlite'


def sqlite_file_bytes() -> int:
    name = connections[TS_DB].settings_dict.get('NAME')
    if not name:
        return 0
    total = 0
    for suffix in ('', '-wal', '-shm'):
        path = f'{name}{suffix}'
        try:
            total += os.path.getsize(path)
        except OSError:
            continue
    return total


def postgres_sizes() -> dict[str, Any]:
    with connections[TS_DB].cursor() as cur:
        cur.execute('SELECT pg_database_size(current_database())')
        physical = int(cur.fetchone()[0] or 0)
        cur.execute(
            """
            SELECT COALESCE(SUM(n_live_tup),0), COALESCE(SUM(n_dead_tup),0)
            FROM pg_stat_user_tables
            """
        )
        live_t, dead_t = cur.fetchone()
    return {
        'physical_bytes': physical,
        'live_tuples': int(live_t or 0),
        'dead_tuples': int(dead_t or 0),
    }


def estimated_live_bytes() -> tuple[int, str]:
    """Return (bytes, method). method is unknown when we cannot estimate."""
    if _backend() == 'sqlite':
        return sqlite_file_bytes(), 'sqlite_main_wal_shm'
    try:
        sizes = postgres_sizes()
        sample_count = 0
        sample_bytes = 0
        with connections[TS_DB].cursor() as cur:
            for _name, model, _field, _rank in TABLES:
                table = model._meta.db_table
                cur.execute(f'SELECT COUNT(*) FROM {table}')
                sample_count += int(cur.fetchone()[0] or 0)
            cur.execute(
                """
                SELECT COALESCE(SUM(pg_total_relation_size(oid)),0)
                FROM pg_class
                WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace
                """
            )
            rel = int(cur.fetchone()[0] or 0)
        if sample_count <= 0:
            return 0, 'postgres_empty'
        # Prefer relation size * live/(live+dead) when stats exist.
        live = sizes['live_tuples']
        dead = sizes['dead_tuples']
        if live + dead > 0:
            frac = live / (live + dead)
            return int(rel * frac), 'postgres_live_frac'
        avg = max(64, rel // max(1, sample_count))
        return int(sample_count * avg), 'postgres_row_avg'
    except Exception:
        logger.debug('live-bytes estimate failed', exc_info=True)
        return 0, 'unknown'


def volume_headroom_bytes() -> tuple[Optional[int], str]:
    if _backend() == 'sqlite':
        name = connections[TS_DB].settings_dict.get('NAME')
        try:
            usage = os.statvfs(os.path.dirname(str(name)) or '.')
            free = usage.f_bavail * usage.f_frsize
            return int(free), 'sqlite_fs'
        except OSError:
            return None, 'unknown'
    # PostgreSQL: do not infer from the web filesystem.
    return None, 'unknown'


def metrics_reserve_bytes(fs_total: Optional[int] = None) -> int:
    if fs_total and fs_total > 0:
        return int(max(10 * 1024 ** 3, 0.15 * fs_total))
    return 10 * 1024 ** 3


@dataclass
class RetentionPlan:
    mode: str
    revision: int
    raw_cutoff: Optional[datetime] = None
    history_cutoff: Optional[datetime] = None
    floor_at: Optional[datetime] = None
    live_bytes: int = 0
    live_method: str = ''
    budget_bytes: int = 0
    high_water: int = 0
    low_water: int = 0
    batch: int = 5000
    incremental_vacuum: bool = False
    rows_preview: dict[str, int] = field(default_factory=dict)
    stop_reason: str = ''
    warnings: list[str] = field(default_factory=list)


def current_policy() -> dict[str, Any]:
    snap = resolve_all()
    prefs = LabvaultGlobalPrefs.objects.get_or_create(singleton_key='default')[0]
    return {
        'mode': snap.values.get('retention_mode') or '',
        'days': snap.values.get('retention_days'),
        'budget_gib': snap.values.get('retention_disk_budget_gib'),
        'min_recent_hours': int(snap.values.get('retention_min_recent_hours') or 24),
        'low_water_pct': int(snap.values.get('retention_low_water_pct') or 85),
        'batch': int(snap.values.get('retention_batch_rows') or 5000),
        'interval': int(snap.values.get('retention_check_interval_seconds') or 86400),
        'incremental_vacuum': bool(snap.values.get('retention_sqlite_incremental_vacuum')),
        'revision': snap.revision,
        'metrics_writes_paused': bool(prefs.metrics_writes_paused),
        'hysteresis_active': bool(prefs.retention_hysteresis_active),
        'floor_blocked': bool(prefs.retention_floor_blocked),
    }


def build_plan(*, preview: bool = True) -> RetentionPlan:
    policy = current_policy()
    now = timezone.now()
    live, method = estimated_live_bytes()
    batch = max(500, min(20000, int(policy['batch'])))
    plan = RetentionPlan(
        mode=policy['mode'] or 'deployment',
        revision=policy['revision'],
        live_bytes=live,
        live_method=method,
        batch=batch,
        incremental_vacuum=bool(policy['incremental_vacuum']),
        floor_at=now - timedelta(hours=int(policy['min_recent_hours'] or 24)),
    )
    if policy['mode'] == 'days':
        cutoff = now - timedelta(days=int(policy['days']))
        plan.raw_cutoff = cutoff
        plan.history_cutoff = cutoff
    elif policy['mode'] == 'disk':
        budget = int(policy['budget_gib'] or 0) * 1024 ** 3
        plan.budget_bytes = budget
        plan.high_water = budget
        plan.low_water = int(budget * (int(policy['low_water_pct']) / 100.0))
        if method == 'unknown':
            plan.stop_reason = 'unknown_headroom'
            plan.warnings.append('Live-byte estimate unavailable; disk mode will not delete.')
    else:
        raw_days = _positive_int(os.environ.get('LABVAULT_METRICS_RAW_RETENTION_DAYS'), 7)
        hist_days = _positive_int(os.environ.get('LABVAULT_METRICS_HISTORY_RETENTION_DAYS'), 31)
        plan.raw_cutoff = now - timedelta(days=raw_days)
        plan.history_cutoff = now - timedelta(days=hist_days)
        plan.mode = 'deployment'
    if preview:
        plan.rows_preview = _preview_counts(plan)
    return plan


def _cutoff_for(plan: RetentionPlan, model) -> Optional[datetime]:
    if plan.mode == 'disk':
        return plan.floor_at
    if model is LabMetricSample:
        cutoff = plan.raw_cutoff
    else:
        cutoff = plan.history_cutoff
    if cutoff is None:
        return None
    if plan.floor_at is not None:
        return min(cutoff, plan.floor_at)
    return cutoff


def _preview_counts(plan: RetentionPlan) -> dict[str, int]:
    counts = {}
    for name, model, field, _rank in TABLES:
        cutoff = _cutoff_for(plan, model)
        if cutoff is None:
            counts[name] = 0
            continue
        qs = model.objects.using(TS_DB).filter(**{f'{field}__lt': cutoff})
        counts[name] = qs.count()
    return counts



def ensure_time_indexes() -> None:
    """Best-effort oldest-first indexes. PostgreSQL uses IF NOT EXISTS; SQLite ignores failure."""
    statements = [
        'CREATE INDEX IF NOT EXISTS connect_lms_sampled_at_pk ON connect_labmetricsample (sampled_at, id)',
        'CREATE INDEX IF NOT EXISTS connect_lmr_bucket_pk ON connect_labmetricrollup (bucket_start, id)',
        'CREATE INDEX IF NOT EXISTS connect_lre_started_pk ON connect_labresourceevent (started_at, id)',
        'CREATE INDEX IF NOT EXISTS connect_nprs_ts_pk ON connect_npresourcesample (timestamp, id)',
        'CREATE INDEX IF NOT EXISTS connect_pus_started_pk ON connect_portusagesample (started_at, id)',
    ]
    try:
        with connections[TS_DB].cursor() as cur:
            for sql in statements:
                cur.execute(sql)
    except Exception:
        logger.debug('ensure_time_indexes skipped', exc_info=True)

def acquire_lock():
    backend = _backend()
    if backend == 'postgresql':
        conn = connections[TS_DB]
        conn.ensure_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(872314001)")
            ok = bool(cur.fetchone()[0])
        if not ok:
            return None

        class _PgLock:
            def close(self):
                with connections[TS_DB].cursor() as c:
                    c.execute("SELECT pg_advisory_unlock(872314001)")

        return _PgLock()
    path = (os.environ.get('LABVAULT_METRICS_PRUNE_LOCK') or '/tmp/labvault_np_timeseries_prune.lock').strip()
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    handle = open(path, 'a+')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    return handle


def release_lock(lock) -> None:
    if lock is None:
        return
    try:
        if hasattr(lock, 'fileno'):
            fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    except Exception:
        logger.debug('retention lock release failed', exc_info=True)


def _oldest_head(plan: RetentionPlan) -> Optional[tuple[datetime, int, int, Any, str]]:
    """Return (ts, rank, pk, model, field) of the globally oldest eligible row."""
    heads = []
    for name, model, field, rank in TABLES:
        cutoff = _cutoff_for(plan, model)
        if cutoff is None:
            continue
        qs = model.objects.using(TS_DB).filter(**{f'{field}__lt': cutoff})
        row = qs.order_by(field, 'pk').values_list(field, 'pk').first()
        if row:
            heads.append((row[0], rank, row[1], model, field, name))
    if not heads:
        return None
    heads.sort(key=lambda x: (x[0], x[1], x[2]))
    ts, rank, pk, model, field, name = heads[0]
    return ts, rank, pk, model, field


def _delete_batch(plan: RetentionPlan) -> int:
    """Delete up to plan.batch oldest eligible rows in (timestamp, rank, pk) order."""
    cutoff_map = {model: _cutoff_for(plan, model) for _n, model, _f, _r in TABLES}
    # Collect a window of candidates from each table, merge, take oldest batch.
    candidates = []
    window = max(plan.batch, 500)
    for name, model, field, rank in TABLES:
        cutoff = cutoff_map[model]
        if cutoff is None:
            continue
        qs = model.objects.using(TS_DB).filter(**{f'{field}__lt': cutoff})
        for ts, pk in qs.order_by(field, 'pk').values_list(field, 'pk')[:window]:
            candidates.append((ts, rank, pk, model, name))
    if not candidates:
        return 0
    candidates.sort(key=lambda x: (x[0], x[1], x[2]))
    chosen = candidates[:plan.batch]
    deleted = 0
    by_model: dict[Any, list[int]] = {}
    for _ts, _rank, pk, model, _name in chosen:
        by_model.setdefault(model, []).append(pk)
    with transaction.atomic(using=TS_DB):
        for model, ids in by_model.items():
            n, _ = model.objects.using(TS_DB).filter(pk__in=ids).delete()
            deleted += n
    return deleted


def sqlite_checkpoint() -> None:
    if _backend() != 'sqlite':
        return
    name = str(connections[TS_DB].settings_dict.get('NAME') or '')
    if not name or name == ':memory:' or 'mode=memory' in name:
        return
    try:
        with connections[TS_DB].cursor() as cur:
            cur.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    except Exception:
        logger.debug('sqlite checkpoint skipped', exc_info=True)


def sqlite_incremental_vacuum() -> None:
    if _backend() != 'sqlite':
        return
    try:
        with connections[TS_DB].cursor() as cur:
            cur.execute('PRAGMA incremental_vacuum')
    except Exception:
        logger.debug('sqlite incremental vacuum skipped', exc_info=True)


def postgres_bloat_report() -> dict[str, Any]:
    if _backend() != 'postgresql':
        return {}
    sizes = postgres_sizes()
    return {
        'physical_bytes': sizes['physical_bytes'],
        'live_tuples': sizes['live_tuples'],
        'dead_tuples': sizes['dead_tuples'],
        'vacuum_full': False,
        'note': 'DELETE frees reusable pages; VACUUM FULL is never run automatically.',
    }


def pause_metrics_writes(reason: str) -> None:
    prefs = LabvaultGlobalPrefs.objects.get_or_create(singleton_key='default')[0]
    prefs.metrics_writes_paused = True
    prefs.save(update_fields=['metrics_writes_paused', 'updated_at'])
    logger.warning('np_timeseries writes paused: %s', reason)


def resume_metrics_writes() -> None:
    prefs = LabvaultGlobalPrefs.objects.get_or_create(singleton_key='default')[0]
    prefs.metrics_writes_paused = False
    prefs.save(update_fields=['metrics_writes_paused', 'updated_at'])


def run_retention(
    *,
    dry_run: bool = False,
    trigger: str = 'scheduled',
    max_seconds: int = 120,
    run: Optional[RetentionRun] = None,
    batch_override: int = 0,
) -> dict[str, Any]:
    lock = acquire_lock()
    if lock is None:
        return {'ok': False, 'error': 'already running', 'deleted': 0}
    started = time.monotonic()
    plan = build_plan(preview=True)
    if batch_override:
        plan.batch = max(500, min(20000, int(batch_override)))
    ensure_time_indexes()
    deleted = 0
    stop = ''
    try:
        if dry_run:
            return {
                'ok': True,
                'dry_run': True,
                'plan': {
                    'mode': plan.mode,
                    'revision': plan.revision,
                    'live_bytes': plan.live_bytes,
                    'live_method': plan.live_method,
                    'rows_preview': plan.rows_preview,
                    'raw_cutoff': plan.raw_cutoff.isoformat() if plan.raw_cutoff else None,
                    'history_cutoff': plan.history_cutoff.isoformat() if plan.history_cutoff else None,
                    'floor_at': plan.floor_at.isoformat() if plan.floor_at else None,
                    'warnings': plan.warnings,
                    'stop_reason': plan.stop_reason,
                },
                'deleted': 0,
            }
        if plan.stop_reason == 'unknown_headroom' and plan.mode == 'disk':
            return {
                'ok': True, 'deleted': 0, 'stop_reason': 'unknown_headroom',
                'plan': {'mode': plan.mode, 'live_method': plan.live_method},
            }
        prefs = LabvaultGlobalPrefs.objects.get_or_create(singleton_key='default')[0]
        if plan.mode == 'disk' and plan.live_bytes <= plan.high_water and not prefs.retention_hysteresis_active:
            return {'ok': True, 'deleted': 0, 'stop_reason': 'under_budget', 'live_bytes': plan.live_bytes}

        target_live = plan.low_water if plan.mode == 'disk' else None
        while True:
            snap = resolve_all()
            if snap.revision != plan.revision:
                stop = 'policy_changed'
                break
            if time.monotonic() - started > max_seconds:
                stop = 'time_limit'
                break
            live, method = estimated_live_bytes()
            if plan.mode == 'disk':
                if method == 'unknown':
                    stop = 'unknown_headroom'
                    break
                if live <= (target_live or 0):
                    stop = 'low_water'
                    prefs.retention_hysteresis_active = False
                    prefs.retention_floor_blocked = False
                    prefs.save(update_fields=['retention_hysteresis_active', 'retention_floor_blocked', 'updated_at'])
                    break
            head = _oldest_head(plan)
            if head is None:
                if plan.mode == 'disk' and live > plan.high_water:
                    stop = 'budget_unmet_floor'
                    prefs.retention_floor_blocked = True
                    prefs.save(update_fields=['retention_floor_blocked', 'updated_at'])
                else:
                    stop = 'no_eligible_rows'
                break
            n = _delete_batch(plan)
            if not n:
                stop = 'no_progress'
                break
            deleted += n
            if _backend() == 'postgresql':
                time.sleep(0.05)
            if plan.mode == 'disk':
                prefs.retention_hysteresis_active = True
                prefs.save(update_fields=['retention_hysteresis_active', 'updated_at'])
            if _backend() == 'sqlite':
                sqlite_checkpoint()
                if plan.incremental_vacuum:
                    sqlite_incremental_vacuum()
            headroom, hmethod = volume_headroom_bytes()
            reserve = metrics_reserve_bytes()
            if headroom is not None and headroom < reserve:
                pause_metrics_writes('reserve_exhausted')
                stop = 'reserve_pause'
                break
        if run is not None:
            run.rows_deleted = deleted
            run.stop_reason = stop
            run.status = 'succeeded' if stop not in ('policy_changed',) else 'stopped'
            run.finished_at = timezone.now()
            run.detail_json = {
                'mode': plan.mode, 'live_bytes': plan.live_bytes, 'bloat': postgres_bloat_report(),
            }
            run.save()
        return {
            'ok': True,
            'deleted': deleted,
            'stop_reason': stop,
            'live_bytes': estimated_live_bytes()[0],
            'mode': plan.mode,
            'trigger': trigger,
            'bloat': postgres_bloat_report(),
        }
    except Exception as exc:
        logger.exception('retention failed')
        if run is not None:
            run.status = 'failed'
            run.error = str(exc)
            run.finished_at = timezone.now()
            run.rows_deleted = deleted
            run.save()
        return {'ok': False, 'error': str(exc), 'deleted': deleted}
    finally:
        release_lock(lock)


def queue_manual_run(*, actor, confirmation_token: str, backup_sha256: str, idempotency_key: str) -> RetentionRun:
    existing = RetentionRun.objects.filter(idempotency_key=idempotency_key).exclude(idempotency_key='').first()
    if existing:
        return existing
    policy = current_policy()
    return RetentionRun.objects.create(
        idempotency_key=idempotency_key,
        status='queued',
        trigger='manual',
        config_revision=policy['revision'],
        policy_json=policy,
        confirmation_token=confirmation_token,
        backup_sha256=backup_sha256,
        actor=actor,
    )


def confirmation_token(actor_id: int, revision: int, policy: dict) -> str:
    blob = f'{actor_id}:{revision}:{policy.get("mode")}:{policy.get("days")}:{policy.get("budget_gib")}'.encode()
    return hashlib.sha256(blob).hexdigest()[:32]
