"""Export a run as a zip (SCRUM-61): preview, step-by-step progress, masking,
the fixed layout, errors that explain themselves, and the audit trail.
Same setup as test_privacy_routes.py: real routes, in-memory database."""
import io
import shutil
import json
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import User, get_current_user
from app.collectors.base import Collector, PluginError
from app.collectors.registry import PluginRegistry
from app.db import Base, get_db
from app.ingestion import pipeline
from app.main import app
from app.models import AcquiredFileRecord, AuditLogEntry, Job, Signal
from app.orchestrator.jobs import job_output_dir, read_results, run_job
from app.packaging import service

HEADER = (
    "timeStampAndOffset,processCounter,concentrationCounter,logLevel,hostName,"
    "sourceUUID,friendlyName,processInfo,sourceInfo,eventCategory,description"
)
SSN = "123-45-6789"
LAYOUT = {"metadata.json", "logs/", "logs/events.jsonl", "logs/summary.json", "privacy/", "privacy/report.json",
          "tools/", "tools/results.json", "findings/", "findings/findings.json", "audit.json"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_db():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(id="tester", name="Tester")
    monkeypatch.setattr("app.auth.is_locked", lambda *_: False)
    monkeypatch.setattr("app.packaging.routes.SessionLocal", Session)   # the background build's own session
    seed = Session()
    seed.add(Job(id="job-1", mode="live", status="done", tools='["netshoot", "tshark"]'))
    seed.add(Signal(job_id="job-1", rule_id="r1", title="Timeouts", severity="warning", count=2))
    seed.commit()
    lines = [HEADER] + [
        f'"2024-06-02T04:00:{i:02d}.000+0000","0","{i}","INFO","host-a","u","unsetFriendlyName","svc[1:0]",":0","General","{m}"'
        for i, m in enumerate(["all quiet", f"billing ssn {SSN}"])
    ]
    path = tmp_path / "a.csv"
    path.write_text("\n".join(lines) + "\n")
    pipeline.ingest_file(path, seed, job_id="job-1")

    out = job_output_dir("job-1")
    (out / "netshoot").mkdir(parents=True)
    (out / "netshoot" / "checks.txt").write_text(f"ping ok\nnote: ssn {SSN}\n")
    (out / "tshark").mkdir()
    (out / "tshark" / "capture.pcap").write_bytes(b"\xd4\xc3\xb2\xa1binary")
    (out / "results.json").write_text(json.dumps([
        {"tool": "netshoot", "summary": "2 checks", "warnings": [],
         "artifact_paths": [str(out / "netshoot" / "checks.txt"), str(out / "netshoot" / "gone.txt")]},
        {"tool": "tshark", "summary": "1 capture", "warnings": [], "artifact_paths": [str(out / "tshark" / "capture.pcap")]},
        {"tool": "rti", "error": "RTI is turned off on this server."},
    ]))
    yield TestClient(app), seed
    seed.close()
    app.dependency_overrides.clear()
    service._building.clear()


def export(client, **body):
    r = client.post("/api/jobs/job-1/package", json=body)
    assert r.status_code == 202, r.text
    r = client.get("/api/jobs/job-1/package")
    assert r.status_code == 200, r.text
    return r.json()


def open_zip(client):
    r = client.get("/api/jobs/job-1/package/download")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    return zipfile.ZipFile(io.BytesIO(r.content))


def test_preview_lists_what_will_be_exported(env):
    client, _ = env
    r = client.get("/api/jobs/job-1/package/preview")
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["finished"] and p["events"] == 2 and p["findings"] == 1 and p["package"] is None
    assert [(t["tool"], t["ok"], t["files"]) for t in p["tools"]] == [("netshoot", True, 2), ("tshark", True, 1), ("rti", False, 0)]
    assert p["tools"][2]["error"] == "RTI is turned off on this server."
    assert p["privacy"]["flagged_events"] == 1
    assert [s["status"] for s in p["steps"]] == ["pending"] * len(service.STEPS)


def test_export_builds_the_standard_layout(env):
    client, _ = env
    s = export(client)
    assert s["state"] == "ready" and s["downloadable"] and s["masked"]
    assert s["file_name"].startswith("portrait-iq-job-1-") and s["size_bytes"] > 0 and len(s["sha256"]) == 64
    zf = open_zip(client)
    names = set(zf.namelist())
    assert LAYOUT <= names
    assert "tools/netshoot/checks.txt" in names
    assert "tools/tshark/capture.pcap" not in names          # binary: cannot be masked, so left out
    meta = json.loads(zf.read("metadata.json"))
    assert meta["format_version"] == 1 and meta["run"]["id"] == "job-1" and meta["export"]["masked"] is True
    assert json.loads(zf.read("findings/findings.json"))[0]["title"] == "Timeouts"


def test_firewall_text_artifact_is_downloaded_in_run_zip(env):
    client, _ = env
    out = job_output_dir("job-1") / "firewall"
    out.mkdir(parents=True, exist_ok=True)
    artifact = out / "firewall-info.txt"
    artifact.write_text("external (active)\n  services: ssh\n")
    results_path = job_output_dir("job-1") / "results.json"
    results = json.loads(results_path.read_text())
    results.append({"tool": "firewall", "summary": "External-zone firewall settings captured.",
                    "warnings": [], "artifact_paths": [str(artifact)]})
    results_path.write_text(json.dumps(results))

    export(client)
    assert open_zip(client).read("tools/firewall/firewall-info.txt").decode() == artifact.read_text()


def test_masked_by_default_in_logs_and_text_tool_files(env):
    client, _ = env
    export(client)
    zf = open_zip(client)
    logs = zf.read("logs/events.jsonl").decode()
    assert SSN not in logs and "[REDACTED:ssn]" in logs
    assert SSN not in zf.read("tools/netshoot/checks.txt").decode()


def test_masked_tool_files_keep_ip_and_mac_addresses(env):
    """The Logs page masks personal data only; equipment addresses are what tool files are for."""
    client, _ = env
    (job_output_dir("job-1") / "netshoot" / "checks.txt").write_text(
        f"ping 10.1.2.3 ok\nmac aa:bb:cc:dd:ee:ff\nnote: ssn {SSN}\n")
    export(client)
    text = open_zip(client).read("tools/netshoot/checks.txt").decode()
    assert "10.1.2.3" in text and "aa:bb:cc:dd:ee:ff" in text and SSN not in text


def test_unmasked_export_includes_binary_tool_files(env):
    client, _ = env
    export(client, mask=False)
    assert "tools/tshark/capture.pcap" in open_zip(client).namelist()


def _seed_tsdb_archive() -> str:
    out = job_output_dir("job-1") / "prometheus_tsdb"
    out.mkdir(parents=True, exist_ok=True)
    archive = out / "prometheus_tsdb.tar.gz"
    archive.write_bytes(b"\x1f\x8b\x08\x00tsdb-bytes")              # gzip magic + payload
    results_path = job_output_dir("job-1") / "results.json"
    results = json.loads(results_path.read_text())
    results.append({"tool": "prometheus_tsdb", "summary": "TSDB exported.",
                    "warnings": [], "artifact_paths": [str(archive)]})
    results_path.write_text(json.dumps(results))
    return "tools/prometheus_tsdb/prometheus_tsdb.tar.gz"


def test_tsdb_archive_is_left_out_of_a_masked_export(env):
    # The Prometheus TSDB export is a binary .tar.gz: it can't be masked, so a
    # masked zip leaves it out and says so (allen re-review #2).
    client, _ = env
    arcname = _seed_tsdb_archive()
    status = export(client)                                        # masked (default)
    assert arcname not in open_zip(client).namelist()
    tools = next(s for s in status["steps"] if s["id"] == "tools")
    assert any("prometheus_tsdb.tar.gz" in i["item"] for i in tools["issues"])


def test_tsdb_archive_is_included_in_an_unmasked_export(env):
    # With masking off the raw metrics archive is in the zip as-is (allen re-review #2).
    client, _ = env
    arcname = _seed_tsdb_archive()
    export(client, mask=False)
    assert arcname in open_zip(client).namelist()


# --- core dumps (collectors/core_dumps.py): filed by node, pod and container -------------------------------------

CORE = "node-a/pods/pm/view-pod-7f9/view/core.view.123"
CRASH = "node-a/host/var-crash/_usr_bin_portrait.0.crash"


def _seed_core_dumps():
    out = job_output_dir("job-1") / "core_dumps"
    (out / CORE).parent.mkdir(parents=True, exist_ok=True)
    (out / CRASH).parent.mkdir(parents=True, exist_ok=True)
    (out / CORE).write_bytes(b"\x7fELF\x02\x01\x01\x00" + bytes(range(256)))
    (out / CRASH).write_text(f"ProblemType: Crash\nCmdline: viewer --patient {SSN}\n")
    (out / "core_dumps.json").write_text(json.dumps({"files": [{"file": CORE}, {"file": CRASH}]}))
    results_path = job_output_dir("job-1") / "results.json"
    results = json.loads(results_path.read_text())
    results.append({"tool": "core_dumps", "summary": "2 core dump files collected.", "warnings": [],
                    "artifact_paths": [str(out / CORE), str(out / CRASH), str(out / "core_dumps.json")]})
    results_path.write_text(json.dumps(results))


def test_unmasked_export_keeps_core_dumps_in_their_pod_and_container_folders(env):
    client, _ = env
    _seed_core_dumps()
    status = export(client, mask=False)
    z = open_zip(client)
    names = set(z.namelist())
    assert {f"tools/core_dumps/{CORE}", f"tools/core_dumps/{CRASH}", "tools/core_dumps/core_dumps.json"} <= names
    # Other tools' files are still flat in their folders.
    assert "tools/tshark/capture.pcap" in names
    results = json.loads(z.read("tools/results.json"))
    core = next(r for r in results if r["tool"] == "core_dumps")
    assert f"tools/core_dumps/{CORE}" in core["artifact_paths"]
    # The binary dump is in the zip but could not be scanned; the privacy report says so.
    report = json.loads(z.read("privacy/report.json"))["tools"]
    entry = next(f for f in report["files"] if f["file"] == CORE)
    assert entry["included"] and not entry["scanned"]
    assert any(CORE in w and "could not be scanned" in w for w in status["warnings"])
    manifest = {m["key"]: m for m in json.loads(z.read("system/manifest.json"))}
    assert manifest["core_dumps"]["status"] == "included"
    assert set(manifest["core_dumps"]["files"]) == {f"tools/core_dumps/{CORE}", f"tools/core_dumps/{CRASH}"}


def test_masked_export_leaves_binary_core_dumps_out_and_masks_crash_reports(env):
    client, _ = env
    _seed_core_dumps()
    status = export(client)                                         # masked (default)
    z = open_zip(client)
    assert f"tools/core_dumps/{CORE}" not in z.namelist()
    crash = z.read(f"tools/core_dumps/{CRASH}").decode()
    assert "ProblemType: Crash" in crash and SSN not in crash
    tools = next(s for s in status["steps"] if s["id"] == "tools")
    assert any(CORE in i["item"] and "only text files can be masked" in i["reason"] for i in tools["issues"])
    manifest = {m["key"]: m for m in json.loads(z.read("system/manifest.json"))}
    assert manifest["core_dumps"]["files"] == [f"tools/core_dumps/{CRASH}"]


def _add_core_dump_file(rel: str, data: bytes):
    """One more file in the seeded core_dumps result."""
    out = job_output_dir("job-1") / "core_dumps"
    (out / rel).parent.mkdir(parents=True, exist_ok=True)
    (out / rel).write_bytes(data)
    results_path = job_output_dir("job-1") / "results.json"
    results = json.loads(results_path.read_text())
    next(r for r in results if r["tool"] == "core_dumps")["artifact_paths"].append(str(out / rel))
    results_path.write_text(json.dumps(results))


ZEROS = "node-a/pods/pm/view-pod-7f9/view/core.view.456"
EMBEDDED = "node-a/host/var-crash/_usr_bin_viewer.0.crash"
EMBEDDED_TEXT = (f"ProblemType: Crash\nCmdline: viewer --patient {SSN}\n"
                 "CoreDump: base64\n H4sICAAAAAAC/0NvcmVEdW1wAA==\n AAAAAAAAAAAAAAAAAAAAAAAA\n")


def test_masked_export_leaves_out_a_dump_that_decodes_as_utf8_but_has_nul_bytes(env):
    client, _ = env
    _seed_core_dumps()
    _add_core_dump_file(ZEROS, b"\x7fELF" + b"\x00" * 4096)        # valid UTF-8, still a binary dump
    status = export(client)
    z = open_zip(client)
    assert f"tools/core_dumps/{ZEROS}" not in z.namelist()
    assert f"tools/core_dumps/{CRASH}" in z.namelist()              # a plain crash report is still masked and kept
    tools = next(s for s in status["steps"] if s["id"] == "tools")
    assert any(ZEROS in i["item"] and "only text files can be masked" in i["reason"] for i in tools["issues"])


def test_masked_export_leaves_out_a_crash_report_with_an_embedded_core_dump(env):
    client, _ = env
    _seed_core_dumps()
    _add_core_dump_file(EMBEDDED, EMBEDDED_TEXT.encode())
    export(client)
    z = open_zip(client)
    assert f"tools/core_dumps/{EMBEDDED}" not in z.namelist()
    assert f"tools/core_dumps/{CRASH}" in z.namelist()


def test_unmasked_export_includes_an_embedded_core_dump_as_not_scanned(env):
    client, _ = env
    _seed_core_dumps()
    _add_core_dump_file(EMBEDDED, EMBEDDED_TEXT.encode())
    status = export(client, mask=False)
    z = open_zip(client)
    assert z.read(f"tools/core_dumps/{EMBEDDED}").decode() == EMBEDDED_TEXT
    entry = next(f for f in json.loads(z.read("privacy/report.json"))["tools"]["files"] if f["file"] == EMBEDDED)
    assert entry["included"] and not entry["scanned"]
    assert any(EMBEDDED in w and "embedded core dump" in w for w in status["warnings"])


def test_read_text_treats_nul_bytes_and_embedded_cores_as_unscannable(tmp_path):
    f = tmp_path / "x.txt"
    f.write_bytes(b"a\x00b\n")
    assert service._read_text(f)[0] is None
    f.write_text("ProblemType: Crash\nCoreDump: base64\n QUJD\n")
    assert service._read_text(f)[0] is None
    f.write_text("ProblemType: Crash\nTitle: mentions CoreDump: in the middle\n")
    assert service._read_text(f)[0] is not None


def test_preview_shows_core_dumps_when_the_run_collected_some(env):
    client, _ = env
    sysf = {x["key"]: x for x in client.get("/api/jobs/job-1/package/preview").json()["system"]}
    assert sysf["core_dumps"]["available"] is False and "CORE_DUMPS_ENABLED" in sysf["core_dumps"]["needed"]
    _seed_core_dumps()
    sysf = {x["key"]: x for x in client.get("/api/jobs/job-1/package/preview").json()["system"]}
    assert sysf["core_dumps"]["available"] is True


def test_exports_root_uses_the_reserved_name_excluded_from_retention():
    # The packaging export store and the retention exclusion must name the same
    # folder, or run pruning could delete every export (allen re-review #1).
    from app.cleanup.files import EXPORTS_DIRNAME
    assert service.exports_root().name == EXPORTS_DIRNAME


def test_findings_in_the_zip_carry_their_evidence_fields(env):
    client, _ = env
    export(client)
    f = json.loads(open_zip(client).read("findings/findings.json"))[0]
    assert {"first_seen", "last_seen", "devices", "devices_total", "evidence"} <= set(f)


def test_unmasked_export_keeps_values_and_warns(env):
    client, _ = env
    s = export(client, mask=False)
    assert SSN in open_zip(client).read("logs/events.jsonl").decode()
    logs = next(x for x in s["steps"] if x["id"] == "logs")
    assert logs["status"] == "warn" and "not masked" in logs["detail"]
    assert any("Masking was turned off" in w for w in s["warnings"])


def test_each_step_explains_what_it_did_and_what_failed(env):
    client, _ = env
    s = export(client)
    steps = {x["id"]: x for x in s["steps"]}
    assert [x["id"] for x in s["steps"]] == [i for i, _ in service.STEPS]
    assert all(x["detail"] for x in s["steps"])
    tools = steps["tools"]
    assert tools["status"] == "partial" and tools["detail"] == "2 of 3 diagnostics ran; 1 file added. 1 text file scanned; 1 with PHI / PII."
    reasons = {i["item"]: i["reason"] for i in tools["issues"]}
    assert reasons["rti"] == "This diagnostic did not finish during the run: RTI is turned off on this server."
    assert "no longer on the server" in reasons["netshoot: gone.txt"]
    assert "Left out: only text files can be masked" in reasons["tshark: capture.pcap"]
    assert any("capture.pcap was left out" in w for w in s["warnings"])
    assert s["partial"]


def test_cleanup_failure_is_distinct_from_missing_diagnostic_results(env):
    client, db = env
    db.get(Job, "job-1").status = "cleanup_failed"
    db.commit()
    status = export(client)
    assert status["run_status"] == "cleanup_failed" and status["partial"]


def test_failed_tool_keeps_text_partial_in_masked_export(env):
    client, db = env

    class Interrupted(Collector):
        name = "interrupted"

        def run(self, target_ip):
            (self.require_output_dir() / "capture.txt").write_text(f"partial\npatient ssn {SSN}\n")
            raise PluginError("Capture stopped.")

        def cleanup(self):
            pass

    registry = PluginRegistry()
    registry.register(Interrupted)
    job = db.get(Job, "job-1")
    job.tools = '["interrupted"]'
    job.cpu_limit_pct, job.mem_limit_mb, job.max_output_mb = 50, 512, 100
    db.commit()
    run_job(db, job, "192.0.2.10", registry=registry)
    assert job.status == "failed"
    assert len(read_results(job.id)[0]["artifact_paths"]) == 1

    status = export(client)
    tools = next(step for step in status["steps"] if step["id"] == "tools")
    assert tools["status"] == "partial" and status["partial"]
    with open_zip(client) as package:
        assert "tools/interrupted/capture.txt" in package.namelist()
        assert SSN not in package.read("tools/interrupted/capture.txt").decode()
        exported = json.loads(package.read("tools/results.json"))
        assert exported[0]["artifact_paths"] == ["tools/interrupted/capture.txt"]
        assert str(job_output_dir(job.id).resolve()) not in package.read("tools/results.json").decode()


def test_failed_binary_capture_can_be_exported_without_masking(env):
    client, db = env

    class InterruptedBinary(Collector):
        name = "interrupted_binary"

        def run(self, target_ip):
            (self.require_output_dir() / "capture.pcap").write_bytes(b"partial capture")
            raise PluginError("Capture stopped.")

        def cleanup(self):
            pass

    registry = PluginRegistry()
    registry.register(InterruptedBinary)
    job = db.get(Job, "job-1")
    job.tools = '["interrupted_binary"]'
    job.cpu_limit_pct, job.mem_limit_mb, job.max_output_mb = 50, 512, 100
    db.commit()
    run_job(db, job, "192.0.2.10", registry=registry)

    masked = export(client)
    masked_tools = next(step for step in masked["steps"] if step["id"] == "tools")
    assert masked_tools["status"] == "partial"
    assert "tools/interrupted_binary/capture.pcap" not in open_zip(client).namelist()

    unmasked = export(client, mask=False)
    unmasked_tools = next(step for step in unmasked["steps"] if step["id"] == "tools")
    assert unmasked_tools["status"] == "partial"
    assert "tools/interrupted_binary/capture.pcap" in open_zip(client).namelist()


def test_failed_tool_salvage_respects_output_limit_in_unmasked_export(env):
    client, db = env

    class OversizedCapture(Collector):
        name = "oversized_capture"

        def run(self, target_ip):
            folder = self.require_output_dir()
            (folder / "a-small.pcap").write_bytes(b"partial capture")
            (folder / "z-large.pcap").write_bytes(b"x" * (1024 * 1024))
            raise PluginError("Capture stopped.")

        def cleanup(self):
            pass

    registry = PluginRegistry()
    registry.register(OversizedCapture)
    job = db.get(Job, "job-1")
    job.tools = '["oversized_capture"]'
    job.cpu_limit_pct, job.mem_limit_mb, job.max_output_mb = 50, 512, 1
    db.commit()
    run_job(db, job, "192.0.2.10", registry=registry)

    result = read_results(job.id)[0]
    assert [Path(path).name for path in result["artifact_paths"]] == ["a-small.pcap"]
    assert any("exceeded the output limit" in warning for warning in result["warnings"])

    export(client, mask=False)
    with open_zip(client) as package:
        assert "tools/oversized_capture/a-small.pcap" in package.namelist()
        assert "tools/oversized_capture/z-large.pcap" not in package.namelist()


def test_a_failed_step_still_exports_the_rest(env, monkeypatch):
    client, _ = env
    monkeypatch.setitem(service._STEP_FUNCS, "findings", lambda *_: (_ for _ in ()).throw(KeyError("x")))
    s = export(client)
    assert s["state"] == "ready" and s["partial"]
    f = next(x for x in s["steps"] if x["id"] == "findings")
    assert f["status"] == "failed" and f["issues"][0]["reason"].startswith("Unexpected error (KeyError)")
    assert "logs/events.jsonl" in open_zip(client).namelist()


def test_zip_failure_fails_the_export_with_a_reason(env, monkeypatch):
    client, _ = env

    def broken(*_):
        raise service.PackageError("The zip could not be written (No space left on device).")
    monkeypatch.setattr(service, "_write_zip", broken)
    s = export(client)
    assert s["state"] == "failed" and not s["downloadable"]
    assert "No space left" in s["error"]
    assert client.get("/api/jobs/job-1/package/download").status_code == 404


def test_incomplete_scan_warns_but_allows_export(env):
    client, seed = env
    from app.models import NormalizedEvent
    for e in seed.scalars(select(NormalizedEvent)):
        e.privacy_scan_version = 0
    seed.commit()
    p = client.get("/api/jobs/job-1/package/preview").json()
    assert not p["privacy"]["complete_for_packaging"] and p["warnings"]
    s = export(client)
    assert s["state"] == "ready"
    check = next(x for x in s["steps"] if x["id"] == "check")
    assert check["status"] == "warn" and check["issues"]
    assert SSN not in open_zip(client).read("logs/events.jsonl").decode()   # masking still scans unscanned rows


def test_running_job_cannot_be_exported(env):
    client, seed = env
    seed.get(Job, "job-1").status = "running"
    seed.commit()
    r = client.post("/api/jobs/job-1/package", json={})
    assert r.status_code == 409 and "still going" in r.json()["detail"]


def test_second_export_while_preparing_is_refused(env):
    client, _ = env
    service._building.add("job-1")
    r = client.post("/api/jobs/job-1/package", json={})
    assert r.status_code == 409 and "already being prepared" in r.json()["detail"]


def test_export_cut_off_by_a_restart_reads_as_interrupted(env):
    client, seed = env
    service.start(seed, "job-1", masked=True, requested_by="tester")
    service._building.clear()                  # the process that was building it is gone
    s = client.get("/api/jobs/job-1/package").json()
    assert s["state"] == "interrupted" and "restarted" in s["error"]


def test_unknown_run_and_no_export_yet(env):
    client, _ = env
    assert client.get("/api/jobs/nope/package/preview").status_code == 404
    r = client.get("/api/jobs/job-1/package")
    assert r.status_code == 404 and "not been exported" in r.json()["detail"]


def test_export_is_audited_without_log_values(env):
    client, seed = env
    export(client)
    open_zip(client)
    rows = seed.scalars(select(AuditLogEntry).where(AuditLogEntry.action.like("package_%"))).all()
    assert [r.action for r in rows] == ["package_create", "package_ready", "package_download"]
    assert all(SSN not in (r.detail or "") for r in rows)
    assert "sha256=" in rows[-1].detail


# --- exports without a run: imported logs and all logs -------------------------------

def _import_unassigned(seed, tmp_path):
    lines = [HEADER, f'"2024-06-03T04:00:00.000+0000","0","1","INFO","host-z","u","unsetFriendlyName","svc[1:0]",":0","General","imported ssn {SSN}"']
    path = tmp_path / "imported.csv"
    path.write_text("\n".join(lines) + "\n")
    pipeline.ingest_file(path, seed, job_id=None)


def test_imported_logs_export_without_a_run(env, tmp_path):
    client, seed = env
    _import_unassigned(seed, tmp_path)
    p = client.get("/api/jobs/unassigned/package/preview").json()
    assert (p["scope"], p["title"], p["job_status"], p["finished"]) == ("imported", "Imported logs", None, True)
    assert p["events"] == 1 and p["tools"] == [] and p["findings"] == 0
    assert client.post("/api/jobs/unassigned/package", json={}).status_code == 202
    s = client.get("/api/jobs/unassigned/package").json()
    assert s["state"] == "ready" and s["file_name"].startswith("portrait-iq-imported-logs-")
    zf = zipfile.ZipFile(io.BytesIO(client.get("/api/jobs/unassigned/package/download").content))
    assert LAYOUT <= set(zf.namelist())
    logs = zf.read("logs/events.jsonl").decode().splitlines()
    assert len(logs) == 1 and SSN not in logs[0]                       # only the imported entry, masked
    meta = json.loads(zf.read("metadata.json"))
    assert meta["scope"] == "imported" and meta["run"] is None
    tools = next(x for x in s["steps"] if x["id"] == "tools")
    assert tools["status"] == "done" and "no diagnostic results" in tools["detail"]


def test_all_logs_export_covers_every_set(env, tmp_path):
    client, seed = env
    _import_unassigned(seed, tmp_path)
    p = client.get("/api/jobs/all/package/preview").json()
    assert p["scope"] == "all" and p["events"] == 3 and p["findings"] == 1
    client.post("/api/jobs/all/package", json={})
    s = client.get("/api/jobs/all/package").json()
    assert s["state"] == "ready" and s["file_name"].startswith("portrait-iq-all-logs-")
    zf = zipfile.ZipFile(io.BytesIO(client.get("/api/jobs/all/package/download").content))
    assert len(zf.read("logs/events.jsonl").decode().splitlines()) == 3
    summary = json.loads(zf.read("logs/summary.json"))
    assert {x["id"] for x in summary["sets"]} == {"job-1", "unassigned"}
    assert json.loads(zf.read("findings/findings.json"))[0]["run"] == "job-1"


def test_nothing_to_export_without_logs(env):
    client, _ = env
    r = client.post("/api/jobs/unassigned/package", json={})
    assert r.status_code == 409 and "no imported logs" in r.json()["detail"]


def test_collections_list_the_tools_each_run_used(env, tmp_path):
    client, seed = env
    _import_unassigned(seed, tmp_path)
    rows = {c["job_id"]: c for c in client.get("/api/logs/collections").json()}
    assert rows["job-1"]["tools"] == ["netshoot", "tshark"] and rows["unassigned"]["tools"] == []


def test_system_manifest_lists_every_troubleshooting_file(env):
    client, _ = env
    export(client)
    manifest = json.loads(open_zip(client).read("system/manifest.json"))
    assert [m["key"] for m in manifest] == [k for k, _, _ in service.SYSTEM_ITEMS]
    missing = [m for m in manifest if m["status"] == "missing"]
    assert missing and all(m["needed"] for m in missing)     # each gap says what is needed


def test_preview_lists_system_files_with_what_is_needed(env):
    client, _ = env
    sysf = {x["key"]: x for x in client.get("/api/jobs/job-1/package/preview").json()["system"]}
    assert list(sysf) == [k for k, _, _ in service.SYSTEM_ITEMS]
    assert sysf["wireshark_pcap"]["available"] is False or sysf["wireshark_pcap"]["needed"] is None
    assert sysf["firewall"]["available"] is False and sysf["firewall"]["needed"]


def _seed_new_tool_files():
    """The RTI import's .xml and .ser, a TSDB archive and the firewall printout, as the run saved them."""
    _seed_tsdb_archive()
    out = job_output_dir("job-1")
    (out / "rti").mkdir(exist_ok=True)
    (out / "rti" / "rti_admin_console.xml").write_text("<discovery/>")
    (out / "rti" / "rti_monitor.ser").write_bytes(b"\xac\xed\x00\x05session")
    (out / "firewall").mkdir(exist_ok=True)
    (out / "firewall" / "firewall-info.txt").write_text("external (active)\n")
    results_path = out / "results.json"
    results = [r for r in json.loads(results_path.read_text()) if r["tool"] != "rti"]
    results += [{"tool": "rti", "summary": "2 imported", "warnings": [],
                 "artifact_paths": [str(out / "rti" / "rti_admin_console.xml"), str(out / "rti" / "rti_monitor.ser")]},
                {"tool": "firewall", "summary": "captured", "warnings": [],
                 "artifact_paths": [str(out / "firewall" / "firewall-info.txt")]}]
    results_path.write_text(json.dumps(results))


NEW_TOOL_ITEMS = {"rti_monitor_ser": "tools/rti/rti_monitor.ser",
                  "rti_adminconsole_xml": "tools/rti/rti_admin_console.xml",
                  "prometheus": "tools/prometheus_tsdb/prometheus_tsdb.tar.gz",
                  "firewall": "tools/firewall/firewall-info.txt",
                  "wireshark_pcap": "tools/tshark/capture.pcap"}


def test_preview_marks_files_from_the_runs_tools_ready(env):
    client, _ = env
    _seed_new_tool_files()
    sysf = {x["key"]: x for x in client.get("/api/jobs/job-1/package/preview").json()["system"]}
    for key in NEW_TOOL_ITEMS:
        assert sysf[key]["available"] is True and sysf[key]["needed"] is None, key


def test_manifest_lists_new_tool_files_only_when_they_are_in_the_zip(env):
    client, _ = env
    _seed_new_tool_files()
    export(client, mask=False)
    z = open_zip(client)
    manifest = {m["key"]: m for m in json.loads(z.read("system/manifest.json"))}
    for key, path in NEW_TOOL_ITEMS.items():
        assert manifest[key]["status"] == "included" and manifest[key]["files"] == [path] and path in z.namelist()

    export(client)                                                  # masked: binary files are left out
    manifest = {m["key"]: m for m in json.loads(open_zip(client).read("system/manifest.json"))}
    assert {k for k in NEW_TOOL_ITEMS if manifest[k]["status"] == "included"} == {"rti_adminconsole_xml", "firewall"}
    assert all(manifest[k]["needed"] for k in ("rti_monitor_ser", "prometheus", "wireshark_pcap"))


def test_each_export_step_records_when_it_started_and_finished(env):
    client, _ = env
    s = export(client)
    assert all(x["started_at"] and x["finished_at"] and x["started_at"] <= x["finished_at"] for x in s["steps"])


# --- export history, sets of runs, delete ------------------------------------------

def test_a_failed_re_export_keeps_the_last_good_zip(env, monkeypatch):
    client, _ = env
    first = export(client)
    good = client.get(f"/api/exports/{first['export_id']}/download").content
    monkeypatch.setitem(service._STEP_FUNCS, "tools", lambda *_: None)
    monkeypatch.setattr(service.zipfile, "ZipFile", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space")))
    assert client.post("/api/jobs/job-1/package", json={}).status_code == 202
    assert client.get("/api/jobs/job-1/package").json()["state"] == "failed"      # the latest is the failed one
    assert client.get(f"/api/exports/{first['export_id']}/download").content == good


def test_every_export_is_kept_until_deleted(env):
    client, seed = env
    a, b = export(client), export(client)
    assert a["export_id"] != b["export_id"]
    listed = client.get("/api/exports").json()
    assert [x["export_id"] for x in listed["exports"]] == [b["export_id"], a["export_id"]]   # newest first
    assert listed["total_bytes"] == a["size_bytes"] + b["size_bytes"]
    assert client.delete(f"/api/exports/{a['export_id']}").status_code == 200
    assert [x["export_id"] for x in client.get("/api/exports").json()["exports"]] == [b["export_id"]]
    assert client.get(f"/api/exports/{a['export_id']}").status_code == 404
    assert seed.scalars(select(AuditLogEntry).where(AuditLogEntry.action == "package_delete")).one()


def test_export_ids_from_the_url_cannot_reach_other_folders(env):
    client, _ = env
    for bad in ("..", "exp-..%2F..%2Fetc", "legacy-..", "legacy-a%2Fb", "nope"):
        assert client.get(f"/api/exports/{bad}").status_code == 404
        assert client.delete(f"/api/exports/{bad}").status_code == 404


def test_exports_from_before_per_export_folders_are_still_listed(env):
    client, _ = env
    s = export(client)
    legacy = service.package_dir("job-1")
    shutil.copytree(service.export_dir(s["export_id"]), legacy)
    raw = json.loads((legacy / "status.json").read_text())
    raw["export_id"] = ""
    (legacy / "status.json").write_text(json.dumps(raw))
    ids = [x["export_id"] for x in client.get("/api/exports").json()["exports"]]
    assert "legacy-job-1" in ids
    assert client.get("/api/exports/legacy-job-1/download").status_code == 200
    assert client.delete("/api/exports/legacy-job-1").status_code == 200 and not legacy.exists()


def test_several_runs_go_in_one_zip_each_in_the_standard_layout(env):
    client, seed = env
    seed.add(Job(id="job-2", mode="live", status="partial", tools="[]"))
    seed.commit()
    r = client.post("/api/exports", json={"runs": ["job-1", "job-2"]})
    assert r.status_code == 202, r.text
    s = client.get(f"/api/exports/{r.json()['export_id']}").json()
    assert s["state"] == "ready" and s["scope"] == "runs" and s["runs"] == ["job-1", "job-2"]
    assert s["file_name"].startswith("portrait-iq-2-runs-")
    zf = zipfile.ZipFile(io.BytesIO(client.get(f"/api/exports/{s['export_id']}/download").content))
    meta = json.loads(zf.read("metadata.json"))
    assert [x["id"] for x in meta["runs"]] == ["job-1", "job-2"]
    for run in meta["runs"]:
        assert {run["folder"] + p for p in LAYOUT} <= set(zf.namelist())
    assert SSN not in zf.read(meta["runs"][0]["folder"] + "logs/events.jsonl").decode()     # masked by default
    tools = next(x for x in s["steps"] if x["id"] == "run:job-1")
    assert tools["status"] == "partial" and any("rti" in i["item"] for i in tools["issues"])  # partial run surfaces


def test_a_set_refuses_unfinished_or_unknown_runs(env):
    client, seed = env
    seed.add(Job(id="job-3", mode="live", status="running", tools="[]"))
    seed.commit()
    assert client.post("/api/exports", json={"runs": ["job-1", "job-3"]}).status_code == 409
    assert client.post("/api/exports", json={"runs": ["job-1", "nope"]}).status_code == 404
    assert client.post("/api/exports", json={}).status_code == 422
    assert client.post("/api/exports", json={"runs": ["job-1"], "scope": "all"}).status_code == 422
    one = client.post("/api/exports", json={"runs": ["job-1"]})
    assert one.status_code == 202 and one.json()["scope"] == "run"          # a single run is a normal run export
# --- tool output is scanned like logs (S-3) ----------------------------------------------------------------

def _report(client):
    return json.loads(open_zip(client).read("privacy/report.json"))


def test_report_counts_what_the_tools_collected_without_the_values(env):
    client, _ = env
    export(client)
    zf = open_zip(client)
    raw = zf.read("privacy/report.json").decode()
    tools = json.loads(raw)["tools"]
    assert tools["scanned"] is True and tools["files_scanned"] == 1
    assert tools["flagged_files"] == 1 and tools["flagged_lines"] == 1 and tools["by_category"] == {"ssn": 1}
    checks = next(f for f in tools["files"] if f["file"] == "checks.txt")
    assert checks["tool"] == "netshoot" and checks["scanned"] and checks["included"] and checks["lines"] == 2
    assert SSN not in raw                                    # counts only


def test_a_masked_export_leaves_out_the_capture_and_the_report_says_why(env):
    client, _ = env
    export(client)
    tools = _report(client)["tools"]
    cap = next(f for f in tools["files"] if f["file"] == "capture.pcap")
    assert cap["scanned"] is False and cap["included"] is False and "binary" in cap["not_scanned_reason"]
    assert tools["files_not_scanned"] == 1 and tools["complete"] is True      # nothing unscanned is in the zip
    assert tools["limits"]


def test_an_unmasked_export_with_a_capture_says_the_report_is_not_complete(env):
    client, _ = env
    s = export(client, mask=False)
    tools = _report(client)["tools"]
    assert tools["complete"] is False
    assert any("capture.pcap" in w and "could not be scanned" in w for w in s["warnings"])
    assert any("diagnostic output" in w and "as is" in w for w in s["warnings"])
    assert SSN in open_zip(client).read("tools/netshoot/checks.txt").decode()     # unmasked means as is


def test_tool_files_are_scanned_even_when_masking_is_off(env):
    client, _ = env
    export(client, mask=False)
    assert _report(client)["tools"]["flagged_lines"] == 1


def test_network_identifiers_in_tool_files_are_counted_apart_and_not_flagged(env):
    client, _ = env
    (job_output_dir("job-1") / "netshoot" / "checks.txt").write_text("ping 10.1.2.3 ok\nmac aa:bb:cc:dd:ee:ff\n")
    export(client)
    tools = _report(client)["tools"]
    assert tools["flagged_lines"] == 0 and tools["flagged_files"] == 0
    assert tools["network_identifier_lines"] == 2
    assert tools["network_by_category"] == {"ip_address": 1, "mac_address": 1}


def test_the_summary_and_warnings_in_results_json_are_scanned_and_masked(env):
    client, _ = env
    out = job_output_dir("job-1")
    (out / "results.json").write_text(json.dumps([
        {"tool": "netshoot", "summary": f"checked host for ssn {SSN}", "warnings": [f"also {SSN}"],
         "artifact_paths": []},
    ]))
    export(client)
    zf = open_zip(client)
    results = zf.read("tools/results.json").decode()
    assert SSN not in results and "[REDACTED:ssn]" in results
    assert _report(client)["tools"]["results_json"]["flagged_lines"] == 2


def test_the_report_never_claims_a_tool_scan_when_the_tools_step_fails(env, monkeypatch):
    client, _ = env
    monkeypatch.setattr("app.packaging.service.read_results", lambda _id: (_ for _ in ()).throw(RuntimeError("x")))
    export(client)
    tools = _report(client)["tools"]
    assert tools["scanned"] is False and "reason" in tools


def test_the_tools_step_detail_mentions_the_scan(env):
    client, _ = env
    s = export(client)
    tools = next(x for x in s["steps"] if x["id"] == "tools")
    assert "text file scanned" in tools["detail"] and "1 with PHI / PII" in tools["detail"]


# --- the system/ files are scanned too ---------------------------------------------------------------------

def _pulled_csv(seed, tmp_path):
    """A Log Export CSV already pulled from the API, as the system/ step finds it (imported and all-logs exports)."""
    path = tmp_path / "pulled.csv"
    path.write_text(f"{HEADER}\nline one\nbilling ssn {SSN}\n")
    seed.add(AcquiredFileRecord(source="axone", remote_id="r1", name="pulled.csv", status="acquired",
                                local_path=str(path)))
    seed.commit()


def _unassigned_report(client):
    zf = zipfile.ZipFile(io.BytesIO(client.get("/api/jobs/unassigned/package/download").content))
    return zf, json.loads(zf.read("privacy/report.json"))


def test_pulled_log_export_csvs_are_scanned_and_masked_in_logs_raw(env, tmp_path):
    client, seed = env
    _import_unassigned(seed, tmp_path)
    _pulled_csv(seed, tmp_path)
    assert client.post("/api/jobs/unassigned/package", json={}).status_code == 202
    zf, report = _unassigned_report(client)
    raw = report["raw_logs"]
    assert raw["scanned"] is True and raw["files_scanned"] == 1
    assert raw["flagged_lines"] == 1 and raw["by_category"] == {"ssn": 1}
    assert raw["files"][0]["tool"] == "raw_logs" and raw["complete"] is True
    assert SSN not in zf.read("logs/raw/pulled.csv").decode()
    assert SSN not in json.dumps(report)
    assert report["system"]["files_scanned"] == 0               # the original logs are not under system/ any more


def test_an_unmasked_export_warns_about_flagged_lines_in_the_original_logs(env, tmp_path):
    client, seed = env
    _import_unassigned(seed, tmp_path)
    _pulled_csv(seed, tmp_path)
    assert client.post("/api/jobs/unassigned/package", json={"mask": False}).status_code == 202
    s = client.get("/api/jobs/unassigned/package").json()
    assert any("original log files" in w and "as is" in w for w in s["warnings"])
    zf, report = _unassigned_report(client)
    assert SSN in zf.read("logs/raw/pulled.csv").decode()          # byte for byte
    assert report["raw_logs"]["flagged_lines"] == 1


def _acquired(seed, tmp_path, name, job_id, text):
    path = tmp_path / name
    path.write_text(text)
    seed.add(AcquiredFileRecord(source="local", remote_id=name, name=name, status="ingested",
                                local_path=str(path), job_id=job_id))
    seed.commit()


def test_a_run_export_holds_that_runs_original_log_files_and_no_others(env, tmp_path):
    client, seed = env
    _acquired(seed, tmp_path, "mine.csv", "job-1", f"{HEADER}\nline\n")
    _acquired(seed, tmp_path, "other-run.csv", "job-other", f"{HEADER}\nline\n")
    _acquired(seed, tmp_path, "imported.csv", None, f"{HEADER}\nline\n")
    export(client)
    names = open_zip(client).namelist()
    assert "logs/raw/mine.csv" in names
    assert "logs/raw/other-run.csv" not in names and "logs/raw/imported.csv" not in names


def test_an_imported_logs_export_holds_only_logs_imported_without_a_run(env, tmp_path):
    client, seed = env
    _import_unassigned(seed, tmp_path)
    _acquired(seed, tmp_path, "mine.csv", "job-1", f"{HEADER}\nline\n")
    _acquired(seed, tmp_path, "imported.csv", None, f"{HEADER}\nline\n")
    assert client.post("/api/jobs/unassigned/package", json={}).status_code == 202
    names = _unassigned_report(client)[0].namelist()
    assert "logs/raw/imported.csv" in names and "logs/raw/mine.csv" not in names


def test_two_original_files_with_the_same_name_both_stay(env, tmp_path):
    client, seed = env
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    _acquired(seed, tmp_path / "a", "same.csv", "job-1", f"{HEADER}\nfirst\n")
    _acquired(seed, tmp_path / "b", "same.csv", "job-1", f"{HEADER}\nsecond\n")
    export(client)
    zf = open_zip(client)
    raw = sorted(n for n in zf.namelist() if n.startswith("logs/raw/") and not n.endswith("/"))
    assert len(raw) == 2 and {zf.read(n).decode().splitlines()[1] for n in raw} == {"first", "second"}


def test_a_masked_export_leaves_out_an_original_file_that_is_not_text(env, tmp_path):
    client, seed = env
    path = tmp_path / "logs.zip"
    path.write_bytes(b"PK\x03\x04\x00\x00binary")
    seed.add(AcquiredFileRecord(source="box", remote_id="z", name="logs.zip", status="acquired",
                                local_path=str(path), job_id="job-1"))
    seed.commit()
    s = export(client)
    assert "logs/raw/logs.zip" not in open_zip(client).namelist()
    assert any("logs.zip" in i["item"] for st in s["steps"] for i in st["issues"])
    s2 = export(client, mask=False)
    assert "logs/raw/logs.zip" in open_zip(client).namelist()
    assert any("logs.zip" in w and "could not be scanned" in w for w in s2["warnings"])


def test_a_large_original_file_is_still_masked_not_dropped_for_its_size(env, tmp_path, monkeypatch):
    client, seed = env
    monkeypatch.setattr(service, "TEXT_LIMIT", 10)             # the tool-file size limit does not apply to original logs
    _acquired(seed, tmp_path, "big.csv", "job-1", f"{HEADER}\n" + "".join(f"row {i}\n" for i in range(500)) + f"billing ssn {SSN}\n")
    export(client)
    text = open_zip(client).read("logs/raw/big.csv").decode()
    assert SSN not in text and "[REDACTED:ssn]" in text and text.count("\n") == 502
    assert _report(client)["raw_logs"]["files"][0]["scanned"] is True


def test_an_original_file_that_is_not_utf8_keeps_its_bytes_and_is_masked(env, tmp_path):
    client, seed = env
    path = tmp_path / "latin.csv"
    path.write_bytes(f"{HEADER}\ncaf\xe9 ssn {SSN}\n".encode("latin-1"))
    seed.add(AcquiredFileRecord(source="local", remote_id="l", name="latin.csv", status="ingested",
                                local_path=str(path), job_id="job-1"))
    seed.commit()
    export(client)
    data = open_zip(client).read("logs/raw/latin.csv")
    assert b"caf\xe9" in data and SSN.encode() not in data


def test_a_masked_export_says_why_a_compressed_original_was_left_out(env, tmp_path):
    client, seed = env
    path = tmp_path / "day.csv.gz"
    path.write_bytes(b"\x1f\x8b\x08\x00gz")
    seed.add(AcquiredFileRecord(source="box", remote_id="g", name="day.csv.gz", status="acquired",
                                local_path=str(path), job_id="job-1"))
    seed.commit()
    s = export(client)
    reasons = [i["reason"] for st in s["steps"] for i in st["issues"] if "day.csv.gz" in i["item"]]
    assert reasons and ".gz file (compressed or an archive)" in reasons[0] and "masking off" in reasons[0]
    assert "NUL" not in reasons[0] and "read as text" not in reasons[0]


def test_a_file_with_a_nul_byte_after_the_first_8_kb_is_left_out_of_a_masked_export(env, tmp_path):
    client, seed = env
    path = tmp_path / "late.log"
    path.write_bytes(b"plain line\n" * 2000 + b"\x00\x01binary tail\n")
    seed.add(AcquiredFileRecord(source="local", remote_id="n", name="late.log", status="ingested",
                                local_path=str(path), job_id="job-1"))
    seed.commit()
    s = export(client)
    assert "logs/raw/late.log" not in open_zip(client).namelist()
    assert any("late.log" in i["item"] and "NUL" in i["reason"] for st in s["steps"] for i in st["issues"])
    s2 = export(client, mask=False)
    assert open_zip(client).read("logs/raw/late.log") == path.read_bytes()
    assert any("late.log" in w and "could not be scanned" in w for w in s2["warnings"])


def test_a_crash_report_with_an_embedded_core_dump_is_left_out_of_a_masked_export(env, tmp_path):
    client, seed = env
    path = tmp_path / "crash.log"
    path.write_text("ProblemType: Crash\nCoreDump: base64 AAAA\n")
    seed.add(AcquiredFileRecord(source="local", remote_id="c", name="crash.log", status="ingested",
                                local_path=str(path), job_id="job-1"))
    seed.commit()
    export(client)
    assert "logs/raw/crash.log" not in open_zip(client).namelist()


def test_two_records_for_the_same_file_put_it_in_the_zip_once(env, tmp_path):
    client, seed = env
    path = tmp_path / "once.csv"
    path.write_text(f"{HEADER}\nline\n")
    for status, rid in (("acquired", "a"), ("ingested", "b")):
        seed.add(AcquiredFileRecord(source="local", remote_id=rid, name="once.csv", status=status,
                                    local_path=str(path), job_id="job-1"))
    seed.commit()
    export(client)
    assert [n for n in open_zip(client).namelist() if n.startswith("logs/raw/") and not n.endswith("/")] == ["logs/raw/once.csv"]


def test_the_preview_says_how_many_original_files_there_are_and_how_many_a_masked_export_leaves_out(env, tmp_path):
    client, seed = env
    p = client.get("/api/jobs/job-1/package/preview").json()
    assert (p["raw_files"], p["raw_bytes"], p["raw_masked_out"], p["raw_scan_seconds"]) == (0, 0, 0, 0)
    _acquired(seed, tmp_path, "a.csv", "job-1", "x" * 1000)
    gz = tmp_path / "b.csv.gz"
    gz.write_bytes(b"\x1f\x8b" + b"y" * 98)
    seed.add(AcquiredFileRecord(source="box", remote_id="g", name="b.csv.gz", status="acquired",
                                local_path=str(gz), job_id="job-1"))
    seed.commit()
    p = client.get("/api/jobs/job-1/package/preview").json()
    assert (p["raw_files"], p["raw_bytes"], p["raw_masked_out"]) == (2, 1100, 1)


def test_the_raw_files_are_listed_in_the_logs_summary_and_the_contents(env, tmp_path):
    client, seed = env
    _acquired(seed, tmp_path, "mine.csv", "job-1", f"{HEADER}\nline\n")
    s = export(client)
    summary = json.loads(open_zip(client).read("logs/summary.json"))
    assert summary["raw_files"] == [{"file": "mine.csv", "included": True, "not_scanned_reason": None}]
    assert any(c["path"] == "logs/raw/" and c["files"] == 1 for c in s["contents"])


def test_a_cms_snap_is_in_the_zip_but_reported_as_not_scanned(env, tmp_path, monkeypatch):
    client, seed = env
    _import_unassigned(seed, tmp_path)
    monkeypatch.setattr("app.config.settings.cms_base_url", "http://cms.invalid")

    class FakeCms:
        def __init__(self, *_a, **_k): ...
        def list_snaps(self): return ["snap-1.tar"]
        def download(self, name, out):
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"tar-bytes")
            return out

    monkeypatch.setattr("app.sources.cms_client.CmsClient", FakeCms)
    assert client.post("/api/jobs/unassigned/package", json={"mask": False}).status_code == 202
    s = client.get("/api/jobs/unassigned/package").json()
    zf, report = _unassigned_report(client)
    assert "system/cms_logs/snap-1.tar" in zf.namelist()
    snap = next(f for f in report["system"]["files"] if f["file"] == "snap-1.tar")
    assert snap["included"] and not snap["scanned"] and "zip" in snap["not_scanned_reason"]
    assert report["system"]["complete"] is False
    assert any("snap-1.tar" in w and "could not be scanned" in w for w in s["warnings"])


def test_no_system_files_means_an_empty_but_scanned_section(env):
    client, _ = env
    export(client)
    system = _report(client)["system"]
    assert system["scanned"] is True and system["files_scanned"] == 0 and system["complete"] is True


# --- compressed archives, such as the Prometheus database (collectors/prometheus_tsdb.py) -----------------------------

@pytest.mark.parametrize("name", ["prometheus_tsdb.tar.zst", "prometheus_tsdb.tar.gz", "prometheus_tsdb.tar.xz"])
def test_a_compressed_archive_is_never_read_as_text(tmp_path, name):
    src = tmp_path / name
    src.write_bytes(b"\x28\xb5\x2f\xfd binary metric labels")
    lines, why = service._read_text(src)
    assert lines is None and "binary" in why


def test_a_masked_export_leaves_a_prometheus_archive_out_and_an_unmasked_one_keeps_it_unscanned(tmp_path):
    src = tmp_path / "prometheus_tsdb.tar.zst"
    src.write_bytes(b"\x28\xb5\x2f\xfd binary metric labels")
    copied, scan = service._scan_artifact(src, tmp_path / "out" / "masked" / src.name, masked=True)
    assert copied is False and scan.scanned is False and not (tmp_path / "out" / "masked").exists()
    copied, scan = service._scan_artifact(src, tmp_path / "out" / "raw" / src.name, masked=False)
    assert copied is True and scan.scanned is False and "binary" in scan.reason
    assert (tmp_path / "out" / "raw" / src.name).read_bytes() == src.read_bytes()


def test_audit_json_tells_what_was_done_without_sign_in_or_page_views(env):
    client, seed = env
    for action in ("login", "discover", "devices_view", "connect"):
        seed.add(AuditLogEntry(actor="tester", action=action, detail=f"{action} detail"))
    seed.commit()
    export(client)
    audit = json.loads(open_zip(client).read("audit.json"))
    assert [a["action"] for a in audit["setup"]] == ["discover", "connect"]
    assert audit["run"]["id"] == "job-1" and audit["run"]["tools"] == ["netshoot", "tshark"]
    assert audit["results"] == [{"tool": "netshoot", "outcome": "ok"}, {"tool": "tshark", "outcome": "ok"},
                                {"tool": "rti", "outcome": "error"}]
    assert audit["export"]["by"] == "tester" and audit["export"]["masked"] is True


# --- CMS snaps this app built are deleted from the CMS once an export has them ---------------------------------

def _cms_export(env, tmp_path, monkeypatch, *, built, enabled=True, delete_fails=False):
    """Export imported logs unmasked with a fake CMS holding one snap; returns (zip names, step issues, deleted names)."""
    import json as _json
    from app.models import BackgroundTask
    client, seed = env
    _import_unassigned(seed, tmp_path)
    monkeypatch.setattr("app.config.settings.cms_base_url", "http://cms.invalid")
    monkeypatch.setattr("app.config.settings.cms_generate_enabled", enabled)
    deleted: list[str] = []
    if built:
        seed.add(BackgroundTask(kind="cms_generate", requested_by="tester", status="done",
                                params="{}", result=_json.dumps({"filename": "mine.zip"})))
        seed.commit()

    class FakeCms:
        def __init__(self, *_a, **_k): ...
        def list_snaps(self): return ["mine.zip"]
        def download(self, name, out):
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"PK")
            return out
        def delete(self, name):
            if delete_fails:
                from app.sources.base import SourceError
                raise SourceError("The CMS snap could not be deleted (HTTPStatusError).")
            deleted.append(name)

    monkeypatch.setattr("app.sources.cms_client.CmsClient", FakeCms)
    assert client.post("/api/jobs/unassigned/package", json={"mask": False}).status_code == 202
    s = client.get("/api/jobs/unassigned/package").json()
    zf, _ = _unassigned_report(client)
    issues = [i["reason"] for st in s["steps"] for i in st["issues"]]
    return zf.namelist(), issues, deleted, seed


def test_a_snap_the_app_built_is_deleted_from_the_cms_after_export(env, tmp_path, monkeypatch):
    from app.auth import User, get_current_user
    from app.main import app
    app.dependency_overrides[get_current_user] = lambda: User(id="tester", name="Tester", session_id="sess-1")
    names, issues, deleted, seed = _cms_export(env, tmp_path, monkeypatch, built=True)
    assert "system/cms_logs/mine.zip" in names
    assert deleted == ["mine.zip"]
    from app.models import AuditLogEntry
    rows = seed.query(AuditLogEntry).all()
    assert any(a.action == "cms_snap_deleted" and "mine.zip" in a.detail for a in rows)
    # The delete is in the session's timeline: same session as the export request that caused it.
    asked = next(a for a in rows if a.action == "package_create")
    gone = next(a for a in rows if a.action == "cms_snap_deleted")
    assert gone.session_id == asked.session_id == "sess-1"


def test_a_snap_somebody_else_made_is_never_deleted(env, tmp_path, monkeypatch):
    names, _, deleted, _ = _cms_export(env, tmp_path, monkeypatch, built=False)
    assert "system/cms_logs/mine.zip" in names and deleted == []


def test_nothing_is_deleted_unless_generate_is_enabled(env, tmp_path, monkeypatch):
    _, _, deleted, _ = _cms_export(env, tmp_path, monkeypatch, built=True, enabled=False)
    assert deleted == []


def test_a_failed_delete_is_a_note_not_a_failed_export(env, tmp_path, monkeypatch):
    names, _, deleted, seed = _cms_export(env, tmp_path, monkeypatch, built=True, delete_fails=True)
    assert "system/cms_logs/mine.zip" in names and deleted == []
    assert any("could not be deleted from the CMS" in w for w in _export_warnings(env))


def _export_warnings(env):
    client, _ = env
    return client.get("/api/jobs/unassigned/package").json()["warnings"]


def test_the_snap_is_not_deleted_when_the_zip_cannot_be_written(env, tmp_path, monkeypatch):
    """If the zip step fails, the snap on the CMS is the only copy, so it must still be there."""
    def no_zip(ctx, step):
        from app.packaging.service import PackageError
        raise PackageError("The zip could not be written (disk full).")
    monkeypatch.setattr("app.packaging.service._write_zip", no_zip)
    client, seed = env
    import json as _json
    from app.models import BackgroundTask
    _import_unassigned(seed, tmp_path)
    monkeypatch.setattr("app.config.settings.cms_base_url", "http://cms.invalid")
    monkeypatch.setattr("app.config.settings.cms_generate_enabled", True)
    seed.add(BackgroundTask(kind="cms_generate", requested_by="tester", status="done", params="{}",
                            result=_json.dumps({"filename": "mine.zip"})))
    seed.commit()
    deleted = []

    class FakeCms:
        def __init__(self, *_a, **_k): ...
        def list_snaps(self): return ["mine.zip"]
        def download(self, name, out):
            out.parent.mkdir(parents=True, exist_ok=True); out.write_bytes(b"PK"); return out
        def delete(self, name): deleted.append(name)

    monkeypatch.setattr("app.sources.cms_client.CmsClient", FakeCms)
    client.post("/api/jobs/unassigned/package", json={"mask": False})
    assert client.get("/api/jobs/unassigned/package").json()["state"] == "failed"
    assert deleted == []


def test_the_cms_delete_shows_in_the_audit_page(env, tmp_path, monkeypatch):
    _cms_export(env, tmp_path, monkeypatch, built=True)
    client, _ = env
    actions = [a["action"] for a in client.get("/api/audit").json()["items"]]
    assert "cms_snap_deleted" in actions


# --- the text inside a CMS snap is scanned, and masked when the export is masked --------------------------------

def _snap_zip(members: dict[str, bytes]) -> bytes:
    import gzip as _gzip
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, _gzip.compress(data) if name.endswith(".gz") else data)
    return buf.getvalue()


def _snap_export(env, tmp_path, monkeypatch, members, *, mask, built=True, snap_bytes=None):
    """Export imported logs with a fake CMS holding one real snap; returns (zip, report, deleted names, warnings)."""
    import json as _json
    from app.models import BackgroundTask
    client, seed = env
    _import_unassigned(seed, tmp_path)
    monkeypatch.setattr("app.config.settings.cms_base_url", "http://cms.invalid")
    monkeypatch.setattr("app.config.settings.cms_generate_enabled", True)
    if built:
        seed.add(BackgroundTask(kind="cms_generate", requested_by="tester", status="done", params="{}",
                                result=_json.dumps({"filename": "mine.zip"})))
        seed.commit()
    data = snap_bytes if snap_bytes is not None else _snap_zip(members)
    deleted: list[str] = []

    class FakeCms:
        def __init__(self, *_a, **_k): ...
        def list_snaps(self): return ["mine.zip"]
        def download(self, name, out):
            out.parent.mkdir(parents=True, exist_ok=True); out.write_bytes(data); return out
        def delete(self, name): deleted.append(name)

    monkeypatch.setattr("app.sources.cms_client.CmsClient", FakeCms)
    assert client.post("/api/jobs/unassigned/package", json={"mask": mask}).status_code == 202
    zf, report = _unassigned_report(client)
    return zf, report, deleted, _export_warnings(env)


SNAP_LOG = f"16:00:01 host svc ok from 10.1.2.3\n16:00:02 host svc patient ssn {SSN}\n".encode()


def _inner(zf, name):
    import gzip as _gzip
    outer = zipfile.ZipFile(io.BytesIO(zf.read("system/cms_logs/mine.zip")))
    data = outer.read(name)
    return _gzip.decompress(data) if name.endswith(".gz") else data


def test_a_masked_export_includes_a_masked_copy_of_the_snap(env, tmp_path, monkeypatch):
    zf, report, deleted, warnings = _snap_export(env, tmp_path, monkeypatch, {"a.log.gz": SNAP_LOG}, mask=True)
    assert "system/cms_logs/mine.zip" in zf.namelist()
    text = _inner(zf, "a.log.gz").decode()
    assert SSN not in text and "[REDACTED:ssn]" in text and "10.1.2.3" in text
    entry = next(e for e in report["system"]["files"] if e["tool"] == "cms_logs")
    assert entry["file"] == "mine.zip/a.log.gz" and entry["scanned"] and entry["flagged_lines"] == 1
    assert entry["by_category"] == {"ssn": 1} and report["system"]["complete"] is True
    assert SSN not in json.dumps(report)
    assert not any(n.startswith("cms_download") for n in zf.namelist())      # the unmasked original is not in the zip


def test_a_masked_export_deletes_the_snap_this_app_built_from_the_cms(env, tmp_path, monkeypatch):
    _, _, deleted, _ = _snap_export(env, tmp_path, monkeypatch, {"a.log.gz": SNAP_LOG}, mask=True, built=True)
    assert deleted == ["mine.zip"]


def test_a_masked_export_never_deletes_a_snap_somebody_else_made(env, tmp_path, monkeypatch):
    _, _, deleted, _ = _snap_export(env, tmp_path, monkeypatch, {"a.log.gz": SNAP_LOG}, mask=True, built=False)
    assert deleted == []


def test_a_snap_that_was_left_out_of_a_masked_export_is_not_deleted(env, tmp_path, monkeypatch):
    """Refused for being unreadable: the export has no copy, so the CMS holds the only one."""
    _, _, deleted, _ = _snap_export(env, tmp_path, monkeypatch, {}, mask=True, built=True, snap_bytes=b"PK not a zip")
    assert deleted == []


def test_a_masked_export_leaves_out_a_file_in_the_snap_that_is_not_text(env, tmp_path, monkeypatch):
    zf, report, _, warnings = _snap_export(env, tmp_path, monkeypatch, {"a.log.gz": SNAP_LOG, "core.bin": b"\x00\x01binary"}, mask=True)
    outer = zipfile.ZipFile(io.BytesIO(zf.read("system/cms_logs/mine.zip")))
    assert outer.namelist() == ["a.log.gz"]
    assert any("core.bin was left out because it could not be masked" in w for w in warnings)
    assert report["system"]["complete"] is True                         # the omitted file is not in the zip


def test_a_masked_export_leaves_out_a_snap_it_cannot_read(env, tmp_path, monkeypatch):
    zf, _, _, warnings = _snap_export(env, tmp_path, monkeypatch, {}, mask=True, snap_bytes=b"PK not a zip")
    assert "system/cms_logs/mine.zip" not in zf.namelist()
    assert any("left out because it could not be masked" in w for w in warnings)


def test_an_unmasked_export_keeps_the_snap_as_it_came_scans_it_and_deletes_it_from_the_cms(env, tmp_path, monkeypatch):
    members = {"a.log.gz": SNAP_LOG}
    zf, report, deleted, warnings = _snap_export(env, tmp_path, monkeypatch, members, mask=False)
    assert zf.read("system/cms_logs/mine.zip") == _snap_zip(members)    # byte for byte
    assert SSN in _inner(zf, "a.log.gz").decode()
    entry = next(e for e in report["system"]["files"] if e["tool"] == "cms_logs")
    assert entry["scanned"] and entry["by_category"] == {"ssn": 1}
    assert deleted == ["mine.zip"]
    assert any("Masking was turned off" in w for w in warnings)
