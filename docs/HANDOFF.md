# Portrait IQ: hand-off guide

For the mentors and anyone taking the tool over. It says what the app does today, how to run it,
what has and has not been tried on real hardware, the decisions behind the design, and what is not
built. It describes `main`; if it disagrees with the code, the code wins, so please fix this file.

Every other document is linked from the [index at the end](#where-to-find-things).

## 1. What it is

Portrait IQ helps a field engineer collect diagnostics from a live Portrait Mobile system without deep
product knowledge. The engineer signs in, points the tool at the Portrait Mobile server, picks what to
collect, and gets one zip in a standard layout for engineering review. Tools run as short-lived Kubernetes
pods and are removed afterwards. When the engineer signs out, everything Portrait IQ stored is wiped:
the MiniEdge is compute, not storage.

It is a FastAPI backend (`backend/`) with a SQLite event store, a React/Vite frontend (`frontend/`), and
Kubernetes manifests and `make` targets for the lab (`deploy/`, `Makefile`).

## 2. What an engineer can do today

| Step | Page | What happens |
|---|---|---|
| Sign in | Login | Local demo login (not GE SSO). The session locks after 5 idle minutes; runs keep going |
| Look around | Home | Check which ports on the server answer; find the hub, viewers and other devices (ARP read, and a short traffic capture if live capture is on); recent runs, log sources and exports |
| Run diagnostics | Run | Enter the server IP (or pick a found device), choose tools, set limits and namespace (changes are badged), optionally pull system logs for a time range and build a CMS log snap. Progress shows step by step, and a run survives sign-out and idle lock |
| See results | Results pages | Network checks (Netshoot), tool results (tshark, RTI, firewall, Grafana health, core dumps, Prometheus export), Kubernetes diagnostics, a capture-and-logs timeline, and a Grafana viewer for an exported Prometheus archive |
| Read logs | Logs | Every log from every source in one stream: filter by time, source, device, category, severity or text; hide noisy values; insights and metrics; import files; a PHI/PII scan panel |
| Package | Export | Choose a run, imported logs or all logs; masking is on by default; watch the steps; download the zip |
| Check what was done | Audit log | Every action in order: who, when, what |
| Leave | Sign out | Choose what to do with leftover tool pods; then everything is wiped |

### What is in an export zip

```
metadata.json             the run, the export and the environment
audit.json                what was done: setup, the run's tools and settings, each tool's outcome, the export
logs/events.jsonl         every stored event, in the standard shape (the whole selection, not the Logs page filter)
logs/summary.json         per-file counts, completeness issues, and the list of original files
logs/raw/                 the original log files as they were pulled or imported (masked when the export is masked)
privacy/report.json       the PHI/PII scan report: counts only, never the matched text
tools/results.json       each diagnostic's summary, warnings or error
tools/<tool>/...          the files each diagnostic produced
system/manifest.json     the troubleshooting files teams ask for: included, or missing and what is needed
system/<item>/...         the ones that could be collected (CMS snap, RTI files, core dumps, ...)
findings/findings.json   what the analysis found, with evidence
```

`logs/raw/` is there because turning logs into the standard event shape drops some columns and
original values (see [what standardizing drops](../backend/docs/common_log_format.md#what-standardizing-drops)).
The events keep the message text verbatim and the source file and line.

## 3. Requirements and where each is met

IDs are in [PROJECT_CONTEXT.md](PROJECT_CONTEXT.md). "Built" means the code and its tests exist on `main`;
what has been tried on real hardware is in [section 4](#4-what-has-been-tried-on-real-hardware).

| Requirement | How it is met | Notes |
|---|---|---|
| D-1, D-2 deploy and use tools on the live system | Tool plugins start pods in our own namespace (`collectors/`) | Netshoot, tshark, UMF RTI, Kubernetes diagnostics, core dumps, Grafana health, Prometheus export |
| D-3 discover components | Device discovery (`discovery/`): ARP table, plus a short capture when live capture is on, classifies hub and viewer by RTI domain | Without live capture, devices are found but not classified |
| D-4 connection info, derived settings | Home checks the IP is reachable (`/api/connectivity-check`); the Run page takes the IP and starting settings. `POST /api/connect` can return derived settings but no page calls it | The UI collects no credentials. Settings are not inferred beyond the namespace and interfaces; DDS domains are not detected |
| D-5, D-6 choose tools in a GUI | Run page | |
| D-7 override generated values | Run page limits and namespace (badged "Changed"); device names and roles can be corrected | |
| D-8, D-9 validate before deploy; validate every text field | `validation.py`, mirrored in `frontend/src/validation.ts` | |
| D-10 Linux and Windows | [workstation-smoke-test.md](workstation-smoke-test.md) | Windows recorded as passed; Linux is pending |
| D-11 Ubuntu 22 images | The backend image is built `FROM ubuntu:22.04`; Netshoot is the approved exception (D-11a) | |
| D-12 Netshoot, UMF RTI, tshark | All three, plus the extra tools above (D-12a) | |
| C-1 collect logs, network, config, Kubernetes, Grafana, health | Log sources, tools and the Kubernetes and Grafana collectors | |
| C-2, C-3 progress; notify on completion or failure | Step progress on the Run and Export pages; toast notifications | |
| C-4 remove services after use | Pods delete themselves and stop at a deadline; leftovers are listed at the next sign-in | |
| C-5 session end prompts a cleanup choice | The sign-out dialog (`cleanup/`); after a crash, leftover pods are listed for remove or keep | |
| A-1, A-2, A-3 one file, standard format, metadata | The export zip above | |
| A-4 summary of issues | The Logs page insights and metrics; `GET /api/jobs/{id}/summary` | The summary report is an API only: it is not on a page and not in the zip |
| S-1, S-2 login; 5-minute lock, runs continue | `auth.py`; runs are independent of the token | Local demo login only |
| S-3 where PHI/PII can be collected | [PHI-PII-COLLECTION-POINTS.md](PHI-PII-COLLECTION-POINTS.md) and the scanner (`privacy/`) | Pattern-based: "no known pattern found", not "no PHI" |
| S-4 audit | `audit.py`, the Audit page, `audit.json` in every export | |
| U-1 to U-3 branding, readability, guidance | GE colors and Source Sans; hints, an RTI export guide | U-1 and U-2 are met (confirmed by the team) |
| U-4 clear errors with next steps | Messages in `backend/app/messages.py` and each collector | |
| R-1 offline | No runtime internet use; offline build targets and `make offline-audit` | |
| R-2 keep partial results | A failed export step does not stop the others; `results.json` keeps each tool's outcome | |
| R-3, R-4 least impact; limits | Opt-in switches ([CONFIGURATION.md](CONFIGURATION.md)); CPU, memory and output limits per run; Netshoot pacing; size caps on every collector | |

## 4. What has been tried on real hardware

Dated results recorded in the repository:

| What | Result | Where recorded |
|---|---|---|
| Log Export API on the lab | Checked Oct 2026: no login, UTC times, hourly pulls work (`make api-check`) | [deploy/README.md](../deploy/README.md) |
| CMS snaps on the lab | List, build, download and delete worked (2026-12-06 and 12-07). A window ending in the last ~10 minutes has no logs. A one-hour snap was 16.8 MB zipped (233.6 MB of text) and scanned and masked in about a minute | `backend/app/sources/cms_client.py`, the PR 93 and 94 discussions |
| UMF RTI over Real-Time WAN | Worked on the bench 2026-11-08; the reader QoS problem was seen 2026-11-17 and is worked around | `backend/app/collectors/rti.py`, `backend/app/config.py` |
| Windows workstation | Upload and zip download passed. OS, browser and revision were not recorded | [workstation-smoke-test.md](workstation-smoke-test.md) |

Everything else (Kubernetes diagnostics, core dumps, Grafana health, Prometheus export and viewer, firewall,
live capture, device discovery, the Linux smoke test, the Kubernetes pod-log parser against a real lab
log, and the Box source against a real folder) is built and unit-tested, but **no dated lab result is
recorded in the repository**. Ask the team for their results, or run the checklist in
[section 7](#7-lab-checklist). The scanner and analysis rules were built from 35 sample log files
(548,303 rows); other sites' logs may need new rules and new scanner tuning.

## 5. Running it

**On a laptop, no cluster needed:** `make setup`, then `make dev-nocluster` (fake tool pods and a demo
login) and, in `frontend/`, `npm run dev`. `make test` runs the backend and frontend tests. Details are in the
[README](../README.md#quick-start).

**On the lab MiniEdge:** follow [deploy/README.md](../deploy/README.md): fill in `deploy/lab.mk`,
`make api-check`, `make tool-images`, `make ship`, `make deploy`, `make secrets`. Open
`http://<node>:30080`. Every feature that reaches outside our namespace is a switch in `deploy/lab.mk` and is
off by default; the [approval table](CONFIGURATION.md#switches-that-need-approval) lists them.

**Offline:** `make offline-image`, `make offline-tool-images`, `make offline-frontend-image` and
`make offline-audit` build only from approved internal sources and check the frontend for public URLs
([deploy/OFFLINE-AUDIT.md](../deploy/OFFLINE-AUDIT.md)).

## 6. Decisions and why

- **Nothing stays on the server.** The wipe at sign-out (or 5 idle minutes, once no run or task is going)
  removes tool pods, every database row and every working file. A run in progress is never cut off.
  Only the names of CMS snaps this app built are kept, so they can still be deleted.
- **Everything risky is off until someone turns it on.** Switches, not code changes, and each is in the
  approval table with its reason.
- **Masking is on by default** and removes personal data only. IP and MAC addresses stay, because they
  identify equipment, which is what the tool files are for. Masking applies to the standard events, to the
  original log files, to tool text and to CMS snaps. Files that cannot be read as text are left out of a
  masked export and listed with the reason.
- **The export keeps the original logs as well as the standard events**, at the mentors' request, because
  standardizing drops some fields.
- **A CMS snap this app built is deleted after any export that holds it**, masked or not, because leaving
  customer logs on a live service is the worse outcome and the window can be built again. A snap left out
  of an export is not deleted, and one the app did not build is never touched.
- **Nothing is silently dropped.** Every row is stored or counted as rejected with a reason. A file is
  refused only if more than 95% of its rows are rejected (the offline sample validator uses 1% to catch
  parser mistakes). A rejected row marks the collection incomplete, so an engineer is told rows are missing.
- **Kubernetes diagnostics never reads** environment variables, command lines, Secrets, ConfigMaps,
  annotations or pod logs, because those can hold credentials or patient data.
- **Failed sign-ins are audited only for the first 100 per hour**, so anyone who can reach the server cannot
  fill the audit log; every attempt is still refused.

## 7. Lab checklist

Run this on the lab once everything is merged and deployed, and record the result next to each line.

1. `make api-check`, `make deploy`, `make secrets`, `make pod-check`; open the UI and sign in.
2. Home: check reachability, then find devices. Without live capture, devices are listed but not classified.
3. Run Netshoot against the server; import a capture and run tshark in import mode. With approval, run a
   short live capture and open the capture-and-logs timeline.
4. Pull one hour of logs, check the Logs page completeness report, run the PHI/PII scan, and rescan after
   changing nothing to confirm the counts match.
5. Export masked and unmasked. Open both zips: the layout above, `logs/raw/` holds the original CSVs
   (masked in one, byte for byte in the other), `privacy/report.json` has counts only, and the unmasked export
   warns about flagged lines.
6. Sign out and check `kubectl get pods -n portrait-iq` shows no tool pods and the app holds no data.
7. With approval, one at a time: Kubernetes diagnostics, core dumps (needs a real dump), UMF RTI,
   Grafana health, Prometheus export then the viewer, firewall settings, a CMS snap build, export and delete.
8. Run the Linux workstation smoke test and re-run the Windows one, recording OS, browser and image tag.
9. `make offline-audit`.

## 8. Not built, or known limits

- **GE SSO.** The login is one local demo user.
- **One engineer at a time**: one backend process and a SQLite store; a session is wiped when it ends.
- **Hub log import** (`collectors/hub_import.py`) is a stub; a hub log pulled by hand can be imported through the normal Import log files button instead.
- **The compute-platform log parser** (`parsers/compute_csv.py`) is a placeholder; we never had a sample.
  The Kubernetes pod-log parser was built from synthetic tests and is not validated against a real lab log.
- **Manual matching** (`knowledge/lookup.py`) always answers "unconfirmed" until real service manuals are
  ingested, so suggested actions are drafts.
- **Usage analytics** (`analytics/service.py`) is not connected to any route.
- **Findings are not shown on a page.** The Logs page Insights panel shows counts and repeated messages, not rule matches; findings (six pattern rules) are in the export, and the Export page shows only how many there are. The per-run summary report is an API, not a page.
- **No filtered export.** An export is the whole run, imported set or machine, never the Logs page filter.
  An optional filter would need decisions on masking and the completeness summary.
- **Standardized events still drop some raw fields** (raw log level, original timestamp offset,
  `sourceUUID`, one of the two host names, the counters, the process id and thread, the package path and line
  of the source). Adding them to the schema, or storing excerpts of rejected rows, was offered to the mentors
  and not decided. The original files in `logs/raw/` carry all of it.
- **Masked exports leave out** compressed or archive originals (`.gz`, `.zip`), binary files and crash
  reports with an embedded core dump. A line longer than 1 MB is scanned in pieces, so a value that straddles
  a cut can be missed.
- **The scanner is pattern-based.** A name in free text can be missed. Events scanned by an older scanner
  version show as "needs scanning" until a rescan.
- **The on-demand RTI tools image** (`RTI_EXPORT = true`, `backend/app/rti_image.py`) is tested only against fakes and the production nginx image. The pod itself (a root pod reading the node's container runtime, a real ~10 GB export) has never run on a node, so do the first run with the mentors present ([first run on a node](CONFIGURATION.md#first-run-on-a-node)). `make rti-tools-image` is the manual fallback.
- **The Box source** is tested only against a mock. The TSDB viewer's Windows loader script
  (`tools/tsdb-viewer/load-tsdb.ps1`) is not written; use WSL or Docker Compose.

## Where to find things

| I want to... | Read |
|---|---|
| Run it, see the layout, contribute | [README.md](../README.md) |
| Understand the backend, its endpoints and each tool | [backend/README.md](../backend/README.md) |
| Know what the standard log shape keeps and drops, or add a log source | [backend/docs/common_log_format.md](../backend/docs/common_log_format.md) |
| Call the plugin, discovery, timeline, Kubernetes and core dump endpoints | [plugins-api.md](plugins-api.md) |
| Change a setting, or see what needs approval | [CONFIGURATION.md](CONFIGURATION.md) |
| Deploy to the lab, update it, fix a problem | [deploy/README.md](../deploy/README.md) |
| Set up secrets | [backend/SECRETS.md](../backend/SECRETS.md) |
| Build offline, or check the frontend for public URLs | [deploy/OFFLINE-AUDIT.md](../deploy/OFFLINE-AUDIT.md) |
| Size the etcd quota on the bench | [deploy/ETCD-QUOTA.md](../deploy/ETCD-QUOTA.md) |
| See every place patient data can enter and what we do | [PHI-PII-COLLECTION-POINTS.md](PHI-PII-COLLECTION-POINTS.md) |
| Read the requirements and the lab network | [PROJECT_CONTEXT.md](PROJECT_CONTEXT.md) |
| View an exported Prometheus archive on a workstation | [tools/tsdb-viewer/README.md](../tools/tsdb-viewer/README.md) |
| Test on Windows and Linux | [workstation-smoke-test.md](workstation-smoke-test.md) |
| Work on the frontend | [frontend/README.md](../frontend/README.md) |
