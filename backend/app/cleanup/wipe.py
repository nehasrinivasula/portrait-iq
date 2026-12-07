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


# What a wipe could not remove (C-4: the customer system is left as it was found). Held in memory, as names
# only, and retried by the periodic check until it is gone. Pod names and folder paths hold no patient data.
_left_pods: set[str] = set()
_left_folders: set[str] = set()
_pods_unlisted = False          # the cluster could not be read, so which pods remain is unknown
_left_lock = threading.Lock()


def _empty(folder: str) -> bool:
    """Empty a working folder. True when nothing is left in it."""
    root = Path(folder)
    if not root.is_dir():
        return True
    for entry in root.iterdir():
        try:
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink(missing_ok=True)
        except OSError:
            log.exception("wipe: could not remove %s", entry.name)
    return not any(root.iterdir())


def pending_removals() -> list[str]:
    """What an earlier wipe could not remove and the periodic check is still retrying."""
    with _left_lock:
        return sorted(_left_pods) + sorted(_left_folders) + (["tool pods (cluster not reachable)"] if _pods_unlisted else [])


def _remove_pods(only: set[str] | None = None) -> tuple[set[str], bool]:
    """Delete tool pods: every one, or only the named ones (a retry, so a pod a new session started in
    the meantime is left alone). Returns the names that would not go and whether the cluster could be read."""
    left: set[str] = set()
    try:
        runner = k8s.get_pod_runner()
        for pod in runner.list_tool_pods():
            if only is not None and pod.name not in only:
                continue
            try:
                runner.delete(pod.name)
            except Exception:  # noqa: BLE001  one pod must not stop the rest of the wipe
                log.exception("wipe: could not delete tool pod %s", pod.name)
                left.add(pod.name)
    except Exception:  # noqa: BLE001  no cluster reachable: files and rows still go
        log.exception("wipe: could not list tool pods")
        return left, False
    return left, True


def wipe(db: Session) -> list[str]:
    """Remove everything. Returns what could not be removed (pod names, folders), for the server log.
    The rows are removed whatever happens to the pods and files; what was left is remembered and
    retried by the periodic check (retry_leftovers) until it is gone."""
    global _pods_unlisted
    pods_left, listed = _remove_pods()
    try:    # the task records go with the rows: keep the names of CMS snaps this app built so they can still be cleaned up
        from app.sources.cms_snaps import remember_built_snaps
        remember_built_snaps(db)
    except Exception:  # noqa: BLE001  never stop the wipe
        log.exception("wipe: could not note the CMS snaps this app built")
    for table in reversed(Base.metadata.sorted_tables):
        db.execute(table.delete())
    db.commit()
    folders_left = {f for f in (settings.staging_dir, settings.job_output_dir, settings.upload_dir) if not _empty(f)}
    with _left_lock:
        _left_pods.clear(); _left_pods.update(pods_left)
        _left_folders.clear(); _left_folders.update(folders_left)
        _pods_unlisted = not listed
    failed = pending_removals()
    log.info("wipe: session data removed%s", f"; not removed, will retry: {failed}" if failed else "")
    return failed


def _session_active(db: Session, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return any(r.locked_at is None and now - r.last_active_at <= settings.session_idle_timeout_seconds
               for r in db.query(SessionActivity).all())


def retry_leftovers(db: Session) -> bool:
    """Try again to remove what an earlier wipe could not. Only while no session is active and nothing
    is running, so a new session's pods and files are never touched. True when nothing is left."""
    global _pods_unlisted
    if not pending_removals():
        return True
    if busy(db) or _session_active(db):
        return False
    with _left_lock:
        names = set(_left_pods)
        unlisted = _pods_unlisted
    # Which pods remain is only unknown when the cluster could not be read last time; otherwise retry
    # exactly the pods that would not go.
    if unlisted:
        pods_left, listed = _remove_pods()
    elif names:
        pods_left, listed = _remove_pods(only=names)
    else:
        pods_left, listed = set(), True
    with _left_lock:
        folders = list(_left_folders)
    folders_left = {f for f in folders if not _empty(f)}
    with _left_lock:
        _left_pods.clear(); _left_pods.update(pods_left)
        _left_folders.clear(); _left_folders.update(folders_left)
        _pods_unlisted = not listed
    left = pending_removals()
    log.info("wipe retry: %s", f"still not removed: {left}" if left else "everything is removed")
    return not left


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
                if not wipe_if_session_over(db):
                    retry_leftovers(db)
        except Exception:  # noqa: BLE001  the check must keep running
            log.exception("wipe: periodic check failed")


def start_sweeper(session_factory) -> None:
    if settings.session_wipe_interval_seconds > 0:
        threading.Thread(target=sweep_forever, args=(session_factory, settings.session_wipe_interval_seconds),
                         daemon=True, name="session-wipe").start()
