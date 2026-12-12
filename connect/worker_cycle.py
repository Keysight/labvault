"""Shared worker loop: snapshot at cycle start, skip missed starts, 5s revision recheck."""
from __future__ import annotations

import time
from typing import Callable, Optional

from connect.runtime_settings import resolve_all, wait_for_next_cycle
from connect.service_runs import begin_run, finish_run


def run_managed_loop(
    service: str,
    tick: Callable,
    interval_key: str,
    *,
    once: bool = False,
    explicit_interval: Optional[int] = None,
    stdout=None,
) -> None:
    def log(msg: str) -> None:
        if stdout is not None:
            stdout.write(msg)

    while True:
        snap = resolve_all()
        interval = int(explicit_interval or snap.values.get(interval_key) or 60)
        started = time.monotonic()
        run = begin_run(service, detail={'revision': snap.revision, 'interval': interval})
        try:
            result = tick(snap) or {}
            finish_run(
                run,
                status=result.get('status', 'ok'),
                items_ok=result.get('items_ok', 0),
                items_failed=result.get('items_failed', 0),
                items_total=result.get('items_total', 0),
                detail=result.get('detail'),
                error=result.get('error', ''),
            )
        except Exception as exc:
            finish_run(run, status='error', error=str(exc))
            log(f'{service} tick failed: {exc}')
        if once:
            return
        wait_for_next_cycle(interval, started_at=started, revision=snap.revision)
