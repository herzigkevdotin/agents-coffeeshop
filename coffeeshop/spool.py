"""File spool to the isolated media worker and storage of the finished media.

All paths come from IDs created on the server. `inside` still checks
every path against its root directory.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

import media_contract as mc

from .errors import DomainError


def inside(root: Path, *parts: str) -> Path:
    """Normalizes the path and makes sure it stays inside the root directory."""
    path = root.joinpath(*parts).resolve()
    if path == root or not path.is_relative_to(root):
        raise DomainError(404, "not_found", "Not found")
    return path


def media_path(media_dir: Path, media_id: str, kind: str) -> Path:
    if not mc.JOB_ID_RE.match(media_id):
        raise DomainError(404, "not_found", "Not found")
    return inside(media_dir, f"{media_id}.{mc.OUTPUT[kind][1]}")


class Spool:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.inbox = self.root / "in"
        self.outbox = self.root / "out"

    def ensure(self) -> None:
        for path in (self.inbox, self.outbox):
            path.mkdir(parents=True, exist_ok=True)

    def staging(self, job_id: str) -> Path:
        path = inside(self.inbox, f".tmp-{job_id}")
        path.mkdir(mode=0o770)
        return path

    def submit(self, job_id: str, op: str, params: dict) -> None:
        """Makes a prepared job visible to the worker (atomic rename)."""
        job = {"v": mc.JOB_VERSION, "op": op, "params": params}
        mc.parse_job(job)
        staging = inside(self.inbox, f".tmp-{job_id}")
        (staging / "job.json").write_text(json.dumps(job))
        os.replace(staging, inside(self.inbox, job_id))

    def discard_staging(self, job_id: str) -> None:
        shutil.rmtree(inside(self.inbox, f".tmp-{job_id}"), ignore_errors=True)

    def discard(self, job_id: str) -> None:
        # Order matters: without out/<id> the worker would process in/<id> again.
        if not mc.JOB_ID_RE.match(job_id):
            raise mc.ContractError("job id")
        remove_entry(self.inbox / job_id)
        remove_entry(self.outbox / job_id)


def remove_entry(path: Path) -> None:
    """Deletes a spool entry without following a symlink planted by the worker."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path, ignore_errors=True)


def read_untrusted(path: Path, limit: int) -> bytes:
    """Reads a file written by the worker without following symlinks or special files."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise mc.ContractError("unexpected output file")
        data = fh.read(limit + 1)
    if len(data) > limit:
        raise mc.ContractError("output too large")
    return data
