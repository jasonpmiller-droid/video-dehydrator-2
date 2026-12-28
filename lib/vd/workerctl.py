"""Pause and drain flag files shared by vd-encode and vd-web.

Control files live next to the database:

- ``work/worker-paused``: immediate pause. The daemon claims no jobs and asks
  active jobs to stop cleanly. Survives daemon restarts.
- ``work/worker-draining``: stop claiming new jobs, but let active encodes
  finish (including checks, VMAF, and swap). When no jobs remain active the
  daemon (or vd-web, if already idle) replaces this flag with ``worker-paused``.

``worker-paused`` always wins if both files exist.
"""
from __future__ import annotations

import time
from pathlib import Path

ACTIVE_JOB_STATES = ("running", "encoding", "validating")


def work_dir(db_path) -> Path:
    return Path(db_path).parent / "work"


def worker_paused_path(db_path) -> Path:
    return work_dir(db_path) / "worker-paused"


def worker_draining_path(db_path) -> Path:
    return work_dir(db_path) / "worker-draining"


def job_cancel_dir(db_path) -> Path:
    return work_dir(db_path) / "job-cancel"


def _flag_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _write_flag(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(time.time()) + "\n", encoding="utf-8")


def _unlink_flag(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def worker_is_paused(db_path) -> bool:
    """True if Stop Worker (or a completed drain) left the pause flag."""
    return _flag_exists(worker_paused_path(db_path))


def worker_is_draining(db_path) -> bool:
    """True while Drain is in effect and the worker is not yet paused."""
    return (not worker_is_paused(db_path)) and _flag_exists(worker_draining_path(db_path))


def worker_holds_claims(db_path) -> bool:
    """True when the daemon must not claim queued jobs (paused or draining)."""
    return worker_is_paused(db_path) or worker_is_draining(db_path)


def set_worker_paused(db_path, paused: bool) -> None:
    """Create or remove the pause flag.

    Pausing also clears drain (immediate stop). Resuming clears both flags so
    Start always returns the worker to claiming queued jobs.
    """
    pause = worker_paused_path(db_path)
    drain = worker_draining_path(db_path)
    if paused:
        _write_flag(pause)
        _unlink_flag(drain)
    else:
        _unlink_flag(pause)
        _unlink_flag(drain)


def set_worker_draining(db_path, draining: bool) -> None:
    """Create or remove the drain flag. A paused worker stays paused."""
    drain = worker_draining_path(db_path)
    if draining:
        if worker_is_paused(db_path):
            return
        _write_flag(drain)
    else:
        _unlink_flag(drain)


def complete_drain_if_idle(db_path) -> bool:
    """Turn a drain request into a pause once the caller knows no jobs are active.

    Returns True if the worker is paused afterwards because drain completed or
    the worker was already paused. Returns False if drain was cancelled (Start
    or Cancel drain) before the transition finished.
    """
    drain = worker_draining_path(db_path)
    pause = worker_paused_path(db_path)
    if worker_is_paused(db_path):
        _unlink_flag(drain)
        return True
    if not _flag_exists(drain):
        return False
    _write_flag(pause)
    # Start / Cancel drain may have removed the drain flag after we decided to
    # finish. If so, undo the pause we just wrote so resume is not lost.
    if not _flag_exists(drain):
        _unlink_flag(pause)
        return False
    _unlink_flag(drain)
    return True


def count_active_jobs(conn) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE state IN ('running', 'encoding', 'validating')"
    ).fetchone()
    return int(row[0] if row is not None else 0)
