"""Driver factory for Keysight/Ixia chassis (``KeysightChassis`` rows).

Unlike :mod:`connect.drivers`, these drivers do not subclass ``BaseDriver``; they
share a duck-typed interface (``probe``, ``get_chassis_info``, ``get_cards``,
``get_ports``, ``get_health``, ``get_sensors``, ``get_licenses``, ``get_lldp_ssh``,
port/card operations, snapshot stubs) and return
:class:`connect.keysight_drivers.ixos.DriverResult`.

Selection is by ``KeysightChassis.chassis_type``: values in ``KCOS_TYPES`` get
:class:`~connect.keysight_drivers.kcos.KCOSDriver`; everything else gets
:class:`~connect.keysight_drivers.ixos.IxOSDriver`. ``bps.BPSDriver`` is not
returned here; KCOS code instantiates it directly when it needs BPS topology.
"""
import os
import time

from .ixos import IxOSDriver
from .kcos import KCOSDriver

# Chassis types that run KCOS instead of IxOS
KCOS_TYPES = {'aps_m1010', 'aps_m8400', 'aps_standalone', 'aresone_htrex', 'trex'}


def _build_driver(chassis, host: str):
    """Instantiate the KCOS or IxOS driver for *host* using the chassis credentials."""
    if chassis.chassis_type in KCOS_TYPES:
        return KCOSDriver(
            ip=host,
            username=chassis.username,
            password=chassis.password,
        )
    return IxOSDriver(
        ip=host,
        username=chassis.username,
        password=chassis.password,
        hostname=(chassis.hostname or '').strip(),
        chassis_type=(chassis.chassis_type or '').strip(),
        chassis_id=getattr(chassis, 'pk', None),
    )


def _remember_ixos_host(chassis_id: int, host: str) -> None:
    from connect.cache_utils import cache_set
    cache_set(f'ixos:last_host:{chassis_id}', host, 86400)


def preferred_connect_hosts(chassis) -> list[str]:
    """Connect targets with the last host that completed ``/chassis`` first.

    Cache read only — no chassis I/O. Heartbeat uses this so driver selection
    does not log in to every alias before the real probe.
    """
    from connect.cache_utils import cache_get
    targets = [t for t in (getattr(chassis, 'connect_targets', None) or []) if t]
    if not targets:
        addr = getattr(chassis, 'connect_address', '') or ''
        targets = [addr] if addr else []
    remembered = cache_get(f'ixos:last_host:{getattr(chassis, "pk", "")}')
    ordered: list[str] = []
    if remembered and remembered in targets:
        ordered.append(remembered)
    for host in targets:
        if host not in ordered:
            ordered.append(host)
    return ordered


def _probe_budget_seconds() -> float:
    try:
        from connect.runtime_settings import get_setting
        return max(3.0, min(60.0, float(get_setting('ixos_probe_budget_seconds') or 20)))
    except Exception:
        try:
            return max(1.0, float(os.environ.get('LABVAULT_IXOS_PROBE_BUDGET_S', '20')))
        except (TypeError, ValueError):
            return 20.0


def probe_ixos_bounded(chassis, deadline: float):
    """Probe IxOS targets until ``/chassis`` succeeds, the budget ends, or credentials fail.

    TCP 443 must be open on the candidate before any login. ``auth_failed`` and
    ``lockout`` do not continue to the next alias. Returns ``(driver, status)``.
    """
    from connect.reachability import tcp_connect
    hosts = preferred_connect_hosts(chassis) or ['']
    last_driver = _build_driver(chassis, hosts[0])
    last_probe = 'unreachable'
    for host in hosts:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            last_probe = 'unreachable'
            break
        if not tcp_connect(host, 443, timeout_s=min(2.0, max(0.2, remaining))):
            last_driver = _build_driver(chassis, host)
            last_probe = 'unreachable'
            continue
        drv = _build_driver(chassis, host)
        last_driver = drv
        probe = drv.probe(deadline=deadline) if hasattr(drv, 'probe') else 'ok'
        last_probe = probe
        if probe == 'ok':
            pk = getattr(chassis, 'pk', None)
            if pk is not None and host:
                _remember_ixos_host(pk, host)
            return drv, 'ok'
        if probe in ('auth_failed', 'lockout'):
            break
    return last_driver, last_probe


def get_driver(chassis):
    """Return the appropriate driver for the given chassis model object.

    APS / KCOS chassis keep the previous probe-until-ok selection. IxOS with one
    target does no network I/O here. IxOS with several targets prefers the last
    working host, requires TCP 443, stays inside one wall-clock budget, and does
    not try another alias after an authentication failure or lockout.
    """
    targets = list(chassis.connect_targets or [])
    if chassis.chassis_type in KCOS_TYPES:
        if len(targets) <= 1:
            return _build_driver(chassis, targets[0] if targets else chassis.connect_address)
        for host in targets:
            drv = _build_driver(chassis, host)
            if hasattr(drv, 'probe') and drv.probe() == 'ok':
                return drv
        return _build_driver(chassis, targets[0])
    if len(targets) <= 1:
        return _build_driver(chassis, targets[0] if targets else chassis.connect_address)
    drv, _status = probe_ixos_bounded(chassis, time.monotonic() + _probe_budget_seconds())
    return drv
