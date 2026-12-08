"""
Build the export zip for a set of logs (SCRUM-61), step by step, so the UI can
show what is happening and what went wrong. A set is one run (its job id),
the logs imported without a run (UNASSIGNED), or every log on this machine
(ALL), so logs can be exported whether or not a run was ever made.

Every package has the same layout (A-2, SCRUM-63), whether or not a section
has anything in it:

    metadata.json            the run, the export and the environment (A-3)
    audit.json               what was done: setup, the run's tools and settings, each tool's outcome, the export
    logs/events.jsonl        every stored event of the run, one JSON object per line
    logs/summary.json        per-file counts, completeness issues and the list of original files
    logs/raw/                the original log files as pulled or imported (masked in a masked export)
    privacy/report.json      the PHI/PII scan report for the run: its log events, the original log files, the tool output and the system files
    tools/results.json       each diagnostic's summary, warnings or error
    tools/<tool>/...         the files each diagnostic produced
    system/manifest.json     the 7 troubleshooting files teams ask for: included, or missing and what is needed
    system/<item>/...        the ones that could be collected
    findings/findings.json   what the analysis engine found

Several runs can go in one zip (a "set"): runs/<folder>/ holds each run's own
package in the layout above, and a top metadata.json lists the runs (A-3).

Every export gets its own id and folder under <job output dir>/_exports/<id>/,
so earlier zips are kept until the engineer deletes them (local disk is the
only limit). Exports made before that lived in <job dir>/package/ and are
still listed, downloadable and deletable ("legacy-<job id>").

Progress lives in <export dir>/status.json. Each step ends as done,
warn (finished, with something the engineer should know) or failed (with a
reason safe to show). One failed step does not stop the others (R-2: keep
partial results); only failing to write the zip itself fails the export.

Masking (on by default) uses the same rules as the Logs page's mask switch.
Text files from the tools are masked too, with the personal kinds only: IP
and MAC addresses are what the tool files are for, as on the Logs page.
Binary files (packet captures) cannot be masked, so a masked export leaves
them out and says so; turn masking off to include them.

Tool output and the system/ files are scanned like logs (S-3): every line of
every text file, and the summary and warnings in tools/results.json, go
through privacy.scanner.scan_text whether or not masking is on, and the counts
(never the matched text) go into privacy/report.json under "tools" and
"system". A file that cannot be scanned (binary, too large, not UTF-8, a tar)
is listed there with the reason, and the export warns when one is in the zip.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import os
import shutil
import threading
import zipfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.cleanup.files import EXPORTS_DIRNAME
from app.config import settings
from app.models import AcquiredFileRecord, AuditLogEntry, Job, Signal
from app.orchestrator.jobs import job_output_dir, read_results
from app.privacy import service as privacy
from app.privacy.scanner import SCANNER_VERSION, category_group, mask_text, scan_text
from app.storage import events as store
from app.storage.filters import UNASSIGNED, EventFilter

log = logging.getLogger(__name__)

FORMAT_VERSION = 1
ALL = "all"                        # every log on this machine
FINISHED = ("done", "partial", "failed", "cleanup_failed", "interrupted")

# (id, label). Labels are what the engineer reads, in the style of the run steps.
STEPS: list[tuple[str, str]] = [
    ("check", "Checking the PHI / PII scan"),
    ("logs", "Adding the logs"),
    ("tools", "Adding the diagnostic results"),
    ("system", "Adding the troubleshooting files"),
    ("findings", "Adding the findings"),
    ("audit", "Writing the audit record"),
    ("metadata", "Writing the package details"),
    ("zip", "Building the zip file"),
]

SECTIONS = ["logs", "privacy", "tools", "system", "findings"]
TEXT_LIMIT = 50 * 1024 * 1024      # larger tool files are copied, not scanned line by line
RAW_SCAN_BYTES_PER_SECOND = 4_600_000   # what the scanner managed on the lab (2026-12-07), for the time estimate
RAW_LINE_CHUNK = 1 << 20              # a line longer than this is read in pieces, so one huge line cannot fill memory
BINARY_SUFFIXES = {".pcap", ".pcapng", ".gz", ".tgz", ".zst", ".xz", ".bz2", ".7z", ".zip", ".tar", ".bin", ".png", ".jpg"}
# An Ubuntu (apport) .crash report can carry the whole core, base64 encoded, in a "CoreDump:" field. It is
# valid text and scans clean, so a report with one is treated like a binary dump.
_CORE_DUMP_FIELD = re.compile(r"^CoreDump:")

_building: set[str] = set()        # job ids being packaged by this process
_lock = threading.Lock()


class PackageError(Exception):
    """A request that cannot be met; the message is safe to show."""


SET_PREFIX = "set-"                # a set of runs exported together
LEGACY_PREFIX = "legacy-"          # an export from before per-export folders: <job dir>/package/
_EXPORT_ID = re.compile(r"^(exp|set)-[0-9a-z-]{6,40}$")
_SAFE_SCOPE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def scope_kind(scope: str) -> str:
    if scope.startswith(SET_PREFIX):
        return "runs"
    return "imported" if scope == UNASSIGNED else "all" if scope == ALL else "run"


def scope_title(scope: str) -> str:
    return {"imported": "Imported logs", "all": "All logs", "runs": "Runs"}.get(scope_kind(scope), "Run")


def _event_scope(scope: str) -> Optional[str]:
    """The job filter for event queries: None means every event."""
    return None if scope == ALL else scope


def find_job(db: Session, scope: str) -> Optional[Job]:
    """The run behind a scope; None for imported or all logs. LookupError for an unknown run."""
    if scope in (UNASSIGNED, ALL) or scope.startswith(SET_PREFIX):
        return None
    job = db.get(Job, scope)
    if job is None:
        raise LookupError(scope)
    return job


@dataclass
class Issue:
    item: str          # what it concerns: a tool, a file, a section
    reason: str        # why, in plain words


@dataclass
class Step:
    id: str
    label: str
    status: str = "pending"            # pending | running | done | warn | failed
    detail: Optional[str] = None       # one line: what this step did
    issues: list[Issue] = field(default_factory=list)
    started_at: Optional[str] = None   # UTC ISO; the UI shows each step's duration from these
    finished_at: Optional[str] = None


@dataclass
class ContentEntry:
    path: str          # folder or file inside the zip
    description: str
    files: int = 0
    events: Optional[int] = None
    masked: Optional[bool] = None


@dataclass
class PackageStatus:
    job_id: str
    state: str                          # preparing | ready | failed | interrupted
    masked: bool
    requested_by: str
    started_at: str
    run_status: Optional[str] = None
    finished_at: Optional[str] = None
    steps: list[Step] = field(default_factory=list)
    file_name: Optional[str] = None
    size_bytes: Optional[int] = None
    sha256: Optional[str] = None
    contents: list[ContentEntry] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: Optional[str] = None
    export_id: str = ""                 # empty only for legacy exports (see LEGACY_PREFIX)
    runs: list[str] = field(default_factory=list)   # a set's run ids, in the order they were picked

    @property
    def id(self) -> str:
        return self.export_id or f"{LEGACY_PREFIX}{self.job_id}"

    @property
    def partial(self) -> bool:
        return self.run_status in ("partial", "failed", "cleanup_failed", "interrupted") or any(
            s.status in ("partial", "failed") for s in self.steps
        )


# --- reading state --------------------------------------------------------------

def package_dir(job_id: str) -> Path:
    """Where exports lived before each got its own folder; read and deleted, never written."""
    return job_output_dir(job_id) / "package"


def exports_root() -> Path:
    # Reserved folder, excluded from run retention (see cleanup.files.EXPORTS_DIRNAME).
    return Path(settings.job_output_dir) / EXPORTS_DIRNAME


def export_dir(export_id: str) -> Path:
    """The folder for one export id. ValueError for anything that is not a valid id (it comes from the URL)."""
    if export_id.startswith(LEGACY_PREFIX):
        job_id = export_id[len(LEGACY_PREFIX):]
        if not _SAFE_SCOPE.match(job_id):
            raise ValueError(export_id)
        return package_dir(job_id)
    if not _EXPORT_ID.match(export_id):
        raise ValueError(export_id)
    return exports_root() / export_id


def _dir(status: PackageStatus) -> Path:
    return export_dir(status.id)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _utc(dt: Optional[datetime]) -> Optional[str]:
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def _save(status: PackageStatus) -> None:
    path = _dir(status) / "status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(status), indent=2))
    tmp.replace(path)                  # never a half-written file for a poll to read


def _read(path: Path) -> Optional[PackageStatus]:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    job_id = raw.get("job_id", "")
    steps = [Step(**{**s, "issues": [Issue(**i) for i in s.get("issues", [])]}) for s in raw.pop("steps", [])]
    contents = [ContentEntry(**c) for c in raw.pop("contents", [])]
    status = PackageStatus(**raw, steps=steps, contents=contents)
    if status.state == "preparing" and job_id not in _building:
        # The process that was building it stopped (restart or crash).
        status.state = "interrupted"
        status.error = "The export stopped before it finished, most likely because the server restarted."
        for s in status.steps:
            if s.status == "running":
                s.status, s.issues = "failed", [Issue("export", "Stopped before this step finished.")]
    return status


def list_exports() -> list[PackageStatus]:
    """Every export on this machine, newest first: per-export folders and legacy ones."""
    paths = list(exports_root().glob("*/status.json")) + list(Path(settings.job_output_dir).glob("*/package/status.json"))
    found = [s for s in (_read(p) for p in paths) if s is not None]
    return sorted(found, key=lambda s: s.started_at, reverse=True)


def load_status(job_id: str) -> Optional[PackageStatus]:
    """The latest export of one set of logs (a run, imported, all), or None."""
    return next((s for s in list_exports() if s.job_id == job_id), None)


def load_export(export_id: str) -> Optional[PackageStatus]:
    try:
        return _read(export_dir(export_id) / "status.json")
    except ValueError:
        return None


def delete_export(export_id: str) -> PackageStatus:
    """Remove one export's folder and zip. LookupError if unknown; PackageError while it is being built."""
    status = load_export(export_id)
    if status is None:
        raise LookupError(export_id)
    if status.state == "preparing":
        raise PackageError("This export is still being prepared. Delete it once it has finished.")
    shutil.rmtree(_dir(status), ignore_errors=True)
    return status


def zip_path(status: PackageStatus) -> Optional[Path]:
    if status.state != "ready" or not status.file_name:
        return None
    path = _dir(status) / status.file_name
    return path if path.is_file() else None


# --- what an export would hold --------------------------------------------------

@dataclass
class Readiness:
    complete_for_packaging: bool
    all_scanned: bool
    ingest_complete: bool
    events: int
    flagged_events: int
    unscanned_events: int
    warnings: list[str]


def readiness(db: Session, job_id: str) -> Readiness:
    """The same check the Logs page's PHI/PII panel shows (complete_for_packaging).
    Failing it does not stop an export; the export carries the warnings instead."""
    from app.storage.routes import _ingest_complete   # the one definition of "all stored"
    report = privacy.privacy_report(db, _event_scope(job_id))
    complete = _ingest_complete(db, _event_scope(job_id))
    warnings = []
    if report.unscanned_events:
        warnings.append(f"{report.unscanned_events:,} log entries have not been scanned for PHI / PII. "
                        "Masking still checks them as they are exported, but the scan report will not count them.")
    if not complete and report.events:
        warnings.append("Not every log file here was stored completely. "
                        "The Logs page's completeness report lists which files and rows are missing.")
    if job_id == ALL and not complete and not report.events:
        complete = True    # nothing stored anywhere: nothing can be missing
    return Readiness(
        complete_for_packaging=report.all_scanned and complete,
        all_scanned=report.all_scanned, ingest_complete=complete, events=report.events,
        flagged_events=report.flagged_events, unscanned_events=report.unscanned_events, warnings=warnings,
    )


# --- building -------------------------------------------------------------------

def start(db: Session, job_id: str, *, masked: bool, requested_by: str) -> PackageStatus:
    """Check the run can be exported and record the export as preparing.
    The caller then runs build() in the background."""
    job = find_job(db, job_id)
    if job is not None and job.status not in FINISHED:
        raise PackageError("This run is still going. Export it once it has finished.")
    if job is None and not store.count_events(db, EventFilter(job_id=_event_scope(job_id))):
        raise PackageError("There are no imported logs to export yet." if job_id == UNASSIGNED
                           else "There are no logs on this machine to export yet.")
    with _lock:
        if job_id in _building:
            raise PackageError("An export of this run is already being prepared.")
        _building.add(job_id)
    status = PackageStatus(job_id=job_id, state="preparing", masked=masked, requested_by=requested_by,
                           started_at=_now(), run_status=job.status if job is not None else None,
                           steps=[Step(i, label) for i, label in STEPS], export_id=_new_id("exp"))
    _save(status)
    return status


def start_set(db: Session, run_ids: list[str], *, masked: bool, requested_by: str) -> PackageStatus:
    """Several finished runs in one zip. LookupError names an unknown run; PackageError a run still going."""
    runs = list(dict.fromkeys(run_ids))
    if len(runs) < 2:
        raise PackageError("Pick at least two runs to export together.")
    for rid in runs:
        job = find_job(db, rid)
        if job is None:
            raise LookupError(rid)
        if job.status not in FINISHED:
            raise PackageError(f"Run {rid[:8]} is still going. Export it once it has finished.")
    set_id = _new_id(SET_PREFIX.rstrip("-"))
    with _lock:
        _building.add(set_id)
    steps = [Step(f"run:{rid}", f"Adding run {rid[:8]}") for rid in runs]
    steps += [Step("metadata", "Writing the package details"), Step("zip", "Building the zip file")]
    status = PackageStatus(job_id=set_id, state="preparing", masked=masked, requested_by=requested_by,
                           started_at=_now(), steps=steps, export_id=set_id, runs=runs)
    _save(status)
    return status


def build(db: Session, export_id: str, session_id: Optional[str] = None) -> PackageStatus:
    """Run every step for an export start() or start_set() recorded. Never raises:
    the outcome, and any error, are in the saved status."""
    status = load_status_unchecked(export_id)
    job_id = status.job_id
    work = _dir(status) / "build"
    try:
        shutil.rmtree(work, ignore_errors=True)
        if not status.runs:
            for name in SECTIONS:
                (work / name).mkdir(parents=True, exist_ok=True)
        ctx = _Ctx(db=db, scope=job_id, job=find_job(db, job_id), work=work, status=status, session_id=session_id)
        for step in status.steps:
            if step.id == "zip":
                continue
            if step.id.startswith("run:"):
                _run_step(ctx, step, _step_run)
            elif status.runs and step.id == "metadata":
                _run_step(ctx, step, _step_set_metadata)
            else:
                _run_step(ctx, step, _STEP_FUNCS[step.id])
        zip_step = next(s for s in status.steps if s.id == "zip")
        _run_step(ctx, zip_step, _write_zip, fatal=True)
        status.state = "ready"
        _run_after_zip(ctx)
    except _Fatal as e:
        status.state, status.error = "failed", str(e)
    except Exception as e:  # noqa: BLE001  the status must always end, whatever happened
        log.exception("package %s: unexpected error", job_id)
        status.state, status.error = "failed", f"Unexpected error ({type(e).__name__})."
    finally:
        shutil.rmtree(work, ignore_errors=True)
        status.finished_at = _now()
        _save(status)
        with _lock:
            _building.discard(job_id)
    return status


def load_status_unchecked(export_id: str) -> PackageStatus:
    """The saved status as written, without the interrupted check (the builder itself is reading it)."""
    raw = load_export(export_id)
    if raw is None:
        raise LookupError(export_id)
    with _lock:
        _building.add(raw.job_id)
    status = load_export(export_id)
    assert status is not None
    return status


class _Fatal(Exception):
    pass


@dataclass
class _Ctx:
    db: Session
    scope: str                 # a job id, UNASSIGNED or ALL
    job: Optional[Job]         # None for imported or all logs
    work: Path
    status: PackageStatus
    readiness: Optional[Readiness] = None
    persist: bool = True       # False for a run inside a set: only the set's status is saved
    report: dict = field(default_factory=dict)   # privacy/report.json; the tools and system steps add sections
    # Things to do only once the zip is written (e.g. removing a CMS snap from the CMS). Shared with a set's runs.
    after_zip: list = field(default_factory=list)
    session_id: Optional[str] = None   # the login session that asked for the export, for audit rows


def _run_step(ctx: _Ctx, step: Step, func, *, fatal: bool = False) -> None:
    step.status = "running"
    step.started_at = _now()
    if ctx.persist:
        _save(ctx.status)
    try:
        func(ctx, step)
        if step.status == "running":
            step.status = "warn" if step.issues else "done"
    except PackageError as e:
        step.status = "failed"
        step.issues.append(Issue(step.label, str(e)))
    except Exception as e:  # noqa: BLE001  type only: an unexpected error's text may hold anything
        log.exception("package %s: step %s failed", ctx.scope, step.id)
        step.status = "failed"
        step.issues.append(Issue(step.label, f"Unexpected error ({type(e).__name__}). The server log has the details."))
    step.finished_at = _now()
    if ctx.persist:
        _save(ctx.status)
    if fatal and step.status == "failed":
        raise _Fatal(step.issues[-1].reason)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str))


def _step_check(ctx: _Ctx, step: Step) -> None:
    r = readiness(ctx.db, ctx.scope)
    ctx.readiness = r
    report = privacy.privacy_report(ctx.db, _event_scope(ctx.scope))
    ctx.report = {
        "scanner_version": report.scanner_version, "events": report.events,
        "scanned_events": report.scanned_events, "unscanned_events": report.unscanned_events,
        "flagged_events": report.flagged_events, "network_identifier_events": report.network_events,
        "by_category": report.flags_by_category, "complete_for_packaging": r.complete_for_packaging,
        # Filled in by the tools and system steps; they stay like this if a step fails, so the report never
        # claims a scan that did not happen.
        "tools": {"scanned": False, "reason": "The diagnostic results were not scanned (that step did not run)."},
        "system": {"scanned": False, "reason": "The troubleshooting files were not scanned (that step did not run)."},
        "raw_logs": {"scanned": False, "reason": "The original log files were not scanned (that step did not run)."},
    }
    _write_json(ctx.work / "privacy" / "report.json", ctx.report)
    ctx.status.contents.append(ContentEntry("privacy/report.json", "PHI / PII scan report", files=1))
    for w in r.warnings:
        step.issues.append(Issue("PHI / PII scan", w))
        ctx.status.warnings.append(w)
    if not r.events:
        step.detail = "There are no logs to scan."
    elif r.complete_for_packaging:
        step.detail = f"All {r.events:,} log entries scanned; {r.flagged_events:,} flagged."
    else:
        step.detail = f"{r.flagged_events:,} of {r.events:,} log entries flagged; the scan is incomplete."


def _step_logs(ctx: _Ctx, step: Step) -> None:
    from app.storage.routes import _event_out          # the Logs page's own masking, so both agree
    masked = ctx.status.masked
    n = flagged = 0
    with (ctx.work / "logs" / "events.jsonl").open("w") as fh:
        for e in store.iter_events(ctx.db, EventFilter(job_id=_event_scope(ctx.scope))):
            out = _event_out(e, mask=masked)
            flagged += bool(out.masked)
            fh.write(json.dumps(out.model_dump(mode="json")) + "\n")
            n += 1
    if ctx.scope == ALL:
        # Every log set on the machine, each with its own per-file summary.
        sets = [store.collection_summary(ctx.db, c.job_id) for c in store.list_collections(ctx.db, limit=1_000_000)]
        sets = [x for x in sets if x is not None]
    else:
        one = store.collection_summary(ctx.db, ctx.scope)
        sets = [one] if one else []
    files = [f for x in sets for f in x.files]
    raw = _add_raw_logs(ctx, step)
    _write_json(ctx.work / "logs" / "summary.json", {
        "events": n,
        "raw_files": [{"file": e["file"], "included": e["included"], "not_scanned_reason": e["not_scanned_reason"]} for e in raw],
        "sets": [{
            "id": x.job_id, "events": x.events_stored, "by_source": x.by_source, "by_severity": x.by_severity,
            "files": [asdict(f) for f in x.files], "issues": [asdict(i) for i in x.issues],
        } for x in sets],
    })
    ctx.status.contents.append(ContentEntry("logs/", "Every log entry in the selection (not the Logs page filter) in the standard format, and a per-file summary",
                                            files=2, events=n, masked=masked))
    kept = sum(1 for e in raw if e["included"])
    if raw:
        ctx.status.contents.append(ContentEntry(
            "logs/raw/", "The original log files, as they were pulled or imported (standardizing drops some columns and original values)",
            files=kept, masked=masked))
    if not n:
        step.detail = "No logs. The logs folder is in the zip, empty."
        return
    step.detail = f"{n:,} log entries from {len(files)} file{'s' if len(files) != 1 else ''}"
    step.detail += f"; {flagged:,} masked." if masked else "; not masked."
    step.detail += f" {kept} original file{'s' if kept != 1 else ''} kept in logs/raw/."
    if not masked and ctx.readiness and ctx.readiness.flagged_events:
        w = f"Masking was turned off: {ctx.readiness.flagged_events:,} log entries with PHI / PII are in the zip as is."
        step.issues.append(Issue("Masking", w))
        ctx.status.warnings.append(w)


class _NotText(Exception):
    """A raw file turned out not to be text part-way through (a NUL byte, or a crash report with a core dump)."""


def _scan_raw_text(src: Path, dest: Path, masked: bool) -> tuple[bool, ArtifactScan]:
    """Scan one original log file line by line (no size limit: the file is never read whole). With masking on, write
    a masked copy; otherwise copy it byte for byte. A compressed or archive file, a file with a NUL byte anywhere,
    or a crash report with an embedded core dump cannot be scanned: a masked export leaves it out, an unmasked one
    copies it and says it was not scanned. A line longer than RAW_LINE_CHUNK is read in pieces, so a value that
    straddles a cut can be missed."""
    suffix = src.suffix.lower()
    scan = ArtifactScan()
    why = f"{suffix} file (compressed or an archive): it cannot be scanned or masked" if suffix in BINARY_SUFFIXES else None
    dest.parent.mkdir(parents=True, exist_ok=True)
    if why is None:
        try:
            with src.open("rb") as fh, (dest.open("wb") if masked else open(os.devnull, "wb")) as out:
                while raw := fh.readline(RAW_LINE_CHUNK):
                    if b"\x00" in raw:
                        raise _NotText("binary file (contains NUL bytes): it cannot be scanned or masked")
                    line = raw.decode("utf-8", "surrogateescape")
                    if _CORE_DUMP_FIELD.match(line):
                        raise _NotText("crash report with an embedded core dump: it cannot be scanned or masked")
                    personal = scan.add_line(scan_text(line))
                    if masked:
                        out.write((mask_text(line, personal, "message") or line).encode("utf-8", "surrogateescape"))
        except _NotText as e:
            why = str(e)
        except BaseException:
            dest.unlink(missing_ok=True)              # never leave a half-written masked copy
            raise
    if why is None:
        scan.scanned = True
        if not masked:
            shutil.copyfile(src, dest)                # byte for byte
        return True, scan
    dest.unlink(missing_ok=True)
    scan = ArtifactScan(reason=why)                   # counts from a part-read file would be misleading
    if masked:
        return False, scan
    shutil.copyfile(src, dest)
    return True, scan


def _add_raw_logs(ctx: _Ctx, step: Step) -> list[dict]:
    """Copy the original log files into logs/raw/, scanned like every other file in the zip (counts only in the
    report; with masking on, personal data is masked and a file that cannot be read as text is left out)."""
    entries: list[dict] = []
    raw_dir = ctx.work / "logs" / "raw"
    used: set[str] = set()
    files = _raw_log_files(ctx.db, ctx.scope, ctx.job)
    total = sum(p.stat().st_size for _, p in files)
    for i, (rec, src) in enumerate(files, 1):
        name = src.name if src.name not in used else f"{rec.id}-{src.name}"
        used.add(name)
        if ctx.persist:         # the page polls the status: say how far along the (slow) scan is
            step.detail = f"Scanning the original log files: {i} of {len(files)} ({total / 1e6:,.0f} MB in all; about {RAW_SCAN_BYTES_PER_SECOND / 1e6:.0f} MB a second)."
            _save(ctx.status)
        ok, scan = _scan_raw_text(src, raw_dir / name, ctx.status.masked)
        entries.append(_file_entry("raw_logs", name, scan, ok))
    for e in entries:
        if e["included"] and not e["scanned"]:
            w = f"logs/raw/{e['file']} is in the zip but could not be scanned for PHI / PII ({e['not_scanned_reason']})."
            step.issues.append(Issue(f"Original log: {e['file']}", w))
            ctx.status.warnings.append(w)
        elif not e["included"]:
            step.issues.append(Issue(f"Original log: {e['file']}", f"Left out of a masked export: {e['not_scanned_reason']}. "
                                                                    "Export with masking off to include it."))
    report = _files_report(entries)
    ctx.report["raw_logs"] = report
    _write_json(ctx.work / "privacy" / "report.json", ctx.report)
    if report["flagged_lines"] and not ctx.status.masked:
        w = f"Masking was turned off: {report['flagged_lines']:,} line(s) in the original log files with PHI / PII are in the zip as is."
        step.issues.append(Issue("Masking", w))
        ctx.status.warnings.append(w)
    return entries


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


@dataclass
class ArtifactScan:
    """What scanning one tool file found. Counts only: never the matched text."""
    scanned: bool = False
    reason: Optional[str] = None                 # why it was not scanned
    lines: int = 0
    flagged_lines: int = 0                       # lines with personal data
    network_lines: int = 0                       # lines with IP / MAC addresses
    personal: Counter = field(default_factory=Counter)
    network: Counter = field(default_factory=Counter)

    def add_line(self, flags) -> list:
        """Count one line's flags; returns the personal ones (what masking removes)."""
        self.lines += 1
        personal = [f for f in flags if category_group(f.category) == "personal"]
        network = [f for f in flags if category_group(f.category) == "network"]
        self.flagged_lines += bool(personal)
        self.network_lines += bool(network)
        self.personal.update(f.category for f in personal)
        self.network.update(f.category for f in network)
        return personal


def _read_text(src: Path) -> tuple[Optional[list[str]], Optional[str]]:
    """(lines, None), or (None, why it cannot be scanned)."""
    if src.suffix.lower() in BINARY_SUFFIXES:
        return None, "binary file: it cannot be scanned or masked"
    if src.stat().st_size > TEXT_LIMIT:
        return None, f"larger than {TEXT_LIMIT // (1024 * 1024)} MB: too large to scan"
    data = src.read_bytes()
    # A small or mostly-zero dump can still decode as UTF-8, so a NUL byte marks a file as binary too.
    if b"\x00" in data:
        return None, "binary file (contains NUL bytes): it cannot be scanned or masked"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "not UTF-8 text: it cannot be scanned or masked"
    lines = text.splitlines(keepends=True)
    if any(_CORE_DUMP_FIELD.match(line) for line in lines):
        return None, "crash report with an embedded core dump: it cannot be scanned or masked"
    return lines, None


def _scan_artifact(src: Path, dest: Path, masked: bool) -> tuple[bool, ArtifactScan]:
    """Scan one tool file and copy it into the package. Returns (copied, scan).

    Every readable text file is scanned, masked or not, so the report counts what a tool collected even when the
    engineer chose not to mask it. With masking on, personal data only is removed (IPs and MACs are the point of a
    tool file, as on the Logs page) and a file that cannot be read as text is left out, copying nothing, because
    it could hold patient data; with masking off it is copied as it is."""
    lines, why = _read_text(src)
    scan = ArtifactScan(reason=why)
    if lines is None:
        if masked:
            return False, scan
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        return True, scan
    scan.scanned = True
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not masked:
        for line in lines:
            scan.add_line(scan_text(line))
        shutil.copyfile(src, dest)                  # byte for byte
        return True, scan
    with dest.open("w", encoding="utf-8") as fh:
        for line in lines:
            personal = scan.add_line(scan_text(line))
            fh.write(mask_text(line, personal, "message") or line)
    return True, scan


def _clean_text(value, scan: ArtifactScan, masked: bool):
    """One string from results.json: scanned always, masked (personal data only) when masking is on."""
    if not isinstance(value, str) or not value:
        return value
    personal = scan.add_line(scan_text(value))
    return (mask_text(value, personal, "message") or value) if masked else value


def _clean_results(results: list, masked: bool) -> tuple[list, ArtifactScan]:
    """results.json carries each tool's summary, warnings and error as free text; scan them like log lines."""
    scan = ArtifactScan(scanned=True)
    cleaned = []
    for r in results:
        r = dict(r)
        for key in ("summary", "error"):
            if key in r:
                r[key] = _clean_text(r[key], scan, masked)
        if isinstance(r.get("warnings"), list):
            r["warnings"] = [_clean_text(w, scan, masked) for w in r["warnings"]]
        cleaned.append(r)
    return cleaned, scan


def _files_report(entries: list[dict], results_scan: Optional[ArtifactScan] = None) -> dict:
    """The "tools" or "system" section of privacy/report.json: counts per file, never the matched text."""
    has_results = results_scan is not None
    results_scan = results_scan or ArtifactScan(scanned=True)
    scanned = [e for e in entries if e["scanned"]]
    missed = [e for e in entries if not e["scanned"]]
    personal, network = Counter(results_scan.personal), Counter(results_scan.network)
    for e in scanned:
        personal.update(e["by_category"])
        network.update(e["network_by_category"])
    return {
        "scanned": True,
        "files_scanned": len(scanned),
        "files_not_scanned": len(missed),
        "flagged_files": sum(1 for e in scanned if e["flagged_lines"]),
        "flagged_lines": sum(e["flagged_lines"] for e in scanned) + results_scan.flagged_lines,
        "network_identifier_lines": sum(e["network_identifier_lines"] for e in scanned) + results_scan.network_lines,
        "by_category": dict(sorted(personal.items())),
        "network_by_category": dict(sorted(network.items())),
        # True only when every file in the package was read by the scanner. A file left out of the zip does not count.
        "complete": not any(e["included"] for e in missed),
        **({"results_json": {"flagged_lines": results_scan.flagged_lines,
                             "network_identifier_lines": results_scan.network_lines}} if has_results else {}),
        "files": entries,
        "limits": ["Only text can be scanned: packet captures (pcap payloads), archives and other binary files are "
                   "not (the text files inside a CMS snap are), so an unmasked export that includes one may hold "
                   "patient data this report cannot see."],
    }


def _file_entry(tool: str, name: str, scan: ArtifactScan, included: bool) -> dict:
    return {"tool": tool, "file": name, "included": included, "scanned": scan.scanned,
            "not_scanned_reason": None if scan.scanned else scan.reason,
            "lines": scan.lines, "flagged_lines": scan.flagged_lines,
            "network_identifier_lines": scan.network_lines,
            "by_category": dict(sorted(scan.personal.items())),
            "network_by_category": dict(sorted(scan.network.items()))}


def _step_tools(ctx: _Ctx, step: Step) -> None:
    tools_dir = ctx.work / "tools"
    if ctx.job is None:
        _write_json(tools_dir / "results.json", [])
        ctx.report["tools"] = _files_report([], ArtifactScan(scanned=True))
        _write_json(ctx.work / "privacy" / "report.json", ctx.report)
        ctx.status.contents.append(ContentEntry("tools/", "Diagnostic results (exported with each run)", files=1))
        step.detail = ("Imported logs have no diagnostic results." if ctx.scope == UNASSIGNED
                       else "Diagnostic results are exported with each run, from its own export.")
        return
    masked = ctx.status.masked
    results, results_scan = _clean_results(read_results(ctx.job.id), masked)
    job_root = job_output_dir(ctx.job.id)
    copied = 0
    entries: list[dict] = []
    omitted_for_masking = False
    exported_results = []
    for r in results:
        tool = str(r.get("tool", "unknown"))
        exported = {key: value for key, value in r.items() if key != "artifact_paths"}
        exported_paths = []
        exported_results.append(exported)
        if "error" in r:
            step.issues.append(Issue(tool, f"This diagnostic did not finish during the run: {r['error']}"))
        for raw in r.get("artifact_paths", []):
            src = Path(raw)
            if not src.is_absolute():
                # Accept both paths relative to the backend and paths relative
                # to this run, then enforce containment in either case.
                if not _inside(src, job_root):
                    src = job_root / src
            # Keep a file's folders under its tool's own folder (core dumps are filed by node, pod and
            # container); a file elsewhere in the run keeps just its name.
            tool_root = job_root / tool
            name = src.resolve().relative_to(tool_root.resolve()).as_posix() if _inside(src, tool_root) \
                else src.name
            if not _inside(src, job_root):
                step.issues.append(Issue(f"{tool}: {name}", "Left out: the file is outside this run's folder."))
                continue
            if not src.is_file():
                step.issues.append(Issue(f"{tool}: {name}", "Left out: the file is no longer on the server."))
                continue
            ok, scan = _scan_artifact(src, tools_dir / tool / name, masked)
            entries.append(_file_entry(tool, name, scan, ok))
            if not ok:
                omitted_for_masking = True
                step.issues.append(Issue(f"{tool}: {name}", "Left out: only text files can be masked. "
                                                              "Export with masking off to include it."))
                ctx.status.warnings.append(f"{tool}: {name} was left out because it could not be masked.")
                continue
            copied += 1
            exported_paths.append(f"tools/{tool}/{name}")
            if not scan.scanned:                      # in the zip, and the scanner could not read it
                w = f"{tool}: {name} is in the zip but could not be scanned for PHI / PII ({scan.reason})."
                step.issues.append(Issue(f"{tool}: {name}", w))
                ctx.status.warnings.append(w)
        if exported_paths:
            exported["artifact_paths"] = exported_paths
    _write_json(tools_dir / "results.json", exported_results)
    tool_report = _files_report(entries, results_scan)
    ctx.report["tools"] = tool_report
    _write_json(ctx.work / "privacy" / "report.json", ctx.report)
    if tool_report["flagged_lines"] and not masked:
        w = (f"Masking was turned off: {tool_report['flagged_lines']:,} line(s) of diagnostic output "
             "with PHI / PII are in the zip as is.")
        step.issues.append(Issue("Masking", w))
        ctx.status.warnings.append(w)
    ctx.status.contents.append(ContentEntry("tools/", "Diagnostic results and the files each tool produced",
                                            files=copied + 1, masked=masked))
    ran = len(results)
    failed = sum(1 for r in results if "error" in r)
    if failed:
        step.status = "failed" if failed == ran and copied == 0 and not omitted_for_masking else "partial"
    if not ran:
        step.detail = "This run used no diagnostics."
    else:
        scanned = tool_report["files_scanned"]
        step.detail = (f"{ran - failed} of {ran} diagnostic{'s' if ran != 1 else ''} ran; "
                       f"{copied} file{'s' if copied != 1 else ''} added. "
                       f"{scanned} text file{'s' if scanned != 1 else ''} scanned"
                       + (f"; {tool_report['flagged_files']} with PHI / PII." if tool_report["flagged_files"]
                          else "; none flagged."))


# The troubleshooting files teams ask for. (key, what it is, what is needed to collect it.)
# Any that could not be collected are listed as missing in system/manifest.json, so the gap is
# visible in every export.
SYSTEM_ITEMS: list[tuple[str, str, str]] = [
    ("rti_monitor_ser", "RTI Monitor *.ser",
     "Run the UMF RTI tool in import mode with the Monitor's saved .ser. It is binary and cannot be "
     "masked, so only an unmasked export includes it."),
    ("rti_adminconsole_xml", "RTI AdminConsole *.xml (discovery details)",
     "Run the UMF RTI tool in import mode with the AdminConsole discovery XML."),
    ("wireshark_pcap", "Wireshark saved *.pcap",
     "Included when the run's packet-capture tool produced one and the export is unmasked (a capture "
     "cannot be masked); hand-saved captures need an upload linked to the run."),
    ("cms_logs", "CMS logs via API",
     "CMS_BASE_URL set and the server reachable (and its auth, if any, which is not known yet). "
     "Downloads the newest existing snap (a zip of hourly log files). Its text is scanned; a masked export masks "
     "personal data in it, and an unmasked export includes it as it came. "
     "A snap can be built on the CMS from the Run page (the 'Also build a CMS log snap' option) when that is turned on."),
    ("prometheus", "Prometheus databases",
     "Run the Prometheus TSDB export tool. The archive cannot be masked, so only an unmasked export includes it."),
    ("core_dumps", "Core Dump folder files",
     "Run the Core dump files tool (off unless CORE_DUMPS_ENABLED is set). Binary dumps "
     "cannot be masked, so only an unmasked export includes them."),
    ("firewall", "Firewall settings (printed)",
     "Run the Firewall settings tool."),
]


def _add_cms_snap(ctx: _Ctx, sys_dir: Path, got: dict[str, list[str]], step: Step, scans: list[dict]) -> None:
    """The newest existing CMS snap, if the CMS is configured and reachable. Its text files are scanned. With
    masking on, the zip in the export is a masked copy (personal data replaced; a file that is not text is left
    out); with masking off it is the snap as it came."""
    from app.config import settings
    from app.packaging.snapzip import SnapRefused, scan_zip
    from app.sources.base import SourceError
    from app.sources.cms_client import CmsClient, newest
    if not settings.cms_base_url:
        return
    masked = ctx.status.masked
    try:
        client = CmsClient(settings.cms_base_url, timeout=settings.axone_timeout_seconds)
        snaps = client.list_snaps()
        if not snaps:
            step.issues.append(Issue("CMS logs", "The CMS has no snaps yet; one must be generated there first."))
            return
        snap = newest(snaps)
        final = sys_dir / "cms_logs" / snap
        # A masked export downloads the original outside the zip's folders, so an unmasked copy is never in the export.
        original = ctx.work / "cms_download" / snap if masked else final
        client.download(snap, original)
    except SourceError as e:
        step.issues.append(Issue("CMS logs", str(e)))
        return
    try:
        try:
            result = scan_zip(original, final if masked else None, masked=masked, new_scan=ArtifactScan)
        except SnapRefused as e:
            if masked:
                step.issues.append(Issue("CMS logs", f"Left out: {e} Export with masking off to include it."))
                ctx.status.warnings.append(f"CMS logs: the snap was left out because it could not be masked ({e})")
                return
            scans.append(_file_entry("cms_logs", snap, ArtifactScan(reason=str(e)), True))       # kept as it came
        else:
            for m in result.members:
                scans.append(_file_entry("cms_logs", f"{snap}/{m.name}", m.scan, m.included))
                if masked and not m.included:
                    step.issues.append(Issue(f"CMS logs: {m.name}", "Left out: only text files can be masked. "
                                                                    "Export with masking off to include it."))
                    ctx.status.warnings.append(f"CMS logs: {m.name} was left out because it could not be masked.")
        got["cms_logs"].append(f"system/cms_logs/{snap}")
        # A snap this app built is deleted from the CMS once an export holds it (masked or not), and not before the
        # zip exists: if the zip step fails, the snap on the CMS is the only copy. A snap that was left out of this
        # export (refused above) is not deleted: nothing else has it.
        ctx.after_zip.append(lambda: _delete_built_snap(ctx, client, snap))
    finally:
        if masked:
            original.unlink(missing_ok=True)
            try:
                original.parent.rmdir()          # the scratch folder must not be left in the export
            except OSError:
                pass


def _run_after_zip(ctx: _Ctx) -> None:
    """Run what was waiting for the zip. Never raises: the export is already ready, so a problem is a warning."""
    for action in ctx.after_zip:
        try:
            action()
        except Exception:  # noqa: BLE001
            log.exception("package %s: a step after the zip failed", ctx.scope)
    ctx.after_zip.clear()
    _save(ctx.status)


def _delete_built_snap(ctx: _Ctx, client, snap: str) -> None:
    """A snap this app built is removed from the CMS once it is in the export, so snaps do not pile up on a live
    GE service. Only a snap whose name a finished cms_generate task recorded is ever deleted; one somebody else
    made is left alone. A failed delete is a warning on the finished export, never a failed export."""
    from app.config import settings
    from app.sources.base import SourceError
    from app.sources.cms_snaps import built_snap_names, delete_built_snap
    if not settings.cms_generate_enabled or snap not in built_snap_names(ctx.db):
        return
    try:
        delete_built_snap(ctx.db, client, snap, actor=ctx.status.requested_by,
                          session_id=ctx.session_id, via="export")
    except SourceError as e:
        ctx.status.warnings.append(f"The CMS snap is in the export, but it could not be deleted from the CMS: {e}")


# Troubleshooting items a run's own tools produce: key -> does this (tool, file) count.
FROM_TOOLS = {
    "rti_monitor_ser": lambda t, p: t == "rti" and p.suffix.lower() == ".ser",
    "rti_adminconsole_xml": lambda t, p: t == "rti" and p.suffix.lower() == ".xml",
    "wireshark_pcap": lambda t, p: p.suffix.lower() in (".pcap", ".pcapng"),
    "prometheus": lambda t, p: t == "prometheus_tsdb" and p.name.startswith("prometheus_tsdb.tar"),
    "core_dumps": lambda t, p: t == "core_dumps" and p.name != "core_dumps.json",
    "firewall": lambda t, p: t == "firewall" and p.name == "firewall-info.txt",
}


def _run_files(job: Optional[Job]) -> list[tuple[str, Path]]:
    """(tool, file) for each file the run's tools saved that is still in the run's folder."""
    if job is None:
        return []
    root = job_output_dir(job.id)
    found = ((str(r.get("tool", "unknown")), root / a) for r in read_results(job.id) for a in r.get("artifact_paths", []))
    return [(t, p) for t, p in found if _inside(p, root) and p.is_file()]


def _raw_log_files(db: Session, scope: str, job: Optional[Job]) -> list[tuple[AcquiredFileRecord, Path]]:
    """The original log files the events were read from, still on disk: a run's own pulls, the imported ones, or
    every file for an all-logs / set export. Normalizing drops some columns and original values, so the zip keeps
    the files as they came."""
    q = select(AcquiredFileRecord).where(AcquiredFileRecord.status.in_(("acquired", "ingested")),
                                         AcquiredFileRecord.local_path.is_not(None))
    if job is not None:
        q = q.where(AcquiredFileRecord.job_id == job.id)
    elif scope == UNASSIGNED:
        q = q.where(AcquiredFileRecord.job_id.is_(None))
    found, seen = [], set()
    for r in db.scalars(q.order_by(AcquiredFileRecord.id)).all():
        p = Path(r.local_path)
        key = p.resolve()
        if key in seen or not p.is_file():       # re-acquired rows can point at the same file
            continue
        seen.add(key)
        found.append((r, p))
    return found


def raw_log_summary(db: Session, scope: str, job: Optional[Job]) -> dict:
    """For the Export page, before anything is built: how many original files there are, how big, and how many a
    masked export would leave out (compressed or archive files cannot be masked) and how long scanning takes."""
    files = _raw_log_files(db, scope, job)
    sizes = [p.stat().st_size for _, p in files]
    return {"raw_files": len(files), "raw_bytes": sum(sizes),
            "raw_masked_out": sum(1 for _, p in files if p.suffix.lower() in BINARY_SUFFIXES),
            "raw_scan_seconds": round(sum(sizes) / RAW_SCAN_BYTES_PER_SECOND)}


def system_preview(db: Session, job: Optional[Job]) -> list[dict]:
    """Per troubleshooting file: can an export collect it now, and if not, what is needed.
    Same checks the export makes, without collecting anything."""
    from app.config import settings
    files = _run_files(job)
    have = {k: any(match(t, p) for t, p in files) for k, match in FROM_TOOLS.items()}
    have.update(cms_logs=bool(settings.cms_base_url))
    return [{"key": k, "label": label, "available": have.get(k, False),
             "needed": None if have.get(k) else needed} for k, label, needed in SYSTEM_ITEMS]


def _step_system(ctx: _Ctx, step: Step) -> None:
    sys_dir = ctx.work / "system"
    got: dict[str, list[str]] = {k: [] for k, _, _ in SYSTEM_ITEMS}
    # Files the tools step put in the zip under tools/<tool>/ (a masked export leaves binary ones out).
    tools_dir = ctx.work / "tools"
    in_zip = [p.relative_to(tools_dir) for p in tools_dir.rglob("*") if p.is_file()] if tools_dir.is_dir() else []
    for k, match in FROM_TOOLS.items():
        got[k] = sorted(f"tools/{r.as_posix()}" for r in in_zip if len(r.parts) > 1 and match(r.parts[0], r))
    scans: list[dict] = []
    _add_cms_snap(ctx, sys_dir, got, step, scans)
    for e in scans:
        if e["included"] and not e["scanned"]:
            w = f"{e['tool']}: {e['file']} is in the zip but could not be scanned for PHI / PII ({e['not_scanned_reason']})."
            step.issues.append(Issue(f"{e['tool']}: {e['file']}", w))
            ctx.status.warnings.append(w)
    system_report = _files_report(scans)
    ctx.report["system"] = system_report
    _write_json(ctx.work / "privacy" / "report.json", ctx.report)
    if system_report["flagged_lines"] and not ctx.status.masked:
        w = (f"Masking was turned off: {system_report['flagged_lines']:,} line(s) in the troubleshooting files "
             "with PHI / PII are in the zip as is.")
        step.issues.append(Issue("Masking", w))
        ctx.status.warnings.append(w)
    items = [{"key": k, "label": label, "status": "included" if got[k] else "missing",
              "files": got[k], "needed": None if got[k] else needed} for k, label, needed in SYSTEM_ITEMS]
    _write_json(sys_dir / "manifest.json", items)
    n = sum(len(v) for v in got.values())
    ctx.status.contents.append(ContentEntry("system/", "Troubleshooting files, and which ones could not be collected",
                                            files=n + 1, masked=ctx.status.masked))
    for i in items:
        if i["status"] == "missing":
            step.issues.append(Issue(i["label"], f"Not collected. {i['needed']}"))
    step.detail = f"{sum(1 for i in items if i['status'] == 'included')} of {len(items)} items collected; the rest are listed in system/manifest.json."


def _step_findings(ctx: _Ctx, step: Step) -> None:
    from app.analysis.findings import findings_for     # each finding with its evidence (PHI/PII masked)
    if ctx.scope == UNASSIGNED:
        found: list[tuple[str, Any]] = []
    else:
        if ctx.scope == ALL:
            job_ids = sorted(set(ctx.db.scalars(select(Signal.job_id)).all()))
        else:
            job_ids = [ctx.scope]
        found = [(jid, f) for jid in job_ids for f in findings_for(ctx.db, jid)]
    _write_json(ctx.work / "findings" / "findings.json",
                [{"run": jid, **f.model_dump(mode="json")} for jid, f in found])
    ctx.status.contents.append(ContentEntry("findings/findings.json", "What the analysis found, with the evidence for each",
                                            files=1))
    none = "Imported logs are not analysed for findings." if ctx.scope == UNASSIGNED else "No findings."
    step.detail = f"{len(found)} finding{'s' if len(found) != 1 else ''}." if found else none


SETUP_ACTIONS = ("connect", "discover", "device_add", "device_update", "acquire_logs", "upload")


def _step_audit(ctx: _Ctx, step: Step) -> None:
    """audit.json: what the FE did, in order. Setup (connecting, discovery, device edits, log pulls),
    the run (tools, settings, steps), each tool's outcome, and this export. One FE per app instance and
    nothing kept between sessions, so every setup action on the server belongs to this story."""
    from app.orchestrator.jobs import tool_outcome
    job = ctx.job
    q = select(AuditLogEntry).where(AuditLogEntry.action.in_(SETUP_ACTIONS)).order_by(AuditLogEntry.id)
    if job is not None and job.finished_at is not None:
        q = q.where(AuditLogEntry.timestamp <= job.finished_at)
    setup = [{"at": _utc(a.timestamp), "action": a.action, "detail": a.detail} for a in ctx.db.scalars(q).all()]
    run = None
    results = []
    if job is not None:
        run = {"id": job.id, "by": job.requested_by, "mode": job.mode, "status": job.status,
               "tools": json.loads(job.tools or "[]"), "settings": json.loads(job.configuration or "null"),
               "started_at": _utc(job.created_at), "finished_at": _utc(job.finished_at), "error": job.error,
               "steps": [{"step": s, "started_at": t[0], "finished_at": t[1]} for s, t in job.step_times.items()]}
        results = [{"tool": str(r.get("tool", "unknown")), "outcome": tool_outcome(r)} for r in read_results(job.id)]
    _write_json(ctx.work / "audit.json", {
        "setup": setup, "run": run, "results": results,
        "export": {"by": ctx.status.requested_by, "at": ctx.status.started_at, "masked": ctx.status.masked},
    })
    ctx.status.contents.append(ContentEntry("audit.json", "What was done: setup, the run's tools and settings, "
                                            "each tool's outcome, and this export", files=1))
    step.detail = f"{len(setup)} setup action{'s' if len(setup) != 1 else ''}" + (
        f", {len(run['tools'])} tool{'s' if len(run['tools']) != 1 else ''}, {len(run['steps'])} steps." if run else ".")


def _step_metadata(ctx: _Ctx, step: Step) -> None:
    job = ctx.job
    _write_json(ctx.work / "metadata.json", {
        "format_version": FORMAT_VERSION,
        "scope": scope_kind(ctx.scope),
        "run": None if job is None else {
            "id": job.id, "mode": job.mode, "status": job.status, "tools": json.loads(job.tools or "[]"),
            "requested_by": job.requested_by, "started_at": _utc(job.created_at),
            "finished_at": _utc(job.finished_at)},
        "export": {"exported_by": ctx.status.requested_by, "exported_at": ctx.status.started_at,
                   "masked": ctx.status.masked, "scanner_version": SCANNER_VERSION,
                   "steps": [{"id": s.id, "status": s.status, "detail": s.detail,
                              "issues": [asdict(i) for i in s.issues]} for s in ctx.status.steps if s.id != "metadata"],
                   "warnings": ctx.status.warnings},
        "layout": [c.path for c in ctx.status.contents],
    })
    ctx.status.contents.insert(0, ContentEntry("metadata.json", "The run, this export and its warnings" if job
                                               else "This export and its warnings", files=1))
    step.detail = "Run, export and environment details." if job else "Export and environment details."


def _write_zip(ctx: _Ctx, step: Step) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    label = (f"{len(ctx.status.runs)}-runs" if ctx.status.runs else ctx.job.id[:8] if ctx.job
             else {"imported": "imported-logs", "all": "all-logs"}[scope_kind(ctx.scope)])
    name = f"portrait-iq-{label}-{stamp}.zip"
    dest = _dir(ctx.status) / name
    tmp = dest.with_suffix(".part")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(ctx.work.rglob("*")):
                arc = path.relative_to(ctx.work).as_posix()
                if path.is_dir():
                    zf.writestr(arc + "/", "")      # empty sections stay in the layout
                else:
                    zf.write(path, arc)
        tmp.replace(dest)                        # each export has its own folder: earlier zips are kept
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise PackageError(f"The zip could not be written ({e.strerror or type(e).__name__}). "
                           "Check there is free disk space on the server, then try again.") from None
    digest = hashlib.sha256()
    with dest.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    ctx.status.file_name, ctx.status.size_bytes, ctx.status.sha256 = name, dest.stat().st_size, digest.hexdigest()
    step.detail = f"{name}, {ctx.status.size_bytes:,} bytes."


def _run_folder(job: Job) -> str:
    """runs/<this>/ inside a set: sortable by start time, unique by id."""
    when = job.created_at.strftime("%Y%m%d-%H%M") if job.created_at else "unknown"
    return f"{when}-{job.id[:8]}"


def _step_run(ctx: _Ctx, step: Step) -> None:
    """One run of a set: its own standard package under runs/<folder>/. Its notes come up to this step."""
    job = find_job(ctx.db, step.id[len("run:"):])
    assert job is not None
    folder = _run_folder(job)
    work = ctx.work / "runs" / folder
    for name in SECTIONS:
        (work / name).mkdir(parents=True, exist_ok=True)
    sub = PackageStatus(job_id=job.id, state="preparing", masked=ctx.status.masked,
                        requested_by=ctx.status.requested_by, started_at=ctx.status.started_at,
                        run_status=job.status,
                        steps=[Step(i, label) for i, label in STEPS if i != "zip"])
    sub_ctx = _Ctx(db=ctx.db, scope=job.id, job=job, work=work, status=sub, persist=False, after_zip=ctx.after_zip,
                   session_id=ctx.session_id)
    for s in sub.steps:
        _run_step(sub_ctx, s, _STEP_FUNCS[s.id])
    step.label = f"Adding run {folder}"
    for s in sub.steps:
        step.issues += [Issue(f"{s.label}: {i.item}", i.reason) for i in s.issues]
    ctx.status.warnings += [f"Run {job.id[:8]}: {w}" for w in sub.warnings]
    logs = next((c for c in sub.contents if c.path == "logs/"), None)
    ctx.status.contents.append(ContentEntry(f"runs/{folder}/", f"Run {job.id[:8]}: its own package (standard layout)",
                                            files=sum(c.files for c in sub.contents), events=logs.events if logs else None,
                                            masked=ctx.status.masked))
    step.detail = next((s.detail for s in sub.steps if s.id == "logs"), None)
    if any(s.status == "failed" for s in sub.steps):
        raise PackageError("Part of this run could not be added. The notes say which.")
    if any(s.status == "partial" for s in sub.steps):
        step.status = "partial"


def _step_set_metadata(ctx: _Ctx, step: Step) -> None:
    jobs = [find_job(ctx.db, rid) for rid in ctx.status.runs]
    _write_json(ctx.work / "metadata.json", {
        "format_version": FORMAT_VERSION,
        "scope": "runs",
        "runs": [{"id": j.id, "folder": f"runs/{_run_folder(j)}/", "status": j.status,
                  "tools": json.loads(j.tools or "[]"), "started_at": _utc(j.created_at),
                  "finished_at": _utc(j.finished_at)} for j in jobs if j is not None],
        "export": {"exported_by": ctx.status.requested_by, "exported_at": ctx.status.started_at,
                   "masked": ctx.status.masked, "scanner_version": SCANNER_VERSION,
                   "steps": [{"id": s.id, "status": s.status, "detail": s.detail,
                              "issues": [asdict(i) for i in s.issues]} for s in ctx.status.steps if s.id != "metadata"],
                   "warnings": ctx.status.warnings},
        "layout": [c.path for c in ctx.status.contents],
    })
    ctx.status.contents.insert(0, ContentEntry("metadata.json", "The runs in this zip, this export and its warnings", files=1))
    step.detail = f"{len(jobs)} runs, export and environment details."


_STEP_FUNCS = {
    "check": _step_check, "logs": _step_logs, "tools": _step_tools, "system": _step_system,
    "findings": _step_findings, "audit": _step_audit, "metadata": _step_metadata,
}
