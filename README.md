# Portrait IQ

An intelligent diagnostic platform for GE HealthCare's Portrait Mobile
patient-monitoring ecosystem. Portrait IQ automates deployment, configuration,
and execution of engineering analysis tools (Netshoot, UMF RTI, tshark/
Wireshark), collects diagnostic data and logs, and packages it into a
standardized format for engineering review, so field engineers can gather
high-quality diagnostics without deep Portrait Mobile expertise.

UW-Madison Capstone, Fall 2026, sponsored by GE HealthCare.

## Status

Built and tested end to end; see [what has been tried on real hardware](docs/HANDOFF.md#4-what-has-been-tried-on-real-hardware).
Start with the [hand-off guide](docs/HANDOFF.md).

| Area | State |
|---|---|
| Login and session handling | Local demo login (not GE SSO), signed tokens, 5-minute idle lock, an [auditable session timeline](backend/README.md#audit-timeline-scrum-36), and a wipe of everything stored at sign-out |
| Home | Reachability check, device finder, recent runs, log sources and exports |
| Diagnostics | Netshoot, tshark (import and live), UMF RTI, Kubernetes diagnostics, core dumps, Grafana health, Prometheus export with a viewer, firewall settings. Each runs as a short-lived pod or a bounded read, with limits and progress |
| RTI tools image | The Run page can download GE's ~10 GB RTI tools image. With `RTI_EXPORT = true` the app prepares it from the node on demand, serves it behind a login ticket, and deletes it after the download, after 2 hours, on Remove, on sign-out or on failure. Off by default; **not yet run on a real node** (a supervised first run is needed). [Details](docs/CONFIGURATION.md#when-the-rti-tools-image-is-removed) |
| Log acquisition | Local files, folders, ZIPs and uploads; Box (tested against a mock only); the Axone log export API (tested on the lab); CMS log snaps (tested on the lab) |
| Common log format | Portrait CSV and Kubernetes pod logs convert to one event shape; every row is stored or counted as rejected. What it drops is in [common_log_format.md](backend/docs/common_log_format.md#what-standardizing-drops) |
| Log view | One time-ordered stream across sources and devices, filters, completeness report, insights, metrics and a PHI/PII scan |
| Analysis | The Logs page Insights panel shows counts, spans and the most repeated messages. Separately, six pattern rules (written from the sample logs) turn known problems into findings with evidence and draft actions; findings are in the export. Manual matching always returns "unconfirmed" until real manuals are ingested |
| Export | One zip: events, original log files, audit trail, privacy report, tool output, system files and findings, masked by default. [Layout](docs/HANDOFF.md#what-is-in-an-export-zip) |
| Deployment | Image build and lab deploy to the MiniEdge via `make`; every feature that reaches beyond our namespace is an opt-in switch ([list](docs/CONFIGURATION.md#switches-that-need-approval)) |
| Frontend | React app: Home, Run, results pages, Logs, Export, Audit log, Grafana viewer |

What is not built is listed in [docs/HANDOFF.md](docs/HANDOFF.md#8-not-built-or-known-limits).

## Repo layout

- `backend/`: FastAPI backend. [backend/README.md](backend/README.md) has the
  setup steps, every endpoint, and how each part works;
  [backend/docs/common_log_format.md](backend/docs/common_log_format.md) describes the
  standard event shape and how to add a log source.
- `frontend/`: React + TypeScript + Vite app ([frontend/README.md](frontend/README.md)).
  `/api` is proxied to the backend in development.
- `deploy/`: Kubernetes manifests, tool image build, and lab scripts.
  [deploy/README.md](deploy/README.md) walks through the lab setup.
- `tools/tsdb-viewer/`: loads an exported Prometheus archive into a local Grafana on a
  workstation ([README](tools/tsdb-viewer/README.md)).
- `docs/`: [HANDOFF.md](docs/HANDOFF.md) (start here),
  [CONFIGURATION.md](docs/CONFIGURATION.md) (settings and approval switches),
  [PROJECT_CONTEXT.md](docs/PROJECT_CONTEXT.md) (requirements, lab diagram, workflow),
  [plugins-api.md](docs/plugins-api.md) (plugin endpoints),
  [PHI-PII-COLLECTION-POINTS.md](docs/PHI-PII-COLLECTION-POINTS.md) (where patient data can enter) and
  [workstation-smoke-test.md](docs/workstation-smoke-test.md).
- `Makefile`: one-command targets for setup, tests, local run and lab deploy.
  `make help` lists them.

## Quick start

You need Python 3.12 and Node.js.

```bash
make setup      # creates backend/.venv, installs dependencies and the secret-scanning hook
make test       # backend and frontend tests
make dev        # backend at http://localhost:8000/docs
```

No cluster? `make dev-nocluster` runs the backend with fake tool pods and a built-in demo login, so
the whole UI can be tried on a laptop (nothing it shows is real lab data).

The backend needs a local login before you can use any endpoint. Copy
`backend/.env.example` to `backend/.env` and set `DEMO_AUTH_USERNAME`,
`DEMO_AUTH_PASSWORD` and `AUTH_TOKEN_SECRET` to values you make up for your own
demo (never real or GE credentials). `backend/.env` is gitignored. Then open
`/docs`, run `POST /api/auth/login`, and click Authorize with the token.

Frontend, in a second terminal:

```bash
cd frontend
npm run dev     # http://localhost:5173
```

To run on the lab MiniEdge, follow [deploy/README.md](deploy/README.md).

For Windows and Linux workstation startup commands, packaged testing, and
upload/download acceptance checks, see the
[workstation smoke-test checklist (SCRUM-114)](docs/workstation-smoke-test.md).

## How the pieces fit

```
Frontend  ->  Orchestrator API  ->  Collectors (tool plugins, run as pods)
                   |                        |
                   |                  Log sources (local, Box, Axone export)
                   v                        v
            Event store  <-  Common log format (parsers)
                   |
        Analysis rules -> Knowledge lookup -> Findings
```

Every log, whichever source or format it came from, is converted to the same
event shape (UTC time, device, source, category, severity, process, message,
and the file and line it came from). Search, the unified view and the analysis
rules all read only that shape. Adding a log source or a plugin is one new
file and one registry line.

## Data and privacy

Raw logs can contain patient or staff identifiers. Treat any log text as
sensitive.

- Never commit real log exports, packet captures, GE service manuals, the
  sponsor's requirements document, branding assets, or anything pulled from a
  real hospital deployment. Treat GitHub as public.
- Never commit credentials, `k3s.yaml`, or the etcd database. Secrets live
  outside the repo (see [backend/SECRETS.md](backend/SECRETS.md)); a
  pre-commit hook (`gitleaks`) blocks commits that contain them.
- Local data (`portrait_iq.db`, `data/`, `dist/`) is gitignored. Delete it when
  you finish with real lab data.
- The audit log records who did what, never file contents, search text or
  secrets.
- A CMS log snap is scanned for personal data as streamed text, and a masked
  export holds a masked copy of it. The scanner reads a line in pieces of at
  most 1 MB, so a line over 1 MB is cut there, and a value that straddles the
  cut can be missed. Details are in
  [docs/PHI-PII-COLLECTION-POINTS.md](docs/PHI-PII-COLLECTION-POINTS.md) (row 12).
- An export also keeps the original log files (`logs/raw/`), because standardizing
  drops some columns and original values. They are scanned and, in a masked
  export, masked the same way, with the same 1 MB limit per piece of a line, so a
  masked export is not a guarantee for a line over 1 MB. Compressed or archive
  files (`.gz`, `.zip`) and files that are not text are left out of a masked export
  (row 19 of the same document).

## Contributing

1. Branch from the latest `main` (`git pull` first).
2. Keep changes small and add tests next to what you change.
3. Run `make test` before you push.
4. Open a pull request; a teammate reviews it before it is merged.

If a change adds a column to a table, say so in the PR: the local database
only holds development data, so teammates should delete `portrait_iq.db` and
restart.

## Team

- Neha Srinivasula: Product Owner
- Ashley Rong: Scrum Master
- Hudson Treinen: UX
- Abhijay Movva: Demo Coordinator
- Chang Zhou: Scribe
- Qiancheng Yang: Testing Lead
