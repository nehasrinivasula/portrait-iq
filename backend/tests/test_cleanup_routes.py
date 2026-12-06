"""The cleanup and sign-out endpoints: auth, the prompt's data, the chosen action and its audit."""
import secrets

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from pydantic import SecretStr  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.collectors import k8s  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLogEntry, Job  # noqa: E402
from tests.test_cleanup import FakeRunner, pod  # noqa: E402


@pytest.fixture()
def creds(monkeypatch):
    c = {"username": f"demo-{secrets.token_hex(4)}", "password": secrets.token_urlsafe(24)}
    monkeypatch.setattr(settings, "demo_auth_username", c["username"])
    monkeypatch.setattr(settings, "demo_auth_password", SecretStr(c["password"]))
    monkeypatch.setattr(settings, "auth_token_secret", SecretStr(secrets.token_urlsafe(32)))
    monkeypatch.setattr(settings, "auth_token_ttl_seconds", 3600)
    return c


@pytest.fixture()
def client(engine):
    Session = sessionmaker(bind=engine)

    def override_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_db
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture()
def headers(client, creds):
    token = client.post("/api/auth/login", json=creds).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def runner(monkeypatch):
    r = FakeRunner([pod("piq-tshark-aaaa", "adhoc", phase="Succeeded")])
    monkeypatch.setattr(k8s, "get_pod_runner", lambda: r)
    return r


def audit_actions(db):
    return [e.action for e in db.query(AuditLogEntry).order_by(AuditLogEntry.id).all()]


def test_the_endpoints_need_a_signed_in_user(client, runner):
    assert client.get("/api/cleanup").status_code == 401
    body = {"action": "remove", "context": "logout", "items": ["pod:piq-tshark-aaaa"]}
    assert client.post("/api/cleanup", json=body).status_code == 401
    assert runner.deleted == []


def test_status_lists_leftovers_per_run(client, headers, runner, db):
    db.add(Job(id="job-1", status="interrupted", mode="live", tools="[]"))
    db.commit()
    runner.pods["piq-rti-bbbb"] = pod("piq-rti-bbbb", "job-1", "rti")
    body = client.get("/api/cleanup", headers=headers).json()
    assert body["state"] == "pending" and body["pending_count"] == 2 and body["interrupted_runs"] == 1
    by_job = {g["job_id"]: g for g in body["groups"]}
    assert by_job["job-1"]["status"] == "interrupted"
    assert by_job["adhoc"]["items"][0]["id"] == "pod:piq-tshark-aaaa"


def test_remove_carries_out_the_choice_and_audits_it(client, headers, runner, engine):
    r = client.post("/api/cleanup", headers=headers,
                    json={"action": "remove", "context": "restart", "items": ["pod:piq-tshark-aaaa"]})
    assert r.status_code == 200
    body = r.json()
    assert body["outcomes"] == [{"id": "pod:piq-tshark-aaaa", "result": "removed", "reason": None}]
    assert body["status"]["state"] == "clean"
    assert runner.deleted == ["piq-tshark-aaaa"]
    with sessionmaker(bind=engine)() as db:
        entry = db.query(AuditLogEntry).filter_by(action="cleanup_choice").one()
        assert "context=restart action=remove items=1 removed=1" in entry.detail
        item = db.query(AuditLogEntry).filter_by(action="cleanup_item").one()      # one row per item
        assert "item=pod:piq-tshark-aaaa result=removed" in item.detail
        assert "state=clean" in entry.detail and entry.session_id


def test_keep_leaves_the_pod_and_reports_preserved(client, headers, runner):
    r = client.post("/api/cleanup", headers=headers,
                    json={"action": "keep", "context": "logout", "items": ["pod:piq-tshark-aaaa"]})
    assert r.json()["status"]["state"] == "preserved" and runner.deleted == []
    assert client.get("/api/cleanup", headers=headers).json()["pending_count"] == 0


@pytest.mark.parametrize("body,code", [
    ({"action": "remove", "context": "logout", "items": []}, 422),
    ({"action": "nuke", "context": "logout", "items": ["pod:a"]}, 422),
    ({"action": "remove", "context": "elsewhere", "items": ["pod:a"]}, 422),
    ({"action": "remove", "context": "logout", "items": ["files:../../etc"]}, 400),
    ({"action": "remove", "context": "logout", "items": ["pod:a b"]}, 400),
])
def test_bad_requests_are_refused_and_delete_nothing(client, headers, runner, body, code):
    assert client.post("/api/cleanup", headers=headers, json=body).status_code == code
    assert runner.deleted == []


def test_sign_out_wipes_everything_the_session_left(client, headers, engine, runner):
    from pathlib import Path
    from app.models import AcquiredFileRecord, NormalizedEvent
    with sessionmaker(bind=engine)() as db:
        db.add(Job(id="job-done", mode="live", status="done"))
        db.add(AcquiredFileRecord(source="local", remote_id="r", name="a.csv", status="ingested"))
        db.commit()
    for folder in (settings.staging_dir, settings.job_output_dir, settings.upload_dir):
        Path(folder, "x").mkdir(parents=True, exist_ok=True)
        Path(folder, "x", "file.txt").write_text("collected")
    assert client.post("/api/auth/logout", headers=headers).status_code == 204
    assert client.get("/api/auth/me", headers=headers).status_code == 423      # the old token no longer works
    with sessionmaker(bind=engine)() as db:
        for model in (Job, AcquiredFileRecord, NormalizedEvent, AuditLogEntry):
            assert db.query(model).count() == 0                               # runs, logs, audit: all gone
    for folder in (settings.staging_dir, settings.job_output_dir, settings.upload_dir):
        assert list(Path(folder).iterdir()) == []                             # pulled logs, run output, exports
    assert runner.deleted == ["piq-tshark-aaaa"]                              # and the tool pods


def test_a_run_in_progress_is_not_wiped_until_it_ends(client, headers, engine, runner):
    from app.cleanup.wipe import wipe_if_session_over
    with sessionmaker(bind=engine)() as db:
        db.add(Job(id="job-live", mode="live", status="running"))
        db.commit()
    assert client.post("/api/auth/logout", headers=headers).status_code == 204
    with sessionmaker(bind=engine)() as db:
        assert db.get(Job, "job-live") is not None and runner.deleted == []  # signed out, run untouched
        db.get(Job, "job-live").status = "done"
        db.commit()
        assert wipe_if_session_over(db)                                       # the periodic check, once it ends
        assert db.query(Job).count() == 0


def test_an_active_session_is_never_wiped(client, headers, engine, runner):
    from app.cleanup.wipe import wipe_if_session_over
    with sessionmaker(bind=engine)() as db:
        db.add(Job(id="job-done", mode="live", status="done"))
        db.commit()
        assert not wipe_if_session_over(db)
        assert db.get(Job, "job-done") is not None


def test_a_running_pod_nobody_owns_cannot_be_removed_through_the_api(client, headers, runner):
    runner.pods["piq-scan"] = pod("piq-scan", "adhoc", "rti", phase="Running")           # e.g. a discovery scan
    runner.pods["piq-other"] = pod("piq-other", "another-backends-job", phase="Running")
    r = client.post("/api/cleanup", headers=headers, json={
        "action": "remove", "context": "logout", "items": ["pod:piq-scan", "pod:piq-other", "pod:piq-tshark-aaaa"]})
    assert {o["id"]: o["result"] for o in r.json()["outcomes"]} == {
        "pod:piq-scan": "skipped", "pod:piq-other": "skipped", "pod:piq-tshark-aaaa": "removed"}
    assert runner.deleted == ["piq-tshark-aaaa"]
    assert r.json()["status"]["state"] == "busy"


def test_each_item_gets_its_own_audit_row(client, headers, runner, engine):
    runner.pods["piq-b"] = pod("piq-b", "adhoc", phase="Failed")
    client.post("/api/cleanup", headers=headers, json={
        "action": "remove", "context": "logout", "items": ["pod:piq-tshark-aaaa", "pod:piq-b"]})
    with sessionmaker(bind=engine)() as db:
        rows = sorted(e.detail for e in db.query(AuditLogEntry).filter_by(action="cleanup_item").all())
    assert [r.split("item=")[1] for r in rows] == ["pod:piq-b result=removed", "pod:piq-tshark-aaaa result=removed"]


def test_logout_rejects_a_nonsense_leftover_count(client, headers):
    assert client.post("/api/auth/logout?leftovers=-1", headers=headers).status_code == 422


def test_logout_without_a_token_is_refused(client):
    assert client.post("/api/auth/logout").status_code == 401


def test_what_a_wipe_could_not_remove_is_retried_until_it_is_gone(client, headers, engine, runner):
    from pathlib import Path
    from app.cleanup import wipe as wipe_mod
    runner.fail.add("piq-tshark-aaaa")                       # the cluster refuses the first time
    with sessionmaker(bind=engine)() as db:
        db.add(Job(id="job-done", mode="live", status="done"))
        db.commit()
    assert client.post("/api/auth/logout", headers=headers).status_code == 204
    assert wipe_mod.pending_removals() == ["piq-tshark-aaaa"]
    with sessionmaker(bind=engine)() as db:
        assert db.query(Job).count() == 0                     # rows are gone whatever happens to the pod
        assert not wipe_mod.retry_leftovers(db)               # still refused: still pending, not forgotten
        runner.fail.clear()
        assert wipe_mod.retry_leftovers(db)                   # the periodic check removes it
    assert runner.deleted == ["piq-tshark-aaaa"] and wipe_mod.pending_removals() == []


def test_a_retry_never_touches_a_new_session(client, headers, engine, runner, creds):
    from app.cleanup import wipe as wipe_mod
    runner.fail.add("piq-tshark-aaaa")
    assert client.post("/api/auth/logout", headers=headers).status_code == 204
    runner.fail.clear()
    new = client.post("/api/auth/login", json=creds).json()["access_token"]       # a new engineer signs in
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {new}"}).status_code == 200
    with sessionmaker(bind=engine)() as db:
        assert not wipe_mod.retry_leftovers(db)               # waits: a session is active
    assert runner.deleted == []
    wipe_mod._left_pods.clear()                               # leave no state for other tests
