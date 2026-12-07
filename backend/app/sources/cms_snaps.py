"""The CMS snaps this app built, and removing them from the live CMS.

A snap is only ever deleted if a finished cms_generate task recorded its exact file name: one somebody else
made is never touched. Every delete (and every one that fails) is in the audit log."""
import threading

from sqlalchemy.orm import Session

from app.audit import log_action
from app.models import BackgroundTask
from app.sources.base import SourceError
from app.tasks.service import task_result


# Names of snaps whose task records a session wipe removed (sign-out or idle). Held in memory, as file names only
# (no patient data), so the cleanup can still find them and the customer's CMS is left as found (C-4, C-5).
_remembered: set[str] = set()
_lock = threading.Lock()


def remember_built_snaps(db: Session) -> None:
    """Call before a wipe clears the task records: keep the names of the snaps this app built."""
    names = built_snap_names(db)
    with _lock:
        _remembered.update(names)


def built_snap_names(db: Session) -> set[str]:
    """File names of the snaps this app built (whether or not they are still on the CMS): from finished cms_generate
    tasks, plus the names kept across a wipe."""
    rows = db.query(BackgroundTask).filter(BackgroundTask.kind == "cms_generate", BackgroundTask.status == "done").all()
    with _lock:
        kept = set(_remembered)
    return kept | {name for t in rows if isinstance(name := (task_result(t) or {}).get("filename"), str)}


def delete_built_snap(db: Session, client, name: str, *, actor: str, session_id: str | None = None, via: str) -> None:
    """Delete one snap this app built. `via` says why ("export" or "cleanup") in the audit entry. Raises
    SourceError if the CMS refuses; the failure is audited too."""
    try:
        client.delete(name)
    except SourceError:
        log_action(db, actor, "cms_snap_delete_failed", detail=f"snap={name} via={via}", session_id=session_id)
        raise
    with _lock:
        _remembered.discard(name)
    log_action(db, actor, "cms_snap_deleted", detail=f"snap={name} via={via}", session_id=session_id)
