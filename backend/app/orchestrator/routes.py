"""
HTTP surface. One router, mounted in main.py. Endpoint shapes follow the
prototype's five tabs: Connect, Choose tools, Collect, Insights, Package.
"""
import json
import logging
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, UploadFile
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app import uploads
from app.analysis.coverage import coverage_report
from app.analysis.engine import run_analysis
from app.analysis.findings import findings_for
from app.analysis.status import findings_status
from app.audit import log_action
from app.auth import User, get_active_user, get_unlocked_user
from app.collectors.base import Collector, PluginError, ResourceLimits
from app.collectors.netshoot import NetshootCollector
from app.collectors.registry import get_registry
from app.connection_setup import inspect_connection
from app.collectors.rti import RtiCollector
from app.collectors.tshark import TsharkCollector
from app.config import allowed_tools_namespaces, settings
from app.connectivity.service import check_connectivity
from app.discovery import service as discovery
from app.db import SessionLocal, get_db
from app.models import Device, Job, Signal
from app.orchestrator.jobs import create_job, read_results, run_job
from app.reporting.summary import build_summary, render_markdown, summary_to_json
from app.schemas import (
    ConnectRequest,
    ConnectResponse,
    CoverageOut,
    FindingsStatusOut,
    ConnectivityCheckRequest,
    ConnectivityCheckResponse,
    DeviceOut,
    DeviceUpdate,
    DiscoveredDeviceOut,
    DiscoverRequest,
    DiscoveryOut,
    JobCreateRequest,
    JobOut,
    SignalOut,
    DeviceOut,
    JobCreateRequest,
    JobOut,
    PluginListOut,
    PluginOut,
    SignalOut,
    RtiUploadOut,
    UploadOut,
)
from app.secrets_loader import redaction_scope
from app.validation import ValidationFailure, validate_ipv4

log = logging.getLogger(__name__)

router = APIRouter()


@router.post("/connectivity-check", response_model=ConnectivityCheckResponse)
def connectivity_check(
    req: ConnectivityCheckRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    """Run a bounded TCP reachability check before diagnostics start.

    An unreachable result is returned as a successful HTTP response because
    the check itself completed successfully; callers should inspect `status`
    and the per-port results.
    """
    log_action(
        db,
        user.id,
        "connectivity_check",
        detail=json.dumps(
            {"target": req.target, "ports": req.ports, "event": "started"},
            ensure_ascii=True,
        ),
        session_id=user.session_id,
    )
    try:
        response = check_connectivity(req.target, req.ports, req.timeout_seconds)
    except Exception:
        log_action(
            db,
            user.id,
            "connectivity_check",
            detail=json.dumps(
                {"target": req.target, "ports": req.ports, "event": "failed"},
                ensure_ascii=True,
            ),
            session_id=user.session_id,
        )
        raise
    else:
        log_action(
            db,
            user.id,
            "connectivity_check",
            detail=json.dumps(
                {
                    "target": req.target,
                    "ports": req.ports,
                    "event": "completed",
                    "result": response.status,
                },
                ensure_ascii=True,
            ),
            session_id=user.session_id,
        )
        return response


@router.post("/connect", response_model=ConnectResponse)
def connect(
    req: ConnectRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    """Safely prefill run settings after a bounded connection preflight.

    The request credentials remain in memory only.  The current local-demo
    provider does not authenticate to GE systems or discover DDS domains; it
    exposes a stable contract for a future approved provider to replace.
    """
    with redaction_scope(req.password.get_secret_value(), "CONNECT_PASSWORD"):
        log_action(
            db, user.id, "connect",
            detail=json.dumps({"mode": req.mode, "ip": req.ip_address, "event": "started"}),
            session_id=user.session_id,
        )
        try:
            response = inspect_connection(req.ip_address, req.mode)
        except Exception:
            log_action(
                db, user.id, "connect",
                detail=json.dumps({"mode": req.mode, "ip": req.ip_address, "event": "failed"}),
                session_id=user.session_id,
            )
            raise
        log_action(
            db, user.id, "connect",
            detail=json.dumps(
                {"mode": req.mode, "ip": req.ip_address, "event": "completed", "result": response.connectivity.status}
            ),
            session_id=user.session_id,
        )
        return response


@router.get("/plugins", response_model=PluginListOut)
def list_plugins(user: User = Depends(get_unlocked_user)):
    """Every registered plugin, for the tool-selection screen (SCRUM-40).
    Comes straight from the registry, so a new plugin shows up here
    without any change to this file. Auth required like every other
    endpoint (S-1); a read-only GET fetched on screen load, so it uses
    get_unlocked_user (checks the idle lock but does not count as
    activity). SCRUM-122."""
    reg = get_registry()
    # Tools the server has switched off, so the UI can say so before a run is refused.
    notes = {}
    if not settings.rti_enabled:
        notes["rti"] = "Turned off on this server."
    if not settings.k8s_diagnostics_enabled:
        notes["kubernetes"] = "Turned off on this server."
    if not settings.tshark_live_capture_enabled:
        notes["tshark"] = "Live capture is turned off on this server. Importing a capture file still works."
    return PluginListOut(
        plugins=[
            PluginOut(name=p.name, display_name=p.display_name or p.name, description=p.description,
                      note=notes.get(p.name), enabled=not (p.name == "rti" and not settings.rti_enabled) and not (p.name == "kubernetes" and not settings.k8s_diagnostics_enabled))
            for p in reg.all()
        ],
        load_errors=reg.load_errors,
    )


@router.get("/devices", response_model=list[DeviceOut])
def list_devices(db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    log_action(db, user.id, "devices_view", detail="", session_id=user.session_id)
    return db.query(Device).filter(Device.session_id == user.session_id).all()


@router.post("/discover", response_model=DiscoveryOut)
def discover(req: DiscoverRequest, db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    """Find the hub, viewers and other devices on the system's network (D-3).
    Takes about duration_s plus pod start-up; one search at a time."""
    log_action(db, user.id, "discover", detail=f"duration_s={req.duration_s} sweep_subnet={req.sweep_subnet}",
               session_id=user.session_id)
    try:
        result = discovery.run_discovery(req.duration_s, sweep=req.sweep_subnet)
    except discovery.DiscoveryBusy as e:
        raise HTTPException(409, str(e))
    except PluginError as e:
        raise HTTPException(502, f"Device search failed: {e}")
    rows = discovery.save(db, result, user.session_id)
    log_action(db, user.id, "discover", detail=(
        f"system={result.node_ip} found={len(rows)} "
        f"kinds={sorted({row.kind for row, _ in rows})} traffic={result.captured}"),
        session_id=user.session_id)
    return DiscoveryOut(
        system_ip=result.node_ip, traffic_checked=result.captured, notes=result.notes,
        devices=[DiscoveredDeviceOut(**DeviceOut.model_validate(row).model_dump(), evidence=f.evidence)
                 for row, f in rows],
    )


@router.patch("/devices/{device_id}", response_model=DeviceOut)
def update_device(device_id: str, req: DeviceUpdate, db: Session = Depends(get_db),
                  user: User = Depends(get_active_user)):
    """Correct a discovered name or role (D-7). Later searches keep it."""
    device = db.query(Device).filter(Device.id == device_id, Device.session_id == user.session_id).first()
    if device is None:   # also another session's device: not found, so its id is not confirmed
        raise HTTPException(404, "device not found")
    changes = req.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(400, "Give a name or a role to change.")
    if "kind" in changes and "name" not in changes and device.name == discovery.auto_name(device.kind, device.ip_address):
        changes["name"] = discovery.auto_name(changes["kind"], device.ip_address)   # the generated name follows the role
    for key, value in changes.items():
        setattr(device, key, value.strip() if isinstance(value, str) else value)
    device.overridden = 1
    db.commit()
    log_action(db, user.id, "device_update", detail=f"device={device_id} ip={device.ip_address} fields={sorted(changes)}",
               session_id=user.session_id)
    return device


@router.get("/jobs/configuration")
def job_configuration(user: User = Depends(get_active_user)):
    """Defaults offered for manual review before starting a diagnostic run."""
    return {
        "namespace": settings.tools_namespace,
        "allowed_namespaces": sorted(allowed_tools_namespaces()),
        "cpu_limit_pct": settings.default_cpu_limit_pct,
        "mem_limit_mb": settings.default_mem_limit_mb,
        "max_output_mb": settings.default_max_output_mb,
        "tshark": {"duration_s": TsharkCollector.DEFAULT_DURATION_S,
                   "interface": TsharkCollector.DEFAULT_INTERFACE,
                   "filter_preset": TsharkCollector.DEFAULT_FILTER_PRESET},
        "rti": {"domain": RtiCollector.DEFAULT_DOMAIN,
                "duration_s": RtiCollector.DEFAULT_DURATION_S},
        "netshoot": {"ports": list(NetshootCollector.DEFAULT_PORTS),
                     "dns_names": list(NetshootCollector.DEFAULT_DNS_NAMES),
                     "extra_targets": [],
                     "check_interval_seconds": NetshootCollector.DEFAULT_CHECK_INTERVAL_SECONDS},
    }


@router.post("/jobs", response_model=JobOut)
def start_job(
    req: JobCreateRequest,
    target_ip: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    """Validates the selection, creates the job and returns it "queued".
    The job runs after the response is sent; poll GET /jobs/{id}. It keeps
    running if the UI session locks (S-2)."""

    try:
        target_ip = validate_ipv4(target_ip)
    except ValidationFailure as e:
        raise HTTPException(422, str(e))
    namespace = req.namespace or settings.tools_namespace
    if namespace not in allowed_tools_namespaces():
        raise HTTPException(422, "namespace is not enabled for diagnostic pods")
    allowed_override_fields = {
        "target_ip", "namespace", "cpu_limit_pct", "mem_limit_mb", "max_output_mb",
        "tshark.duration_s", "tshark.interface", "tshark.filter_preset", "tshark.capture_filter",
        "rti.domain", "rti.duration_s", "netshoot.ports", "netshoot.dns_names",
        "netshoot.extra_targets", "netshoot.check_interval_seconds",
    }
    if len(req.overridden_fields) > len(allowed_override_fields) or any(
        field not in allowed_override_fields for field in req.overridden_fields
    ):
        raise HTTPException(422, "overridden_fields contains an unknown field")
    for name, value, maximum in (
        ("cpu_limit_pct", req.cpu_limit_pct, 100),
        ("mem_limit_mb", req.mem_limit_mb, 65536),
        ("max_output_mb", req.max_output_mb, 65536),
    ):
        if value is not None and (value < 1 or value > maximum):
            raise HTTPException(422, f"{name} must be from 1 to {maximum}")
    limits = ResourceLimits(
        cpu_pct=req.cpu_limit_pct or settings.default_cpu_limit_pct,
        mem_mb=req.mem_limit_mb or settings.default_mem_limit_mb,
        max_output_mb=req.max_output_mb or settings.default_max_output_mb,
    )

    # Configure every selected plugin before creating the job: configure()
    # has no side effects, so an unknown plugin or bad option is a 400 here
    # instead of a half-started job. These configured instances are the ones
    # the job runs; they are not configured again.
    try:
        plugins = get_registry().create_all(req.tools, limits, req.plugin_options)
    except PluginError as e:
        raise HTTPException(400, str(e))
    for plugin in plugins:
        plugin.namespace = namespace

    configuration = {
        "target_ip": target_ip, "namespace": namespace,
        "cpu_limit_pct": limits.cpu_pct, "mem_limit_mb": limits.mem_mb,
        "max_output_mb": limits.max_output_mb,
        "plugin_options": {
            name: {key: value for key, value in opts.items() if key in {
                "mode", "duration_s", "interface", "filter_preset", "capture_filter",
                "domain", "ports", "dns_names", "extra_targets", "check_interval_seconds",
            }}
            for name, opts in req.plugin_options.items()
        },
        "overridden_fields": req.overridden_fields,
    }

    job = create_job(
        db,
        mode=req.mode,
        tools=req.tools,
        limits=limits,
        requested_by=user.id,
        session_id=user.session_id,
        configuration=configuration,
    )
    # Option names only, never values: a future plugin option could hold a
    # credential. A plugin lists the values worth auditing (e.g. tshark's
    # full-payload switch and its reason) in audit_fields().
    option_keys = {name: sorted(opts) for name, opts in req.plugin_options.items()}
    audited = {p.name: fields for p in plugins if (fields := p.audit_fields())}
    log_action(
        db, user.id, "job_start",
        detail=f"job={job.id} tools={req.tools} option_keys={option_keys} overridden_fields={req.overridden_fields} audited={audited}",
        session_id=user.session_id,
    )

    background_tasks.add_task(_run_in_background, job.id, target_ip, plugins)
    return job


def _run_in_background(job_id: str, target_ip: str, plugins: list[Collector]) -> None:
    """Runs after the response, with its own session: the request's session
    is closed by then."""
    db = SessionLocal()
    try:
        run_existing_job(db, job_id, target_ip, plugins)
    finally:
        db.close()


def run_existing_job(db: Session, job_id: str, target_ip: str, plugins: list[Collector]) -> None:
    try:
        run_job(db, db.get(Job, job_id), target_ip, plugins=plugins)
    except Exception:
        # job.status is already "failed" or "cleanup_failed".
        log.exception("job %s stopped with an unexpected error", job_id)


@router.get("/jobs/{job_id}/results")
def get_job_results(job_id: str, db: Session = Depends(get_db), user: User = Depends(get_unlocked_user)):
    """Each plugin's summary, warnings and files, or the error that stopped
    it, in the order the plugins ran. Partial while the job is running.
    Polled by the page, so it checks the idle lock but is not activity."""
    if db.get(Job, job_id) is None:
        raise HTTPException(404, "job not found")
    log_action(db, user.id, "job_results_view", detail=f"job={job_id}", session_id=user.session_id)
    return read_results(job_id)


@router.post("/uploads", response_model=UploadOut)
def upload_file(
    kind: str,
    file: UploadFile,
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    """A file a field engineer already has, e.g. a capture from hospital IT
    (kind=pcap) for tshark's import mode. Returns the upload_id to pass in
    the plugin's options."""
    try:
        upload_id, size = uploads.save(file.file, kind)
    except uploads.UploadError as e:
        raise HTTPException(400, str(e))
    # Never the client's file name: it can name a patient.
    log_action(db, user.id, "upload", detail=f"upload={upload_id} kind={kind} bytes={size}", session_id=user.session_id)
    return UploadOut(upload_id=upload_id, kind=kind, size_bytes=size)


@router.post("/uploads/rti", response_model=RtiUploadOut)
def upload_rti_file(
    file: UploadFile,
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    """An RTI export in either format: we work out whether it is the Admin
    Console .xml or the Monitor .ser, and say what is wrong when it is neither.
    Returns the artifact ('admin_console' or 'monitor') and its upload_id for
    the rti plugin's import options."""
    try:
        upload_id, kind, size = uploads.save_rti(file.file)
    except uploads.UploadError as e:
        raise HTTPException(400, str(e))
    artifact = "admin_console" if kind == "rti_admin" else "monitor"
    log_action(db, user.id, "upload", detail=f"upload={upload_id} kind={kind} bytes={size}", session_id=user.session_id)
    return RtiUploadOut(upload_id=upload_id, kind=kind, artifact=artifact, size_bytes=size)


@router.get("/jobs/{job_id}", response_model=JobOut)
def get_job(job_id: str, db: Session = Depends(get_db), user: User = Depends(get_unlocked_user)):
    """Polled while a job runs: checks the idle lock but is not activity."""
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    log_action(db, user.id, "job_view", detail=f"job={job_id}", session_id=user.session_id)
    return job


@router.get("/jobs/{job_id}/findings", response_model=list[SignalOut])
def get_findings(job_id: str, db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    """The patterns found in this collection's logs, each with its evidence: counts, first and last time,
    the devices involved, and the earliest and latest matching log lines (PHI/PII masked). Returns log
    lines, so a locked session is refused, as for /api/logs."""
    if db.get(Job, job_id) is None:
        raise HTTPException(404, "job not found")
    log_action(db, user.id, "findings_view", detail=f"job={job_id}", session_id=user.session_id)
    return findings_for(db, job_id)


@router.post("/jobs/{job_id}/findings/run", response_model=list[SignalOut])
def run_findings(job_id: str, db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    """Run the pattern rules over this collection's stored events now, replacing its earlier findings."""
    if db.get(Job, job_id) is None:
        raise HTTPException(404, "job not found")
    log_action(db, user.id, "findings_run", detail=f"job={job_id}", session_id=user.session_id)
    run_analysis(db, job_id)
    return findings_for(db, job_id)


@router.get("/jobs/{job_id}/findings/status", response_model=FindingsStatusOut)
def get_findings_status(job_id: str, db: Session = Depends(get_db), user: User = Depends(get_unlocked_user)):
    """Whether this collection's findings are there, being produced, failed, or out of date. Not audited:
    a page polls it while it waits. Refuses a locked session, but does not count as activity, so a page
    left polling does not keep the session from locking."""
    if db.get(Job, job_id) is None:
        raise HTTPException(404, "job not found")
    return findings_status(db, job_id)


@router.get("/jobs/{job_id}/findings/coverage", response_model=CoverageOut)
def get_findings_coverage(job_id: str, top: int = Query(20, ge=1, le=100), db: Session = Depends(get_db),
                          user: User = Depends(get_active_user)):
    """What the rules do not cover: the ERROR and WARN events no rule matches, grouped by message shape."""
    if db.get(Job, job_id) is None:
        raise HTTPException(404, "job not found")
    log_action(db, user.id, "findings_coverage_view", detail=f"job={job_id}", session_id=user.session_id)
    return coverage_report(db, job_id, top=top)


@router.get("/jobs/{job_id}/summary")
def get_summary(
    job_id: str,
    format: Literal["md", "json"] = Query("md"),
    mask: bool = Query(True),
    db: Session = Depends(get_db),
    user: User = Depends(get_active_user),
):
    """One readable report for a run: key errors with when and where they
    happened, diagnostics outcome, data completeness and suggested next
    steps. Markdown by default, the same content as JSON with format=json."""
    summary = build_summary(db, job_id, mask=mask)
    if summary is None:
        raise HTTPException(status_code=404, detail="Job not found")
    log_action(db, user.id, "summary_view", detail=f"job={job_id} format={format} mask={mask}",
               session_id=user.session_id)
    if format == "json":
        return summary_to_json(summary)
    return PlainTextResponse(render_markdown(summary), media_type="text/markdown; charset=utf-8")


# Export (POST/GET /jobs/{job_id}/package...) lives in app/packaging/routes.py (SCRUM-61).
