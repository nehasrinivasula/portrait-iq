"""Preparing the RTI tools image on demand (SCRUM-123): the state the pod reports, the routes, and the
export script itself run against a fake node, so the clean-up promise (nothing left behind) is tested."""
import os
import stat
import subprocess
import textwrap
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import rti_image
from app.auth import User, get_current_user
from app.collectors import k8s
from app.config import settings
from app.db import get_db
from app.main import app
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from app.db import Base


class FakeRunner:
    def __init__(self):
        self.pods = {}      # name -> PodState
        self.created = []
        self.deleted = []

    def list_tool_pods(self):
        return [k8s.PodInfo(name=n, tool=rti_image.TOOL, job_id="adhoc", phase=s.phase, created_at=s.created_at)
                for n, s in self.pods.items()]

    def read_state(self, name):
        return self.pods.get(name)

    def create_manifest(self, *, name, tool, job_id, spec, deadline_s):
        self.created.append((name, spec, deadline_s))
        self.pods[name] = k8s.PodState("Pending", False, None, "2026-12-08T10:00:00")

    def delete(self, name, grace_period_seconds=0):
        self.deleted.append(name)
        self.pods.pop(name, None)

    def wait_gone(self, name, timeout_s):
        return name not in self.pods


@pytest.fixture
def runner(monkeypatch):
    r = FakeRunner()
    monkeypatch.setattr(k8s, "get_pod_runner", lambda: r)
    monkeypatch.setattr(settings, "rti_export_enabled", True)
    return r


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr("app.auth.is_locked", lambda *_: False)
    monkeypatch.setattr(settings, "demo_auth_username", "demo-test")
    monkeypatch.setattr(settings, "demo_auth_password", SecretStr("x" * 24))
    monkeypatch.setattr(settings, "auth_token_secret", SecretStr("s" * 32))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: User(id="eng", name="Eng", session_id="s")
    yield TestClient(app)
    app.dependency_overrides.clear()


def _only(r):
    return next(iter(r.pods.values()))


def test_it_is_off_unless_switched_on(client, monkeypatch):
    monkeypatch.setattr(settings, "rti_export_enabled", False)
    assert client.get("/api/downloads/rti-tools/status").json()["state"] == "off"
    assert client.post("/api/downloads/rti-tools/prepare").status_code == 409


def test_no_pod_means_not_prepared(client, runner):
    assert client.get("/api/downloads/rti-tools/status").json()["state"] == "none"


def test_prepare_starts_one_pod_and_a_second_click_does_not_start_another(client, runner):
    assert client.post("/api/downloads/rti-tools/prepare").json()["state"] == "preparing"
    assert client.post("/api/downloads/rti-tools/prepare").json()["state"] == "preparing"
    assert len(runner.created) == 1
    name, spec, deadline = runner.created[0]
    assert name.startswith(k8s.GRACEFUL_POD_PREFIXES)      # so every delete lets it remove the file
    c = spec["containers"][0]
    assert c["securityContext"]["capabilities"] == {"drop": ["ALL"], "add": ["SYS_CHROOT"]}
    mounts = {m["name"]: m for m in c["volumeMounts"]}
    assert mounts["node-root"]["readOnly"] is True and mounts["node-root"]["mountPath"] == "/host"
    assert "readOnly" not in mounts["tools-dir"] and mounts["tools-dir"]["mountPath"] == "/host" + settings.rti_export_path
    env = {e["name"]: e["value"] for e in c["env"]}
    assert env["REF"] == settings.rti_image
    assert deadline > settings.rti_export_timeout_seconds + settings.rti_export_keep_minutes * 60


def test_states_follow_the_pod(client, runner):
    client.post("/api/downloads/rti-tools/prepare")
    pod = _only(runner)
    state = lambda: client.get("/api/downloads/rti-tools/status").json()["state"]
    pod.phase = "Running"
    assert state() == "preparing"
    pod.ready = True
    assert state() == "ready"
    pod.phase, pod.ready = "Succeeded", False
    assert state() == "expired"
    pod.phase, pod.exit_code = "Failed", 22
    body = client.get("/api/downloads/rti-tools/status").json()
    assert body["state"] == "failed" and "free disk" in body["message"]
    pod.exit_code = 20
    assert "not on the system's node" in client.get("/api/downloads/rti-tools/status").json()["message"]


def test_a_finished_pod_is_replaced_by_a_new_prepare(client, runner):
    client.post("/api/downloads/rti-tools/prepare")
    old = next(iter(runner.pods))
    runner.pods[old].phase = "Failed"
    client.post("/api/downloads/rti-tools/prepare")
    assert old in runner.deleted and len(runner.pods) == 1 and next(iter(runner.pods)) != old


def test_no_ticket_until_the_image_is_ready(client, runner):
    assert client.post("/api/downloads/rti-tools/ticket").status_code == 409
    client.post("/api/downloads/rti-tools/prepare")
    pod = _only(runner)
    assert client.post("/api/downloads/rti-tools/ticket").status_code == 409
    pod.phase, pod.ready = "Running", True
    assert client.post("/api/downloads/rti-tools/ticket").status_code == 200


def test_remove_deletes_the_pod_and_waits_for_it(client, runner):
    client.post("/api/downloads/rti-tools/prepare")
    name = next(iter(runner.pods))
    body = client.delete("/api/downloads/rti-tools").json()
    assert body["state"] == "none" and name in runner.deleted


def test_every_delete_of_the_export_pod_is_given_time_to_remove_the_file(monkeypatch):
    seen = {}
    api = SimpleNamespace(delete_namespaced_pod=lambda name, ns, grace_period_seconds, _request_timeout: seen.update(g=grace_period_seconds))
    k8s.PodRunner("ns", core_api=api).delete("piq-rti-image-export-adhoc-ab12")
    assert seen["g"] == k8s.GRACEFUL_DELETE_SECONDS
    k8s.PodRunner("ns", core_api=api).delete("piq-netshoot-abcd1234-ab12")
    assert seen["g"] == 0


# -- the export script, run against a fake node ------------------------------------------------------------

@pytest.fixture
def node(tmp_path):
    """A fake node: H is a folder, `chroot` runs the fake `ctr`, `timeout` and `nice` just pass through."""
    host = tmp_path / "host"
    tools = host / "opt" / "tools"
    tools.mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    bin_ = tmp_path / "bin"
    bin_.mkdir()

    def tool(name, body):
        p = bin_ / name
        p.write_text("#!/bin/sh\n" + textwrap.dedent(body))
        p.chmod(p.stat().st_mode | stat.S_IEXEC)

    tool("timeout", 'shift; exec "$@"\n')
    tool("nice", 'shift 2; exec "$@"\n')
    # chroot ROOT /usr/bin/env PATH=x k3s ctr -n k8s.io images (ls -q | export FILE REF)
    tool("chroot", f"""
        root="$1"; shift 3
        case " $* " in
          *" ls "*) [ -n "$FAKE_LS_FAIL" ] && {{ echo "no socket" >&2; exit 1; }}; echo "$FAKE_IMAGES";;
          *" export "*)
            [ -n "$FAKE_EXPORT_FAIL" ] && exit 1
            if [ -n "$FAKE_EXPORT_SLOW" ]; then   # a long export: some bytes written, then it keeps going
              file="$(echo "$*" | sed 's/.*images export //; s/ .*//')"
              echo partial > "{host}$file"; exec sleep 30
            fi
            file="$(echo "$*" | sed 's/.*images export //; s/ .*//')"
            cd "{scratch}" && echo data > payload && tar -cf "{host}$file" payload;;
        esac
    """)
    return SimpleNamespace(host=host, tools=tools, scratch=scratch, bin=bin_)


def _run(node, **env):
    script = rti_image._SCRIPT.replace("H=/host", f"H={node.host}").replace("/tmp/", f"{node.scratch}/")
    e = {**os.environ, "PATH": f"{node.bin}:{os.environ['PATH']}", "TOOLS": "/opt/tools",
         "REF": "axone-umf-rtitools:router-certs", "CTR": "k3s ctr -n k8s.io", "MIN_KB": "1",
         "EXPORT_S": "60", "KEEP_S": "0", "NODE_PATH": "/usr/bin", "FAKE_IMAGES": "docker.io/library/axone-umf-rtitools:router-certs",
         **env}
    return subprocess.run(["sh", "-c", script], env=e, capture_output=True, text=True, timeout=60)


def test_script_exports_checks_marks_ready_and_cleans_up_when_the_time_is_up(node):
    r = _run(node)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (node.scratch / "ready").exists()
    assert list(node.tools.iterdir()) == []           # the keep time (0) ran out: the file is gone again


def test_script_leaves_the_file_in_place_while_it_is_being_kept(node):
    p = subprocess.Popen(["sh", "-c", rti_image._SCRIPT.replace("H=/host", f"H={node.host}").replace("/tmp/", f"{node.scratch}/")],
                         env={**os.environ, "PATH": f"{node.bin}:{os.environ['PATH']}", "TOOLS": "/opt/tools",
                              "REF": "axone-umf-rtitools:router-certs", "CTR": "k3s ctr -n k8s.io", "MIN_KB": "1",
                              "EXPORT_S": "60", "KEEP_S": "30", "NODE_PATH": "/usr/bin",
                              "FAKE_IMAGES": "axone-umf-rtitools:router-certs"})
    import time
    for _ in range(100):
        if (node.scratch / "ready").exists():
            break
        time.sleep(0.1)
    assert (node.tools / "rti-tools.tar").exists()
    assert oct((node.tools / "rti-tools.tar").stat().st_mode & 0o777) == "0o644"
    p.terminate()                                      # what a delete does
    p.wait(10)
    assert list(node.tools.iterdir()) == []


def test_stopping_it_during_the_export_stops_the_export_and_removes_the_partial_file(node):
    """A shell runs a trap only after the foreground command ends: TERM during a long export used to wait for it."""
    import signal
    import time
    script = rti_image._SCRIPT.replace("H=/host", f"H={node.host}").replace("/tmp/", f"{node.scratch}/")
    p = subprocess.Popen(["sh", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         env={**os.environ, "PATH": f"{node.bin}:{os.environ['PATH']}", "TOOLS": "/opt/tools",
                              "REF": "axone-umf-rtitools:router-certs", "CTR": "k3s ctr -n k8s.io", "MIN_KB": "1",
                              "EXPORT_S": "60", "KEEP_S": "30", "NODE_PATH": "/usr/bin", "FAKE_EXPORT_SLOW": "1",
                              "FAKE_IMAGES": "axone-umf-rtitools:router-certs"})
    part = node.tools / ".rti-tools.tar.part"
    for _ in range(100):
        if part.exists():
            break
        time.sleep(0.1)
    assert part.exists()
    started = time.monotonic()
    p.send_signal(signal.SIGTERM)
    p.wait(10)
    assert time.monotonic() - started < 5            # not the 30 s the fake export would have taken
    assert p.returncode == 143
    assert list(node.tools.iterdir()) == []


@pytest.mark.parametrize("env, code", [
    ({"FAKE_IMAGES": "something-else:latest"}, 20),
    ({"FAKE_LS_FAIL": "1"}, 21),
    ({"MIN_KB": str(10**12)}, 22),
    ({"FAKE_EXPORT_FAIL": "1"}, 23),
])
def test_script_failures_have_their_own_exit_code_and_leave_nothing(node, env, code):
    (node.tools / "rti-tools.tar").write_text("stale")   # a file left by a crashed earlier one
    r = _run(node, **env)
    assert r.returncode == code, r.stdout + r.stderr
    assert list(node.tools.iterdir()) == []


# -- removing it once it has been downloaded ---------------------------------------------------------------

@pytest.mark.parametrize("status_code, completion, rng, whole", [
    ("200", "OK", "", True),
    ("200", "", "", False),                              # connection dropped part way
    ("206", "OK", "bytes 100-9999/10000", True),         # a resumed download that reached the end
    ("206", "OK", "bytes 0-4999/10000", False),          # a range that stopped early
    ("206", "", "bytes 100-9999/10000", False),
    ("206", "OK", "garbage", False),
    ("403", "OK", "", False),
])
def test_only_a_finished_delivery_of_the_end_of_the_file_counts(status_code, completion, rng, whole):
    from app import downloads
    assert downloads._whole_file_sent(status_code, completion, rng) is whole


@pytest.mark.parametrize("method", ["HEAD", "POST", ""])
def test_only_a_get_counts_as_a_download(method):
    from app import downloads
    assert downloads._whole_file_sent("200", "OK", "", method) is False


def _done(client, runner, uri, **h):
    headers = {"X-Original-URI": uri, "X-Completion": "OK", "X-Status": "200", "X-Method": "GET", **h}
    return client.get("/api/downloads/done", headers=headers)


def test_a_finished_download_removes_the_prepared_image(client, runner, monkeypatch):
    import threading
    client.post("/api/downloads/rti-tools/prepare")
    pod = _only(runner)
    pod.phase, pod.ready = "Running", True
    url = client.post("/api/downloads/rti-tools/ticket").json()["url"]
    ran = threading.Event()
    real = rti_image.remove_quietly
    monkeypatch.setattr(rti_image, "remove_quietly", lambda: (real(), ran.set()))
    assert _done(client, runner, url).status_code == 204
    assert ran.wait(5) and runner.pods == {}


def test_an_unfinished_or_unticketed_download_removes_nothing(client, runner):
    client.post("/api/downloads/rti-tools/prepare")
    pod = _only(runner)
    pod.phase, pod.ready = "Running", True
    url = client.post("/api/downloads/rti-tools/ticket").json()["url"]
    assert _done(client, runner, url, **{"X-Completion": ""}).status_code == 204
    assert _done(client, runner, url, **{"X-Method": "HEAD"}).status_code == 204     # curl -I, a link scanner
    assert _done(client, runner, "/downloads/rti-tools.tar?t=forged").status_code == 204
    assert _done(client, runner, "/downloads/rti-tools.tar").status_code == 204
    assert len(runner.pods) == 1 and runner.deleted == []
