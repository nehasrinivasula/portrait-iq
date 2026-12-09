# Configuration reference

Every setting the backend reads, by feature. Settings come from environment variables or
`backend/.env` (copy `backend/.env.example`); defaults are in `backend/app/config.py`, which is
the source of truth and has a comment on each. On the lab you do not set these by hand: you set the
`deploy/lab.mk` switches below and `make deploy` writes them into the pod
(`deploy/k8s/deployment.yaml`). Secrets are never plain settings; see
[backend/SECRETS.md](../backend/SECRETS.md).

## Switches that need approval

These features reach outside Portrait IQ's own namespace, write to a live GE service, or collect
material that can hold patient data. Each is **off by default** and only turns on when a person sets
it in `deploy/lab.mk` and runs `make deploy`. Ask the mentors before turning one on at a site.

| Feature | `deploy/lab.mk` switch | Backend setting | What it adds | Why it needs approval |
|---|---|---|---|---|
| Kubernetes diagnostics | `K8S_DIAGNOSTICS = true` | `K8S_DIAGNOSTICS_ENABLED`, `K8S_DIAGNOSTICS_NAMESPACES` | Read-only access to nodes and to pods and events in Portrait's namespace (`deploy/k8s-diagnostics/`, `deploy/k8s-portrait/`) | Reads outside our namespace. Turning it back to `false` and deploying removes the access |
| Core dump files | `CORE_DUMPS = true` | `CORE_DUMPS_ENABLED` and `CORE_DUMPS_*` | A short-lived root pod per node reads `/var/crash` and each container's `/var/corefiles` volume, read-only | A core dump is process memory and can hold anything |
| tshark live capture | `TSHARK_LIVE_CAPTURE = true` | `TSHARK_LIVE_CAPTURE_ENABLED` | A host-network pod with raw-socket rights. Also lets device discovery watch traffic | Sees all traffic on the node. Importing a capture someone else made works without it |
| UMF RTI | `RTI = true` (+ `RTI_IMAGE`, `RTI_PEER`, ...) | `RTI_ENABLED`, `RTI_*` | A host-network pod from GE's rtitools image that listens (never publishes) on a DDS domain | The image and its security files come from GE |
| CMS snap building | `CMS_GENERATE = true` | `CMS_GENERATE_ENABLED` | Lets the app ask the CMS to build a log snap, and delete the snaps it built after an export | Writes a file on a live GE service (about 63 MB per 5 minutes) |
| Prometheus TSDB export | `PROMETHEUS_TSDB_HOSTPATH`, `PROMETHEUS_TSDB_URL` set | `PROMETHEUS_TSDB_*` | Asks Prometheus for a snapshot (needs its admin API), then a short-lived non-root pod archives it onto our volume | Adds heavy disk I/O on the node, near etcd, and a multi-GB archive |
| RTI tools image download | `RTI_EXPORT = true` | `RTI_EXPORT_*` | A short-lived **root** pod mounts the node's whole filesystem read-only and `chroot`s into it to run the node's own `k3s ctr`, so it can reach the node's container runtime (containerd socket) and can do more than write files: it can read any file on the node and ask the runtime to list, export or manage images. The pod's own writes are limited to the tools folder, but that limit comes from the pod's script, not from a sandbox. It reads GE's RTI image out of the runtime and the app serves it behind a login ticket; the pod deletes it after a complete download, the keep time, Remove, sign-out or a failure (see [When the image is removed](#when-the-rti-tools-image-is-removed)) | ~10 GB of node disk and a read of the node's filesystem while it exists |
| TSDB viewer | `TSDB_VIEWER = true` | `TSDB_VIEWER_*` | A short-lived pod with a throwaway Prometheus and Grafana to look at an exported archive | Memory on a small node; needs the viewer images imported first |
| Grafana health | `GRAFANA_BASE_URL` set (+ a `GRAFANA_API_TOKEN` secret) | `GRAFANA_*` | A read-only snapshot over Grafana's HTTP API | Needs a read-only Grafana token |
| Firewall settings | `FIREWALL_SSH_HOST_KEY` set (+ a `FIREWALL_SSH_KEY` secret) | `FIREWALL_SSH_*` | One SSH command on the node that prints the external firewall zone | Needs a dedicated, command-restricted key on the node ([deploy/README.md](../deploy/README.md#firewall-settings-scrum-126)) |

Not on this list because it only reads: the Log Export API (`AXONE_BASE_URL`), reading and
downloading existing CMS snaps (`CMS_BASE_URL`), Netshoot, device discovery's ARP read, and
everything that imports files an engineer hands in.

## Login and session

| Setting | Default | What it does |
|---|---|---|
| `DEMO_AUTH_USERNAME`, `DEMO_AUTH_PASSWORD`, `AUTH_TOKEN_SECRET` | none (required) | The single local demo login and the token signing secret. Never GE credentials. On the lab they come from files in `SECRETS_DIR`, via `NAME_FILE` |
| `AUTH_TOKEN_TTL_SECONDS` | `3600` | How long a login token lasts |
| `SESSION_IDLE_TIMEOUT_SECONDS` | `300` | The session locks after this much inactivity (S-2). Runs keep going |
| `SESSION_WIPE_INTERVAL_SECONDS` | `30` | How often the server checks whether the session has ended and, if no run or task is going, removes everything it holds (`app/cleanup/wipe.py`). `0` turns the check off; sign-out still wipes |

## Storage, limits and background work

| Setting | Default | What it does |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./portrait_iq.db` | The event store. SQLite is for one engineer at a time |
| `SQLITE_BUSY_TIMEOUT_MS`, `SQLITE_WAL` | `30000`, `true` | How long to wait for a write lock; WAL lets readers and one writer work together |
| `STAGING_DIR` | `./data/staging` | Where pulled log files land before ingest (gitignored: logs can hold PHI) |
| `JOB_OUTPUT_DIR` | `./data/jobs` | One folder per run and per export |
| `UPLOAD_DIR`, `UPLOAD_MAX_MB` | `./data/uploads`, `500` | Files an engineer hands in (captures, RTI exports) |
| `DEFAULT_CPU_LIMIT_PCT`, `DEFAULT_MEM_LIMIT_MB`, `DEFAULT_MAX_OUTPUT_MB` | `50`, `1024`, `2048` | Ceilings a collector run cannot exceed (R-4). The Run page can lower them per run |
| `JOB_RETENTION_KEEP`, `JOB_RETENTION_MAX_TOTAL_MB`, `JOB_RETENTION_MIN_AGE_SECONDS` | `5`, `32000`, `900` | Old run folders are pruned at the start of each run so the volume cannot fill. `0` and `0` turns pruning off |
| `BACKGROUND_TASK_MODE`, `BACKGROUND_TASK_CONCURRENCY`, `BACKGROUND_TASK_NICE` | `process`, `1`, `10` | Log pulls and PHI/PII scans run in a separate low-priority process so `/health` stays responsive. `inline` is for tests |
| `CMS_LEFT_SNAPS_FILE` | `./data/cms_left_snaps.json` | File names only of CMS snaps this app built, kept across a wipe so they can still be cleaned up. Not inside any folder the wipe empties |

## Log sources

| Setting | Default | What it does |
|---|---|---|
| `AXONE_BASE_URL` | none | The Log Export API. In the pod: `http://axone-log-export-tcp.<namespace>.svc.cluster.local:9200`. From a laptop, use the port-forward in [backend/README.md](../backend/README.md#log-sources-scrum-43) |
| `AXONE_TIMEOUT_SECONDS`, `AXONE_REQUEST_DELAY_SECONDS` | `60`, `0.5` | Request timeout; pause between calls so a long pull does not load the live system |
| `AXONE_TIMEZONE`, `AXONE_DEFAULT_LOOKBACK_HOURS`, `AXONE_SETTLE_MINUTES` | `UTC`, `24`, `15` | The API's clock; default range when no start is given; how long to wait after an hour ends before pulling it |
| `AXONE_CMS_EVENT_CATEGORY` | none | GE has to confirm this integer before CMS event collection can be enabled. Unset keeps it unavailable |
| `ACQUIRE_MAX_DAYS`, `ZIP_MAX_MEMBERS` | `30`, `1000` | A pull may reach back at most 30 days; a ZIP with more entries is refused |
| `BOX_FOLDER_ID`, `BOX_ENTERPRISE_ID` or `BOX_USER_ID` | none | Optional Box source (needs internet; the client id and secret are secrets). Tested only against a mock |
| `CMS_BASE_URL` | none | The CMS snap service (`axone-compute-management`). Set to list and download existing snaps (read-only) |
| `CMS_GENERATE_ENABLED` | `false` | See the approval table. With it on: |
| `CMS_GENERATE_MAX_WINDOW_MINUTES`, `CMS_GENERATE_WAIT_SECONDS`, `CMS_GENERATE_CLOCK_SKEW_SECONDS` | `30`, `300`, `300` | Longest snap window; how long to wait for a new snap to show in the list; an end time up to this far ahead of the server clock is treated as "now" |

## Diagnostic tools

| Setting | Default | What it does |
|---|---|---|
| `TOOLS_NAMESPACE`, `TOOLS_ALLOWED_NAMESPACES` | `portrait-iq`, none | Where tool pods run (never Portrait's `pm` or GE's `compute`) |
| `KUBECONFIG_PATH` | none | Laptop use only. In the cluster the pod uses its service account |
| `TOOL_IMAGE_PULL_POLICY`, `TOOL_POD_START_TIMEOUT_SECONDS` | `IfNotPresent`, `120` | The lab has no internet; images are imported by hand |
| `SWEEP_TOOL_PODS_ON_STARTUP` | `false` | Delete tool pods left by a crash when the backend starts. Off: the engineer chooses at the next sign-in |
| `NETSHOOT_IMAGE`, `TSHARK_IMAGE` | `nicolaka/netshoot:v0.13`, `portrait-iq-tshark:0.1` | Tool images (`make tool-images`) |
| `WIRESHARK_BIN_DIR` | none | Where `tshark` and `editcap` are when importing a capture on a machine where they are not on PATH |
| `TSHARK_LIVE_CAPTURE_ENABLED` | `false` | See the approval table |
| `RTI_ENABLED`, `RTI_IMAGE`, `RTI_QOS_FILE`, `RTI_QOS_PROFILE`, `RTI_PEER`, `RTI_WAN_*`, `RTI_SECURITY_SECRET`, `RTI_SDDS_DIR`, `RTI_FIX_READER_QOS` | off, GE's image, the `-WithWAN` QoS file, ... | How the RTI tool reaches a UMF domain over Real-Time WAN. Defaults are what worked on the bench (2026-11-08); change only to experiment. Details are in `app/config.py` and [deploy/lab.mk.example](../deploy/lab.mk.example) |
| `K8S_DIAGNOSTICS_ENABLED`, `K8S_DIAGNOSTICS_NAMESPACES` | `false`, ours and `pm` | See the approval table |
| `CORE_DUMPS_ENABLED`, `CORE_DUMPS_HOST_PATH`, `CORE_DUMPS_CONTAINER_PATH`, `CORE_DUMPS_KUBELET_ROOT`, `CORE_DUMPS_MAX_FILE_MB`, `CORE_DUMPS_MAX_TOTAL_MB`, `CORE_DUMPS_TIMEOUT_SECONDS`, `CORE_DUMPS_IMAGE` | `false`, `/var/crash`, `/var/corefiles`, `/var/lib/kubelet`, `4096`, `16000`, `1800`, netshoot | Core dump collection and its limits (R-4) |
| `FIREWALL_SSH_IDENTITY_FILE`, `FIREWALL_SSH_HOST_KEY` | none | The dedicated SSH key and the node's host key for the firewall tool |
| `GRAFANA_BASE_URL`, `GRAFANA_API_TOKEN`, `GRAFANA_TIMEOUT_SECONDS`, `GRAFANA_MAX_SNAPSHOT_MB`, `GRAFANA_DATASOURCE_UID` | none, none, `15`, `16`, auto | The Grafana health snapshot. An empty base URL leaves the tool off |
| `PROMETHEUS_TSDB_HOSTPATH`, `PROMETHEUS_TSDB_PROMETHEUS_URL`, `PROMETHEUS_TSDB_SNAPSHOTS_HOSTPATH`, `PROMETHEUS_TSDB_TSDB_UID`, `PROMETHEUS_TSDB_OUTPUT_GID` | none, none, derived, `1000`, `10001` | Where the Prometheus database is, how to ask it for a snapshot, and the ids the non-root pod runs as |
| `PROMETHEUS_TSDB_DATA_PVC`, `PROMETHEUS_TSDB_DATA_MOUNT`, `PROMETHEUS_TSDB_COMPRESSOR`, `PROMETHEUS_TSDB_LEVEL`, `PROMETHEUS_TSDB_IMAGE`, `PROMETHEUS_TSDB_MAX_OUTPUT_MB`, `PROMETHEUS_TSDB_TIMEOUT_SECONDS` | `portrait-iq-data`, `/data`, `gzip`, `3`, netshoot, `30000`, `3600` | Archive output and limits |
| `RTI_EXPORT_ENABLED`, `RTI_EXPORT_PATH`, `RTI_EXPORT_KEEP_MINUTES`, `RTI_EXPORT_TIMEOUT_SECONDS`, `RTI_EXPORT_MIN_FREE_GB`, `RTI_EXPORT_CTR` | `false`, `/opt/portrait-iq-tools`, `120`, `3600`, `14`, `k3s ctr -n k8s.io` | Preparing the RTI tools image on demand and removing it again |
| `TSDB_VIEWER_ENABLED`, `TSDB_VIEWER_PROMETHEUS_IMAGE`, `TSDB_VIEWER_GRAFANA_IMAGE`, `TSDB_VIEWER_INIT_IMAGE`, `TSDB_VIEWER_DEADLINE_SECONDS`, `TSDB_VIEWER_PROMETHEUS_MEM_MB`, `TSDB_VIEWER_GRAFANA_MEM_MB`, `TSDB_VIEWER_ROUTE_PREFIX` | `false`, `prom/prometheus:v3.5.0`, `grafana/grafana:12.3.0`, netshoot, `3600`, `2048`, `512`, `/api/tsdb-view` | The viewer. It stops itself after the deadline |

## Where the `deploy/lab.mk` switches go

`make deploy` fills the `__NAME__` placeholders in `deploy/k8s/deployment.yaml` from the Makefile
variables. If a feature seems off after you set its switch, run `make status` and check the pod's
environment, then see [deploy/README.md](../deploy/README.md#troubleshooting).

### First run on a node

The export reads and writes about 10 GB. `nice` lowers only CPU priority; the pod also uses `ionice -c3`
(idle disk priority) when the image has it. On the bench a 158 MB image import stalled the cluster's
database for about 17 s, and the node had about 1 GB of available memory, so:

- check where the tools folder lives before the first run: `df -h /opt` on the node (the default folder
  is `/opt/portrait-iq-tools`) and that it is the disk you expect, with at least `RTI_EXPORT_MIN_FREE_GB` free;
- do the first run with the mentors present, watching `free -h` and the cluster's health, and be ready to
  press **Remove it from the system**, which stops the export;
- the backend can't see the disk or memory use of the node while it runs; nothing slows the export down further.

## When the RTI tools image is removed

With `RTI_EXPORT = true` the app prepares the ~10 GB image when someone presses the download button
(`backend/app/rti_image.py`) and takes it away again. The prepared copy is deleted:

| What happens | Removed? |
|---|---|
| A download finishes: a complete `200`, or a resumed download whose last range reaches the final byte | Yes, at once. The audit log records `rti_image_remove` with `reason=downloaded` |
| Someone presses **Remove it from the system** | Yes |
| The keep time runs out (`RTI_EXPORT_KEEP_MINUTES`, 120 by default, counted from when it is ready) | Yes |
| The sign-out wipe or the backend's startup sweep deletes the pod | Yes (these deletes always give the pod 20 s to remove the file) |
| Remove, the sign-out wipe or a delete **while it is still preparing**: the export is stopped at once and the half-written file removed (within the pod's 20 s grace) | Yes |
| Preparing fails (image not on the node, no free space, export or check failed, timeout) | Yes, nothing is left behind |
| A new prepare starts | Any file left by a crashed earlier one is cleared first |

It is **not** removed, and stays until the keep time runs out or someone presses Remove, when:

- the connection drops or the browser is closed part way through: only a finished delivery of the end of
  the file counts, so the download can be retried;
- a resumed download stops before the last byte;
- the call that reports a finished download has no valid ticket (an expired ticket, or none): the
  request is ignored;
- the node loses power, or the pod is killed without its 20 s grace (a crash skips the cleanup); the next
  prepare, or `rm /opt/portrait-iq-tools/rti-tools.tar` on the node, clears it.

It can also be removed **too early**: nginx counts a download as finished once it has handed the last bytes
to the socket, not when the laptop has them, so a connection that drops in the final few MB can still be
reported as finished. The engineer then presses the button again. (Checked with nginx 1.27.3: a large file
abandoned part way is not reported as finished; a small one abandoned late is.)

The download works once per prepare: after it finishes, the next engineer prepares the image again.
`make rti-tools-image` is a manual fallback that leaves the image on the node for good.
