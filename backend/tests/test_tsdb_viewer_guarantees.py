"""SCRUM-131 review fixes: the viewer follows the login session, and pod cleanup fails closed."""
import secrets
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import sessionmaker

from app import auth
from app.collectors.base import PluginError
from app.config import settings
from app.db import get_db
from app.main import app
from app.viewer import routes, tsdb_viewer
from app.viewer.tsdb_viewer import ViewerHandle

HANDLE = ViewerHandle(job_id="job1", pod="p", pod_ip="10.0.0.9", from_ms=1, to_ms=2)


@pytest.fixture()
def env(engine, monkeypatch):
    creds = {"username": f"demo-{secrets.token_hex(4)}", "password": secrets.token_urlsafe(24)}
    monkeypatch.setattr(settings, "demo_auth_username", creds["username"])
    monkeypatch.setattr(settings, "demo_auth_password", SecretStr(creds["password"]))
    monkeypatch.setattr(settings, "auth_token_secret", SecretStr(secrets.token_urlsafe(32)))
    monkeypatch.setattr(settings, "auth_token_ttl_seconds", 3600)
    Session = sessionmaker(bind=engine)

    def override_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_db
    monkeypatch.setattr(tsdb_viewer, "start", lambda job_id: HANDLE)
    monkeypatch.setattr(tsdb_viewer, "current", lambda: HANDLE)

    class FakeAsyncClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def request(self, method, url, **k):
            return SimpleNamespace(content=b"grafana", status_code=200, headers={"content-type": "text/plain"})

    monkeypatch.setattr(routes.httpx, "AsyncClient", FakeAsyncClient)
    client = TestClient(app)
    token = client.post("/api/auth/login", json=creds).json()["access_token"]
    yield client, {"Authorization": f"Bearer {token}"}
    app.dependency_overrides.pop(get_db, None)


def _start(client, headers) -> str:
    r = client.post("/api/tsdb-viewer/start/job1", headers=headers)
    assert r.status_code == 200
    return r.cookies.get("tsdb_view") or client.cookies.get("tsdb_view")


def test_viewer_cookie_works_while_the_session_is_valid(env):
    client, h = env
    cookie = _start(client, h)
    assert client.get("/api/tsdb-view/job1/", cookies={"tsdb_view": cookie}).status_code == 200


def test_viewer_is_denied_after_sign_out_and_the_cookie_is_cleared(env):
    client, h = env
    cookie = _start(client, h)
    out = client.post("/api/auth/logout", headers=h)
    assert out.status_code == 204
    assert "tsdb_view=" in out.headers.get("set-cookie", "")        # cleared in the browser
    # Even a browser that kept the cookie is refused: the login session is over.
    client.cookies.clear()
    assert client.get("/api/tsdb-view/job1/", cookies={"tsdb_view": cookie}).status_code == 403


def test_viewer_is_denied_once_the_session_goes_idle(env, monkeypatch):
    client, h = env
    cookie = _start(client, h)
    real = auth.time.time
    monkeypatch.setattr(auth.time, "time", lambda: real() + settings.session_idle_timeout_seconds + 5)
    client.cookies.clear()
    assert client.get("/api/tsdb-view/job1/", cookies={"tsdb_view": cookie}).status_code == 403


def test_a_cookie_without_a_session_is_not_honoured(env):
    client, _ = env
    legacy = routes._make_cookie("job1", auth.User(id="u", name="u", session_id=None))
    client.cookies.clear()
    assert client.get("/api/tsdb-view/job1/", cookies={"tsdb_view": legacy}).status_code == 403


# -- pod cleanup fails closed --------------------------------------------------

class Runner:
    def __init__(self, pods=("old",), list_error=False, delete_error=False, gone=True):
        self.pods = list(pods)
        self.list_error, self.delete_error, self.gone = list_error, delete_error, gone
        self.deleted, self.created = [], []

    def list_tool_pods(self):
        if self.list_error:
            raise PluginError("api down")
        return [SimpleNamespace(name=n, tool="tsdb-viewer") for n in self.pods]

    def delete(self, name, *a, **k):
        if self.delete_error:
            raise PluginError("delete refused")
        self.deleted.append(name)

    def wait_gone(self, name, timeout):
        return self.gone

    def create_manifest(self, **k):
        self.created.append(k["name"])


@pytest.fixture()
def lifecycle(monkeypatch):
    monkeypatch.setattr(tsdb_viewer, "is_enabled", lambda: True)
    monkeypatch.setattr(tsdb_viewer, "_find_archive", lambda job: "archive")
    monkeypatch.setattr(tsdb_viewer, "_active", HANDLE)

    def use(runner):
        monkeypatch.setattr(tsdb_viewer.k8s, "get_pod_runner", lambda: runner)
        return runner
    return use


@pytest.mark.parametrize("kw", [{"list_error": True}, {"delete_error": True}, {"gone": False}])
def test_start_does_not_launch_a_second_viewer_when_the_old_one_cannot_be_removed(lifecycle, kw):
    runner = lifecycle(Runner(**kw))
    with pytest.raises(PluginError):
        tsdb_viewer.start("job2")
    assert runner.created == []                 # no replacement pod
    assert tsdb_viewer._active is HANDLE        # the running viewer is still tracked


@pytest.mark.parametrize("kw", [{"list_error": True}, {"delete_error": True}, {"gone": False}])
def test_stop_reports_failure_and_keeps_the_handle(lifecycle, kw):
    lifecycle(Runner(**kw))
    with pytest.raises(PluginError):
        tsdb_viewer.stop()
    assert tsdb_viewer._active is HANDLE


def test_stop_clears_the_handle_when_the_pod_is_gone(lifecycle):
    runner = lifecycle(Runner())
    tsdb_viewer.stop()
    assert runner.deleted == ["old"] and tsdb_viewer._active is None


def test_stop_route_reports_the_failure_instead_of_success(lifecycle, env):
    client, h = env
    lifecycle(Runner(gone=False))
    r = client.post("/api/tsdb-viewer/stop", headers=h)
    assert r.status_code == 502 and "still shutting down" in r.json()["detail"]
