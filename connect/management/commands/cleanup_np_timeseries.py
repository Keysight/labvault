"""CLI/loop orchestration for bounded np_timeseries retention."""
from __future__ import annotations

import logging
import os
import time

from django.core.management.base import BaseCommand
from django.utils import timezone

from connect.models import RetentionRun
from connect.np_timeseries_retention import current_policy, run_retention
from connect.runtime_settings import get_setting, resolve_all, wait_for_next_cycle
from connect.service_runs import begin_run, finish_run

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Prune np_timeseries using the saved age-or-disk policy (legacy 7d/31d when unset).'

    def add_arguments(self, parser):
        parser.add_argument('--loop', action='store_true')
        parser.add_argument('--interval', type=int, default=0)
        parser.add_argument('--dry-run', action='store_true')
        parser.add_argument('--batch', type=int, default=0)
        parser.add_argument('--raw-days', type=int, default=0)
        parser.add_argument('--history-days', type=int, default=0)

    def handle(self, *args, **options):
        if options['loop']:
            while True:
                snap = resolve_all()
                interval = options['interval'] or int(
                    get_setting('retention_check_interval_seconds') or 86400
                )
                started = time.monotonic()
                self._run(options)
                wait_for_next_cycle(interval, started_at=started, revision=snap.revision)
        else:
            self._run(options)

    def _run(self, options) -> None:
        queued = RetentionRun.objects.filter(status='queued', trigger='manual').order_by('pk').first()
        run_row = queued
        trigger = 'manual' if queued else 'scheduled'
        if queued:
            queued.status = 'running'
            queued.started_at = timezone.now()
            queued.save(update_fields=['status', 'started_at'])
        svc = begin_run('retention', detail={'trigger': trigger})
        result = run_retention(
            dry_run=bool(options.get('dry_run')),
            trigger=trigger,
            run=run_row,
        )
        finish_run(
            svc,
            status='ok' if result.get('ok') else 'error',
            items_ok=int(result.get('deleted') or 0),
            error=result.get('error') or '',
            detail=result,
        )
        if result.get('ok'):
            self.stdout.write(self.style.SUCCESS(
                f"Deleted {result.get('deleted', 0)} row(s) stop={result.get('stop_reason') or result.get('plan', {}).get('stop_reason', '')}"
            ))
        else:
            msg = result.get('error') or 'failed'
            if msg == 'already running':
                self.stdout.write('cleanup already running; skipped')
            else:
                self.stderr.write(self.style.ERROR(msg))
