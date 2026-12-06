# Windows and Linux workstation smoke test (SCRUM-114)

Run the checklist on one Windows workstation and one Linux workstation using
a browser on each OS. Record the app commit or image tag so the two results
can be compared.

## Start Portrait IQ

**Packaged lab deployment:** Use the team's deployed build and open its web
URL on each workstation. The packaged web service serves the UI and proxies
requests to the API on the MiniEdge. See the [lab deployment guide](../deploy/README.md)
for the URL and network setup. Record that the UI and API were served by the
MiniEdge. If the release provides a workstation launcher or local backend
package, start that package on each workstation and record its result separately.

**Local source checkout:** Use Python 3.12 and Node.js 22.12 or later in the
22.x series. Run the backend and
frontend in separate terminals. Keep both terminal sessions open. Create
`backend/.env` from `.env.example` only if it does not already exist. Set
`DEMO_AUTH_USERNAME`, `DEMO_AUTH_PASSWORD`, and `AUTH_TOKEN_SECRET` to disposable
local values before starting the backend.

Windows (PowerShell, from the repository root):

```powershell
cd backend
py -3.12 -m venv .venv
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# Set the local demo values in .env before starting the backend.
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app
```

Linux (from the repository root):

```bash
cd backend
python3.12 -m venv .venv
test -f .env || cp .env.example .env
# Set the local demo values in .env before starting the backend.
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python -m uvicorn app.main:app
```

On either system, open a second terminal at the repository root:

```text
cd frontend
npm ci
npm run dev
```

Open the URL printed by Vite, normally `http://localhost:5173`. Sign in using
the local demo account. Use the packaged deployment path above when recording
packaged-build acceptance.

## Smoke-test checklist

- [ ] Start the selected build and record how the UI and API were launched.
- [ ] Open the UI in a browser running on the workstation. Sign in and confirm
  that **Home** and **Logs** load.
- [ ] Save the sample below as `workstation-smoke.csv` in UTF-8. In **Logs**,
  click **Import log files** and wait for the import to finish.
- [ ] In **Imported files**, search for `SCRUM-114 synthetic smoke test` and
  confirm the corresponding event appears. Clear any active date filters first.
- [ ] In **Export**, select **Imported files**, keep masking enabled, click
  **Export zip**, and then **Download zip** when the export is ready. Use a
  test installation with only synthetic imported data for this step.
- [ ] Open the downloaded ZIP using the workstation's archive viewer and verify
  that its log export contains the synthetic message.
- [ ] Record each outcome as Pass, Fail, or Pending. Include OS and version,
  browser, app commit or image tag, launch method, and any path, line-ending,
  or launcher issue. Rerun affected checks after a fix.

The fixture is synthetic and the upload/export flow can be exercised without
GE connectivity. Use an approved lab deployment for checks that require live
services.

```csv
timeStampAndOffset,processCounter,concentrationCounter,logLevel,hostName,sourceUUID,friendlyName,processInfo,sourceInfo,eventCategory,description
2024-06-02T02:00:00.393+0000,0,1,INFO,smoke-host,11111111-1111-4111-8111-111111111111,Smoke Test,smoke[1:0],:0,General,SCRUM-114 synthetic smoke test
```

## Current verification

- **Windows:** Chang Zhou completed workstation acceptance and reported that
  the application ran normally and the upload and ZIP download checks passed.
  The exact OS version, browser, tested revision, and startup method were
  not recorded.
- **Linux:** Workstation smoke test pending. Record launch, upload, and download
  results after testing on a Linux workstation.
