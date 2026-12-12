"""Persistent worker-cycle records for heartbeat, collector, retention, sampler, doctor."""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Optional

from django.utils import timezone

from connect.models import ServiceRun
from connect.runtime_settings import current_revision


def begin_run(service: str, *, items_total: int = 0, detail: Optional[dict] = None) -> ServiceRun:
    return ServiceRun.objects.create(
        service=service,
        started_at=timezone.now(),
        status='running',
        items_total=items_total,
        detail_json=detail or {},
        config_revision=current_revision(),
    )


def finish_run(
    run: Optional[ServiceRun],
    *,
    status: str = 'ok',
    error: str = '',
    items_ok: int = 0,
    items_failed: int = 0,
    items_total: Optional[int] = None,
    detail: Optional[dict[str, Any]] = None,
) -> Optional[ServiceRun]:
    if run is None:
        return None
    now = timezone.now()
    run.finished_at = now
    run.duration_ms = max(0, int((now - run.started_at).total_seconds() * 1000))
    run.status = status
    run.error = error or ''
    run.items_ok = items_ok
    run.items_failed = items_failed
    if items_total is not None:
        run.items_total = items_total
    if detail:
        merged = dict(run.detail_json or {})
        merged.update(detail)
        run.detail_json = merged
    run.save()
    return run


def prune_old_runs(*, keep_days: int = 30) -> int:
    cutoff = timezone.now() - timedelta(days=keep_days)
    deleted, _ = ServiceRun.objects.filter(started_at__lt=cutoff).delete()
    return deleted
