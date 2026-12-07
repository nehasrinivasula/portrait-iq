"""The CMS snaps this app built, and removing them from the live CMS.

A snap is only ever deleted if a finished cms_generate task recorded its exact file name: one somebody else
made is never touched. Every delete (and every one that fails) is in the audit log."""
from sqlalchemy.orm import Session

from app.audit import log_action
from app.models import BackgroundTask
from app.sources.base import SourceError
from app.tasks.service import task_result


def built_snap_names(db: Session) -> set[str]:
    """File names of the snaps finished cms_generate tasks built (whether or not they are still on the CMS)."""
    rows = db.query(BackgroundTask).filter(BackgroundTask.kind == "cms_generate", BackgroundTask.status == "done").all()
    return {name for t in rows if isinstance(name := (task_result(t) or {}).get("filename"), str)}


def delete_built_snap(db: Session, client, name: str, *, actor: str, session_id: str | None = None, via: str) -> None:
    """Delete one snap this app built. `via` says why ("export" or "cleanup") in the audit entry. Raises
    SourceError if the CMS refuses; the failure is audited too."""
    try:
        client.delete(name)
    except SourceError:
        log_action(db, actor, "cms_snap_delete_failed", detail=f"snap={name} via={via}", session_id=session_id)
        raise
    log_action(db, actor, "cms_snap_deleted", detail=f"snap={name} via={via}", session_id=session_id)
