# Portrait IQ backend

FastAPI service behind the Portrait IQ UI: login, tool plugins that run as Kubernetes pods, log
acquisition and ingestion, central log storage, analysis, the PHI/PII scanner, the audit trail, the
export zip and the end-of-session wipe. For the whole-project picture start with
[docs/HANDOFF.md](../docs/HANDOFF.md); settings are in [docs/CONFIGURATION.md](../docs/CONFIGURATION.md).

The full, always-current endpoint list is the interactive API page at `/docs` when the backend runs.
Prefixes, as mounted in `app/main.py` (every one except `/health` and login needs the bearer token):

| Prefix | What |
|---|---|
| `/api/auth`, `/health` | Login, logout, who am I, health |
| `/api` (orchestrator) | `connectivity-check`, `connect`, `plugins`, `devices`, `discover`, `jobs` (+ `/results`, `/findings`, `/summary`), `uploads` |
| `/api` (packaging) | `jobs/{id}/package` (+ `/preview`, `/download`) and `exports` for imported, all and set exports |
| `/api/sources` | Log sources, remote file lists, acquire, local upload, CMS status, generate and cleanup |
| `/api/logs` | Events, facets, metrics, sequences, collections, privacy scan and categories |
| `/api/tasks` | Background task status (pulls, scans, exports) |
| `/api/audit`, `/api/cleanup` | Audit log; the sign-out wipe choice |
| `/api` (timeline) | `jobs/{id}/timeline`: capture and logs together |
| `/api/downloads` | Short-lived download tickets, and preparing/removing the RTI tools image on demand (`rti_image.py`, off unless `RTI_EXPORT = true`; when it is removed: [docs/CONFIGURATION.md](../docs/CONFIGURATION.md#when-the-rti-tools-image-is-removed)) |
| `/api/tsdb-viewer`, `/api/tsdb-view` | Open and proxy the Prometheus archive viewer |

## SCRUM-32 — Login: frontend handoff

This branch provides the backend contract for the Login UI. It is a **local
demo** authentication flow only; it is not GE SSO and must not use GE or
hospital credentials.

1. Send `POST /api/auth/login` with JSON:

   ```json
   {"username": "your-demo-user", "password": "your-demo-password"}
   ```

   A successful response is `200` and contains:

   ```json
   {"access_token": "<signed-token>", "token_type": "bearer", "expires_in": 3600}
   ```

2. Store the token only for the active local-demo session and use it to check
   whether the user is signed in: `GET /api/auth/me` with
   `Authorization: Bearer <access_token>`. A `200` response returns the demo
   user's `username` and `name`.

3. Send the same `Authorization` header on every diagnostic request:
   `/api/connect`, `/api/devices`, `/api/jobs`, job status, findings, and
   package export. `GET /health` intentionally needs no token.

Invalid login credentials return `401` with `Invalid username or password.`
Missing tokens return `401` with `Authentication required.` Invalid or expired
tokens return `401` with `Invalid or expired bearer token.` If the backend demo
credentials have not been configured, login returns `503`.

The implementation is in `app/auth.py`; route definitions are in `app/main.py`;
the request and response shapes are in `app/schemas.py`. This dependency
boundary is deliberate so a real identity provider can replace the local-demo
implementation later without changing the frontend's protected-route pattern.

## Layout

```
app/
  main.py            FastAPI app entrypoint
  config.py           Settings (DB path, resource limit defaults)
  db.py                SQLAlchemy engine/session setup
  models.py             ORM tables: Device, Job, NormalizedEvent, Signal,
                         AcquiredFileRecord, IngestedFile, AuditLogEntry
  schemas.py             Pydantic request/response models
  auth.py                 Local-demo bearer auth + in-memory session activity tracking
  audit.py                 Audit log helper, used everywhere an action happens

  orchestrator/
    routes.py            HTTP endpoints: connect, discover, jobs, findings, uploads
    jobs.py               Job state machine (queued -> running -> done/failed), run in
                          the background after POST /jobs; results.json per job

  collectors/
    base.py               Plugin contract: configure(), run(), cleanup(), resource limits
    registry.py            The list of plugins; the orchestrator looks them up by name
    k8s.py                 Starts, execs into and deletes tool pods in our namespace
    netshoot.py, tshark.py, rti.py, firewall.py, grafana.py,
    k8s_diagnostics.py, core_dumps.py, prometheus_tsdb.py     Working, see "Tool plugins" below
    capture_timeline.py   Lines a capture up with the logs from the same minutes
    hub_import.py         Stub (import a hub log with Import log files instead)
                          To add a tool: one new file here + one line in PLUGINS in registry.py.

  uploads.py             Files a field engineer hands in (POST /api/uploads), e.g. a .pcap

  sources/               Log acquisition (SCRUM-43): where raw log files come from
    base.py               LogSource interface every source implements
    registry.py            The list of sources; add one line here per new source
    local_import.py         Local file / folder / ZIP / upload. Works offline
    axone_client.py          Client for GE's log export API (all 8 endpoints)
    axone_export.py          Log source that pulls hour by hour from that API
    box.py                   Optional Box folder (needs internet + credentials)
    cms_client.py, cms_snaps.py   CMS log snaps: list, build, download, delete
    devices.py               Known devices, for the device picker
    service.py                acquire(): only-new-files, limits, safe ZIPs, audit
    routes.py                  /api/sources endpoints

  ingestion/
    schema.py             NormalizedEvent — the one shape everything downstream reads
    parsers/
      portrait_csv.py     Real parser, built from the 35 sample files you uploaded
      k8s_log.py          Kubernetes pod logs (built from synthetic tests; not yet checked on a real lab log)
      compute_csv.py      Stub — we don't have a sample of this format yet
    pipeline.py            Glue: find files, pick a parser, write normalized events

  storage/               Central log storage + unified log view (see below)
    filters.py            Search filters, time rules, paging cursors (no database)
    completeness.py        "Is every entry there?" verdict (no database)
    events.py               Queries: search, facets, collections, completeness summary
    removal.py               remove_events(): the only way to delete stored events
    routes.py                /api/logs endpoints
    schemas.py                Response models for those endpoints

  analysis/
    rules.py               The pattern rules (matchers + their own examples)
    scan.py                  Matching and evidence over a stream of events, no database
    engine.py                Reads a collection's events, writes Signal + evidence rows
    findings.py              Reads findings back out, evidence masked for PHI/PII
    coverage.py              ERROR/WARN events no rule matches (also a CLI)
    text.py                  Message shape and masking helpers

  reporting/
    summary.py             One readable diagnostic summary per run (Markdown / JSON)

  privacy/                 PHI/PII scanner, masking and the scan service
  packaging/               The export zip (service.py), CMS snap zips (snapzip.py), routes
  cleanup/                 Sign-out and idle wipe of pods, rows and files
  tasks/                   Background tasks: launcher, runner, handlers, status
  discovery/, connectivity/, timeline/   Device finder, TCP preflight, capture timeline
  viewer/                  Prometheus archive viewer (opt-in)
  validation.py, messages.py   Input checks and the plain-language error text

  knowledge/
    lookup.py               Signal -> manual entry. Returns "unconfirmed" until
                             real manuals are ingested — see Marco's feedback,
                             this must never silently invent a confirmed match.

  analytics/
    service.py               Stub only. Not wired into any route yet — this is
                             the Andrew Welch "how often is Hub A used" idea,
                             deliberately kept separate from the analysis engine.

tests/                       pytest suite, one file per area (`make test`)
```

## Running it

Use Python 3.12 for development (the source needs 3.10 or newer, the pinned Pydantic does not
support 3.14, and the pinned pandas has no prebuilt wheel for 3.13). The backend image uses the
Ubuntu 22.04 base's own Python.

```bash
cd backend
cp .env.example .env
# Edit .env: set DEMO_AUTH_USERNAME, DEMO_AUTH_PASSWORD, and AUTH_TOKEN_SECRET.
# Generate a token secret with: python -c "import secrets; print(secrets.token_urlsafe(32))"
pip install -r requirements.txt
uvicorn app.main:app --reload
# API docs at http://localhost:8000/docs
pytest tests/
```

Without a cluster, `python dev_nocluster.py` (or `make dev-nocluster`) runs the backend with fake tool
pods and a printed demo login; never use it on the lab box.

## Diagnostic limits (SCRUM-107)

In **Run diagnostics → Limits and namespace**, set CPU, memory, output size,
and the interval between Netshoot checks. The Netshoot interval defaults to
1 second and accepts whole numbers from 1 to 60. API clients can set
`plugin_options.netshoot.check_interval_seconds` on `POST /api/jobs`.
The delay runs after each completed check except the last. The existing pod
deadline still applies, so large batches with long intervals can time out.

Netshoot caps each report at the configured output size and flags truncated
command streams or report files in the run warnings. JSON reports remain
parseable, and individual check statuses remain available.

The initial throttling assumption is to pace checks launched by Portrait IQ.
Per-packet, bandwidth, and passive-capture rate limits remain outside this
implementation.

## Connectivity preflight

Before starting diagnostics, the backend can run bounded TCP checks against a
target host. The endpoint returns HTTP 200 even when the target is unreachable;
inspect the overall status and each port result for the observed reason.

```bash
curl -X POST http://localhost:8000/api/connectivity-check \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <token>' \
  -d '{"target":"192.168.0.3","ports":[22,443,6443],"timeout_seconds":3}'
```

A timeout is reported as potentially filtered or unresponsive. TCP alone cannot
prove that a remote firewall blocked the port. Requests are limited to 16 unique
ports and a maximum 10-second timeout per port.
DNS resolution uses the same configured timeout. TCP checks use a shared pool
of at most eight workers across all requests, so an otherwise idle request for
16 ports takes at most two TCP rounds (plus DNS): about 30 seconds at the
maximum timeout. Under concurrent load, a request may also wait for shared
worker capacity.

## Connection setup (SCRUM-99)

The protected `POST /api/connect` endpoint returns derived starting settings (no page calls it today; the UI uses the connectivity check).
It accepts an IP address plus request-scoped credentials and returns a bounded
TCP preflight plus initial run settings. The password is a `SecretStr`, is
redacted while the request runs, and is never returned, stored, or included in
the audit record.

```bash
curl -X POST http://localhost:8000/api/connect \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <token>' \
  -d '{"ip_address":"192.168.0.3","username":"demo-user","password":"demo-password"}'
```

For the local demo, the provider returns the configured Portrait IQ tools
namespace, addresses resolved from the target, and interfaces on the tool host.
It intentionally returns no DDS domain IDs: those cannot be inferred safely
from an IP address and require an approved RTI discovery adapter. This is not
GE authentication or GE SSO.
## Login setup

This is a local demo implementation, not GE SSO. The one demo user's username,
password, and token signing secret are read from `backend/.env` (which is
gitignored). Do not use GE credentials or any real hospital account.

Log in, keep the returned bearer token, and send it with each diagnostic API
request:

```bash
curl -X POST http://localhost:8000/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"your-demo-user","password":"your-demo-password"}'

curl http://localhost:8000/api/auth/me \
  -H 'Authorization: Bearer YOUR_ACCESS_TOKEN'
```

`GET /health` is public. Every diagnostic route (`/api/connect`, `/api/devices`,
`/api/jobs`, job status/findings, and package export) requires
`Authorization: Bearer <access_token>`. Invalid credentials and missing or
invalid tokens return safe `401` responses. Tokens expire after
`AUTH_TOKEN_TTL_SECONDS` (one hour by default).

## Audit timeline (SCRUM-36)

Portrait IQ records a UTC timestamp, authenticated actor, action, safe
description, and (for browser work) the signed token's internal session ID for
each audited action. This lets a reviewer reconstruct a chronological local
demo session without recording passwords, bearer tokens, raw logs, file names,
or log-search values.

Use the protected reviewer endpoint to read a paginated timeline:

```bash
curl 'http://localhost:8000/api/audit?actor=your-demo-user&limit=100' \
  -H 'Authorization: Bearer YOUR_ACCESS_TOKEN'
```

Optional filters are `session_id`, `actor`, `action`, `since`, `until`,
`limit`, `offset` and `order`. Times are ISO 8601 UTC; `since` is inclusive and
`until` is exclusive. Results are ordered oldest-first (`order=asc`, the default) so a
reviewer can read the session as a timeline; `order=desc` lists the newest first, which
is how the Audit page opens on the latest entries in one request. Reading the audit timeline is itself recorded as an
`audit_view` action, but its filter values are not saved.

This is a local-demo authorization model with one authenticated role. A real
identity provider and role/tenant authorization are required before a
production reviewer can access another engineer's audit records.

The audit timeline records server-side API actions. Browser-only logout, and
the observation of a stateless token expiry, do not create server-side events;
the existing idle-lock behavior is owned by the separate session-lock work.
Before production, those lifecycle events need a server-managed session and a
retention/rate-limiting policy for high-frequency views. Failed sign-ins are the
one write anyone who can reach the server can trigger, so only the first 100 per hour
are audited (`FAILED_LOGIN_AUDIT_PER_HOUR` in `main.py`); every attempt is still refused.

**Error codes.** A request the server cannot accept because of its own rules (a bad
date range, an IP that is not allowed, a value over its limit) is a 400 or a 422
depending on which check found it. Both mean "fix the request and send it again": the
frontend treats any 4xx the same way and shows the server's message, so the two are
deliberately left as they are rather than renumbered.

## Log sources (SCRUM-43)

Every way of getting raw logs into the tool is a `LogSource`
(`app/sources/base.py`). The acquisition service lists what a source has in
the requested time range (maximum: last 30 days; default 30 days, or 24 hours
for the log export API), skips anything
already in the `acquired_files` manifest, downloads the rest into
`data/staging/`, unpacks ZIPs safely, and hands CSVs to
`ingestion.pipeline.ingest_file`. Running it twice pulls nothing new; a file
that changed at the source counts as new. One bad file is recorded as failed
and retried next run without losing the others. Every run is audit-logged.

| Source | Status | Needs |
|---|---|---|
| `local` | Working | Nothing. Path to a file/folder/ZIP, or upload through the API |
| `box` | Working against a mocked Box; untested against a real folder | Internet, `BOX_CLIENT_ID` / `BOX_CLIENT_SECRET`, `BOX_FOLDER_ID`, one of `BOX_ENTERPRISE_ID` / `BOX_USER_ID` |
| `axone` | Working against a fake of the API; to be verified on the lab system | `AXONE_BASE_URL` pointing at the log export API (see below) |

```
GET  /api/sources                  sources + whether each is usable (and why not)
POST /api/sources/{id}/test        connection check with a specific reason
GET  /api/sources/{id}/files       preview, flags files already pulled
POST /api/sources/{id}/acquire     {"since", "until", "options": {...}, "ingest": true}
POST /api/sources/axone/cms/acquire  CMS CSV pull using the GE-confirmed category
POST /api/sources/local/upload     multipart files / ZIPs
```

To add a source: subclass `LogSource`, add a `register()` line in
`sources/registry.py`. Nothing else changes.

### Log export API (`axone`)

GE's Axone log export API (port 9200) is the preferred source: it returns the
same CSV format as the "all device log" exports. It only answers from inside
the Kubernetes cluster. Optional `options`:
`{"device_uuid": "...", "event_category": "3"}` (category is the API's
integer code; the name mapping is not confirmed yet).

#### CMS logs (SCRUM-124)

CMS retrieval deliberately reuses the Axone CSV export path rather than
creating a second ingestion format. GE must first confirm that CMS is an
`eventCategory` on this API and provide its integer code. Set that code only
on the server with `AXONE_CMS_EVENT_CATEGORY`; leaving it unset keeps CMS
collection unavailable and returns a clear `409` from the API. The browser
cannot choose or relabel a category.

The run screen first requests all categories, so if CMS is included in that
export, the subsequent CMS-specific pull can be skipped as already covered.
Confirm with GE whether CMS is included or requires a separate source before
enabling this option.

Once configured, call `POST /api/sources/axone/cms/acquire` with the same
`since`, `until`, optional `device_uuids`, `job_id`, and `ingest` fields as a
normal acquisition. Like every long acquisition, it returns a `202` background
task; poll `GET /api/tasks/{id}` until its `result` is available. The pull is
CSV-derived and follows the existing hour-window limits, settle time,
deduplication and audit behavior. Rows enter `normalized_events`, the unified
Logs page, and the automatic PHI/PII scan with every other acquired file. No
credential or endpoint URL is included in audit details; the completed task
records only the configured CMS category and aggregate outcome.

This is distinct from the optional read-only CMS *snap* client used by package
export (`CMS_BASE_URL` and `/cms/sprsnap/*`). That client downloads a support
artifact into an export package; it does not claim that the artifact is
normalized CMS event data or replace the Axone CSV ingestion path above.

Time-frame selection (SCRUM-44): a pull covers exactly `[since, until)` and
nothing outside it. Times are ISO 8601; a time without an offset is read as
UTC; the window must be within the last 30 days.

- The window is cut into requests the API accepts while keeping its exact
  edges. All devices: cut at every hour boundary of the API's clock
  (`AXONE_TIMEZONE`; both timestamps must be in the same hour there), so 09:30 to 11:15 is 09:30-10:00, 10:00-11:00, 11:00-11:15.
  One device: chunks of at most 7 days.
- The end is held back by `AXONE_SETTLE_MINUTES` (default 15) for logs that
  devices upload late; the response's `notes` says when that happened.
- "Only new" compares time, not request ids: after pulling 09:00-10:00, a
  pull of 09:30-10:30 only requests 10:00-10:30. Windows that failed are
  requested again. One call at a time, with a short pause between calls.

Device selection (SCRUM-70): pull one, several or all devices in one run
with `"device_uuids": [...]` on the acquire request (empty = all devices).
Selected devices use the per-device endpoint, up to 7 days per request, and
"already pulled" is tracked per device, so adding a device to a selection
only fetches that device. At most 50 devices per pull.

Each log line is stored once, whatever order pulls happen in: a device pull
skips time an all-devices pull already covered, and when an all-devices
window is ingested, rows earlier single-device pulls stored for that time are
replaced (the response's `notes` says so). The same holds for an event
category inside a broader pull. Known limit: a device-only pull and a
category-only pull overlap without either containing the other, so lines in
both (that device AND that category) can be stored twice; the API's category
codes have no confirmed name mapping yet, so they can't be matched to rows.

The API cannot list devices, so the tool keeps its own list
(`known_devices` table):

```
GET  /api/sources/devices      devices to pick from: ID, latest name, host, first/last seen
POST /api/sources/devices      {"device_uuid": "...", "name": "..."} add a device by hand
```

It fills itself from every Portrait-format CSV acquired (log export API,
ZIP / folder import, Box): no extra calls to the live system, works offline.
Devices are keyed on their ID and the newest friendly name wins (devices get
renamed). A device that has never appeared in pulled logs can be added by
hand; once real logs mention it, the logged name replaces the typed one.
Adding a device that is new is written to the audit log (`device_add`);
adding one already in the list changes nothing and is not logged. Only files
that were acquired or ingested successfully add devices to the list.

Reaching it from a laptop on the lab network (development only):

```bash
# 1. On the MiniEdge, as root: find the service, then forward it to the box itself
kubectl get svc -A | grep axone-log-export
kubectl port-forward -n pm svc/axone-log-export-tcp 9200:9200

# 2. On the laptop: carry that port over SSH
ssh -N -L 9200:localhost:9200 gehc@192.168.0.3

# 3. Start the backend pointed at it
AXONE_BASE_URL=http://localhost:9200 uvicorn app.main:app
```

Settings: `AXONE_BASE_URL`, `AXONE_TIMEOUT_SECONDS` (60),
`AXONE_REQUEST_DELAY_SECONDS` (0.5), `AXONE_TIMEZONE` (UTC, the timezone the
API's timestamps are in; confirmed on the lab system), `AXONE_DEFAULT_LOOKBACK_HOURS`
(24), `AXONE_SETTLE_MINUTES` (15, wait after an hour ends before pulling it,
for late-arriving logs). The 15 minutes is an estimate, not a measured
value: a device that was offline can upload its logs much later than that,
and an hour already pulled is not pulled again. Running inside
the cluster later only changes `AXONE_BASE_URL` to
`http://axone-log-export-tcp.pm.svc.cluster.local:9200`.

Security note: the local source's `path` option (preview, acquire) reads
any file or folder the server process can read. That is how thumb-drive
and folder imports work, and it is acceptable only while the backend runs
on the field engineer's own laptop bound to localhost (uvicorn's default,
127.0.0.1). Real authentication and a path allow-list must come before the
backend is ever exposed on a shared network or deployed as a pod.

Acquired files are raw logs and may contain patient or staff data. They stay in the gitignored staging
folder and are never written to the audit log. All collection points are listed in
[docs/PHI-PII-COLLECTION-POINTS.md](../docs/PHI-PII-COLLECTION-POINTS.md).

## Export zip

Built by `packaging/service.py`: `POST /api/jobs/{id}/package` for a run, `POST /api/exports` for imported logs, everything, or a set. Layout, masking rules and what a masked export leaves out are in [docs/HANDOFF.md](../docs/HANDOFF.md#what-is-in-an-export-zip) and [PHI-PII-COLLECTION-POINTS.md](../docs/PHI-PII-COLLECTION-POINTS.md) (rows 12 and 19). `logs/raw/` holds the original files; see [what standardizing drops](docs/common_log_format.md#what-standardizing-drops).

## Central log storage and the unified log view

Every log that goes through `ingestion.pipeline.ingest_file` ends up in one
table, `normalized_events`, in one shape, whichever source, parser or device
it came from. The `/api/logs` endpoints are how you read it back. All of them
need a signed-in, unlocked session.

```
GET /api/logs/events                        search everything, newest first
GET /api/logs/facets                        counts per source / severity / category / device / message kind
GET /api/logs/metrics                       counts per level, over time, and errors/warnings by service (A-4)
GET /api/logs/sequences                     request/reply sequences: answered, nak, unanswered, latency
GET /api/logs/collections                   every collection (job) and how many events it holds
GET /api/logs/collections/{id}              is this collection complete? what is missing?
GET /api/logs/collections/{id}/events       unified log view: all its entries, oldest first
```

`{id}` is a job id, or `unassigned` for logs ingested without a job.

**Search.** One request searches every source and device at once. Filters
combine (AND): `since` (inclusive) / `until` (exclusive) as ISO times (no
timezone means UTC), `device`, `source`, `category`, `severity` (each can be
repeated), `min_severity` (e.g. `WARN` = WARN and ERROR), `process`,
`source_file`, `job_id`, `q` (case-insensitive text in the message), and the
parsed exchange fields `message_kind`, `component` (each repeatable) and
`correlation_id` (one whole exchange: a request and its reply).
`order=asc|desc` and `limit` (1-1000, default 100). Paging uses a cursor:
send the previous page's `next_cursor` back as `cursor`. The cursor is
stable when new logs arrive between pages, which `offset` is not. `total`
is returned on the first page only.

**Sequences.** `GET /api/logs/sequences` rebuilds request/reply pairs from the
parsed messages (see `backend/docs/common_log_format.md`) with the same filters, plus
`state` (`answered`, `nak`, `unanswered`, `pending`, `unexpected`) and
`command`. It returns counts per state and per-command stats (median and max
latency) for the whole search, and a page of sequences, newest first. Requests
pair by correlation id, or (HL7 health check, which logs none) with the next
reply from the same device within 60 s. Components that never log replies are
left out instead of being reported as unanswered. On the 35-file sample:
16,099 sequences, 2,081 naks (2,080 "active profile already exists"), 1,260
unexpected ping responses, none unanswered. When a reply is logged before its
request (two devices whose clocks disagree), the sequence has `clock_skew: true`
and no latency, and it is left out of the latency stats. `mask=true` masks
PHI/PII in the command, status, component, device and correlation id.

The parsed fields never hold free text: `command` is a command name or a
`cmd://` route without digits, and `status` is one word or an HTTP code. Paths,
response bodies and patient ids on a line are not copied (see
`backend/docs/common_log_format.md`). With `mask=true`, `/events` masks these fields
too.

Upgrading: these fields are five nullable columns on `normalized_events`
(`component`, `message_kind`, `command`, `correlation_id`, `status`), added in
place at startup with their indexes, so existing events and the audit log are
kept. Do not delete `portrait_iq.db` for this. Events stored before the
upgrade keep these fields empty and cannot be filled in afterwards
(`component` comes from `sourceInfo`, which is not stored), so pull those logs
again to get sequences for them.

```bash
# everything at WARN or above, from any device, since a given time
curl -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8000/api/logs/events?min_severity=WARN&since=2024-06-02T00:00:00Z"
# hide the noisy category: ask /facets what is there, then filter the rest
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/logs/facets"
```

**Metrics (A-4).** `GET /api/logs/metrics` takes the same filters as search
(period, `job_id`, device, text, ...) and returns plain counts for exactly those
logs: `severities` (DEBUG / INFO / WARN / ERROR, zeros included), `buckets`
(counts per minute, hour or day; `bucket=auto` picks the smallest size that stays
under 500 bars, quiet buckets are zero-filled, a period too long for the size asked
for is a 422), and `groups` (errors and warnings by `group_by` = `process` (the
default, "service"), `category`, `source`, `device` or `component`; the top `top`
values, most errors first, plus an `other` row so the totals add up). CRITICAL and
FATAL logs are folded into ERROR when ingested, so they count as errors here. With
`mask=true`, groups by fields that can hold flagged text are withheld
(`withheld: true`). The diagnostic summary report also carries the level counts and
the five services with the most errors. No scoring or guessing, only counts.

**Unified log view.** `/collections/{id}/events` returns every entry of one
collection as a single time-ordered stream across all its files, sources and
devices. "Every entry is there" is checked, not assumed:

- Each file stored by ingestion leaves a receipt (`ingested_files` table:
  rows read, events stored, rows rejected), written in the same transaction as
  its events.
- `GET /api/logs/collections/{id}` compares those receipts with what is in the
  store now and with the acquisition manifest. `complete` is `true` only if
  there are no `problem` issues. Problems it reports, each with the file and
  the count: rows that could not be converted (`rows_rejected`), events missing
  from the store (`store_mismatch`), files that failed, were unrecognised, hit
  the size limit or were never ingested (`file_not_stored`), events with no
  receipt (`untracked_events`), a collection that is still running or failed,
  or one with no logs at all. For `unassigned` (logs ingested without a job,
  which is every pull through `/api/sources` today) the acquisition records
  that have no job are checked too, so one failed file in such a pull makes it
  incomplete.
- Events removed on purpose (see below) show as an `info` note,
  `events_removed`, not as a problem.
- The first page of `/events` has `total`: it equals `events_stored` in the
  report when no filters are used.

**Rejected rows (decided).** Ingest refuses a file only if more than 95% of its rows
cannot be converted (`DEFAULT_MAX_REJECT_RATE` in `ingestion/pipeline.py`; the offline sample
validator uses 1% to catch parser mistakes). Below that the file is stored, and the rejected rows are not. A rejected row is a
`problem`, so `complete` is `false` and the issue names the file and the count.
This is on purpose: the requirement is that nothing is silently left out of the
view, and a field engineer who exports logs for a customer must be told when some
rows are missing. The cost is that one bad row keeps that collection marked
incomplete; the counts (`rows_rejected`, `rows_read`) say how small the gap is. If a
mentor later asks for rejected rows to be reported without flipping `complete`, it is
one line in `storage/completeness.py`.

**Removing events on purpose.** Never delete rows from `normalized_events`
directly: the receipts would say events were lost. Call
`storage.removal.remove_events(db, event_ids)` instead. It deletes the events
and records the count on each file's receipt (`events_removed`), in one
transaction, and returns how many were deleted. SCRUM-70's duplicate removal
(a device pull followed by an all-devices pull) should use it.

A freshly cloned database has no receipts for logs ingested before this
feature, so those show as `untracked_events`. They are development data:
delete `portrait_iq.db` and re-ingest.

Searches and unified-view requests are written to the audit log (who, which
filters were used, how many matched). Filter values, including the `q` text,
are never recorded, because a search term can be a patient identifier.

**PHI/PII.** `message` is raw log text. In the sample logs it contains patient
identifiers. The API returns it as is, so treat any screen, export or
screenshot of it as sensitive, and never paste it into issues, PRs or chat.

Limits to know about:

- `q` is a substring match (`LIKE`), which scans messages. Fine at the
  ~550,000 events in the 35 sample files; combine it with `since`/`until` or
  `source` to keep it fast. A real full-text index (SQLite FTS5 or Postgres)
  is the next step if searches get slow.
- Device ids are not reconciled across sources yet (a Portrait `hostName`, a
  pod name and an IP are different values), so filtering by `device` finds one
  naming scheme at a time. Category names are not unified either; use
  `/facets` to see what exists.
- `complete` says nothing was lost after the logs were read. It cannot say
  that the source gave us everything (for example a device that never
  uploaded an hour).
- New tables and indexes: `init_db` creates the `ingested_files` table and the
  two new indexes on an existing database, so nothing needs deleting just for
  that. The standalone `device_id` index is gone because `(device_id, timestamp)`
  covers it; a database created earlier keeps the old one, which is harmless.

## PHI/PII flagging (S-3)

Every event is scanned for known patterns of protected health information and
personal data **as it is ingested**, and the result is stored with the event.
Nothing reaches the event store unjudged: each event carries the scanner
version that checked it (`privacy_scan_version`), and a flag list
(`sensitive_flags`) that is empty when nothing was found.

What it looks for (`GET /api/logs/privacy/categories` lists these live):
labelled values (`patientName=`, `mrn=`, `dob=`, `patient_id`, insurance and
account numbers), HL7 patient segments (`PID`, `NK1`, `GT1`, `IN1`), SSNs,
emails, US phone numbers, payment card numbers (real card-network prefix and
Luhn-checked), and street addresses (including `123 N Main St` and `123 MAIN ST` forms). The `message`, `device_id`, `process` and
`category` fields are all scanned. Each flag has a kind, a confidence
(`high`, `medium`, `low`) and a character range.

**A flag stores where the data is, never what it is.** The stored value is
`[["message","ssn","high",12,23]]`-shaped; the matched text is not copied into
flags, reports or the audit log.

What it cannot do: a name written in a plain sentence ("John Smith left bed 4")
has no pattern and is not detected; a name after a label is. IP and MAC
addresses are recorded separately as **network identifiers** (`network_flags`,
`network_identifiers` in the API, `network_identifier_events` in the report):
they identify equipment, which this tool exists to read (on the real sample set
58% of events have a MAC-style device name), so they never make an event count
as "flagged" and `mask=true` leaves them alone. Treat the scan as a safety net for known patterns, not
as proof a log is clean. Flagging marks text; it removes nothing unless the
caller asks for `mask=true`.

| Endpoint | Purpose |
|---|---|
| `GET /api/logs/events`, `GET /api/logs/collections/{id}/events` | Each event now has `privacy_scanned`, `sensitive` (flags) and `masked`. Add `mask=true` to get `[REDACTED:<kind>]` in place of flagged text (positions are then omitted, for network identifiers too). An event the current scanner has not judged is scanned on the spot for that response, and an event whose stored flags cannot be read is withheld entirely (`[REDACTED:unreadable]`), so `mask=true` never returns unchecked text. Filters: `flagged=true/false` (`false` means judged clean by the *current* scanner), `flag_category=ssn` (repeatable) |
| `GET /api/logs/metrics?mask=true` | Counts only, no log text. Withholds the group values for `process`, `category`, `device` and `component` (log fields that can hold flagged text); `source` is a fixed vocabulary and stays. Audited as `logs_metrics_view` with filter names, never values |
| `GET /api/logs/facets?mask=true` | Withholds the `devices` and `categories` lists: those are log fields that can hold flagged text, and the table masks them |
| `GET /api/logs/collections/{id}/privacy`, `GET /api/logs/privacy` | Report for one collection, or for every event (what the Logs page shows with no run chosen): events, how many were scanned by the current scanner (`all_scanned`), flagged events, flags by kind, confidence and field, and per file. Counts only. `all_scanned` is false for a collection with no events. `ingest_complete` is true only when everything pulled in was stored (no rejected rows or failed files; for "all", true for every collection; a finished run that holds no logs, such as a Netshoot-only run, is not counted against it, but a running or failed one is) and is false when that cannot be told. **The export includes this report as `privacy/report.json` (counts only) and says in it whether the scan was complete (`complete_for_packaging`)** (`all_scanned` and `ingest_complete`) |
| `POST /api/logs/collections/{id}/privacy/scan`, `POST /api/logs/privacy/scan` | Scans events the current scanner has not judged yet (older data, or after a rule change). Safe to repeat. Audited when it starts (`logs_privacy_scan_start`) and when it ends or fails (`logs_privacy_scan`). A very large scan runs inside the request; running it in the background is a follow-up |
| `GET /api/logs/privacy/categories` | The kinds and what they mean |

Changing a rule: edit `app/privacy/scanner.py`, add a test case, and **bump
`SCANNER_VERSION`**. Existing events then count as unscanned in the report
until `POST .../privacy/scan` re-judges them.

Try it on real logs without a database. It prints counts and timing only,
never log text:

```bash
python -m app.privacy.scan_samples path/to/samples.zip
```

Upgrading: this adds three nullable columns to `normalized_events`
(`privacy_scan_version`, `sensitive_flags`, `network_flags`). They are added in
place at startup (as for the audit columns), so existing events are kept. They
have no scan version, so the report shows them as unscanned until
`POST /api/logs/privacy/scan` judges them. Nothing needs deleting.

## Pattern detection

Pattern rules (`analysis/rules.py`) run over a collection's normalized events and flag known issues:
ping scheduler time-outs, DDS discovery/authentication errors, failed Patient Data Recording cleanups,
the `hidepid` mount warning, health checks logged as warnings, and request/response time-outs that
are not tied to ping. Each finding carries its evidence:

- `count`, `first_seen`, `last_seen`;
- `devices`: the devices with the most matches, and `devices_total`;
- `evidence`: the earliest and latest 5 matching log lines (event id, time, device, source file and line, level,
  message with PHI/PII masked), pointing back into the event store so they can be opened in the Logs view.

| Endpoint | What it does |
|---|---|
| `POST /api/jobs/{id}/findings/run` | Run the rules over the collection's stored events now. Replaces its earlier findings, so running twice never doubles them. Audit action `findings_run` |
| `GET /api/jobs/{id}/findings` | The findings from the last run, with evidence. Audit action `findings_view` |
| `GET /api/jobs/{id}/findings/status` | `state` (`never`, `running`, `ok`, `failed`), `last_run_at`, `events_scanned`, the error type if it failed, and `stale`: logs arrived after the last run, so running again would change the findings. Not audited (a page polls it) |
| `GET /api/jobs/{id}/findings/coverage?top=20` | What the rules do **not** cover: how many ERROR/WARN events match no rule, and the most frequent message shapes among them (numbers and ids folded, one masked example each). Audit action `findings_coverage_view` |

**Automatic runs.** When an acquisition (`POST /api/sources/{id}/acquire`, `POST /api/sources/local/upload`) stores new
events for a collection (`job_id` given), the rules run on that collection in the background, after the response. The pull never
waits for it and never fails because of it: a failure is recorded in `analysis_runs` (exception type only) and audited as
`findings_run_failed`, the earlier findings are kept, and `POST .../findings/run` retries. Automatic runs are audited as
`findings_run` with `auto=true`. A manual run shows as `running` too; a run that fails is marked `failed` at once, and a run left `running` by a process that died is marked `failed` ("Interrupted") when the server starts. The status endpoint refuses a locked session but does not count as activity. Runs for one collection are serialised in-process, so two at once cannot leave two sets of
findings. Run the rules again by hand after changing a rule.

The same report from a terminal: `python -m app.analysis.coverage <collection id>`.

**How "none missed" is checked.** A rule can only catch what it knows, so there are two checks:

1. Every rule lists `examples` (lines it must catch) and `near_misses` (lines it must not). `tests/test_analysis_rules.py`
   runs them all, so a rule cannot be added without a line it is required to catch. `tests/test_analysis_scan.py` plants every
   example among ordinary lines, shuffled, and requires every one to be found with exact counts and nothing else.
2. The coverage report above, run on real collections, shows what is still unexplained. A shape that keeps appearing there is
   either a known issue that needs a rule or noise that deserves one. Run it on the 35 sample files after ingesting them and
   add what it shows; the rules and their examples were written from the sample notes in `rules.py` and the messages in the tests,
   not from the full sample set.

Matching is case-insensitive and accepts the spellings seen in practice (`time-out`, `timed out`, `timeout`). An event can
support more than one finding. Findings stay `unconfirmed` and their actions are drafts until the knowledge layer has
real manuals to match against.

## Diagnostic summary report

`GET /api/jobs/{job_id}/summary` gives one readable report for a run, so a
field engineer can see what happened without opening the log files. It is
Markdown by default (`format=json` for the same content as JSON) and needs a
signed-in, unlocked session. Unknown job: 404. Each view is audited as
`summary_view job=<id>`, never with report contents.

What it contains:
- **Run**: one-line verdict, mode, status, diagnostics run, start/finish (UTC).
- **Suggested next steps**: failed diagnostics to re-run and missing logs
  first, then each finding's actions, errors before warnings, no repeats.
  Actions from the analysis are marked as drafts until they are matched
  against service manuals (`knowledge/lookup.py`).
- **Key errors found by the analysis**: each finding with how often, first and
  last seen, affected devices (top 5) and components. The report applies
  every rule to the run's events itself, in one pass, so it is right even when
  pattern detection never ran for the run (an uploaded collection) or ran
  before more logs arrived. It says so when that happens (`analysis` in the
  JSON: `current`, `not_run` or `out_of_date`). A saved finding still supplies
  its manual match status and actions.
- **Other errors and warnings**: the 10 most frequent ERROR/WARN messages no
  rule covers, grouped by component and message with numbers, ids and quoted
  values blanked (`<n>`, `<id>`), each with count, first/last seen, devices.
  At most 2,000 distinct messages are grouped; lines past that are counted.
- **Diagnostics**: each tool's outcome, failure reason or warnings.
- **Data completeness**: the same verdict as the unified log view.

Personal data: messages, device names and component names go through the
PHI/PII scanner, and flagged parts are shown as `[REDACTED:<category>]`, the
same as the Logs page. IP and MAC addresses stay readable since they identify
equipment. `mask=false` turns masking off for investigation. The summary is an API only: it is not on a page and not in the export zip.

## Tool plugins (SCRUM-39)

Plugins: `netshoot`, `tshark`, `rti`, `k8s_diagnostics`, `core_dumps`, `grafana`, `prometheus_tsdb`, `firewall` and the stub `hub_import`; `GET /api/plugins` lists what is loaded. Each feature that reaches beyond our namespace is off until its switch is set ([docs/CONFIGURATION.md](../docs/CONFIGURATION.md)); their request options are in [docs/plugins-api.md](../docs/plugins-api.md).

Start a job with `POST /api/jobs?target_ip=...`. It returns at once with
status `queued`; poll `GET /api/jobs/{id}`, then read each plugin's summary,
warnings and files from `GET /api/jobs/{id}/results`. Files land in
`JOB_OUTPUT_DIR/<job id>/<plugin>/` (default `./data/jobs`, gitignored).

**Firewall settings** (`{"tools": ["firewall"]}`) connects from the backend
to the target IP as `gehc` via SSH and reads `sudo -n firewall-cmd
--zone=external --list-all`. It saves `firewall-info.txt` in the run's
`firewall/` directory; the normal run ZIP includes it at
`tools/firewall/firewall-info.txt`. The backend needs network access to the
node, a trusted SSH host key in its `known_hosts`, an approved SSH identity
(agent/default identity or a mounted private key selected by
`FIREWALL_SSH_IDENTITY_FILE`), and noninteractive sudo permission for this
read-only command. Do not place the private key in the repository or job
options. SSH, sudo and firewalld failures are reported as tool failures.
Only the external zone is collected; confirm any additional zones with the
sponsor before expanding this scope.

**Netshoot** (`{"tools": ["netshoot"]}`) starts one pod from
`NETSHOOT_IMAGE` in `TOOLS_NAMESPACE` (default `portrait-iq`), runs
interface, route and DNS checks plus ping, traceroute and TCP port checks
against the target, and deletes the pod. Options: `ports`, `dns_names`,
`extra_targets`. A failed check is a warning, not a failed job.

**tshark** has two modes:

- `import`: upload the capture first with
  `POST /api/uploads?kind=pcap` (multipart field `file`), then pass
  `{"tshark": {"mode": "import", "upload_id": "..."}}`. Runs `editcap` and
  `tshark -r` where the backend runs, so install Wireshark's command-line
  tools there (Ubuntu `apt install tshark`, macOS `brew install wireshark`,
  Windows: the Wireshark installer, then set `WIRESHARK_BIN_DIR`).
- `run`: a live capture from a host-network pod (`TSHARK_IMAGE`, built from
  `deploy/images/tshark`). Refused unless `TSHARK_LIVE_CAPTURE_ENABLED=true`,
  because the pod gets raw-socket rights on the customer's node. Options:
  `duration_s` (5 to 900), `interface`, and exactly one of `filter_preset`
  or `capture_filter` (a live capture never takes everything). Presets:
  `rti_all` (UMF DDS domains 7, 12 and 13), `rti_logging` (7),
  `rti_source_pod` (12), `rti_view_pod` (13). `capture_filter` is a BPF
  filter for anything else, e.g. `host 192.0.2.1`.

Both keep headers only (first 128 bytes per packet) unless `headers_only`
is false with a `full_payload_reason`.

**UMF RTI** (`{"tools": ["rti"]}`) starts a host-network pod from GE's
rtitools image (`RTI_IMAGE`) and runs `rtiddsspy` on one DDS domain for
`duration_s` (10 to 300, default 30), with the target as discovery peer.
Options: `domain` (7 logging, 12 source pod, 13 view pod; default 12). It
reports hosts, topics and types only, never sample contents. Refused unless
`RTI_ENABLED=true`: the image must come from GE (it carries Connext Pro and
the domain's security files) and the site must approve a listen-only
participant. `RTI_QOS_FILE` / `RTI_QOS_PROFILE` pick the QoS profile with
the domain's security settings. The spy output parser is based on RTI's
docs and still needs checking against real output on the bench.

Kubernetes access: in the cluster the backend uses its service account
(`deploy/k8s/tool-rbac.yaml`: pods and pods/exec in its own namespace only).
From a laptop it uses `KUBECONFIG_PATH` or `~/.kube/config`. Tool pods are
labelled `portrait-iq/role=tool`, stop themselves at a deadline, and any
left over from a crash are deleted when the backend starts. The lab is
offline, so import `NETSHOOT_IMAGE` and `TSHARK_IMAGE` into the node's
containerd the same way as the backend image.

Captures (`capture.pcapng`) and uploads can hold patient data even with headers only. They stay in the
gitignored data folders and are never logged; the audit log records upload ids, not file names. See
[docs/PHI-PII-COLLECTION-POINTS.md](../docs/PHI-PII-COLLECTION-POINTS.md).

## Data & privacy

Never commit real log exports, GE service manuals, branding assets, or
anything pulled from a real hospital deployment to this repo, even in a
private repo — treat GitHub as public. Sample logs used to build the
event-store parser and analysis rules live outside this repo; if your team
adds sample data for testing, put it in a gitignored folder (e.g. `data/`)
and share it through Google Drive, Slack, or whatever your team already
uses for GE-provided files instead.

Collected logs are scanned for PHI/PII patterns on ingest; see
[PHI/PII flagging](#phipii-flagging-s-3) for what is and is not detected, and
[docs/PHI-PII-COLLECTION-POINTS.md](../docs/PHI-PII-COLLECTION-POINTS.md) for every place data can enter.
Text from the Netshoot and tshark tools is scanned the same way when a package is built.

## Deliberately not built yet

The current list, kept in one place: [docs/HANDOFF.md, section 8](../docs/HANDOFF.md#8-not-built-or-known-limits).
In short: GE SSO, the compute-platform parser, manual matching, usage analytics, a Findings page, a filtered
export, and the raw fields the standard event drops (the original files in the export's `logs/raw/` keep them).
Any new field that copies log text must be scanned for PHI/PII too.
