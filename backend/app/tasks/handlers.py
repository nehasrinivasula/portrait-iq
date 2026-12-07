"""What each kind of task does. Imports are inside the functions so importing the task package stays cheap."""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Optional

from sqlalchemy.orm import Session

from app.messages import ASK_ADMIN
from app.models import BackgroundTask
from app.tasks.service import task_params


def run_noop(db: Session, task: BackgroundTask, progress) -> tuple[dict, None]:
    """Does nothing. Lets an operator (and the tests) prove the worker path end to end without touching data."""
    progress(1, 1, "Nothing to do")
    return {"ok": True}, None


def run_acquire(db: Session, task: BackgroundTask, progress) -> tuple[dict, Optional[Callable[[], None]]]:
    from app.analysis import auto as auto_analysis
    from app.audit import log_action
    from app.sources import registry
    from app.sources.routes import to_out
    from app.sources.service import acquire

    p = task_params(task)
    source = registry.get_source(p["source_id"])
    result = acquire(
        db, source, actor=task.requested_by, session_id=task.session_id,
        since=datetime.fromisoformat(p["since"]) if p.get("since") else None,
        until=datetime.fromisoformat(p["until"]) if p.get("until") else None,
        options=p.get("options") or {}, job_id=p.get("job_id"), ingest=bool(p.get("ingest")),
        progress=progress,
    )
    if category := p.get("cms_event_category"):
        result.notes.insert(0, f"CMS collection used configured Axone event category {category}.")
    if action := p.get("audit_action"):
        log_action(
            db, task.requested_by, action,
            detail=f"{p.get('audit_detail', '')} files={result.new_files} failed={result.count('failed')}",
            session_id=task.session_id,
        )
    after = None
    if auto_analysis.should_run(p.get("job_id"), result.files):
        # After the pull is recorded as done: pattern detection must not hold the pull back or fail it.
        bind, job_id, actor, session_id = db.get_bind(), p["job_id"], task.requested_by, task.session_id
        after = lambda: auto_analysis.run_in_background(bind, job_id, actor, session_id)  # noqa: E731
    return to_out(result).model_dump(mode="json"), after


def run_privacy_scan(db: Session, task: BackgroundTask, progress) -> tuple[dict, None]:
    from app.audit import log_action
    from app.privacy import service as privacy

    p = task_params(task)
    scope = p.get("scope")            # a collection id, "unassigned", or None for every event
    label = scope or "all"
    # Each batch is committed as it goes, so a scan that stops partway has already changed events.
    # Record that it started, and how it ended.
    log_action(db, task.requested_by, "logs_privacy_scan_start", detail=f"job={label}", session_id=task.session_id)
    db.commit()
    try:
        n = privacy.rescan(db, scope, progress=progress)
    except Exception as e:
        db.rollback()
        log_action(db, task.requested_by, "logs_privacy_scan", detail=f"job={label} failed error={type(e).__name__}",
                   session_id=task.session_id)
        db.commit()
        raise
    log_action(db, task.requested_by, "logs_privacy_scan", detail=f"job={label} scanned={n}",
               session_id=task.session_id)
    return {"scanned": n}, None


def run_cms_generate(db: Session, task: BackgroundTask, progress) -> tuple[dict, None]:
    """Ask the CMS to build a log snap for a window, then wait for it to appear. The snap stays on the CMS; an
    export downloads it from there. This writes to a live GE service, so it re-checks the switch the route checked."""
    from app.audit import log_action
    from app.config import settings
    from app.sources.base import SourceError
    from app.sources.cms_client import CmsClient

    p = task_params(task)
    if not settings.cms_base_url or not settings.cms_generate_enabled:
        raise SourceError(f"Building CMS snaps is turned off on this server (CMS_GENERATE_ENABLED). {ASK_ADMIN}")
    start, end = datetime.fromisoformat(p["since"]), datetime.fromisoformat(p["until"])
    window = f"{p['since']} to {p['until']}"
    client = CmsClient(settings.cms_base_url, timeout=settings.axone_timeout_seconds)
    progress(0, None, "Asking the CMS to build the snap")
    log_action(db, task.requested_by, "cms_snap_generate_request", detail=f"window={window}", session_id=task.session_id)
    db.commit()
    name = client.generate(start, end)
    total = int(settings.cms_generate_wait_seconds)
    progress(0, total, "Waiting for the CMS to finish the snap")
    client.wait_for(name, timeout_s=total, on_wait=lambda waited: progress(int(waited), total, "Waiting for the CMS to finish the snap"))
    log_action(db, task.requested_by, "cms_snap_generated", detail=f"window={window} snap={name}", session_id=task.session_id)
    return {"filename": name, "since": p["since"], "until": p["until"]}, None
