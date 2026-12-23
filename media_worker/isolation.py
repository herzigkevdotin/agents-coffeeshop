"""Selbstprüfung der Isolation. Fehlt sie, startet der Worker nicht."""

from __future__ import annotations

import os
import socket
from pathlib import Path


def network_problems() -> list[str]:
    """Liefert alle Gründe, warum der Prozess Netzzugang haben könnte."""
    problems = []
    try:
        names = [name for _, name in socket.if_nameindex()]
    except OSError:
        # Das Seccomp-Profil verbietet Sockets; dann liest /sys die Schnittstellen.
        sys_net = Path("/sys/class/net")
        if not sys_net.is_dir():
            return ["interfaces unknown"]
        names = [p.name for p in sys_net.iterdir()]
    problems += [f"interface {name}" for name in names if name != "lo" and not _is_down(name)]
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                # UDP-connect sendet nichts, schlägt ohne Route aber fehl.
                probe.connect(("192.0.2.1" if family == socket.AF_INET else "2001:db8::1", 9))
                problems.append(f"route for {family.name}")
        except OSError:
            pass
    return problems


def _is_down(name: str) -> bool:
    """Tunnel-Platzhalter wie tunl0 existieren in jedem Namespace, sind aber inaktiv."""
    try:
        flags = int(Path(f"/sys/class/net/{name}/flags").read_text(), 16)
    except (OSError, ValueError):
        return False
    return not flags & 0x1


def privilege_problems() -> list[str]:
    problems = []
    if os.geteuid() == 0:
        problems.append("running as root")
    status = Path("/proc/self/status").read_text()
    fields = dict(line.split(":\t", 1) for line in status.splitlines() if ":\t" in line)
    if int(fields.get("CapEff", "0"), 16):
        problems.append("effective capabilities")
    if fields.get("NoNewPrivs", "0").strip() != "1":
        problems.append("no_new_privs not set")
    if fields.get("Seccomp", "0").strip() != "2":
        problems.append("seccomp filter not active")
    if os.access("/", os.W_OK) or os.access("/app", os.W_OK):
        problems.append("writable root filesystem")
    return problems
