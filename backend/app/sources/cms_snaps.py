"""The CMS snaps this app built, and removing them from the live CMS.

A snap is only ever deleted if a finished cms_generate task recorded its exact file name: one somebody else
made is never touched. Every delete (and every one that fails) is in the audit log."""
import json
import logging
import threading
from pathlib import Path

from sqlalchemy.orm import Session

from app.audit import log_action
from app.config import settings
from app.models import BackgroundTask
from app.sources.base import SourceError
from app.tasks.service import task_result


# Names of snaps whose task records a session wipe removed (sign-out or idle). Kept as file names only (no patient
# data) in a small file the wipe does not empty, so they survive a backend restart and the cleanup can still find
# them: a snap left on the customer's CMS has no deadline that removes it, unlike a pod (C-4, C-5).
_lock = threading.Lock()
log = logging.getLogger(__name__)


def _read_remembered() -> set[str]:
    try:
        data = json.loads(Path(settings.cms_left_snaps_file).read_text())
    except (OSError, ValueError):
        return set()
    return {n for n in data if isinstance(n, str)} if isinstance(data, list) else set()


def _write_remembered(names: set[str]) -> None:
    path = Path(settings.cms_left_snaps_file)
    try:
        if not names:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(sorted(names)))
        tmp.replace(path)
    except OSError:
        log.exception("could not save the names of the CMS snaps this app built")


def remember_built_snaps(db: Session) -> None:
    """Call before a wipe clears the task records: keep the names of the snaps this app built."""
    names = built_snap_names(db)
    if names:
        with _lock:
            _write_remembered(_read_remembered() | names)


def built_snap_names(db: Session) -> set[str]:
    """File names of the snaps this app built (whether or not they are still on the CMS): from finished cms_generate
    tasks, plus the names kept across a wipe."""
    rows = db.query(BackgroundTask).filter(BackgroundTask.kind == "cms_generate", BackgroundTask.status == "done").all()
    with _lock:
        kept = _read_remembered()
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
        _write_remembered(_read_remembered() - {name})
    log_action(db, actor, "cms_snap_deleted", detail=f"snap={name} via={via}", session_id=session_id)
