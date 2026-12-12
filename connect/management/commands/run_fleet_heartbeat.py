"""Run the fleet heartbeat worker."""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from connect.fleet_heartbeat import heartbeat_interval_seconds, run_heartbeat_tick
from connect.runtime_settings import resolve_all, wait_for_next_cycle
from connect.service_runs import begin_run, finish_run
import time


class Command(BaseCommand):
    help = 'Poll AresONE/Keysight chassis heartbeats and update shared cache.'

    def add_arguments(self, parser):
        parser.add_argument('--interval', type=int, default=0, help='Explicit operator override (visible in ServiceRun).')
        parser.add_argument('--once', action='store_true', help='Run a single tick and exit')

    def handle(self, *args, **options):
        explicit = options['interval'] or None
        if options['once']:
            payload = run_heartbeat_tick()
            self.stdout.write(self.style.SUCCESS(
                f"tick ok mode={payload.get('mode')} chassis={payload.get('counts', {}).get('total')}"
            ))
            return
        self.stdout.write('Starting fleet heartbeat worker (registry cadence)')
        while True:
            snap = resolve_all()
            interval = int(explicit or heartbeat_interval_seconds())
            started = time.monotonic()
            run = begin_run('heartbeat', detail={'interval': interval, 'override': bool(explicit), 'revision': snap.revision})
            try:
                payload = run_heartbeat_tick()
                counts = payload.get('counts') or {}
                finish_run(
                    run, status='ok',
                    items_ok=int(counts.get('heartbeat_ok') or 0),
                    items_total=int(counts.get('total') or 0),
                    items_failed=int(counts.get('halt_suspect') or 0),
                    detail={'mode': payload.get('mode')},
                )
                self.stdout.write(
                    f"heartbeat tick mode={payload.get('mode')} "
                    f"ok={counts.get('heartbeat_ok')}/{counts.get('total')} "
                    f"halt={counts.get('halt_suspect')} revision={snap.revision}"
                )
            except Exception as exc:
                close_old_connections()
                finish_run(run, status='error', error=str(exc))
                self.stderr.write(f'heartbeat tick failed: {exc}')
            wait_for_next_cycle(interval, started_at=started, revision=snap.revision)
