"""Isolation of the media worker: configuration, self-check and the real container."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
import yaml

import media_contract as mc
from media_worker import isolation
from tests.fixtures import media as m

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
GVISOR = yaml.safe_load((ROOT / "docker-compose.gvisor.yml").read_text())["services"]
SECCOMP = ROOT / "deploy/seccomp/media-worker.json"
SERVICES = COMPOSE["services"]
UNSHARE = ["unshare", "--user", "--map-root-user", "--net"]
NET_CHECK = "from media_worker.isolation import network_problems as n; import json; print(json.dumps(n()))"


# --- Configuration --------------------------------------------------------------------------------


def test_compose_worker_is_isolated():
    worker = SERVICES["worker"]
    assert worker["network_mode"] == "none"
    assert "networks" not in worker and "ports" not in worker
    assert "secrets" not in worker and "environment" not in worker
    assert worker["read_only"] is True and worker["cap_drop"] == ["ALL"] and "cap_add" not in worker
    assert set(worker["security_opt"]) == {
        "no-new-privileges:true",
        "seccomp:./deploy/seccomp/media-worker.json",
    }
    assert worker["mem_limit"] and worker["pids_limit"] and worker["cpus"]
    assert worker["volumes"] == ["spool_in:/data/spool/in:ro", "spool_out:/data/spool/out"]
    assert all("noexec" in mount for mount in worker["tmpfs"])
    # The worker's only writable storage is limited and does not belong to it.
    options = COMPOSE["volumes"]["spool_out"]["driver_opts"]
    assert options["type"] == "tmpfs"
    assert {"size=256m", "uid=10003", "mode=2770"} <= set(options["o"].split(","))


def test_compose_services_run_with_least_privilege():
    for name, service in SERVICES.items():
        assert service["read_only"] is True, name
        assert service["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in service["security_opt"], name
        assert "privileged" not in service, name
        assert not any("docker.sock" in str(v) for v in service.get("volumes", [])), name
        if name != "caddy":
            assert "ports" not in service, name
    for name in ("front", "data"):
        assert COMPOSE["networks"][name]["internal"] is True
    assert "media:/data/media:ro" in SERVICES["web"]["volumes"]
    assert "spool_out:/data/spool/out" not in SERVICES["web"]["volumes"]
    owner = {name for name, s in SERVICES.items() if "db_owner_password" in s.get("secrets", [])}
    assert owner == {"db", "migrate", "restore"}


def test_gvisor_override_only_tightens_the_worker():
    assert set(GVISOR) == {"worker"} and set(GVISOR["worker"]) == {"runtime", "tmpfs"}
    assert GVISOR["worker"]["runtime"] == "runsc"
    assert all(mount.split(":")[1].startswith("ro,") for mount in GVISOR["worker"]["tmpfs"])


def test_seccomp_profile_denies_sockets_by_default():
    profile = json.loads(SECCOMP.read_text())
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"
    allowed = {n for rule in profile["syscalls"] if rule["action"] == "SCMP_ACT_ALLOW" for n in rule["names"]}
    denied = {"socket", "connect", "bind", "ptrace", "mount", "unshare", "setns", "bpf", "io_uring_setup"}
    assert not denied & allowed


# --- Self-check --------------------------------------------------------------------------------


def _run(prefix: list[str], code: str) -> subprocess.CompletedProcess:
    return subprocess.run([*prefix, sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)


def _can_unshare() -> bool:
    return (
        bool(shutil.which("unshare")) and subprocess.run([*UNSHARE, "true"], capture_output=True).returncode == 0
    )


@pytest.mark.skipif(not _can_unshare(), reason="no network namespaces available")
def test_network_check_accepts_an_empty_namespace_and_detects_a_link():
    assert json.loads(_run(UNSHARE, NET_CHECK).stdout) == []
    if shutil.which("ip"):
        script = f"ip link add d0 type dummy && ip link set d0 up && exec {sys.executable} -c '{NET_CHECK}'"
        result = subprocess.run([*UNSHARE, "sh", "-c", script], cwd=ROOT, capture_output=True, text=True)
        if result.returncode == 0:
            assert "interface d0" in json.loads(result.stdout)


@pytest.mark.parametrize(
    ("listed", "problems"),
    [
        ("    lo:  0 0\n", []),
        ("    lo:  0 0\n  eth0: 0 0\n", ["interface eth0"]),
        ("", ["interfaces unknown"]),
        (None, ["interfaces unknown"]),
    ],
)
def test_network_check_without_sys_directory(tmp_path, monkeypatch, listed, problems):
    """gVisor offers no /sys/class/net, and the seccomp profile forbids sockets."""

    def forbidden(*_):
        raise PermissionError

    monkeypatch.setattr(isolation.socket, "if_nameindex", forbidden)
    monkeypatch.setattr(isolation.socket, "socket", forbidden)
    monkeypatch.setattr(isolation, "SYS_NET", tmp_path / "missing")
    monkeypatch.setattr(isolation, "PROC_NET", tmp_path / "dev")
    if listed is not None:
        (tmp_path / "dev").write_text("Inter-|\n face |\n" + listed)
    assert isolation.network_problems() == problems


def test_worker_refuses_to_start_without_isolation(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "WORKER_UNSAFE_DEV_MODE"}
    result = subprocess.run(
        [sys.executable, "-m", "media_worker"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=20
    )
    assert result.returncode != 0
    assert "isolation" in (result.stdout + result.stderr)


# --- Real container (needs Docker and the image coffeeshop-worker) ----------------------------

RUNTIME = os.environ.get("WORKER_RUNTIME", "runc")  # "runsc" repeats the same tests under gVisor


@pytest.fixture
def spool(tmp_path):
    inbox, outbox = tmp_path / "in", tmp_path / "out"
    for path in (tmp_path, inbox, outbox):
        path.mkdir(exist_ok=True)
        path.chmod(0o777)
    return inbox, outbox


def worker(spool, *command: str, network: str = "none", seccomp: bool = True, detach: bool = False):
    """Starts the worker with the same restrictions as docker-compose.yml."""
    service = SERVICES["worker"]
    args = [
        "docker",
        "run",
        "--rm",
        "--runtime",
        RUNTIME,
        "--network",
        network,
        "--read-only",
        "--cap-drop",
        "ALL",
    ]
    args += ["--security-opt", "no-new-privileges:true", "--ipc", service["ipc"]]
    args += ["--memory", service["mem_limit"], "--memory-swap", service["memswap_limit"]]
    args += ["--init", "--pids-limit", str(service["pids_limit"])]
    if seccomp:
        args += ["--security-opt", f"seccomp={SECCOMP}"]
    for mount in service["tmpfs"] + (GVISOR["worker"]["tmpfs"] if RUNTIME == "runsc" else []):
        args += ["--tmpfs", mount]
    args += ["-v", f"{spool[0]}:/data/spool/in:ro", "-v", f"{spool[1]}:/data/spool/out"]
    if detach:
        args.insert(2, "-d")
    return subprocess.run([*args, "coffeeshop-worker", *command], capture_output=True, text=True, timeout=60)


@pytest.mark.docker
def test_container_has_no_network(spool):
    code = """
import socket, pathlib, json
def attempt(f):
    try: f(); return "open"
    except OSError as e: return type(e).__name__
print(json.dumps({
  "interfaces": sorted(p.name for p in pathlib.Path("/sys/class/net").glob("*")
                       if int((p / "flags").read_text(), 16) & 1),
  "routes": len(open("/proc/net/route").read().splitlines()) - 1,
  "tcp": attempt(lambda: socket.create_connection(("1.1.1.1", 443), 3)),
  "socket": attempt(lambda: socket.socket()),
  "unix": attempt(lambda: socket.socket(socket.AF_UNIX)),
  "dns": attempt(lambda: socket.getaddrinfo("example.com", 443)),
}))"""
    facts = json.loads(worker(spool, "python", "-c", code).stdout)
    assert facts["interfaces"] in ([], ["lo"]) and facts["routes"] == 0
    assert facts["socket"] == facts["unix"] == facts["tcp"] == "PermissionError"
    assert facts["dns"] != "open"
    # Even without the seccomp profile only the empty network remains.
    facts = json.loads(worker(spool, "python", "-c", code, seccomp=False).stdout)
    assert facts["tcp"] != "open" and facts["dns"] != "open"


@pytest.mark.docker
def test_container_is_unprivileged_and_read_only(spool):
    code = """
import os, json, pathlib
def write(p):
    try: pathlib.Path(p, "probe").write_text("x"); return True
    except OSError: return False
status = dict(l.split(":\\t", 1) for l in open("/proc/self/status").read().splitlines() if ":\\t" in l)
print(json.dumps({"uid": os.getuid(), "cap": status["CapEff"], "nnp": status["NoNewPrivs"],
  "seccomp": status["Seccomp"], "secrets": os.path.exists("/run/secrets"),
  "writable": [p for p in ("/", "/app", "/venv", "/tmp", "/data/spool/in", "/usr") if write(p)],
  "scratch": write("/scratch")}))""".replace("\\\\t", "\\t")
    facts = json.loads(worker(spool, "python", "-c", code).stdout)
    assert facts["uid"] == 10002 and int(facts["cap"], 16) == 0
    assert facts["nnp"].strip() == "1" and facts["seccomp"].strip() == "2"
    assert facts["writable"] == [] and facts["scratch"] is True and facts["secrets"] is False


@pytest.mark.docker
def test_no_process_survives_its_job(spool):
    """A child with its own session escapes killpg, but not the cleanup in the container."""
    code = """
import os, subprocess, sys, time
from media_worker.__main__ import _kill_leftovers, _protect_self
_protect_self()
hide = "import subprocess, sys; subprocess.Popen(['sleep', '60'], start_new_session=True)"
child = subprocess.Popen([sys.executable, "-c", hide], start_new_session=True)
child.wait()
def alive():
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try: found.append(open(f"/proc/{pid}/comm").read().strip())
        except OSError: pass
    return found.count("sleep")
before = alive(); _kill_leftovers(child, True); time.sleep(0.5)
print(before, alive(), os.stat("/proc/self/mem").st_uid)"""
    assert worker(spool, "python", "-c", code).stdout.split() == ["1", "0", "0"]


@pytest.mark.docker
@pytest.mark.parametrize("network", ["bridge", "host"])
def test_container_refuses_to_start_with_network(spool, network):
    result = worker(spool, network=network)
    assert result.returncode != 0
    assert "isolation" in (result.stdout + result.stderr)


def _sandbox_jobs() -> dict[str, tuple[dict, bytes | None]]:
    note = {"pitch": 60, "start_ms": 0, "duration_ms": 400, "volume": 80}
    colors = ["#ff66cc", "#3366cc", "#ffffff"]
    jobs = {
        "image": ("transcode_image", {}, m.png_with_script()),
        "audio": ("transcode_audio", {}, m.wav()),
        "broken": ("transcode_image", {}, m.png()[:60]),
        "music": ("compose_music", {"waveform": mc.WAVEFORMS[0], "notes": [note]}, None),
    }
    for motif in mc.MOTIFS:
        size = {"width": 320, "height": 240}
        jobs[motif] = ("render_image", {"motif": motif, "colors": colors, "seed": 1, **size}, None)
    for scene in mc.SCENES:
        params = {"scene": scene, "colors": colors, "seconds": mc.VIDEO_MIN_SECONDS, "seed": 1}
        jobs[f"video-{scene}"] = ("render_video", params, None)
    return {k: ({"v": mc.JOB_VERSION, "op": op, "params": p}, data) for k, (op, p, data) in jobs.items()}


@pytest.mark.docker
def test_container_processes_every_job_type_under_the_full_sandbox(spool):
    """Pillow, numpy and ffmpeg run fully under the tight seccomp profile."""
    jobs = _sandbox_jobs()
    ids = {name: uuid.uuid4().hex for name in jobs}
    for name, (job, data) in jobs.items():
        mc.parse_job(job)
        entry = spool[0] / ids[name]
        entry.mkdir()
        (entry / "job.json").write_text(json.dumps(job))
        if data is not None:
            (entry / "input.bin").write_bytes(data)
    started = worker(spool, detach=True)
    assert started.returncode == 0, started.stderr
    container = started.stdout.strip()
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not all((spool[1] / i).exists() for i in ids.values()):
            time.sleep(0.25)
        # The output belongs to the worker user; it is read inside the container.
        code = (
            "import json, pathlib as p; print(json.dumps({d.name: "
            "[json.loads((d / 'result.json').read_text())['status'], "
            "(d / 'output.bin').read_bytes()[:16].hex() if (d / 'output.bin').exists() else ''] "
            "for d in p.Path('/data/spool/out').iterdir()}))"
        )
        read = subprocess.run(
            ["docker", "exec", container, "python", "-c", code], capture_output=True, text=True, timeout=30
        )
        results = json.loads(read.stdout)
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=30)
    assert results.pop(ids["broken"]) == ["rejected", ""]
    status = {name: results[i][0] for name, i in ids.items() if name != "broken"}
    assert set(status.values()) == {"ok"}, status
    assert mc.sniff(bytes.fromhex(results[ids["image"]][1])) == "webp"
