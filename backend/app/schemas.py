"""Pydantic schemas — the API's request/response contracts. Keep these in
sync with models.py by hand for now; consider generating one from the other
once the shape stabilizes."""
import ipaddress
import json
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.validation import has_control_chars


class LoginRequest(BaseModel):
    # Bounds only; the password is never trimmed or character-checked.
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)

    @field_validator("username")
    @classmethod
    def _username_clean(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Enter your username.")
        if has_control_chars(v):
            raise ValueError("Username can't contain control or invisible characters.")
        return v


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class CurrentUserOut(BaseModel):
    username: str
    name: str


class AuditLogEntryOut(BaseModel):
    """Safe reviewer-facing form of one audit record."""

    id: int
    timestamp: datetime
    actor: str
    session_id: Optional[str]
    action: str
    description: str = ""


class AuditLogPageOut(BaseModel):
    items: list[AuditLogEntryOut]
    total: int
    limit: int
    offset: int


class ConnectRequest(BaseModel):
    """Request-scoped connection inputs for the setup screen.

    The password is intentionally absent from every response model.  A future
    lab/identity-provider adapter may consume it during this request, but must
    not persist it.
    """

    mode: Literal["live", "pre_install"] = "live"
    ip_address: str = Field(min_length=1, max_length=45)
    username: str = Field(min_length=1, max_length=128)
    # Typed into the UI, kept in memory only, never saved (SCRUM-72).
    # SecretStr hides it in repr/str. The connect route masks it in logs
    # and the export check for as long as the request runs
    # (secrets_loader.redaction_scope), then forgets it.
    password: SecretStr

    @field_validator("ip_address")
    @classmethod
    def validate_ip_address(cls, value: str) -> str:
        address = value.strip()
        try:
            return str(ipaddress.ip_address(address))
        except ValueError as exc:
            raise ValueError("ip_address must be a valid IPv4 or IPv6 address") from exc

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        username = value.strip()
        if not username:
            raise ValueError("username must not be blank")
        return username

    @field_validator("password")
    @classmethod
    def require_password(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value():
            raise ValueError("password must not be blank")
        return value


class ConnectionSettingsOut(BaseModel):
    """Safe starting configuration returned by the local setup provider.

    ``interfaces`` are the Portrait IQ tool host's interfaces, not a claim
    about the remote system.  DDS domains are deliberately empty until an
    approved RTI discovery provider is available.
    """

    namespace: str
    node_ips: list[str]
    interfaces: list[str]
    dds_domain_ids: list[int]


class ConnectResponse(BaseModel):
    mode: Literal["live", "pre_install"]
    ip_address: str
    connectivity: "ConnectivityCheckResponse"
    settings: ConnectionSettingsOut
    notes: list[str]


class DeviceOut(BaseModel):
    id: str
    name: str
    kind: str
    ip_address: str
    reachable: bool
    overridden: bool

    class Config:
        from_attributes = True


DeviceKind = Literal["hub", "viewer", "server", "unknown"]


class DiscoverRequest(BaseModel):
    """How long to watch the system's traffic (D-3). Longer catches devices
    that only send now and then."""
    duration_s: int = Field(20, ge=5, le=60)
    # Also check every address on the system's own subnet (one small packet
    # each, at most 254). Active scanning: only where the site allows it.
    sweep_subnet: bool = False


class DiscoveredDeviceOut(DeviceOut):
    evidence: list[str]            # why the tool thinks this, e.g. "RTI domain 12 (source pod)"


class DiscoveryOut(BaseModel):
    system_ip: str                 # the node the search ran on
    traffic_checked: bool          # False: ARP table only (live capture off here)
    devices: list[DiscoveredDeviceOut]
    notes: list[str]


class DeviceUpdate(BaseModel):
    """Manual override of a discovered value (D-7). Sticks across searches."""
    name: Optional[str] = Field(None, min_length=1, max_length=80)
    kind: Optional[DeviceKind] = None


TcpPort = Annotated[int, Field(ge=1, le=65535)]


class ConnectivityCheckRequest(BaseModel):
    """A bounded TCP preflight check performed before diagnostics start."""

    target: str = Field(min_length=1, max_length=253)
    ports: list[TcpPort] = Field(min_length=1, max_length=16)
    timeout_seconds: float = Field(default=3.0, ge=0.1, le=10.0)

    @field_validator("target")
    @classmethod
    def normalize_target(cls, value: str) -> str:
        target = value.strip()
        if not target or any(character.isspace() for character in target):
            raise ValueError("target must be an IP address or hostname without whitespace")
        return target

    @field_validator("ports")
    @classmethod
    def reject_duplicate_ports(cls, value: list[int]) -> list[int]:
        if len(value) != len(set(value)):
            raise ValueError("ports must not contain duplicates")
        return value


class ConnectivityPortResult(BaseModel):
    port: int
    status: Literal[
        "reachable",
        "connection_refused",
        "timeout",
        "host_unreachable",
        "network_unreachable",
        "blocked_by_local_policy",
        "connection_error",
        "dns_failure",
    ]
    message: str
    latency_ms: Optional[float] = None


class ConnectivityCheckResponse(BaseModel):
    target: str
    resolved_addresses: list[str]
    status: Literal["reachable", "partially_reachable", "unreachable"]
    reachable: bool
    summary: str
    results: list[ConnectivityPortResult]


class JobCreateRequest(BaseModel):
    # Unknown fields are an error, not silently ignored: a client still
    # sending the old tshark_mode gets a 422 naming it, instead of a job
    # that quietly runs with defaults.
    model_config = ConfigDict(extra="forbid")

    mode: str = "live"
    tools: list[str] = []                 # plugin names, e.g. ["netshoot", "tshark"]
    # Per-plugin options, keyed by plugin name, e.g. {"tshark": {"mode": "import"}}.
    # Each plugin's configure() validates its own entry.
    plugin_options: dict[str, dict[str, Any]] = {}
    cpu_limit_pct: Optional[int] = None
    mem_limit_mb: Optional[int] = None
    max_output_mb: Optional[int] = None
    namespace: Optional[str] = None
    overridden_fields: list[str] = []


class PluginOut(BaseModel):
    name: str
    display_name: str
    description: str
    note: Optional[str] = None   # set when the server has this tool (or part of it) switched off
    enabled: bool = True         # False: the server refuses to run it at all


class PluginListOut(BaseModel):
    plugins: list[PluginOut]
    load_errors: dict[str, str] = {}   # plugins skipped at startup, and why


class RunErrorOut(BaseModel):
    """Why a run failed, for the field engineer (SCRUM-68)."""
    step: Optional[str] = None       # the step it failed at, e.g. "deploy_tools"
    plugin: Optional[str] = None     # the tool involved, when one is
    reason: str                      # plain language, safe to show


class JobOut(BaseModel):
    id: str
    mode: str
    status: str
    current_step: Optional[str]
    tools: list[str] = []                 # the tools selected for this run, in run order
    configuration: Optional[dict[str, Any]] = None
    skipped_steps: list[str] = []         # steps the selected tools never use
    step_times: dict[str, list[Optional[str]]] = {}   # step -> [started, finished], naive UTC ISO
    error: Optional[RunErrorOut] = None   # set only on a failed/interrupted run
    created_at: datetime
    finished_at: Optional[datetime]

    class Config:
        from_attributes = True

    @field_validator("created_at", "finished_at")
    @classmethod
    def _as_utc(cls, v: Optional[datetime]) -> Optional[datetime]:
        # Stored as naive UTC. Without an offset a browser reads the time as
        # local, and the run's elapsed timer (SCRUM-41) would be off by hours.
        return v.replace(tzinfo=timezone.utc) if v is not None and v.tzinfo is None else v

    @field_validator("tools", mode="before")
    @classmethod
    def _parse_tools(cls, value):
        # Stored as a JSON string (or NULL).
        if isinstance(value, str):
            try:
                return json.loads(value) or []
            except ValueError:
                return []
        return value or []

    @field_validator("configuration", mode="before")
    @classmethod
    def _parse_configuration(cls, value):
        return json.loads(value) if isinstance(value, str) else value

    @field_validator("error", mode="before")
    @classmethod
    def _parse_error(cls, value):
        # The Job stores it as a JSON string (or NULL); parse it for the API.
        if isinstance(value, str):
            return json.loads(value) if value else None
        return value


class RtiUploadOut(BaseModel):
    upload_id: str
    kind: str
    artifact: str   # "admin_console" or "monitor"
    size_bytes: int


class UploadOut(BaseModel):
    upload_id: str
    kind: str
    size_bytes: int


class EvidenceEventOut(BaseModel):
    """One log line a finding rests on. The message is masked for PHI/PII."""
    event_id: int
    timestamp: datetime
    device_id: Optional[str] = None
    severity: str
    source_file: Optional[str] = None
    source_line: Optional[int] = None
    message: str


class DeviceCountOut(BaseModel):
    device_id: Optional[str] = None
    count: int


class SignalOut(BaseModel):
    id: str
    rule_id: str
    title: str
    severity: str
    count: int
    status: str
    manual_ref: Optional[str]
    actions: list[str] = []
    first_seen: Optional[datetime] = None
    last_seen: Optional[datetime] = None
    devices: list[DeviceCountOut] = []         # the devices with the most matches
    devices_total: int = 0                      # how many devices matched at all
    evidence: list[EvidenceEventOut] = []       # earliest and latest matching events

    class Config:
        from_attributes = True


class FindingsStatusOut(BaseModel):
    state: str                                  # never | running | ok | failed
    last_run_at: Optional[datetime] = None      # when the last run finished (not while one is running)
    started_at: Optional[datetime] = None       # when the current run started, while running
    events_scanned: Optional[int] = None
    error: Optional[str] = None                 # exception type only, when the last run failed
    stale: bool = False                         # logs arrived after the last run: running again would change the findings


class UnmatchedShapeOut(BaseModel):
    severity: str
    count: int
    shape: str                       # the message with numbers and ids folded away
    example_event_id: int
    example: str                     # one real message of this shape, PHI/PII masked


class CoverageOut(BaseModel):
    events: int
    matched_events: int
    problem_events: int              # ERROR and WARN events
    problem_matched: int
    problem_unmatched: int           # the ones no rule explains
    per_rule: dict[str, int]
    unmatched: list[UnmatchedShapeOut]
    unmatched_not_listed: int = 0


# --- Log acquisition (SCRUM-43) ---

class SourceOut(BaseModel):
    id: str
    display_name: str
    needs_network: bool
    configured: bool
    reason: str = ""                     # why it is unavailable, when configured is False
    options: dict[str, list[str]] = {}


class SourceStatusOut(BaseModel):
    ok: bool
    reason: str = ""


class AcquireRequest(BaseModel):
    # Both optional: default is the source's look-back (24 h for the log export
    # API, otherwise the full 30 days).
    since: Optional[datetime] = Field(None, description=(
        "Start of the window, ISO 8601. A time without an offset is read as UTC. "
        "Must be within the last 30 days."))
    until: Optional[datetime] = Field(None, description=(
        "End of the window, ISO 8601 (UTC if no offset). The log export API pulls "
        "exactly [since, until), minus the last few minutes held back for late logs."))
    # Log export API (SCRUM-70): devices to pull. Empty = all devices.
    device_uuids: list[str] = Field(default_factory=list, description=(
        "Device IDs to pull (see GET /api/sources/devices). Empty means all devices."))
    # Source-specific choices, e.g. {"path": "/Volumes/USB/logs"} for local import.
    options: dict[str, str] = {}
    job_id: Optional[str] = None
    ingest: bool = True


class RemoteFileOut(BaseModel):
    remote_id: str
    name: str
    size: Optional[int]
    modified_at: Optional[datetime]
    already_acquired: bool


class FileOutcomeOut(BaseModel):
    name: str
    status: str
    size: Optional[int] = None
    events: Optional[int] = None
    rows_rejected: Optional[int] = None
    reject_reasons: Optional[dict[str, int]] = None
    error: Optional[str] = None


class AcquisitionOut(BaseModel):
    run_id: str
    source: str
    since: datetime
    until: datetime
    new_files: int
    already_acquired: int
    failed: int
    over_budget: int
    bytes_staged: int
    files: list[FileOutcomeOut]
    notes: list[str] = []


class KnownDeviceOut(BaseModel):
    device_uuid: str
    name: str                      # friendly name, else host name, else the ID
    friendly_name: Optional[str]
    host_name: Optional[str]
    first_seen: Optional[datetime]
    last_seen: Optional[datetime]
    learned_from: str              # "axone" | "local" | "box" | "manual"


class DeviceAddRequest(BaseModel):
    device_uuid: str
    name: Optional[str] = None
