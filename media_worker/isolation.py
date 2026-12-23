"""Self-check of the isolation. Without it the worker does not start."""

from __future__ import annotations

import os
import socket
from pathlib import Path

SYS_NET = Path("/sys/class/net")
PROC_NET = Path("/proc/net/dev")


def network_problems() -> list[str]:
    """Returns every reason why the process might have network access."""
    problems = []
    try:
        names = [name for _, name in socket.if_nameindex()]
    except OSError:
        # The seccomp profile forbids sockets; then the kernel's own lists have to do.
        names = _listed_interfaces()
        if not names:
            return ["interfaces unknown"]
    problems += [f"interface {name}" for name in names if name != "lo" and not _is_down(name)]
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                # UDP connect sends nothing but fails without a route.
                probe.connect(("192.0.2.1" if family == socket.AF_INET else "2001:db8::1", 9))
                problems.append(f"route for {family.name}")
        except OSError:
            pass
    return problems


def _listed_interfaces() -> list[str]:
    """/sys/class/net, or /proc/net/dev under gVisor, which has no such directory."""
    try:
        return [p.name for p in SYS_NET.iterdir()]
    except OSError:
        pass
    try:
        lines = PROC_NET.read_text().splitlines()[2:]
    except OSError:
        return []
    return [line.split(":", 1)[0].strip() for line in lines]


def _is_down(name: str) -> bool:
    """Tunnel placeholders such as tunl0 exist in every namespace but are inactive."""
    try:
        flags = int((SYS_NET / name / "flags").read_text(), 16)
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
