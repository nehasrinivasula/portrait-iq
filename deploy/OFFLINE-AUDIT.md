# SCRUM-112 — offline operation audit

The acceptance test is an end-to-end run with public internet egress blocked.
Internal lab traffic (MiniEdge, Kubernetes API/DNS, Axone Log Export, Grafana,
and approved package mirrors) is separate from public internet. Do not change
GE firewall or Kubernetes resources to create this test; use an approved test
network or an approved temporary egress control, and restore its prior state.

## 1. Prepare all build inputs locally

The normal `make image` and `make tool-images` paths may use public Ubuntu,
apt, pip and Netshoot sources. For an offline build, mirror the required
Ubuntu 22.04 base image, apt packages, Python wheels and Netshoot image to
approved internal services. The internal apt mirror must serve the Ubuntu
`jammy`, `jammy-updates` and `jammy-security` suites used by the Dockerfiles.
The internal Python index must contain all versions in
`backend/requirements.txt`. Do not put credentials in URLs or `deploy/lab.mk`;
use a mirror that the build environment can access without embedded secrets.
Set these values in the gitignored `deploy/lab.mk` so every build and save
target uses the same internal sources:

```make
PLATFORM = linux/amd64
OFFLINE_REGISTRY = registry.lab.local:5000
UBUNTU_IMAGE = registry.lab.local:5000/ubuntu:22.04
APT_MIRROR = http://apt.lab.local/ubuntu
PIP_INDEX_URL = http://pypi.lab.local/simple
OFFLINE_NETSHOOT_IMAGE = registry.lab.local:5000/netshoot:v0.13
OFFLINE_TSHARK_IMAGE = portrait-iq-tshark:offline-1
OFFLINE_IMAGE_TAG = scrum112-offline-1
# Only if your internal mirror names do not end in .local or .svc:
# OFFLINE_ALLOWED_HOSTS = apt.hospital.internal,pypi.hospital.internal
```

The image tag is explicit because changing a mirrored base image or package
mirror can change the image without changing the application source hash.
Use a new tag when those inputs change. These are illustrative names, not
known lab endpoints. Confirm the actual internal mirror addresses with the
lab owner. Before building, verify the workstation cannot reach public hosts
but can reach these internal services. Then run:

```sh
make offline-tool-images
make offline-image
make image-save TAG=scrum112-offline-1
make image-load
make deploy
```

`offline-image` requires the internal registry, apt mirror and pip index;
`offline-tool-images` requires internal Ubuntu and Netshoot images. The
Tshark image uses the internal Ubuntu and apt sources. `image-load` imports
archives into the MiniEdge runtime; the backend Deployment uses
`imagePullPolicy: Never`. GE's RTI image is separate: preload an approved
copy before enabling RTI. Any other enabled tool image must likewise be
present locally before the run.

**Frontend:** `frontend/src/main.tsx` imports Source Sans Pro from the local
`@fontsource` package; the production build bundles fonts with the CSS.
Build the frontend where npm dependencies are already installed or available
from an approved internal npm registry. The current `backend/Dockerfile`
does not include the React frontend; the lab `:30080/docs` endpoint is the
FastAPI documentation, not the React application. Serve the built `frontend/dist`
from an approved local static server or the site's existing frontend deployment,
with `/api` and `/health` routed to the backend. Include that server in the
offline test.

## 2. Audit browser assets and runtime requests

```sh
make offline-audit
python3 deploy/scripts/offline-audit.py har dist/offline/network.har \
  --allow-host miniedge.hospital.internal
```

`offline-audit` builds the frontend and rejects external HTML/CSS references
and literal JavaScript network calls, including inline scripts and styles,
form actions and meta refresh redirects.
Ordinary navigation links are not treated as asset requests. The report prints
hostnames and counts, not URL paths or query strings. The static JavaScript
check covers literal URLs passed directly to common network APIs; use the HAR
to verify dynamic URLs assembled at runtime.
Open the deployed UI in a fresh browser session with the Network panel
recording. Export a HAR after completing the workflow below. The HAR checker
rejects an empty capture, accepts internal WebSocket traffic, and ignores
browser-local `data:` and `blob:` entries. It
prints hostnames and counts only; it fails if a request goes to a public host.
It permits RFC 1918, loopback, link-local and Kubernetes `.svc`/`.local`
addresses; use `--allow-host` only for an approved internal DNS name. Check
redirects and WebSocket connections manually too, since browser HAR exports
vary in how they record them. A static scan cannot prove all runtime behavior;
the browser trace and blocked-network run are required.

**Privacy:** HARs can contain bearer tokens, request bodies and log data. Keep
them only in gitignored `dist/offline/`, restrict access, never paste raw HAR
content into a ticket, and delete them after recording aggregate results.

## 3. Run the blocked-network workflow

Record the date, build tag, image IDs, network restriction method and approved
internal host allowlist. With public egress blocked on the lab test network:

1. Load the React UI and verify its fonts and scripts load locally; sign in.
2. Check `/health` and the device list. Acquire one approved, completed Axone
   hour through the backend or import an approved local sample. Confirm only
   counts and status; do not put raw logs in the report.
3. Run approved diagnostics against the MiniEdge/cluster and view their
   results. Include only tools whose local images and internal services are
   available; record any deliberately disabled tool and why.
4. Open Logs, filter the ingested events, and run the PHI/PII scan.
5. Generate a masked run export, download the ZIP and verify its manifest and
   file list. If an unmasked binary export is in scope, perform its explicit
   authorization flow separately. Verify cleanup and the audit record.
6. Export the browser HAR, run the checker, inspect backend logs and Pod events
   for attempted public DNS/pulls/timeouts, and record pass/fail for each step.

Box is an external source and cannot be fetched without internet. The offline
path must use Axone's in-cluster service or local import. If product scope
requires Box in this workflow, SCRUM-112 cannot be marked done until an
approved offline transfer or replacement is defined and tested.

The task is **done** only after this lab run succeeds while public egress is
blocked. Repository tests and static checks alone do not establish that.
