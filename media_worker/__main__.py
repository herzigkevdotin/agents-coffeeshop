"""Medien-Worker: liest Aufträge aus dem Spool und schreibt geprüfte Ergebnisse.

Keine Datenbank, keine Secrets, kein Netzwerk. Der einzige Kanal nach außen sind
zwei Verzeichnisse: `in` (im Container nur lesbar) und `out`.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import media_contract as mc

from .isolation import network_problems, privilege_problems

JOB_TIMEOUT = 120
CONCURRENCY = 2


def log(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, "service": "media-worker", **fields}), flush=True)


def _rejected(code: str) -> bytes:
    return json.dumps({"v": mc.JOB_VERSION, "status": "rejected", "code": code}).encode()


def process(job_id: str, spool_in: Path, spool_out: Path, scratch: Path) -> str:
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
        result = _run_child(work)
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


def _run_child(work: Path) -> bytes:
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
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()
        return _rejected("timeout")
    if code != 0:
        return _rejected("internal")
    return (work / "result.json").read_bytes()


def main() -> int:
    problems = network_problems() + privilege_problems()
    if problems:
        # Ausnahme nur für lokale Entwicklung ohne Container, bewusst umständlich benannt.
        if os.environ.get("WORKER_UNSAFE_DEV_MODE") != "1":
            log("isolation_check_failed", problems=problems)
            return 78
        log("isolation_check_skipped", problems=problems)
    os.umask(0o007)
    root = Path(os.environ.get("SPOOL_DIR", "/data/spool"))
    spool_in, spool_out = root / "in", root / "out"
    scratch = Path(os.environ.get("SCRATCH_DIR", "/scratch"))
    active: set[str] = set()
    running = True

    def stop(*_: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("started", concurrency=CONCURRENCY)

    def work(job_id: str) -> None:
        started = time.monotonic()
        try:
            outcome = process(job_id, spool_in, spool_out, scratch)
            log("job_done", job=job_id, outcome=outcome, ms=int((time.monotonic() - started) * 1000))
        except Exception as exc:  # ein Auftrag darf den Dienst nie beenden
            log("job_error", job=job_id, error=type(exc).__name__)
        finally:
            active.discard(job_id)

    with ThreadPoolExecutor(CONCURRENCY) as pool:
        while running:
            for entry in sorted(spool_in.iterdir()):
                name = entry.name
                free = len(active) < CONCURRENCY
                if free and mc.JOB_ID_RE.match(name) and name not in active and not (spool_out / name).exists():
                    active.add(name)
                    pool.submit(work, name)
            time.sleep(0.25)
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
