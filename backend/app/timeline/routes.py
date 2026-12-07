"""GET /api/jobs/{job_id}/timeline: a run's capture events next to its log events. See service.py."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.messages import RUN_GONE
from app.audit import log_action
from app.auth import User, get_active_user
from app.db import get_db
from app.models import Job
from app.storage.filters import FilterError, build_filter
from app.storage.routes import _event_out
from app.timeline import service

router = APIRouter()


@router.get("/jobs/{job_id}/timeline")
def get_timeline(
    job_id: str,
    offset_s: float = Query(0, ge=-service.MAX_OFFSET_S, le=service.MAX_OFFSET_S,
                            description="Seconds added to every capture time, to correct the capture host's clock."),
    margin_s: int = Query(60, ge=0, le=3600, description="Log events this many seconds either side of the capture."),
    device: list[str] = Query([], description="Device id; repeat for several."),
    severity: list[str] = Query([], description="DEBUG, INFO, WARN or ERROR; repeat for several."),
    min_severity: Optional[str] = Query(None, description="This level and above, e.g. WARN."),
    mask: bool = Query(True, description="Replace flagged PHI/PII in log events with [REDACTED:<kind>]."),
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    """The run's capture events (from its tshark result) and its log events in the capture's time window,
    with the two clocks compared. Returns log lines, so a locked session is refused, as for /api/logs."""
    if db.get(Job, job_id) is None:
        raise HTTPException(404, RUN_GONE)
    try:
        f = build_filter(devices=device, severities=severity, min_severity=min_severity)
    except FilterError as e:
        raise HTTPException(422, str(e))
    try:
        out = service.build(db, job_id, f, offset_s=offset_s, margin_s=margin_s,
                            event_out=lambda e: _event_out(e, mask).model_dump(mode="json"))
    except service.NoTimeline as e:
        raise HTTPException(404, str(e))
    # Field names and numbers only: a device filter could name a patient's bed.
    log_action(db, user.id, "timeline_view",
               detail=f"job={job_id} offset_s={offset_s:g} filters={f.used_fields()} "
                      f"logs={out['logs']['total']} masked={mask}",
               session_id=user.session_id)
    return out
