"""Nothing stays on the server after a session (MiniEdge is compute, not storage).

When the FE's session ends (sign-out, or 5 idle minutes) and no run or background task is still
going, wipe() removes everything Portrait IQ put here: the tool pods on the cluster, every database
row (runs, logs, findings, devices, audit, sessions) and every working file (pulled logs, run output,
exports, uploads). A run in progress is never cut off: the wipe waits for it, and the periodic
check (sweep_forever) does it once the run ends.

Removing the session rows also keeps old tokens out: a token with no session row is locked
(auth.is_locked fails closed).
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
from pathlib import Path

from sqlalchemy.orm import Session

from app.collectors import k8s
from app.config import settings
from app.db import Base
from app.models import BackgroundTask, Job, SessionActivity

log = logging.getLogger(__name__)

ACTIVE = ("queued", "running")


def busy(db: Session) -> bool:
    """A run or a background task (log pull, PHI/PII scan) is still going."""
    return bool(db.query(Job.id).filter(Job.status.in_(ACTIVE)).first()
                or db.query(BackgroundTask.id).filter(BackgroundTask.status.in_(ACTIVE)).first())


def session_over(db: Session, now: float | None = None) -> bool:
    """A session existed and none is active now: every one is signed out, locked or idle."""
    rows = db.query(SessionActivity).all()
    now = time.time() if now is None else now
    return bool(rows) and not any(
        r.locked_at is None and now - r.last_active_at <= settings.session_idle_timeout_seconds for r in rows)


def _empty(folder: str) -> None:
    root = Path(folder)
    if not root.is_dir():
        return
    for entry in root.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)


def wipe(db: Session) -> list[str]:
    """Remove everything. Returns what could not be removed (pod names), for the server log;
    the files and rows are removed whatever happens to the pods."""
    failed: list[str] = []
    try:
        runner = k8s.get_pod_runner()
        for pod in runner.list_tool_pods():
            try:
                runner.delete(pod.name)
            except Exception:  # noqa: BLE001  one pod must not stop the rest of the wipe
                log.exception("wipe: could not delete tool pod %s", pod.name)
                failed.append(pod.name)
    except Exception:  # noqa: BLE001  no cluster reachable: files and rows still go
        log.exception("wipe: could not list tool pods")
        failed.append("tool pods (cluster not reachable)")
    for table in reversed(Base.metadata.sorted_tables):
        db.execute(table.delete())
    db.commit()
    for folder in (settings.staging_dir, settings.job_output_dir, settings.upload_dir):
        _empty(folder)
    log.info("wipe: session data removed%s", f"; not removed: {failed}" if failed else "")
    return failed


def wipe_if_session_over(db: Session) -> bool:
    """Wipe when the session has ended and nothing is still running. True if it wiped."""
    if busy(db) or not session_over(db):
        return False
    wipe(db)
    return True


def sweep_forever(session_factory, interval: float) -> None:
    """Every interval seconds: wipe if the session ended (idle, or signed out during a run)."""
    while True:
        time.sleep(interval)
        try:
            with session_factory() as db:
                wipe_if_session_over(db)
        except Exception:  # noqa: BLE001  the check must keep running
            log.exception("wipe: periodic check failed")


def start_sweeper(session_factory) -> None:
    if settings.session_wipe_interval_seconds > 0:
        threading.Thread(target=sweep_forever, args=(session_factory, settings.session_wipe_interval_seconds),
                         daemon=True, name="session-wipe").start()
