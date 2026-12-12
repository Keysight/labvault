#!/usr/bin/env python3
"""Baseline checks for the five customer reliability issues (customer fleet reliability)."""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from typing import Any, Dict, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "connect.settings")

import django

django.setup()

from connect.fleet_api_views import fleet_ports_telemetry  # noqa: E402
from connect.fleet_api_views import fleet_summary  # noqa: E402
from connect.fleet_api_views import enrich_fleet_port_samples  # noqa: E402
from connect.fleet_heartbeat import run_heartbeat_tick  # noqa: E402
from connect import metric_collectors as mc  # noqa: E402
from connect.models import KeysightChassis  # noqa: E402
from connect.models import LabMetricSample, LabTopology, LabTopologyNode  # noqa: E402
from connect.keysight_drivers import get_driver  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from django.test import RequestFactory  # noqa: E402
from django.utils import timezone  # noqa: E402


def issue1_heartbeat_stall(payload, elapsed: float) -> dict:
    return {
        "tick_elapsed_s": elapsed,
        "chassis_count": len(payload.get("chassis") or []),
        "stall_likely": elapsed > 45,
    }


def issue2_xgs12_port_collisions() -> dict:
    ch = KeysightChassis.objects.filter(chassis_type="xgs12", status="online").first()
    if not ch:
        return {"skipped": True, "reason": "no online xgs12"}
    drv = get_driver(ch)
    pr = drv.get_ports()
    if not pr.success:
        return {"error": "get_ports failed", "ip": ch.ip_address}
    keys: dict[str, list] = {}
    for p in pr.data:
        disp = drv._port_display_name(p)
        card = p.get("card_number", 0)
        k = f"{card}.{disp}"
        keys.setdefault(k, []).append(p.get("port_number"))
    dups = {k: v for k, v in keys.items() if len(v) > 1}
    return {
        "xgs12_ip": ch.ip_address,
        "ports": len(pr.data),
        "duplicate_keys": len(dups),
        "samples": list(dups.items())[:5],
    }


def _call_authed_view(view, *, path: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Call an authenticated GET view and parse the JSON body.

    The view itself does the auth gating; this helper just provides a request
    with a logged-in admin user so we can capture evidence without external HTTP.
    """
    rf = RequestFactory()
    admin = get_user_model().objects.filter(username="admin").first()
    req = rf.get(path, HTTP_HOST="localhost")
    req.user = admin
    resp = view(req)
    return json.loads(resp.content), {"status_code": getattr(resp, "status_code", None)}


def issue3_telemetry_bps_discarded() -> dict:
    # Live check: the fleet telemetry API should enrich bps from the freshest samples.
    ports_payload, raw = _call_authed_view(
        fleet_ports_telemetry, path="/api/fleet/ports/telemetry.json"
    )
    ports = ports_payload.get("ports") or []
    with_bps = sum(
        1
        for p in ports
        if p.get("bps_in") is not None and float(p.get("bps_in") or 0) != 0
    )

    # Diagnostic: do the freshest `bps_in/bps_out` samples exist for the
    # same resource keys the enrichment would consider?
    diag = {}
    try:
        from connect.topology_resource_catalog import port_resource_key, read_labels_for_ports
        from django.utils import timezone as dj_tz

        if ports:
            p0 = ports[0]
            chassis_id = int(p0.get("chassis_id") or 0)
            # Mirror enrich_fleet_port_samples candidate construction for one port.
            as_ports = [{
                'card_number': p0.get('slot'),
                'port_number': p0.get('port'),
                'port_display': p0.get('port_display') or '',
                'fully_qualified_port_name': p0.get('fully_qualified_port_name') or '',
                'chassis_type': p0.get('chassis_type') or '',
            }]
            labels = read_labels_for_ports(as_ports, chassis_type=as_ports[0]['chassis_type'])
            nodes = LabTopologyNode.objects.filter(node_type='chassis', extra__chassis_id=chassis_id).only('pk', 'extra')
            keys = set()
            for node in nodes:
                for label_list in labels:
                    for lbl in label_list:
                        if lbl:
                            keys.add(port_resource_key(node.pk, lbl))
            since = dj_tz.now()
            from datetime import timedelta as td
            since = since - td(hours=1)
            diag['candidate_keys_count'] = len(keys)
            if keys:
                qs = LabMetricSample.objects.using('np_timeseries').filter(
                    resource_key__in=list(keys),
                    metric__in=('bps_in', 'bps_out'),
                    sampled_at__gte=since,
                )
                diag['bps_samples_recent'] = qs.count()
    except Exception as exc:
        diag = {'diagnostic_error': str(exc)}

    # Deterministic check: exercise the same enrichment helper used by the API.
    # This avoids brittle source-text heuristics and ensures the join logic works.
    now = timezone.now()
    chassis = KeysightChassis.objects.order_by("pk").first()
    topo = LabTopology.objects.create(name=f"repro-telemetry-join-{uuid.uuid4().hex[:10]}")
    try:
        node = LabTopologyNode.objects.create(
            topology=topo,
            node_type="chassis",
            label="ixia-join",
            extra={"chassis_id": chassis.pk},
        )
        # Resource key convention expected by enrich_fleet_port_samples.
        resource_key = f"node_{node.pk}__1.1"
        LabMetricSample.objects.using("np_timeseries").create(
            topology_id=topo.pk,
            resource_key=resource_key,
            metric="bps_in",
            value=10e9,
            sampled_at=now - timezone.timedelta(minutes=5),
        )
        LabMetricSample.objects.using("np_timeseries").create(
            topology_id=topo.pk,
            resource_key=resource_key,
            metric="bps_in",
            value=100e9,
            sampled_at=now,
        )
        ports_for_join = [{
            "chassis_id": node.extra["chassis_id"],
            "slot": 1,
            "port": 1,
            "chassis_type": "xgs12",
            "port_display": "1.1",
            "bps_in": 0,
            "bps_out": 0,
            "sample_age_s": None,
        }]
        coverage = enrich_fleet_port_samples(ports_for_join)
        join_bps_in = float(ports_for_join[0].get("bps_in") or 0)
        join_age = ports_for_join[0].get("sample_age_s")
        join_ok = join_bps_in == 100e9 and join_age is not None
    finally:
        # Cleanup synthetic evidence so it doesn't pollute subsequent runs.
        LabMetricSample.objects.using("np_timeseries").filter(topology_id=topo.pk).delete()
        LabTopologyNode.objects.filter(topology=topo).delete()
        LabTopology.objects.filter(pk=topo.pk).delete()

    return {
        "ports_in_api": len(ports),
        "nonzero_bps_in": with_bps,
        "issue3_diag": diag,
        "enrichment_helper_join_ok": join_ok,
        "enrichment_helper_coverage": coverage,
        "raw_view_call": raw,
    }


def issue4_online_when_api_failed(payload) -> dict:
    rows = []
    for row in payload.get("chassis") or []:
        if row.get("api_probe") not in ("ok", ""):
            if row.get("last_probe_ok") and row.get("status") == "online":
                rows.append(
                    {
                        "ip": row.get("ip_address"),
                        "api_probe": row.get("api_probe"),
                        "status": row.get("status"),
                    }
                )
    return {"mislabeled_online_count": len(rows), "samples": rows[:8]}


def issue5_ops() -> dict:
    cap = getattr(mc, "_MAX_PULSE_WRITE_BPS", None)
    margin = os.environ.get("LABVAULT_PORT_BPS_MARGIN", "1.25")
    return {
        "pulse_write_cap_bps": cap,
        "cap_is_1gbps": cap == 1e9,
        "port_bps_margin_env": margin,
        "fixed_cap_removed": cap is None,
        "compose_metrics_prune": "retention service in compose",
    }


def main() -> int:
    t0 = time.monotonic()
    hb_payload = run_heartbeat_tick()
    hb_elapsed = round(time.monotonic() - t0, 2)

    evidence_root = Path(os.environ.get("LABVAULT_EVIDENCE_DIR") or "var/reliability-evidence").resolve()
    ts = datetime.now(dt_timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = uuid.uuid4().hex[:10]
    run_dir = evidence_root / f"{ts}-{run_id}"
    run_dir.mkdir(parents=True, exist_ok=False)

    def git_rev() -> str:
        import subprocess

        try:
            return (
                subprocess.check_output(
                    ["git", "rev-parse", "--short", "HEAD"],
                    cwd=Path(__file__).resolve().parents[1],
                )
                .decode("utf-8")
                .strip()
            )
        except Exception:
            return "unknown"

    issues = {
        "issue1_heartbeat_stall": issue1_heartbeat_stall(hb_payload, hb_elapsed),
        "issue2_xgs12_collisions": issue2_xgs12_port_collisions(),
        "issue3_telemetry_bps": issue3_telemetry_bps_discarded(),
        "issue4_online_auth_fail": issue4_online_when_api_failed(hb_payload),
        "issue5_ops": issue5_ops(),
    }

    # Ensure the chassis cache is warm so /api/fleet/ports/telemetry.json
    # returns actual port rows in live mode (it enriches cached ports only).
    # This keeps the evidence harness deterministic even after cache TTL expiry.
    from connect.keysight_views import _ensure_chassis_data_cached  # noqa: E402

    online_chassis = list(KeysightChassis.objects.filter(status="online").order_by("pk"))
    _ensure_chassis_data_cached(online_chassis, max_workers=6, max_fetch=len(online_chassis))

    # Snapshots (redacted by design: these endpoints do not include chassis credentials).
    telemetry_ports, _raw_t = _call_authed_view(
        fleet_ports_telemetry, path="/api/fleet/ports/telemetry.json"
    )
    fleet_summary_payload, _raw_s = _call_authed_view(fleet_summary, path="/api/fleet/summary.json")

    manifest = {
        "generated_at_utc": datetime.now(dt_timezone.utc).isoformat(),
        "git_rev": git_rev(),
        "run_id": run_id,
        "python": sys.version,
        "issues": issues,
        "snapshots": {
            "heartbeat_tick.json": True,
            "telemetry_ports.json": True,
            "fleet_summary.json": True,
        },
    }

    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")
    (run_dir / "heartbeat_tick.json").write_text(
        json.dumps(hb_payload, indent=2, default=str), encoding="utf-8"
    )
    (run_dir / "telemetry_ports.json").write_text(
        json.dumps(telemetry_ports, indent=2, default=str), encoding="utf-8"
    )
    (run_dir / "fleet_summary.json").write_text(
        json.dumps(fleet_summary_payload, indent=2, default=str), encoding="utf-8"
    )

    out = {"issues": issues, "evidence_dir": str(run_dir)}
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())