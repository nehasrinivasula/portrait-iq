"""Building a CMS snap writes to a live GE service: it is off by default, capped, audited and followed to the end."""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.auth import User, get_current_user
from app.config import settings
from app.db import get_db
from app.main import app
from app.models import AuditLogEntry
from app.sources.base import SourceError


class FakeCms:
    """Stands in for CmsClient: records what it was asked to build."""
    generated: list[tuple[datetime, datetime]] = []
    earliest_value: datetime | None = datetime(2026, 9, 28, 17, 28, 19)
    fail_generate: str | None = None

    def __init__(self, base_url, *, timeout=60, transport=None):
        self.base_url = base_url

    snaps: list[str] = ["old.zip"]
    deleted: list[str] = []
    fail_delete: set[str] = set()

    def list_snaps(self):
        return list(self.snaps)

    def delete(self, name):
        if name in self.fail_delete:
            raise SourceError("The CMS snap could not be deleted (HTTPStatusError).")
        self.deleted.append(name)
        self.snaps.remove(name)

    def earliest(self):
        return self.earliest_value

    def generate(self, start, end):
        if self.fail_generate:
            raise SourceError(self.fail_generate)
        self.generated.append((start, end))
        return "SerialUnknown_x_x_x_22-37-54.zip"

    def wait_for(self, name, *, timeout_s, poll_s=5, sleep=None, on_wait=None):
        if on_wait:
            on_wait(5)


@pytest.fixture
def client(engine, staging, monkeypatch, tmp_path):
    Session = sessionmaker(bind=engine)

    def _db():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(settings, "cms_left_snaps_file", str(tmp_path / "left.json"))
    FakeCms.generated, FakeCms.fail_generate = [], None
    FakeCms.snaps, FakeCms.deleted, FakeCms.fail_delete = ["old.zip"], [], set()
    monkeypatch.setattr("app.sources.routes.CmsClient", FakeCms)
    monkeypatch.setattr("app.sources.cms_client.CmsClient", FakeCms)
    monkeypatch.setattr(settings, "cms_base_url", "http://cms")
    monkeypatch.setattr(settings, "cms_generate_enabled", True)
    monkeypatch.setattr(settings, "cms_generate_max_window_minutes", 30)
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = lambda: User("tester", "Tester", "test-session")
    monkeypatch.setattr("app.auth.is_locked", lambda *_: False)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _window(minutes=5, ago_minutes=60):
    end = datetime.utcnow().replace(microsecond=0) - timedelta(minutes=ago_minutes)
    return {"since": (end - timedelta(minutes=minutes)).isoformat(), "until": end.isoformat()}


def test_status_reports_a_reachable_cms(client):
    body = client.get("/api/sources/cms/status").json()
    assert body["configured"] and body["generate_enabled"] and body["reachable"]
    assert body["snaps"] == ["old.zip"] and body["earliest"].startswith("2026-09-28")
    assert body["max_window_minutes"] == 30


def test_status_when_not_configured_does_not_call_the_cms(client, monkeypatch):
    monkeypatch.setattr(settings, "cms_base_url", None)
    body = client.get("/api/sources/cms/status").json()
    assert body["configured"] is False and body["reachable"] is None


def test_status_reports_a_cms_that_cannot_be_reached(client, monkeypatch):
    def boom(self): raise SourceError("The CMS snap list could not be read (ConnectError).")
    monkeypatch.setattr(FakeCms, "list_snaps", boom)
    body = client.get("/api/sources/cms/status").json()
    assert body["reachable"] is False and "could not be read" in body["problem"]


def test_generate_is_off_unless_enabled(client, monkeypatch):
    monkeypatch.setattr(settings, "cms_generate_enabled", False)
    r = client.post("/api/sources/cms/generate", json=_window())
    assert r.status_code == 409 and "CMS_GENERATE_ENABLED" in r.json()["detail"]
    assert FakeCms.generated == []


def test_generate_needs_the_cms_to_be_set_up(client, monkeypatch):
    monkeypatch.setattr(settings, "cms_base_url", None)
    assert client.post("/api/sources/cms/generate", json=_window()).status_code == 409


def test_generate_builds_waits_and_audits(client, engine):
    r = client.post("/api/sources/cms/generate", json=_window())
    assert r.status_code == 202, r.text
    task = r.json()
    assert task["kind"] == "cms_generate" and task["status"] == "done"
    assert task["result"]["filename"] == "SerialUnknown_x_x_x_22-37-54.zip"
    assert len(FakeCms.generated) == 1
    start, end = FakeCms.generated[0]
    assert end - start == timedelta(minutes=5)
    actions = [a.action for a in sessionmaker(bind=engine)().query(AuditLogEntry).all()]
    assert "cms_snap_generate_request" in actions and "cms_snap_generated" in actions


def test_generate_sends_utc_for_a_zoned_time(client):
    end = datetime.utcnow().replace(microsecond=0) - timedelta(hours=2)
    r = client.post("/api/sources/cms/generate", json={
        "since": (end - timedelta(minutes=5)).isoformat() + "+02:00", "until": end.isoformat() + "+02:00"})
    assert r.status_code == 202, r.text
    start, finish = FakeCms.generated[0]
    assert finish == end - timedelta(hours=2)        # 02:00 ahead of UTC becomes two hours earlier


@pytest.mark.parametrize("make, detail", [
    (lambda w: {"since": w["until"], "until": w["since"]}, "after the start"),
    (lambda w: _window(minutes=31), "at most 30 minutes"),
    (lambda w: {"since": (datetime.utcnow() + timedelta(hours=1)).isoformat(),
                "until": (datetime.utcnow() + timedelta(hours=1, minutes=5)).isoformat()}, "future"),
    (lambda w: {"since": "2026-01-01T00:00:00", "until": "2026-01-01T00:05:00"}, "no logs before"),
])
def test_generate_rejects_a_bad_window_without_calling_the_cms(client, make, detail):
    r = client.post("/api/sources/cms/generate", json=make(_window()))
    assert r.status_code == 422 and detail in r.json()["detail"], r.text
    assert FakeCms.generated == []


def test_a_cms_refusal_fails_the_task_with_its_message(client):
    FakeCms.fail_generate = "The CMS did not accept the snap request (HTTPStatusError)."
    task = client.post("/api/sources/cms/generate", json=_window()).json()
    assert task["status"] == "failed" and "did not accept" in task["error"]


def _audit_actions(client):
    return [a["action"] for a in client.get("/api/audit").json()["items"]]


def test_the_cms_actions_show_on_the_audit_page(client):
    client.post("/api/sources/cms/generate", json=_window())
    actions = _audit_actions(client)
    assert "cms_snap_generate_request" in actions and "cms_snap_generated" in actions


def test_a_refused_request_is_audited_too(client, monkeypatch):
    assert client.post("/api/sources/cms/generate", json=_window(minutes=31)).status_code == 422
    monkeypatch.setattr(settings, "cms_generate_enabled", False)
    assert client.post("/api/sources/cms/generate", json=_window()).status_code == 409
    assert _audit_actions(client).count("cms_snap_request_refused") == 2


def test_a_cms_that_cannot_give_its_start_date_is_a_502_and_audited(client, monkeypatch):
    def boom(self): raise SourceError("The CMS earliest log date could not be read (ConnectError).")
    monkeypatch.setattr(FakeCms, "earliest", boom)
    assert client.post("/api/sources/cms/generate", json=_window()).status_code == 502
    assert "cms_snap_request_refused" in _audit_actions(client)


def test_the_same_window_twice_is_one_task_but_another_window_is_its_own(client, engine):
    from app.tasks import service as tasks
    w = _window()
    db = sessionmaker(bind=engine)()
    scope = f"cms:{datetime.fromisoformat(w['since']).isoformat()}|{datetime.fromisoformat(w['until']).isoformat()}"
    running, _ = tasks.create_task(db, kind="cms_generate", actor="tester", session_id=None, params={}, scope=scope)
    same = client.post("/api/sources/cms/generate", json=w).json()
    assert same["id"] == running.id and FakeCms.generated == []     # the running one is returned, nothing new started
    other = client.post("/api/sources/cms/generate", json=_window(ago_minutes=120)).json()
    assert other["id"] != running.id and other["status"] == "done" and len(FakeCms.generated) == 1


# --- cleanup: delete every snap this app built that is still on the CMS ----------------------------------------

def test_status_lists_the_snaps_this_app_built(client):
    assert client.get("/api/sources/cms/status").json()["built_snaps"] == []
    FakeCms.snaps.append("SerialUnknown_x_x_x_22-37-54.zip")      # the name the fake generate returns
    client.post("/api/sources/cms/generate", json=_window())
    body = client.get("/api/sources/cms/status").json()
    assert body["built_snaps"] == ["SerialUnknown_x_x_x_22-37-54.zip"] and "old.zip" in body["snaps"]


def test_cleanup_deletes_only_the_snaps_this_app_built(client):
    FakeCms.snaps.append("SerialUnknown_x_x_x_22-37-54.zip")
    client.post("/api/sources/cms/generate", json=_window())
    FakeCms.snaps.append("someone-elses.zip")
    r = client.post("/api/sources/cms/cleanup")
    assert r.status_code == 200 and r.json() == {"deleted": ["SerialUnknown_x_x_x_22-37-54.zip"], "failed": [], "problem": None}
    assert FakeCms.snaps == ["old.zip", "someone-elses.zip"]
    actions = _audit_actions(client)
    assert "cms_snap_deleted" in actions


def test_cleanup_with_nothing_to_delete_does_nothing(client):
    assert client.post("/api/sources/cms/cleanup").json() == {"deleted": [], "failed": [], "problem": None}
    assert FakeCms.deleted == []


def test_cleanup_reports_a_failed_delete_and_audits_it(client):
    FakeCms.snaps.append("SerialUnknown_x_x_x_22-37-54.zip")
    client.post("/api/sources/cms/generate", json=_window())
    FakeCms.fail_delete = {"SerialUnknown_x_x_x_22-37-54.zip"}
    body = client.post("/api/sources/cms/cleanup").json()
    assert body["deleted"] == [] and body["failed"] == ["SerialUnknown_x_x_x_22-37-54.zip"] and "could not be deleted" in body["problem"]
    assert "cms_snap_delete_failed" in _audit_actions(client)


def test_cleanup_is_off_unless_enabled_and_the_refusal_is_audited(client, monkeypatch):
    monkeypatch.setattr(settings, "cms_generate_enabled", False)
    r = client.post("/api/sources/cms/cleanup")
    assert r.status_code == 409 and "CMS_GENERATE_ENABLED" in r.json()["detail"]
    assert "cms_snap_request_refused" in _audit_actions(client)
    monkeypatch.setattr(settings, "cms_base_url", None)
    assert client.post("/api/sources/cms/cleanup").status_code == 409


def test_cleanup_when_the_cms_cannot_be_listed_is_a_502(client, monkeypatch):
    def boom(self): raise SourceError("The CMS snap list could not be read (ConnectError).")
    monkeypatch.setattr(FakeCms, "list_snaps", boom)
    assert client.post("/api/sources/cms/cleanup").status_code == 502


# --- sign-out: the snap record is wiped with the session, so the sign-out dialog must offer the delete first ----

def test_a_built_snap_is_still_found_after_a_wipe(client, engine):
    """A wipe (sign-out, or the idle sweeper with no dialog) removes the task records, but the names of snaps this
    app built are kept, so the cleanup can still delete them and nothing is orphaned on the CMS."""
    from app.cleanup import wipe
    FakeCms.snaps.append("SerialUnknown_x_x_x_22-37-54.zip")
    client.post("/api/sources/cms/generate", json=_window())
    assert client.get("/api/sources/cms/status").json()["built_snaps"] == ["SerialUnknown_x_x_x_22-37-54.zip"]
    db = sessionmaker(bind=engine)()
    wipe.wipe(db)                       # what sign-out does once nothing is running
    db.close()
    assert FakeCms.snaps == ["old.zip", "SerialUnknown_x_x_x_22-37-54.zip"]     # still on the CMS ...
    assert client.get("/api/sources/cms/status").json()["built_snaps"] == ["SerialUnknown_x_x_x_22-37-54.zip"]
    assert client.post("/api/sources/cms/cleanup").json()["deleted"] == ["SerialUnknown_x_x_x_22-37-54.zip"]
    assert FakeCms.snaps == ["old.zip"]
    assert client.get("/api/sources/cms/status").json()["built_snaps"] == []    # deleted: no longer remembered


def test_the_idle_sweeper_wipe_keeps_the_snap_names_too(client, engine):
    from app.cleanup import wipe
    from app.models import SessionActivity
    FakeCms.snaps.append("SerialUnknown_x_x_x_22-37-54.zip")
    client.post("/api/sources/cms/generate", json=_window())
    db = sessionmaker(bind=engine)()
    db.add(SessionActivity(session_id="s1", user_id="tester", last_active_at=0.0)); db.commit()
    assert wipe.wipe_if_session_over(db) is True       # every session idle: wiped with no dialog
    db.close()
    assert client.get("/api/sources/cms/status").json()["built_snaps"] == ["SerialUnknown_x_x_x_22-37-54.zip"]


def test_choosing_delete_at_sign_out_removes_the_snap_before_the_wipe(client, engine):
    from app.cleanup import wipe
    FakeCms.snaps.append("SerialUnknown_x_x_x_22-37-54.zip")
    client.post("/api/sources/cms/generate", json=_window())
    assert client.post("/api/sources/cms/cleanup").json()["deleted"] == ["SerialUnknown_x_x_x_22-37-54.zip"]
    db = sessionmaker(bind=engine)()
    wipe.wipe(db)
    db.close()
    assert FakeCms.snaps == ["old.zip"]


def test_the_kept_names_survive_a_backend_restart(client, engine):
    """The names are in a file, not in memory: a restart between the wipe and the cleanup does not lose them."""
    import importlib
    from app.cleanup import wipe
    from app.sources import cms_snaps
    FakeCms.snaps.append("SerialUnknown_x_x_x_22-37-54.zip")
    client.post("/api/sources/cms/generate", json=_window())
    db = sessionmaker(bind=engine)()
    wipe.wipe(db)
    db.close()
    importlib.reload(cms_snaps)          # a new process: nothing held in memory
    assert cms_snaps._read_remembered() == {"SerialUnknown_x_x_x_22-37-54.zip"}
    assert "SerialUnknown_x_x_x_22-37-54.zip" in client.get("/api/sources/cms/status").json()["built_snaps"]
    client.post("/api/sources/cms/cleanup")
    assert cms_snaps._read_remembered() == set()      # deleted: the file no longer lists it


def test_the_names_file_holds_file_names_only(client, engine):
    import json
    from app.cleanup import wipe
    FakeCms.snaps.append("SerialUnknown_x_x_x_22-37-54.zip")
    client.post("/api/sources/cms/generate", json=_window())
    db = sessionmaker(bind=engine)()
    wipe.wipe(db)
    db.close()
    assert json.loads(open(settings.cms_left_snaps_file).read()) == ["SerialUnknown_x_x_x_22-37-54.zip"]


# --- the laptop's clock can be ahead of the server's ------------------------------------------------------------

def test_an_end_a_little_ahead_of_the_server_clock_is_pulled_back_to_now(client):
    """The lab node's clock was 2 minutes behind the laptop's, so "now" on the page looked like the future."""
    end = datetime.utcnow().replace(microsecond=0) + timedelta(minutes=2)
    r = client.post("/api/sources/cms/generate", json={
        "since": (end - timedelta(minutes=10)).isoformat(), "until": end.isoformat()})
    assert r.status_code == 202, r.text
    start, finish = FakeCms.generated[0]
    assert finish <= datetime.utcnow() and finish > datetime.utcnow() - timedelta(minutes=1)   # pulled back to now
    assert start == end - timedelta(minutes=10)                                                # the start is left alone


def test_an_end_well_into_the_future_is_still_refused(client):
    end = datetime.utcnow() + timedelta(minutes=10)
    r = client.post("/api/sources/cms/generate", json={
        "since": (end - timedelta(minutes=5)).isoformat(), "until": end.isoformat()})
    assert r.status_code == 422 and "future" in r.json()["detail"]
    assert FakeCms.generated == []


def test_the_skew_allowance_is_a_setting(client, monkeypatch):
    monkeypatch.setattr(settings, "cms_generate_clock_skew_seconds", 0)
    end = datetime.utcnow().replace(microsecond=0) + timedelta(minutes=2)
    r = client.post("/api/sources/cms/generate", json={
        "since": (end - timedelta(minutes=5)).isoformat(), "until": end.isoformat()})
    assert r.status_code == 422 and "future" in r.json()["detail"]


def test_a_refusal_after_the_end_was_pulled_back_logs_both_ends(client, engine):
    end = datetime.utcnow().replace(microsecond=0) + timedelta(minutes=2)
    r = client.post("/api/sources/cms/generate", json={
        "since": (end - timedelta(minutes=90)).isoformat(), "until": end.isoformat()})
    assert r.status_code == 422
    from app.models import AuditLogEntry
    db = sessionmaker(bind=engine)()
    detail = db.query(AuditLogEntry).filter_by(action="cms_snap_request_refused").one().detail
    db.close()
    assert f"to {end.isoformat()}" in detail and "sent_end=" in detail
