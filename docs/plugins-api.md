# Plugin endpoints (SCRUM-39)

| What it does | Method and path | Body | Returns |
|---|---|---|---|
| List the plugins | `GET /api/plugins` | none | `{ plugins: [{ name, display_name, description }], load_errors }` |
| Upload a capture (tshark import only) | `POST /api/uploads?kind=pcap` | multipart form, field `file` (.pcap or .pcapng, up to 500 MB) | `{ upload_id, kind, size_bytes }` |
| Start a job | `POST /api/jobs?target_ip=<ip>` | JSON: `{ tools: [...], plugin_options: {...} }` | the job, with `status: "queued"` |
| Preview run configuration | `GET /api/jobs/configuration` | none | server defaults for namespace, resource limits, and tool options, plus allowed diagnostic namespaces |

SCRUM-100: The Run form displays the preview defaults and marks changed fields. It sends the final `namespace`, `cpu_limit_pct`, `mem_limit_mb`, `max_output_mb`, and selected `plugin_options` in the job request, with `overridden_fields` as an audit hint. The backend validates these values and persists a safe configuration snapshot on the job. The plugin instance used by that job receives its selected namespace, so concurrent jobs do not change global Kubernetes settings. The default namespace is `TOOLS_NAMESPACE`; additional provisioned diagnostic namespaces may be listed in the local `TOOLS_ALLOWED_NAMESPACES` environment variable as comma-separated names. The backend rejects any namespace outside this list. Existing clients can omit the new fields and keep the server defaults.
| Job status | `GET /api/jobs/{id}` | none | `{ id, status, current_step, error, created_at, finished_at }`. `error` is `null` unless the run failed or was interrupted; then `{ step, plugin, reason }` — the step it failed at, the tool involved (or `null`), and a plain-language reason safe to show (SCRUM-68) |
| Job results | `GET /api/jobs/{id}/results` | none | one entry per tool: `{ tool, summary, warnings, artifact_paths }` or, on failure, `{ tool, step, error }` where `error` is a plain-language reason |

## tshark live capture filters

A live capture (`"mode": "run"`) needs exactly one of these in its options:

| Option | Value | Captures |
|---|---|---|
| `filter_preset` | `rti_all` | All UMF RTI traffic (DDS domains 7, 12, 13) |
| `filter_preset` | `rti_logging` | RTI logging only (domain 7) |
| `filter_preset` | `rti_source_pod` | RTI source pod only (domain 12) |
| `filter_preset` | `rti_view_pod` | RTI view pod only (domain 13) |
| `capture_filter` | BPF text, e.g. `host 192.0.2.1` | Anything else (up to 200 characters: letters, digits, spaces and `. : / ( ) ! = < > & \| [ ] -`) |

Example: `{ "tools": ["tshark"], "plugin_options": { "tshark": { "mode": "run", "filter_preset": "rti_all", "duration_s": 60 } } }`

## Capture and logs timeline

Every tshark run (capture or import) also saves `timeline.json` next to the capture: events read from packet
**header fields only** (`tshark -T fields`: time, addresses, ports, the TCP reset flag, and a second pass for
`tcp.analysis.retransmission`). No payload is read or stored.

| Event | Meaning |
|---|---|
| `first_packet`, `last_packet` | The capture's span, on the capture host's clock |
| `retransmits` | TCP retransmissions in one conversation, grouped into bursts (2 s apart or less) |
| `reset` | TCP resets, grouped the same way |
| `dds_start`, `dds_stop` | RTPS traffic from one host on domain 7, 12 or 13 starts or stops (recognised by port) |
| `dds_gap` | That traffic goes quiet for 5 s or more, then resumes |

It also holds packet-rate buckets (at most 1,800) and keeps at most 2,000 events. If it can't be built, the tshark
result carries a warning and the capture is still kept.

| What it does | Method and path | Query | Returns |
|---|---|---|---|
| A run's capture next to its logs | `GET /api/jobs/{id}/timeline` | `offset_s` (shift capture times, within ±86400), `margin_s` (default 60), `device`, `severity`, `min_severity`, `mask` (default true) | `{ capture: { events, buckets, first_packet, last_packet, *_raw }, logs: { items, total, first, last }, window, skew }` |

Logs are the same run's, in the capture's window plus the margin (at most 1,000, masked like the Logs page).
`skew` compares the two clocks: whether the ranges overlap, the gap, and `suggested_offset_s` when a whole-hour
shift (1 to 14 h) would make them overlap, which usually means a timezone mistake. The offset only changes the
response. 404 with a reason when the run has no capture, the capture failed, or it predates the timeline.
The page is `/jobs/{id}/timeline`, linked from the tshark result.

## Device discovery (D-3)

| What it does | Method and path | Body | Returns |
|---|---|---|---|
| Find the hub, viewers and other devices | `POST /api/discover` | `{ duration_s }` (5 to 60, default 20) | `{ system_ip, traffic_checked, devices: [{ id, name, kind, ip_address, reachable, overridden, evidence }], notes }` |
| Devices from earlier searches | `GET /api/devices` | none | `[{ id, name, kind, ip_address, reachable, overridden }]` |
| Correct a name or role (D-7) | `PATCH /api/devices/{id}` | `{ name?, kind? }` | the device; later searches keep the change |

`kind` is `hub`, `viewer`, `server` (the system the tool runs on) or `unknown`. A search runs one short-lived pod on the system: it reads the ARP table and, when live capture is on, watches the system's own traffic for `duration_s`. A device using RTI domain 12 (source pod) ports is listed as the hub, domain 13 (view pod) as a viewer. Only addresses and ports leave the pod. One search at a time (409 while one runs).

The device list is **session-scoped**: each login session has its own list. `GET /api/devices`, `PATCH /api/devices/{id}` and the discovery search only see and change the caller's own rows (another session's device id returns 404). A session's list is wiped when that session ends (logout or the idle lock); a new login never touches another live session's list and only sweeps devices of sessions that are no longer live. So `overridden` corrections (D-7) are kept across searches within a session, but nothing is retained to the next login. (The log-source registry at `GET /api/sources/devices` is a separate, retained store.)

## Kubernetes diagnostics (`kubernetes`)

A read-only snapshot of the cluster for troubleshooting. Select `kubernetes` in
`tools`; it takes no options. It starts no pod and changes nothing: it only lists
nodes, and pods and events in the namespaces in `K8S_DIAGNOSTICS_NAMESPACES`
(default: ours and Portrait's `pm`). Off unless `K8S_DIAGNOSTICS_ENABLED` is set (`K8S_DIAGNOSTICS = true` in `deploy/lab.mk`); it needs read access outside our namespace, which the mentors approve. RBAC: `deploy/k8s/tool-rbac.yaml`,
`deploy/k8s-diagnostics/` (the node ClusterRole) and `deploy/k8s-portrait/`.

| Collected | Never collected |
|---|---|
| Node Ready state and pressure, roles, kubelet version, capacity | Container environment variables and command lines |
| Pod phase, ready containers, restart counts, last restart reason and exit code | Secrets, ConfigMaps, annotations |
| Events (newest first), `kubectl describe`-style text | Pod logs |

Free text the cluster writes (event, pod and condition messages) has personal data
masked, as on the Logs page. Size caps: 500 pods and 500 events per namespace, a
cut per describe section, and a byte cap per file; anything left out is named in
`warnings`. A namespace that can't be read is a warning, not a failure.

Result: the usual `{ tool, summary, warnings, artifact_paths }`, plus `details`
for the results page (`/jobs/{id}/results/kubernetes`):
`{ namespaces, nodes, problem_pods, problem_pods_total, warning_events,
warning_events_total, notes }`. Files `kubernetes.json`, `describe.txt` and
`events.txt` go in the export zip under `tools/kubernetes/`.

## Core dump files (`core_dumps`)

Copies the host's crash folder (`CORE_DUMPS_HOST_PATH`, default `/var/crash`) and
each application container's core file folder (`CORE_DUMPS_CONTAINER_PATH`,
default `/var/corefiles`) into the run folder. Off unless `CORE_DUMPS_ENABLED` is
set (`CORE_DUMPS = true` in `deploy/lab.mk`). Options: `{ "reason": "..." }`,
required, at most 500 characters; it goes in the `job_start` audit entry (redacted).

How it reads them, with no exec into other pods: it lists the pods in
`K8S_DIAGNOSTICS_NAMESPACES` (read-only) and finds the volume each container
mounts at `/var/corefiles`. A hostPath or emptyDir is a folder on the pod's node,
so one short-lived root pod per node mounts those folders and `/var/crash`
read-only and copies the files onto the data PVC. A container whose folder is on a
PVC, or a pod not on a node yet, is named in `warnings`; a container with no
volume there has nothing on the node to read.

Layout, under `tools/core_dumps/` in the export zip:

| Path | What |
|---|---|
| `<node>/host/var-crash/...` | the host's crash folder |
| `<node>/pods/<namespace>/<pod>/<container>/...` | that container's core files |
| `core_dumps.json` | every file with its node, pod, container, original path, size and time; skipped files and why |

Limits (R-4): a file over `CORE_DUMPS_MAX_FILE_MB` is skipped; the copy stops at
`CORE_DUMPS_MAX_TOTAL_MB` or the run's `max_output_mb`, whichever is smaller; at
most 1000 files per node. Every skip is in `warnings` and `core_dumps.json`.
Finding nothing is a success ("No core dump files found.").
If the host's crash folder is missing on a node (it is not created on every OS),
the reader pod cannot mount it; the tool tries once more without it, still reads
the container folders and says in `warnings` that the host folder was skipped.

Privacy: binary dumps cannot be scanned or masked, so a masked export leaves them
out and says so; an unmasked one includes them and `privacy/report.json` lists
them as not scanned. A file counts as binary if it is not UTF-8 or contains a NUL
byte, so a small or mostly-zero dump is not mistaken for text. A crash report with
an embedded `CoreDump:` field (Ubuntu apport) is treated the same way. Other text
crash reports (`.crash`) are scanned and masked like other tool files. `system/manifest.json` lists the files under `core_dumps`.
