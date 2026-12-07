"""
Capture + log timeline: header-only capture events (collectors/capture_timeline.py), the tshark plugin
writing timeline.json, and GET /api/jobs/{id}/timeline lining them up with the run's logs. tshark is faked
with canned `-T fields` rows; addresses are documentation ranges. Never use a real capture here.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.auth import User, get_current_user
from app.collectors import capture_timeline as ct
from app.collectors import tshark as tshark_module
from app.collectors.base import PluginError
from app.db import Base, get_db
from app.main import app
from app.models import AuditLogEntry, Job, NormalizedEvent
from app.orchestrator.jobs import _record, job_output_dir
from app.timeline import service

T0 = datetime(2024, 6, 2, 10, 0, 0)                     # naive UTC, like stored events
E0 = T0.replace(tzinfo=timezone.utc).timestamp()          # the same instant as a capture epoch
DDS12 = 7400 + 250 * 12                                   # first RTPS port of domain 12 (source pod)


def row(n, s, src="192.0.2.10", dst="192.0.2.3", tcp=None, udp=None, rst=""):
    tsp, tdp = tcp or ("", "")
    usp, udp_ = udp or ("", "")
    return "\t".join([str(n), f"{E0 + s:.6f}", src, dst, str(tsp), str(tdp), str(usp), str(udp_), rst])


def sample_rows():
    rows = [
        row(1, 0, tcp=(51000, 443)),
        row(2, 1.0, tcp=(51000, 443)),
        row(3, 1.5, tcp=(51000, 443)),                      # retransmission
        row(4, 2.0, tcp=(51000, 443)),                      # retransmission, same burst
        row(5, 9.0, tcp=(51000, 443)),                      # retransmission, a new burst (> 2 s later)
        row(6, 10.0, tcp=(443, 51000), src="192.0.2.3", dst="192.0.2.10", rst="True"),
    ]
    # DDS domain 12 from one host: starts at 6 s, every second to 8 s, quiet until 20 s, ends at 21 s.
    rows += [row(10 + i, s, src="192.0.2.20", dst="239.255.0.1", udp=(40000, DDS12))
             for i, s in enumerate([6, 7, 8, 20, 21])]
    rows.append(row(30, 40.0, tcp=(51000, 443)))            # the capture runs on, so the DDS stop shows
    return "\n".join(rows) + "\n"


RETRANSMITTED = "3\n4\n5\n"


def fake_tshark(rows=None, retrans=RETRANSMITTED, calls=None):
    def run(name, args, timeout_s):
        if calls is not None:
            calls.append([name, *args])
        if "-Y" in args:
            return retrans
        return sample_rows() if rows is None else rows
    return run


# --- parsing and events ------------------------------------------------------------------------------------------

def test_reads_header_fields_only():
    args = ct.fields_args("capture.pcapng")
    fields = [args[i + 1] for i, a in enumerate(args) if a == "-e"]
    assert fields == ct.FIELDS
    assert not any(f.startswith(("data", "rtps.", "udp.payload", "tcp.payload", "frame.raw")) for f in fields)


def test_events_cover_span_retransmits_resets_and_dds():
    tl = ct.build(ct.parse_fields(sample_rows()), ct.parse_frame_numbers(RETRANSMITTED))
    assert tl["packets"] == 12
    assert tl["first_packet"] == "2024-06-02T10:00:00.000Z" and tl["last_packet"] == "2024-06-02T10:00:40.000Z"
    kinds = [e["kind"] for e in tl["events"]]
    assert kinds.count("retransmits") == 2
    first_burst = next(e for e in tl["events"] if e["kind"] == "retransmits")
    assert first_burst["count"] == 2 and first_burst["conversation"] == "192.0.2.10:51000 <-> 192.0.2.3:443"
    assert first_burst["time"].endswith("10:00:01.500Z") and first_burst["end"].endswith("10:00:02.000Z")
    reset = next(e for e in tl["events"] if e["kind"] == "reset")
    assert reset["conversation"] == "192.0.2.10:51000 <-> 192.0.2.3:443"     # same conversation either way
    gap = next(e for e in tl["events"] if e["kind"] == "dds_gap")
    assert gap["domain"] == 12 and gap["host"] == "192.0.2.20" and gap["duration_s"] == 12.0
    assert "source pod" in gap["label"]
    assert {"dds_start", "dds_stop"} <= set(kinds)
    assert tl["events"] == sorted(tl["events"], key=lambda e: e["time"])


def test_buckets_count_packets_and_dds_traffic():
    tl = ct.build(ct.parse_fields(sample_rows()), set())
    assert tl["bucket_s"] == 1
    assert sum(b["packets"] for b in tl["buckets"]) == 12 and sum(b["dds"] for b in tl["buckets"]) == 5


def test_long_captures_get_wider_buckets_and_events_are_capped(monkeypatch):
    monkeypatch.setattr(ct, "MAX_EVENTS", 5)
    rows = "\n".join(row(i, i * 10.0, tcp=(51000, 443), rst="1") for i in range(1, 500))  # 499 lone resets
    tl = ct.build(ct.parse_fields(rows), set())
    assert len(tl["buckets"]) <= ct.MAX_BUCKETS and tl["bucket_s"] >= 2
    assert len(tl["events"]) == 5 and tl["truncated"] and tl["events_total"] > 5
    assert {"first_packet", "last_packet"} <= {e["kind"] for e in tl["events"]}


def test_junk_lines_and_an_empty_capture():
    assert ct.parse_fields("eth  frames:3 bytes:180\n\nnot\ta\tpacket\n") == []
    tl = ct.build([], set())
    assert tl["packets"] == 0 and tl["events"] == [] and tl["first_packet"] is None


def test_older_tshark_boolean_output_is_understood():
    assert ct.parse_fields(row(1, 0, tcp=(1, 2), rst="1"))[0].reset
    assert ct.parse_fields(row(1, 0, tcp=(1, 2), rst="True"))[0].reset
    assert not ct.parse_fields(row(1, 0, tcp=(1, 2), rst="False"))[0].reset


# --- the tshark plugin writes it ----------------------------------------------------------------------------------

def test_the_plugin_saves_timeline_json_next_to_the_capture(tmp_path, monkeypatch):
    from tests.test_tshark_plugin import imported

    calls = []

    def tools(name, args, timeout_s):
        if name == "editcap":
            import shutil
            shutil.copyfile(args[-2], args[-1])
            return ""
        if "-T" in args:
            return fake_tshark(calls=calls)(name, args, timeout_s)
        return "eth  frames:15 bytes:900\n"
    monkeypatch.setattr(tshark_module, "_wireshark_tool", tools)
    result = imported(tmp_path).run("192.0.2.10")
    timeline = tmp_path / "timeline.json"
    assert str(timeline) in result.artifact_paths and timeline.is_file()
    assert json.loads(timeline.read_text())["packets"] == 12
    assert any("-Y" in c for c in calls)


def test_a_timeline_failure_is_a_warning_not_a_failed_capture(tmp_path, monkeypatch):
    from tests.test_tshark_plugin import imported

    def tools(name, args, timeout_s):
        if name == "editcap":
            import shutil
            shutil.copyfile(args[-2], args[-1])
            return ""
        if "-T" in args:
            raise PluginError("tshark failed (exit 2) raw output", safe_reason="tshark could not process the capture.")
        return "eth  frames:3 bytes:180\n"
    monkeypatch.setattr(tshark_module, "_wireshark_tool", tools)
    result = imported(tmp_path).run("192.0.2.10")
    assert not any(p.endswith("timeline.json") for p in result.artifact_paths)
    assert any("timeline could not be built: tshark could not process" in w for w in result.warnings)
    assert not any("raw output" in w for w in result.warnings)


# --- clock skew ---------------------------------------------------------------------------------------------------

def W(a, b):
    return service.Window(T0 + timedelta(seconds=a), T0 + timedelta(seconds=b))


def test_overlapping_clocks_need_no_suggestion():
    s = service.analyse_skew(W(0, 60), W(-30, 90), 0)
    assert s.overlap and s.gap_s == 0 and s.suggested_offset_s is None and s.start_difference_s == -30


def test_a_whole_hour_apart_suggests_a_timezone_offset():
    s = service.analyse_skew(W(0, 60), W(7200 + 10, 7200 + 100), 0)
    assert not s.overlap and s.suggested_offset_s == 7200
    assert "ends 2 h before" in s.notes[0] and "timezone" in s.notes[1]
    behind = service.analyse_skew(W(3600, 3660), W(0, 100), 0)
    assert behind.suggested_offset_s == -3600 and "after the run's logs end" in behind.notes[0]


def test_the_suggestion_accounts_for_the_offset_already_applied():
    s = service.analyse_skew(W(0, 60), W(7200 + 10, 7200 + 100), 3600)
    assert s.suggested_offset_s == 7200
    assert service.analyse_skew(W(0, 60), W(7200 + 10, 7200 + 100), 7200).overlap


def test_no_whole_hour_fits_and_no_logs():
    s = service.analyse_skew(W(0, 10), W(1800, 1810), 0)
    assert s.suggested_offset_s is None and "No whole-hour shift" in s.notes[-1]
    assert "no stored logs" in service.analyse_skew(W(0, 10), None, 0).notes[0]


# --- the API ------------------------------------------------------------------------------------------------------

@pytest.fixture
def env(monkeypatch):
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
    seed = Session()
    yield TestClient(app), seed
    seed.close()
    app.dependency_overrides.clear()


def add_job(db, job_id="job-1"):
    db.add(Job(id=job_id, status="done", tools='["tshark"]'))
    db.commit()


def add_event(db, seconds, job_id="job-1", **kw):
    fields = dict(timestamp=T0 + timedelta(seconds=seconds), source="portrait", severity="INFO",
                  message="hello", device_id="hub-1", job_id=job_id, source_file="a.csv", source_line=1)
    fields.update(kw)
    db.add(NormalizedEvent(**fields))
    db.commit()


def add_capture(job_id="job-1", rows=None, shift_s=0.0):
    folder = job_output_dir(job_id) / "tshark"
    folder.mkdir(parents=True, exist_ok=True)
    text = rows if rows is not None else sample_rows()
    if shift_s:
        text = "\n".join(
            "\t".join([c[0], f"{float(c[1]) + shift_s:.6f}", *c[2:]]) for c in (line.split("\t") for line in text.splitlines())
        )
    ct.write(folder / "capture.pcapng", folder / "timeline.json", fake_tshark(rows=text), 10)
    _record(job_id, [], {"tool": "tshark", "artifact_paths": [str(folder / "capture.pcapng"), str(folder / "timeline.json")],
                         "summary": "15 packets imported", "warnings": []})


def test_capture_and_the_runs_logs_in_the_window(env):
    client, db = env
    add_job(db)
    add_capture()
    add_event(db, 5, severity="ERROR", message="Connection to gateway timed out")
    add_event(db, -50)                      # inside the 60 s margin
    add_event(db, -120)                     # outside the window
    add_event(db, 5, job_id=None)           # not this run
    db.add(Job(id="job-2", status="done"))
    db.commit()
    add_event(db, 6, job_id="job-2")        # another run
    body = client.get("/api/jobs/job-1/timeline").json()
    assert body["capture"]["packets"] == 12 and body["capture"]["first_packet"] == "2024-06-02T10:00:00.000Z"
    assert [e["timestamp"][11:19] for e in body["logs"]["items"]] == ["09:59:10", "10:00:05"]
    assert body["logs"]["total"] == 2 and body["skew"]["overlap"]
    assert body["logs"]["first"] == "2024-06-02T09:58:00.000Z"      # the run's whole log range
    assert any(e["kind"] == "dds_gap" for e in body["capture"]["events"])


def test_a_capture_clock_two_hours_behind_is_called_out_and_the_offset_lines_it_up(env):
    client, db = env
    add_job(db)
    add_capture(shift_s=-7200)              # the capture host is on a clock two hours behind
    add_event(db, 5)
    add_event(db, 30)
    body = client.get("/api/jobs/job-1/timeline").json()
    assert not body["skew"]["overlap"] and body["skew"]["suggested_offset_s"] == 7200
    assert body["logs"]["items"] == []
    fixed = client.get("/api/jobs/job-1/timeline", params={"offset_s": 7200}).json()
    assert fixed["skew"]["overlap"] and fixed["logs"]["total"] == 2
    assert fixed["capture"]["first_packet"] == "2024-06-02T10:00:00.000Z"
    assert fixed["capture"]["first_packet_raw"] == "2024-06-02T08:00:00.000Z"
    gap = next(e for e in fixed["capture"]["events"] if e["kind"] == "dds_gap")
    assert gap["time"].startswith("2024-06-02T10:00:08") and gap["end"].startswith("2024-06-02T10:00:20")
    assert fixed["capture"]["buckets"][0]["time"] == "2024-06-02T10:00:00.000Z"


def test_log_filters_and_masking_apply(env):
    client, db = env
    add_job(db)
    add_capture()
    add_event(db, 5, severity="ERROR", message="Patient John Smith MRN: 12345678 alarm", device_id="bed-7")
    add_event(db, 6, severity="INFO", device_id="hub-1")
    body = client.get("/api/jobs/job-1/timeline", params={"min_severity": "WARN"}).json()
    assert body["logs"]["total"] == 1
    item = body["logs"]["items"][0]
    assert "12345678" not in item["message"] and item["masked"]
    assert client.get("/api/jobs/job-1/timeline", params={"device": "hub-1"}).json()["logs"]["total"] == 1
    assert client.get("/api/jobs/job-1/timeline", params={"min_severity": "LOUD"}).status_code == 422


def test_the_audit_entry_has_numbers_and_field_names_only(env):
    client, db = env
    add_job(db)
    add_capture()
    client.get("/api/jobs/job-1/timeline", params={"device": "bed-7", "offset_s": 30})
    entry = db.query(AuditLogEntry).filter_by(action="timeline_view").one()
    assert "offset_s=30" in entry.detail and "'device'" in entry.detail and "bed-7" not in entry.detail


def test_runs_without_a_usable_capture_say_why(env):
    client, db = env
    assert client.get("/api/jobs/nope/timeline").status_code == 404
    add_job(db)
    r = client.get("/api/jobs/job-1/timeline")
    assert r.status_code == 404 and "no packet capture" in r.json()["detail"]
    _record("job-1", [], {"tool": "tshark", "error": "boom", "step": "deploy_tools"})
    assert "failed" in client.get("/api/jobs/job-1/timeline").json()["detail"]
    folder = job_output_dir("job-1") / "tshark"
    folder.mkdir(parents=True)
    _record("job-1", [], {"tool": "tshark", "artifact_paths": [str(folder / "capture.pcapng")], "summary": "", "warnings": []})
    assert "made before the timeline existed" in client.get("/api/jobs/job-1/timeline").json()["detail"]


def test_a_timeline_path_outside_the_run_folder_is_ignored(env, tmp_path):
    client, db = env
    add_job(db)
    outside = tmp_path / "elsewhere" / "timeline.json"
    outside.parent.mkdir()
    outside.write_text(json.dumps(ct.build(ct.parse_fields(sample_rows()), set())))
    _record("job-1", [], {"tool": "tshark", "artifact_paths": [str(outside)], "summary": "", "warnings": []})
    assert client.get("/api/jobs/job-1/timeline").status_code == 404


def test_an_empty_capture_and_offset_bounds(env):
    client, db = env
    add_job(db)
    add_capture(rows="")
    body = client.get("/api/jobs/job-1/timeline").json()
    assert body["capture"]["packets"] == 0 and "no packets" in body["skew"]["notes"][0]
    assert client.get("/api/jobs/job-1/timeline", params={"offset_s": 90000}).status_code == 422


def test_the_export_scans_timeline_json_as_text(tmp_path):
    from app.packaging import service as packaging

    src = tmp_path / "timeline.json"
    src.write_text(json.dumps(ct.build(ct.parse_fields(sample_rows()), set()), indent=1))
    copied, scan = packaging._scan_artifact(src, tmp_path / "out" / "timeline.json", masked=True)
    assert copied and scan.scanned


def test_ipv6_packets_use_the_ipv6_address_columns():
    line = "\t".join(["1", f"{E0:.6f}", "", "", "5000", "443", "", "", "", "2001:db8::1", "2001:db8::2"])
    (p,) = ct.parse_fields(line)
    assert (p.src, p.dst) == ("2001:db8::1", "2001:db8::2")
    assert "ipv6.src" in ct.FIELDS and "ipv6.dst" in ct.FIELDS


def test_a_capture_cut_at_the_packet_limit_says_so(monkeypatch):
    monkeypatch.setattr(ct, "MAX_PACKETS", 3)
    five = "\n".join(row(i, i, tcp=(1, 2)) for i in range(1, 6))
    packets, cut = ct.parse_fields_cut(five)
    assert len(packets) == 3 and cut and ct.build(packets, set(), cut)["packets_truncated"] is True
    exactly = "\n".join(row(i, i, tcp=(1, 2)) for i in range(1, 4))      # exactly the limit: nothing was left out
    packets, cut = ct.parse_fields_cut(exactly)
    assert len(packets) == 3 and not cut and ct.build(packets, set(), cut)["packets_truncated"] is False
