"""Collect lab topology metrics into np_timeseries (daemon or one-shot)."""
from __future__ import annotations

import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from connect.metric_collectors import (
    CollectorState,
    collect_all_topologies,
    collector_mode,
    collector_topology_allowlist,
)
from connect.runtime_settings import get_setting, resolve_all, wait_for_next_cycle
from connect.service_runs import begin_run, finish_run

logger = logging.getLogger('labvault.collect_topology_metrics')


class Command(BaseCommand):
    help = 'Collect CPU/mem/traffic and OCS patch events (registry cadence).'

    def add_arguments(self, parser):
        parser.add_argument('--topology-id', type=int, default=None)
        parser.add_argument('--daemon', action='store_true')
        parser.add_argument('--interval', type=int, default=0, help='Explicit operator override')
        parser.add_argument('--workers', type=int, default=0)

    def handle(self, *args, **options):
        topo_id = options.get('topology_id')
        daemon = options.get('daemon')
        explicit = int(options.get('interval') or 0) or None
        state = CollectorState()
        state.load_if_counters()

        def tick():
            n = collect_all_topologies(topology_id=topo_id, state=state)
            state.persist_if_counters()
            return n

        if not daemon:
            n = tick()
            self.stdout.write(self.style.SUCCESS(f'Wrote {n} metric sample(s)'))
            return

        self.stdout.write(
            f'Daemon mode={collector_mode()} topology_id={topo_id or "all"} '
            f'allowlist={collector_topology_allowlist() or "all"}'
        )
        while True:
            snap = resolve_all()
            interval = explicit or int(get_setting('collector_interval_seconds') or 300)
            started = time.monotonic()
            run = begin_run('collector', detail={'interval': interval, 'revision': snap.revision, 'override': bool(explicit)})
            try:
                n = tick()
                finish_run(run, status='ok' if collector_mode() != 'idle' else 'idle', items_ok=n, items_total=n)
                self.stdout.write(f'[{timezone.now():%H:%M:%S}] wrote {n} metric sample(s) revision={snap.revision}')
            except Exception as e:
                close_old_connections()
                finish_run(run, status='error', error=str(e))
                logger.exception('collect_topology_metrics loop failed: %s', e)
                self.stderr.write(self.style.ERROR(str(e)))
            wait_for_next_cycle(interval, started_at=started, revision=snap.revision)
