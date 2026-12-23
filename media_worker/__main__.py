"""Medien-Worker: liest Aufträge aus dem Spool und schreibt geprüfte Ergebnisse.

Keine Datenbank, keine Secrets, kein Netzwerk. Der einzige Kanal nach außen sind
zwei Verzeichnisse: `in` (im Container nur lesbar) und `out`.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import media_contract as mc

from .isolation import network_problems, privilege_problems

JOB_TIMEOUT = 75


def log(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, "service": "media-worker", **fields}), flush=True)


def _rejected(code: str) -> bytes:
    return json.dumps({"v": mc.JOB_VERSION, "status": "rejected", "code": code}).encode()


def process(job_id: str, spool_in: Path, spool_out: Path, scratch: Path, *, sandboxed: bool = False) -> str:
    """Bearbeitet einen Auftrag und veröffentlicht das Ergebnis atomar in out/<id>."""
    if not mc.JOB_ID_RE.match(job_id):
        raise mc.ContractError("job id")
    work = scratch / job_id
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(mode=0o700)
    target = spool_out / f".tmp-{job_id}"
    shutil.rmtree(target, ignore_errors=True)
    try:
        for name, limit in (("job.json", 256 * 1024), ("input.bin", max(mc.UPLOAD_MAX_BYTES.values()))):
            source = spool_in / job_id / name
            if source.is_symlink() or (source.exists() and source.stat().st_size > limit):
                raise mc.ContractError("spool entry")
            if source.exists():
                shutil.copyfile(source, work / name)
        result = _run_child(work, sandboxed)
        parsed = mc.parse_result(json.loads(result))
        target.mkdir(mode=0o770)
        if parsed["status"] == "ok":
            kind = mc.OPS[json.loads((work / "job.json").read_bytes())["op"]]
            ext = mc.OUTPUT[kind][1]
            shutil.copyfile(work / f"output.{ext}", target / "output.bin")
    except (ValueError, KeyError, OSError):
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(mode=0o770)
        parsed = json.loads(_rejected("internal"))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    (target / "result.json").write_text(json.dumps(parsed))
    os.replace(target, spool_out / job_id)
    return parsed.get("code", "ok")


def _run_child(work: Path, sandboxed: bool) -> bytes:
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
        "PYTHONDONTWRITEBYTECODE": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "LANG": "C.UTF-8",
        "TMPDIR": str(work),
    }
    child = subprocess.Popen(
        # -P: Das Arbeitsverzeichnis mit untrusted Dateien landet nicht in sys.path.
        [sys.executable, "-P", "-m", "media_worker.job"],
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        code = child.wait(timeout=JOB_TIMEOUT)
    except subprocess.TimeoutExpired:
        return _rejected("timeout")
    finally:
        _kill_leftovers(child, sandboxed)
    if code != 0:
        return _rejected("internal")
    return (work / "result.json").read_bytes()


def _kill_leftovers(child: subprocess.Popen, sandboxed: bool) -> None:
    """Kein Prozess eines Auftrags überlebt ihn, auch nicht mit eigener Sitzung (setsid)."""
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if sandboxed:
        # Trifft alle Prozesse im Container außer diesem und PID 1. Außerhalb wäre das fatal,
        # deshalb nur nach bestandener Isolationsprüfung.
        try:
            os.kill(-1, signal.SIGKILL)
        except ProcessLookupError:
            pass
    child.wait()


def _protect_self() -> None:
    """Aufträge laufen als derselbe Nutzer. Sie sollen den Speicher dieses Prozesses nicht erreichen."""
    pr_set_dumpable = 4
    if ctypes.CDLL(None).prctl(pr_set_dumpable, 0, 0, 0, 0) != 0:
        raise OSError("prctl")


def _force_remove(path: Path) -> None:
    """Löscht auch Verzeichnisse, denen ein Auftrag die Rechte entzogen hat."""
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
        return
    os.chmod(path, 0o700)
    for root, dirs, _ in os.walk(path):
        for name in dirs:
            if not os.path.islink(os.path.join(root, name)):
                os.chmod(os.path.join(root, name), 0o700)
    shutil.rmtree(path, ignore_errors=True)


def clean_outbox(spool_in: Path, spool_out: Path) -> None:
    """Entfernt alles ohne zugehörigen Auftrag. Der Collector löscht den Auftrag immer zuerst."""
    for entry in list(spool_out.iterdir()):
        if not mc.JOB_ID_RE.match(entry.name) or not (spool_in / entry.name).exists():
            try:
                _force_remove(entry)
            except OSError as exc:  # der Collector war schneller
                log("cleanup_skipped", error=type(exc).__name__)


def next_job(spool_in: Path, spool_out: Path) -> str | None:
    """Der älteste offene Auftrag, damit niemand überholt wird."""
    waiting = []
    for entry in spool_in.iterdir():
        if mc.JOB_ID_RE.match(entry.name) and not os.path.lexists(spool_out / entry.name):
            try:
                waiting.append((entry.stat().st_mtime_ns, entry.name))
            except FileNotFoundError:
                continue
    return min(waiting)[1] if waiting else None


def main() -> int:
    problems = network_problems() + privilege_problems()
    if problems:
        # Ausnahme nur für lokale Entwicklung ohne Container, bewusst umständlich benannt.
        if os.environ.get("WORKER_UNSAFE_DEV_MODE") != "1":
            log("isolation_check_failed", problems=problems)
            return 78
        log("isolation_check_skipped", problems=problems)
    sandboxed = not problems
    _protect_self()
    os.umask(0o007)
    root = Path(os.environ.get("SPOOL_DIR", "/data/spool"))
    spool_in, spool_out = root / "in", root / "out"
    scratch = Path(os.environ.get("SCRATCH_DIR", "/scratch"))
    running = True

    def stop(*_: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("started")
    # Immer nur ein Auftrag: So kann ein bösartiger keinen gleichzeitig laufenden beeinflussen.
    while running:
        clean_outbox(spool_in, spool_out)
        job_id = next_job(spool_in, spool_out)
        if job_id is None:
            time.sleep(0.25)
            continue
        started = time.monotonic()
        try:
            outcome = process(job_id, spool_in, spool_out, scratch, sandboxed=sandboxed)
            log("job_done", job=job_id, outcome=outcome, ms=int((time.monotonic() - started) * 1000))
        except Exception as exc:  # ein Auftrag darf den Dienst nie beenden
            log("job_error", job=job_id, error=type(exc).__name__)
            time.sleep(1)
        if sandboxed and any(scratch.iterdir()):
            # Der Neustart des Containers bringt ein leeres Scratch-Verzeichnis.
            log("scratch_not_clean")
            return 75
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
