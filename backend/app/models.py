"""
ORM tables. One per architecture-diagram box that needs to persist state:
Device (connect), Job (orchestrator), NormalizedEvent (event store), Signal
(analysis engine output), AcquiredFileRecord (log acquisition manifest),
IngestedFile (receipt of what ingestion stored per file), AuditLogEntry (cross-cutting),
SessionActivity (server-side idle lock).
"""
import json
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import Column, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import relationship

from app.db import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class Device(Base):
    """A component discovered or manually entered during Connect.
    Mirrors Figure 1: viewer / hub / server / student laptop."""
    __tablename__ = "devices"

    id = Column(String, primary_key=True, default=_uuid)
    name = Column(String, nullable=False)          # e.g. "Server / MiniEdge P360"
    kind = Column(String, nullable=False)           # "kubernetes_node" | "hub" | "viewer" | ...
    ip_address = Column(String, nullable=False)
    reachable = Column(Integer, default=0)          # 0/1, set by discovery
    overridden = Column(Integer, default=0)          # 1 if a user edited an auto-filled value
    # The login session this row belongs to (SCRUM discovery is session-scoped). Every read,
    # edit, discovery save and cleanup filters on it, so one login never sees or wipes another's list.
    session_id = Column(String, nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Job(Base):
    """One collection run. mode is 'live' or 'pre_install', matching the
    Connect step's two-mode choice from the EU team's feedback."""
    __tablename__ = "jobs"

    id = Column(String, primary_key=True, default=_uuid)
    mode = Column(String, nullable=False, default="live")     # "live" | "pre_install"
    status = Column(String, nullable=False, default="queued")  # queued|running|done|partial|failed|cleanup_failed|interrupted
    current_step = Column(String, nullable=True)
    # {step: [started, finished]} as naive-UTC ISO strings, so the UI can show how long each step took.
    step_times_json = Column(Text, nullable=True)
    cpu_limit_pct = Column(Integer, nullable=True)
    mem_limit_mb = Column(Integer, nullable=True)
    max_output_mb = Column(Integer, nullable=True)
    tools = Column(Text, nullable=True)              # JSON list, e.g. ["netshoot","rti"]
    configuration = Column(Text, nullable=True)  # final non-secret run settings and override names
    # The request that started this background job. The job can finish after
    # the browser request ends, so these fields preserve its audit ownership.
    requested_by = Column(String, nullable=True)

    @property
    def step_times(self) -> dict[str, list[Optional[str]]]:
        try:
            return json.loads(self.step_times_json or "{}")
        except ValueError:   # a display hint must never break job reads
            return {}

    @property
    def skipped_steps(self) -> list[str]:
        """Steps this run's tool selection never needs (see orchestrator.jobs)."""
        from app.orchestrator.jobs import skipped_steps
        try:
            return skipped_steps(json.loads(self.tools or "[]"))
        except Exception:  # noqa: BLE001 - a display hint must never break job reads
            return []
    session_id = Column(String, nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)
    # Why a run failed, as JSON {step, plugin, reason} for the UI (SCRUM-68).
    # NULL while running and for a clean run. Per-tool failures are in
    # results.json; this is the run-level reason (bad options, a failing
    # step, cleanup, an interruption).
    error = Column(Text, nullable=True)

    events = relationship("NormalizedEvent", back_populates="job")
    signals = relationship("Signal", back_populates="job")


class NormalizedEvent(Base):
    """The one event shape everything downstream reads, regardless of which
    parser produced it. This table IS the 'event store' box in the diagram."""
    __tablename__ = "normalized_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String, ForeignKey("jobs.id"), nullable=True)  # null for ad-hoc ingests
    timestamp = Column(DateTime, nullable=False, index=True)
    device_id = Column(String, nullable=True)                     # hostName / friendlyName from source
    source = Column(String, nullable=False)             # "portrait" | "compute" | "network"
    source_file = Column(String, nullable=True, index=True)
    source_line = Column(Integer, nullable=True)
    category = Column(String, nullable=True)              # e.g. "General", "PerfData"
    severity = Column(String, nullable=False)               # INFO | WARN | ERROR
    process = Column(String, nullable=True)
    message = Column(Text, nullable=False)
    # PHI/PII flagging (app/privacy). privacy_scan_version is the scanner
    # version that judged this event, NULL if it never was. sensitive_flags is
    # a JSON list of [field, category, confidence, start, end] and is NULL when
    # the scan found nothing. Only positions are stored, never the matched text.
    # network_flags holds IP and MAC addresses separately: they identify equipment, not people,
    # so they never make an event count as "flagged".
    privacy_scan_version = Column(Integer, nullable=True)
    sensitive_flags = Column(Text, nullable=True)
    network_flags = Column(Text, nullable=True)
    # Parsed from free-text messages (ingestion/messages.py); NULL for ordinary lines.
    component = Column(String, nullable=True)        # class / source file from sourceInfo
    message_kind = Column(String, nullable=True)     # request | reply | response | publish | timeout
    command = Column(String, nullable=True)
    correlation_id = Column(String, nullable=True)   # ties a request to its reply
    status = Column(String, nullable=True)           # e.g. "ack", "nak_alreadyExists"

    job = relationship("Job", back_populates="events")

    # Search is by time, usually inside one collection or one device. These
    # keep those queries fast at hundreds of thousands of rows. (job_id,
    # timestamp, id) matches the paging order of the unified view exactly.
    __table_args__ = (
        Index("ix_events_job_ts", "job_id", "timestamp", "id"),
        # Also serves plain device_id lookups, so device_id has no index of its own.
        Index("ix_events_device_ts", "device_id", "timestamp"),
        # Request/reply lookups (storage/sequences.py) and "show this exchange".
        Index("ix_events_correlation", "correlation_id"),
        Index("ix_events_kind_ts", "message_kind", "timestamp"),
    )


class IngestedFile(Base):
    """One row per file the pipeline stored, written in the same transaction
    as that file's events. It is the receipt the unified view checks against:
    rows read, events stored, rows rejected. Without it, "every entry is
    visible" could not be told apart from "every entry we happened to keep".
    Keyed like the events: (source_file, job_id)."""
    __tablename__ = "ingested_files"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_file = Column(String, nullable=False, index=True)
    job_id = Column(String, ForeignKey("jobs.id"), nullable=True, index=True)
    parser = Column(String, nullable=True)
    rows_read = Column(Integer, nullable=False, default=0)
    events_written = Column(Integer, nullable=False, default=0)
    rows_rejected = Column(Integer, nullable=False, default=0)
    # Events deliberately deleted after ingest (e.g. duplicates), via
    # storage.removal.remove_events. Keeps rows_read == events_written +
    # rows_rejected true forever; events now expected = written - removed.
    events_removed = Column(Integer, nullable=False, default=0)
    reject_reasons = Column(Text, nullable=True)     # JSON {reason: count}; short constants, never row text
    first_timestamp = Column(DateTime, nullable=True)
    last_timestamp = Column(DateTime, nullable=True)
    ingested_at = Column(DateTime, default=datetime.utcnow)


class Signal(Base):
    """Output of the analysis engine: a pattern that fired, plus (eventually)
    a knowledge-layer match. status starts 'unconfirmed' and stays that way
    until knowledge.lookup finds a real manual entry — see Marco's feedback,
    this must never silently invent a confirmed match."""
    __tablename__ = "signals"

    id = Column(String, primary_key=True, default=_uuid)
    job_id = Column(String, ForeignKey("jobs.id"), nullable=False)
    rule_id = Column(String, nullable=False)
    title = Column(String, nullable=False)
    severity = Column(String, nullable=False)   # "error" | "warning" | "info"
    count = Column(Integer, default=0)
    status = Column(String, default="unconfirmed")  # "unconfirmed" | "confirmed" | "no_match"
    manual_ref = Column(String, nullable=True)
    actions_json = Column(Text, nullable=True)   # JSON list of suggested next steps
    # Supporting evidence (app/analysis/engine.py). The matching events themselves are not copied:
    # the sample is in signal_evidence, which points at normalized_events.
    first_seen = Column(DateTime, nullable=True)     # earliest / latest matching event (naive UTC)
    last_seen = Column(DateTime, nullable=True)
    devices_json = Column(Text, nullable=True)       # JSON {"total": n, "top": [[device_id, count], ...]}

    job = relationship("Job", back_populates="signals")


class SignalEvidence(Base):
    """A few of the events a signal matched: the earliest and the latest, so a finding can be checked
    against the real log lines. Points at the event by id; the text is read from the event store (and
    masked for PHI/PII) when shown, never copied here. rank 0.. orders them by time."""
    __tablename__ = "signal_evidence"

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(String, ForeignKey("signals.id"), nullable=False, index=True)
    event_id = Column(Integer, nullable=False)
    rank = Column(Integer, nullable=False, default=0)


class AnalysisRun(Base):
    """The last time pattern detection ran for a collection, and how it ended: so the UI can say "analysed
    at 10:42" (or "analysing...", or "failed"), and tell findings that are out of date because more logs
    arrived since. One row per collection, replaced on every run. Holds no log text: `error` is an
    exception type name only."""
    __tablename__ = "analysis_runs"

    job_id = Column(String, ForeignKey("jobs.id"), primary_key=True)
    status = Column(String, nullable=False)           # "running" | "ok" | "failed"
    ran_at = Column(DateTime, nullable=False)         # when it started (running) or finished (ok, failed); naive UTC
    events_scanned = Column(Integer, nullable=True)
    error = Column(String, nullable=True)


class AcquiredFileRecord(Base):
    """Manifest of every file pulled from a log source (SCRUM-43). This is
    what makes "only pull new, unprocessed files" true: before fetching, the
    acquisition service skips anything already recorded here as a success.

    Identity is (source, remote_id, remote_checksum), so a file that changed
    at the source (new Box version, re-exported log) counts as new. A
    'failed' row is retried on the next run instead of being skipped."""
    __tablename__ = "acquired_files"
    __table_args__ = (Index("ix_acquired_identity", "source", "remote_id", "remote_checksum"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    source = Column(String, nullable=False)            # LogSource.id: "local" | "box" | ...
    remote_id = Column(String, nullable=False)          # Box file id, sha256 for local files, ...
    remote_checksum = Column(String, nullable=True)       # checksum the source reported, if any
    name = Column(String, nullable=False)
    size = Column(Integer, nullable=True)
    remote_modified_at = Column(DateTime, nullable=True)
    # For export-style sources (Portrait diags): which service/device and
    # time window this file covers, so the next pull can start where it ended.
    scope = Column(String, nullable=True)
    window_start = Column(DateTime, nullable=True)
    window_end = Column(DateTime, nullable=True)
    sha256 = Column(String, nullable=True)               # of the bytes we actually downloaded
    local_path = Column(String, nullable=True)
    status = Column(String, nullable=False)    # acquired | ingested | unrecognized | duplicate | failed
    events = Column(Integer, nullable=True)     # rows ingested, when ingestion ran
    error = Column(Text, nullable=True)          # user-facing reason, never contains secrets
    job_id = Column(String, ForeignKey("jobs.id"), nullable=True)
    acquired_at = Column(DateTime, default=datetime.utcnow)


class KnownDevice(Base):
    """Devices the tool has seen, so a field engineer can pick devices by name
    for a log pull (SCRUM-70). The log export API has no "list devices"
    endpoint, so this registry is built from every Portrait-format log file
    acquired (sourceUUID / friendlyName / hostName columns), plus devices an
    engineer adds by hand. Keyed on the device ID, never the name: devices get
    renamed (4 of the 28 in the real sample were), and the newest name wins."""
    __tablename__ = "known_devices"

    device_uuid = Column(String, primary_key=True)    # sourceUUID; not always a 36-char UUID
    friendly_name = Column(String, nullable=True)     # latest friendlyName, if one was set
    host_name = Column(String, nullable=True)         # latest hostName
    first_seen = Column(DateTime, nullable=True)       # earliest log time seen (naive UTC)
    last_seen = Column(DateTime, nullable=True)        # latest log time seen (naive UTC)
    learned_from = Column(String, nullable=False)      # "axone" | "local" | "box" | "manual"
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AuditLogEntry(Base):
    """Every action, per the requirements doc's 'all tool actions and
    configuration changes to be logged' line."""
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    actor = Column(String, nullable=False, index=True)     # user id — real once auth.py is real
    # JWT ``jti`` for user-initiated work. System/background work has no
    # browser session, so it remains null. This lets a reviewer reconstruct
    # one login session without inferring it from timestamps alone.
    session_id = Column(String, nullable=True, index=True)
    action = Column(String, nullable=False, index=True)
    detail = Column(Text, nullable=True)


class SessionActivity(Base):
    """Last user-initiated request per login session, for the idle lock
    (S-2, SCRUM-34). Kept in the database so a backend restart does not
    unlock idle sessions. One row per token ``jti``; a session with no row is
    treated as locked."""
    __tablename__ = "session_activity"

    session_id = Column(String, primary_key=True)      # token jti
    user_id = Column(String, nullable=False, index=True)
    last_active_at = Column(Float, nullable=False)     # epoch seconds (time.time())
    locked_at = Column(Float, nullable=True)           # set once; a locked session stays locked


class CleanupDecision(Base):
    """An engineer's "keep for later" for one leftover item (a tool pod or a
    job's files), so the cleanup prompt does not ask again. Removal needs no
    row: the item is simply gone. item_id is "pod:<name>" or "files:<job_id>"."""
    __tablename__ = "cleanup_decisions"

    item_id = Column(String, primary_key=True)
    choice = Column(String, nullable=False, default="keep")
    decided_by = Column(String, nullable=False)
    session_id = Column(String, nullable=True)
    decided_at = Column(DateTime, default=datetime.utcnow)


class BackgroundTask(Base):
    """Heavy work that runs outside the request: a log pull with ingest, or a PHI/PII scan.

    The request creates the row and returns its id at once; a separate worker process does the work and
    updates progress here, and the UI polls GET /api/tasks/{id}. A task that was queued or running when the
    backend stopped is marked interrupted at the next start (app/tasks/service.py).
    kind: acquire | privacy_scan | cms_generate | noop.   status: queued | running | done | failed | interrupted."""
    __tablename__ = "background_tasks"

    id = Column(String, primary_key=True, default=lambda: uuid.uuid4().hex[:12])
    kind = Column(String, nullable=False)
    status = Column(String, nullable=False, default="queued", index=True)
    requested_by = Column(String, nullable=False)
    session_id = Column(String, nullable=True)
    scope = Column(String, nullable=True)            # what it works on (a collection id, "all", a source), for de-duplicating
    params = Column(Text, nullable=True)             # JSON the worker needs; never secrets
    stage = Column(String, nullable=True)            # short plain-language line, e.g. "Scanning events"
    done = Column(Integer, nullable=False, default=0)
    total = Column(Integer, nullable=True)           # None while the amount of work is not known yet
    result = Column(Text, nullable=True)             # JSON, set when done
    error = Column(String, nullable=True)            # safe to show; set when failed or interrupted
    pid = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow)
