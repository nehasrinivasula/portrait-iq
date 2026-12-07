"""
HTTP surface for log acquisition (SCRUM-43). Mounted at /api/sources.

  GET  /api/sources                       what sources exist and whether each is usable
  POST /api/sources/{id}/test             reach the source, specific reason on failure
  GET  /api/sources/{id}/files            preview: what is in range, what is already pulled
  POST /api/sources/{id}/acquire          start pulling the new files (and ingesting them) in the background
  POST /api/sources/local/upload          upload files / ZIPs from the browser, then import them in the background
  (both return a task; follow it at GET /api/tasks/{id})
"""
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.messages import ASK_ADMIN, ASK_ADMIN_SET, RUN_GONE
from app.audit import log_action
from app.auth import User, get_active_user
from app.config import settings
from app.db import get_db
from app.models import Job
from app.schemas import (
    AcquireRequest, AcquisitionOut, DeviceAddRequest, FileOutcomeOut, KnownDeviceOut, RemoteFileOut,
    SourceOut, SourceStatusOut,
)
from app.tasks import service as tasks
from app.sources import registry
from app.tasks.routes import TaskOut, task_out
from app.validation import ValidationFailure, validate_upload_name
from app.sources.base import ALLOWED_SUFFIXES, LogSource, SourceError
from app.sources.cms_client import CmsClient
from app.sources.cms_snaps import built_snap_names, delete_built_snap
from app.sources.devices import add_manual, display_name, list_known
from app.sources.service import (
    WindowError, AcquisitionResult, clamp_to_source, is_already_acquired, plan_new_windows,
    resolve_window,
)

router = APIRouter()


def _source(source_id: str) -> LogSource:
    source = registry.get_source(source_id)
    if source is None:
        raise HTTPException(404, f"Unknown log source '{source_id}'.")
    return source


def to_out(result: AcquisitionResult) -> AcquisitionOut:
    return AcquisitionOut(
        run_id=result.run_id,
        source=result.source,
        since=result.since,
        until=result.until,
        new_files=result.new_files,
        already_acquired=result.count("already_acquired", "duplicate"),
        failed=result.count("failed"),
        over_budget=result.count("over_budget"),
        bytes_staged=result.bytes_staged,
        files=[FileOutcomeOut(name=f.name, status=f.status, size=f.size, events=f.events,
                              rows_rejected=f.rows_rejected, reject_reasons=f.reject_reasons, error=f.error)
               for f in result.files],
        notes=result.notes,
    )


def _device_out(d) -> KnownDeviceOut:
    return KnownDeviceOut(device_uuid=d.device_uuid, name=display_name(d), friendly_name=d.friendly_name,
                          host_name=d.host_name, first_seen=d.first_seen, last_seen=d.last_seen,
                          learned_from=d.learned_from)


@router.get("/devices", response_model=list[KnownDeviceOut])
def known_devices(db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    """Devices to pick from for a log pull (SCRUM-70): every device seen in
    acquired logs, plus devices added by hand."""
    log_action(db, user.id, "source_devices_view", detail="", session_id=user.session_id)
    return [_device_out(d) for d in list_known(db)]


@router.post("/devices", response_model=KnownDeviceOut)
def add_device(req: DeviceAddRequest, db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    """Add a device the tool hasn't seen in any logs yet, by its ID."""
    try:
        device, created = add_manual(db, req.device_uuid, req.name)
    except SourceError as e:
        raise HTTPException(400, str(e))
    if created:
        log_action(db, user.id, "device_add", detail=f"device={device.device_uuid}", session_id=user.session_id)
    return _device_out(device)


@router.get("", response_model=list[SourceOut])
def list_sources(db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    out = []
    for s in registry.all_sources():
        status = s.is_configured()
        out.append(SourceOut(
            id=s.id, display_name=s.display_name, needs_network=s.needs_network,
            configured=status.ok, reason=status.reason,
            options=s.options().fields if status.ok else {},
        ))
    log_action(db, user.id, "sources_view", detail="", session_id=user.session_id)
    return out


@router.post("/{source_id}/test", response_model=SourceStatusOut)
def test_source(source_id: str, db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    source = _source(source_id)
    status = source.test_connection()
    log_action(db, user.id, "source_test", detail=f"source={source_id} ok={status.ok}", session_id=user.session_id)
    return SourceStatusOut(ok=status.ok, reason=status.reason)


@router.get("/{source_id}/files", response_model=list[RemoteFileOut])
def preview_files(
    source_id: str,
    since: datetime | None = None,
    until: datetime | None = None,
    path: str | None = Query(None, description="Local import only: file or folder to read"),
    device_uuids: str | None = Query(None, description="Log export API only: comma-separated device IDs"),
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    source = _source(source_id)
    try:
        since, until = resolve_window(since, until, default_lookback=source.default_lookback)
        until, _ = clamp_to_source(source, since, until)
        opts = {k: v for k, v in {"path": path, "device_uuids": device_uuids}.items() if v}
        remotes = source.list_available(since, until, opts)
    except (WindowError, SourceError) as e:
        raise HTTPException(400, str(e))
    # Same planning acquire() uses, so the preview shows exactly what would be requested.
    # The local path and device IDs may be sensitive operational context, so
    # record only which optional selectors were used, never their values.
    log_action(
        db,
        user.id,
        "source_preview",
        detail=f"source={source_id} selectors={[name for name, value in {'path': path, 'device_uuids': device_uuids}.items() if value]}",
        session_id=user.session_id,
    )
    return [RemoteFileOut(remote_id=r.remote_id, name=r.name, size=r.size, modified_at=r.modified_at,
                          already_acquired=covered or is_already_acquired(db, r))
            for r, covered in plan_new_windows(db, remotes, source)]


def _start(db: Session, source: LogSource, user: User, req: AcquireRequest, *,
           scratch_dirs: tuple[str, ...] = (), extra_params: dict | None = None) -> TaskOut:
    """Check the request, then hand the pull to a background task and return at once.

    Only cheap checks happen here (the run exists, the window makes sense, the source is set up). Listing,
    fetching and ingesting - which can take minutes and a lot of CPU - run in the worker (app/tasks), so the API
    stays responsive. A problem found there fails the task with a message the page shows."""
    if req.job_id and db.get(Job, req.job_id) is None:
        raise HTTPException(404, RUN_GONE)
    try:
        since, until = resolve_window(req.since, req.until, default_lookback=source.default_lookback)
        status = source.is_configured()
        if not status.ok:
            raise SourceError(status.reason)
    except WindowError as e:
        raise HTTPException(422, str(e))
    except SourceError as e:
        raise HTTPException(400, str(e))
    options = dict(req.options)
    if req.device_uuids:
        options["device_uuids"] = ",".join(req.device_uuids)
    params = {
        "source_id": source.id, "since": since.isoformat(), "until": until.isoformat(), "options": options,
        "job_id": req.job_id, "ingest": req.ingest, "scratch_dirs": list(scratch_dirs),
    }
    # Endpoint-owned metadata is kept separate from browser options, so a
    # specialised route can add a truthful audit action without a caller
    # relabelling arbitrary source data.
    if extra_params:
        params.update(extra_params)
    task, _ = tasks.create_task(
        db, kind="acquire", actor=user.id, session_id=user.session_id, scope=source.id,
        params=params,
    )
    return task_out(tasks.submit(db, task))


def _cms_event_category() -> int:
    """Return GE-confirmed CMS category, never a caller-supplied guess."""
    category = settings.axone_cms_event_category
    if category is None:
        raise HTTPException(
            409,
            "CMS log rows are not set up yet: GE has not confirmed the CMS event-category code (AXONE_CMS_EVENT_CATEGORY). The other log sources still work; ask GE for the code and whoever looks after Portrait IQ to set it.",
        )
    return category


@router.post("/axone/cms/acquire", response_model=TaskOut, status_code=202)
def acquire_cms_logs(
    req: AcquireRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    """Acquire GE-confirmed CMS rows through the established Axone CSV path.

    The setting is intentionally server-side. It prevents a browser request
    from relabelling an arbitrary event category as CMS, and sends CMS rows
    through the same bounded windows, deduplication, normalization, privacy
    scan and audit trail as the normal Axone export.
    """
    category = _cms_event_category()
    options = dict(req.options)
    options["event_category"] = str(category)
    cms_request = req.model_copy(update={"options": options})
    return _start(
        db, _source("axone"), user, cms_request,
        extra_params={
            "audit_action": "acquire_cms_logs",
            "audit_detail": f"source=axone category={category}",
            "cms_event_category": category,
        },
    )


class CmsStatusOut(BaseModel):
    configured: bool                    # CMS_BASE_URL is set
    generate_enabled: bool              # CMS_GENERATE_ENABLED: building new snaps on the CMS is allowed
    max_window_minutes: int
    reachable: Optional[bool] = None    # None when not configured
    earliest: Optional[datetime] = None
    snaps: list[str] = []
    built_snaps: list[str] = []         # snaps THIS app built that are still on the CMS (what cleanup would delete)
    problem: Optional[str] = None


class CmsGenerateRequest(BaseModel):
    since: datetime
    until: datetime


def _utc_naive(dt: datetime) -> datetime:
    """The CMS takes times with no zone; Axone's are UTC, so send UTC."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


@router.get("/cms/status", response_model=CmsStatusOut)
def cms_status(db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    """What the CMS snap API looks like from here: set up, reachable, its earliest log date and existing snaps.
    Read-only; it never asks the CMS to build anything."""
    out = CmsStatusOut(configured=bool(settings.cms_base_url), generate_enabled=settings.cms_generate_enabled,
                       max_window_minutes=settings.cms_generate_max_window_minutes)
    if not settings.cms_base_url:
        return out
    client = CmsClient(settings.cms_base_url, timeout=10)
    try:
        out.snaps = client.list_snaps()
        out.built_snaps = sorted(built_snap_names(db) & set(out.snaps))
        out.reachable = True
        try:
            out.earliest = client.earliest()
        except SourceError:
            out.earliest = None             # the list worked; the date is only a hint for the window picker
    except SourceError as e:
        out.reachable, out.problem = False, str(e)
    return out


def _cms_refused(db: Session, user: User, status: int, message: str, detail: str = "") -> HTTPException:
    """Record that a request to build or clean up CMS snaps was turned down (it never changed the CMS), then
    return the error to raise."""
    log_action(db, user.id, "cms_snap_request_refused", detail=f"status={status} {detail} reason={message[:160]}".replace("  ", " "),
               session_id=user.session_id)
    return HTTPException(status, message)


@router.post("/cms/generate", response_model=TaskOut, status_code=202)
def generate_cms_snap(req: CmsGenerateRequest, db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    """Ask the CMS to build a log snap for a window (a background task), then wait for it to appear. This writes
    to a live GE service, so it is off unless CMS_GENERATE_ENABLED is set, and the window is capped. Every request,
    including a refused one, is in the audit log."""
    since, until = _utc_naive(req.since), _utc_naive(req.until)
    window = f"request=generate window={since.isoformat()} to {until.isoformat()}"
    if not settings.cms_base_url:
        raise _cms_refused(db, user, 409, f"The CMS address is not set on this server (CMS_BASE_URL). {ASK_ADMIN_SET}", window)
    if not settings.cms_generate_enabled:
        raise _cms_refused(db, user, 409, "Building CMS snaps is turned off on this server (CMS_GENERATE_ENABLED). It writes to the customer's CMS, so it needs approval first. " + ASK_ADMIN, window)
    # The page's "now" is the engineer's laptop clock; the server's can be a little behind it (the lab node was
    # 2 minutes behind). An end time ahead of the server's clock by no more than the skew allowance is pulled back
    # to the server's now; anything further ahead is really in the future and is refused.
    now = datetime.utcnow()
    if now < until <= now + timedelta(seconds=settings.cms_generate_clock_skew_seconds):
        until = now.replace(microsecond=0)
        window += f" sent_end={until.isoformat()}"      # the audit row shows both the requested end and the one sent
    if until <= since:
        raise _cms_refused(db, user, 422, "The end time must be after the start time.", window)
    limit = settings.cms_generate_max_window_minutes
    if (until - since).total_seconds() > limit * 60:
        raise _cms_refused(db, user, 422, f"Choose a window of at most {limit} minutes; longer snaps get very large.", window)
    if until > now:
        raise _cms_refused(db, user, 422, "The end time is in the future.", window)
    try:
        earliest = CmsClient(settings.cms_base_url, timeout=10).earliest()
    except SourceError as e:
        raise _cms_refused(db, user, 502, str(e), window)
    if earliest is not None and since < earliest:
        raise _cms_refused(db, user, 422, f"The CMS has no logs before {earliest:%Y-%m-%d %H:%M} (UTC).", window)
    # One task per window: pressing the button twice for the same window starts one snap, but a different
    # window is its own task, not silently answered with the first one.
    task, created = tasks.create_task(
        db, kind="cms_generate", actor=user.id, session_id=user.session_id, scope=f"cms:{since.isoformat()}|{until.isoformat()}",
        params={"since": since.isoformat(), "until": until.isoformat()}, reuse_active=True)
    return task_out(tasks.submit(db, task) if created else task)


class CmsCleanupOut(BaseModel):
    deleted: list[str]
    failed: list[str]
    problem: Optional[str] = None       # the first reason a delete failed, safe to show


@router.post("/cms/cleanup", response_model=CmsCleanupOut)
def cleanup_cms_snaps(db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    """Delete every snap THIS app built that is still on the CMS (and only those: a snap somebody else made is
    never touched). Writes to a live GE service, so it needs the same switch as building a snap. Every delete,
    and every refused request, is in the audit log."""
    if not settings.cms_base_url:
        raise _cms_refused(db, user, 409, f"The CMS address is not set on this server (CMS_BASE_URL). {ASK_ADMIN_SET}", "request=cleanup")
    if not settings.cms_generate_enabled:
        raise _cms_refused(db, user, 409, "Deleting CMS snaps is turned off on this server (CMS_GENERATE_ENABLED). It changes the customer's CMS, so it needs approval first. " + ASK_ADMIN, "request=cleanup")
    client = CmsClient(settings.cms_base_url, timeout=settings.axone_timeout_seconds)
    try:
        listed = set(client.list_snaps())
    except SourceError as e:
        raise _cms_refused(db, user, 502, str(e), "request=cleanup")
    out = CmsCleanupOut(deleted=[], failed=[])
    for name in sorted(built_snap_names(db) & listed):
        try:
            delete_built_snap(db, client, name, actor=user.id, session_id=user.session_id, via="cleanup")
            out.deleted.append(name)
        except SourceError as e:
            out.failed.append(name)
            out.problem = out.problem or str(e)
    return out


@router.post("/{source_id}/acquire", response_model=TaskOut, status_code=202)
def acquire_logs(source_id: str, req: AcquireRequest, db: Session = Depends(get_db),
                 user: User = Depends(get_active_user)):
    """Start pulling logs. Returns a task right away; poll GET /api/tasks/{id} for progress and, when it is done,
    the same AcquisitionOut this endpoint used to return, under `result`."""
    return _start(db, _source(source_id), user, req)


@router.post("/local/upload", response_model=TaskOut, status_code=202)
def upload_logs(
    files: list[UploadFile] = File(...),
    job_id: str | None = None,
    ingest: bool = True,
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    """Save uploads to a fresh folder, then import that folder through the local source in a background task,
    so uploads get the same dedupe, ZIP checks, limits and audit as everything else.

    Saving the files happens here (it is disk I/O, which does not hold up other requests). Reading, parsing and
    scanning them happens in the worker, which also deletes the folder when it is done."""
    inbox = Path(settings.staging_dir) / "uploads" / uuid.uuid4().hex[:12]
    limit = settings.default_max_output_mb * 1024 * 1024
    total = 0
    try:
        for i, upload in enumerate(files):
            name = Path(upload.filename or "").name
            try:
                validate_upload_name(name, ALLOWED_SUFFIXES, kind="log file")
            except ValidationFailure as e:
                raise HTTPException(400, str(e))
            dest = inbox / f"{i:04d}" / name  # same-named uploads must not overwrite each other
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as out:
                while chunk := upload.file.read(1024 * 1024):
                    total += len(chunk)
                    if total > limit:
                        raise HTTPException(413, f"Upload is larger than the {settings.default_max_output_mb} MB limit.")
                    out.write(chunk)
        req = AcquireRequest(options={"path": str(inbox)}, job_id=job_id, ingest=ingest)
        return _start(db, _source("local"), user, req, scratch_dirs=(str(inbox),))
    except BaseException:
        # Nothing took over the folder (the task was never created), so it is scratch to remove now.
        shutil.rmtree(inbox, ignore_errors=True)
        raise
