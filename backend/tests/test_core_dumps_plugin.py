"""
Core dump files (collectors/core_dumps.py). The cluster, the reader pods and the
copy inside them are faked: the FakeRunner's exec() copies files from a fake
node folder into the output folder and prints the same listing the real script
prints. No real node, pod or kubectl is touched.
"""
import json
import shutil
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from kubernetes.client.exceptions import ApiException

from app.collectors import k8s
from app.collectors.base import PluginConfigError, PluginError, ResourceLimits
from app.collectors.core_dumps import (
    CoreDumpsCollector,
    container_sources,
    parse_listing,
    safe_name,
)
from app.config import settings

LIMITS = ResourceLimits(cpu_pct=50, mem_mb=512, max_output_mb=2048)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "core_dumps_enabled", True)
    monkeypatch.setattr(settings, "core_dumps_host_path", "/var/crash")
    monkeypatch.setattr(settings, "core_dumps_container_path", "/var/corefiles")
    monkeypatch.setattr(settings, "core_dumps_kubelet_root", "/var/lib/kubelet")
    monkeypatch.setattr(settings, "core_dumps_max_file_mb", 1)
    monkeypatch.setattr(settings, "core_dumps_max_total_mb", 100)
    monkeypatch.setattr(settings, "k8s_diagnostics_namespaces", "portrait-iq,pm")


# --- fake cluster -------------------------------------------------------------

def mount(name, path, sub_path=None):
    return NS(name=name, mount_path=path, sub_path=sub_path)


def pod(name, *, node="node-a", uid="uid-1", phase="Running", containers=(), volumes=()):
    return NS(metadata=NS(name=name, uid=uid), status=NS(phase=phase),
              spec=NS(node_name=node, containers=list(containers), volumes=list(volumes)))


def container(name, *mounts, env=None):
    return NS(name=name, volume_mounts=list(mounts), env=env)


def host_vol(name, path):
    return NS(name=name, host_path=NS(path=path), empty_dir=None)


def empty_vol(name):
    return NS(name=name, host_path=None, empty_dir=NS())


def pvc_vol(name):
    return NS(name=name, host_path=None, empty_dir=None, persistent_volume_claim=NS(claim_name="x"))


VIEW_POD = pod("view-pod-7f9", uid="uid-view",
               containers=[container("view", mount("cores", "/var/corefiles")),
                           container("sidecar", mount("logs", "/var/log"))],
               volumes=[empty_vol("cores"), empty_vol("logs")])
SOURCE_POD = pod("source-pod-1", uid="uid-src",
                 containers=[container("source", mount("hostcores", "/var/corefiles", sub_path="source"))],
                 volumes=[host_vol("hostcores", "/data/cores")])


class FakeApi:
    def __init__(self, pods_by_ns, nodes=("node-a",), forbidden=()):
        self.pods_by_ns, self.nodes, self.forbidden = pods_by_ns, nodes, set(forbidden)
        self.calls = []

    def list_node(self, **kw):
        self.calls.append(("list_node", None))
        return NS(items=[NS(metadata=NS(name=n)) for n in self.nodes])

    def list_namespaced_pod(self, ns, **kw):
        self.calls.append(("list_namespaced_pod", ns))
        if ns in self.forbidden:
            raise ApiException(status=403)
        return NS(items=self.pods_by_ns.get(ns, []))


class FakeRunner:
    """The node's folders are real folders under `node_root`: <node_root>/<node>/<host path>.
    exec() imitates the copy script against the pod's /src mounts."""
    def __init__(self, api, node_root: Path, *, exit_code=0, fail_start=False):
        self.api, self.node_root, self.exit_code, self.fail_start = api, node_root, exit_code, fail_start
        self.created, self.deleted, self.scripts = [], [], []

    def create(self, **kw):
        self.created.append(kw)

    def wait_running(self, name, timeout_s):
        if self.fail_start:
            raise PluginError("pod stuck in ContainerCreating")
        # Like the kubelet with hostPath type Directory: a missing folder keeps the pod from starting.
        kw = next(c for c in self.created if c["name"] == name)
        node = kw["node_name"] or "default"
        for v in kw["extra_volumes"]:
            if "hostPath" in v and not (self.node_root / node / v["hostPath"]["path"].lstrip("/")).is_dir():
                raise PluginError(f"pod stuck in ContainerCreating: {v['name']} is not a directory")
        return ""

    def exec(self, name, argv, timeout_s):
        kw = next(c for c in self.created if c["name"] == name)
        script = argv[2]
        self.scripts.append(script)
        out = Path(script.split("OUT=", 1)[1].split("\n", 1)[0].strip("'"))
        maxf = int(script.split("MAXF=", 1)[1].split("\n", 1)[0])
        left = int(script.split("LEFT=", 1)[1].split("\n", 1)[0])
        vols = {v["name"]: v for v in kw["extra_volumes"]}
        lines = []
        node = kw["node_name"] or "default"
        entries = []
        for m in kw["extra_mounts"]:
            if not m["mountPath"].startswith("/src/"):
                continue
            rel_root = m["mountPath"][len("/src/"):]
            src = self.node_root / node / vols[m["name"]]["hostPath"]["path"].lstrip("/")
            if not src.is_dir():
                continue
            for f in sorted(p for p in src.rglob("*") if p.is_file() and not p.is_symlink()):
                entries.append((f, f"{rel_root}/{f.relative_to(src).as_posix()}"))
        for f, rel in sorted(entries, key=lambda e: e[1]):
            size = f.stat().st_size
            if size > maxf:
                lines.append(f"skip\tover_file_cap\t{size}\t0\t{rel}")
                continue
            if size > left:
                lines.append(f"skip\tover_total_cap\t{size}\t0\t{rel}")
                continue
            dest = out / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, dest)
            left -= size
            lines.append(f"copied\t-\t{size}\t1700000000\t{rel}")
        if self.exit_code == 0:
            lines.append("__END__")
        return k8s.ExecResult(self.exit_code, "\n".join(lines) + "\n", "")

    def delete(self, name):
        self.deleted.append(name)


def node_file(root: Path, node: str, path: str, data: bytes) -> Path:
    p = root / node / path.lstrip("/")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def collector(tmp_path, runner, reason="Ticket 42: view pod crashed") -> CoreDumpsCollector:
    c = CoreDumpsCollector(LIMITS)
    c._make_runner = lambda: runner
    c.configure({"reason": reason})
    out = tmp_path / "job" / "core_dumps"
    out.mkdir(parents=True)
    c.bind_job("job-1", out)
    return c


@pytest.fixture
def cluster(tmp_path):
    root = tmp_path / "nodes"
    node_file(root, "node-a", "/var/crash/_usr_bin_portrait.0.crash", b"ProblemType: Crash\nExecutablePath: /usr/bin/x\n")
    node_file(root, "node-a", "/var/crash/127.0.0.1-2026-11-30/vmcore-dmesg.txt", b"kernel panic\n")
    node_file(root, "node-a", "/var/lib/kubelet/pods/uid-view/volumes/kubernetes.io~empty-dir/cores/core.view.123",
              b"\x7fELF view core")
    node_file(root, "node-a", "/data/cores/source/core.source.9", b"\x7fELF source core")
    api = FakeApi({"pm": [VIEW_POD, SOURCE_POD], "portrait-iq": []})
    return root, api


# --- options and audit ------------------------------------------------------------

def test_off_unless_enabled(monkeypatch):
    monkeypatch.setattr(settings, "core_dumps_enabled", False)
    with pytest.raises(PluginConfigError, match="CORE_DUMPS_ENABLED"):
        CoreDumpsCollector(LIMITS).configure({"reason": "x"})


@pytest.mark.parametrize("options,match", [
    ({}, "give a reason"), ({"reason": "   "}, "give a reason"), ({"reason": 5}, "must be text"),
    ({"reason": "x" * 501}, "500 characters"), ({"reason": "x", "path": "/etc"}, "unexpected options"),
])
def test_needs_a_reason_and_nothing_else(enabled, options, match):
    with pytest.raises(PluginConfigError, match=match):
        CoreDumpsCollector(LIMITS).configure(options)


def test_reason_is_audited_and_redacted(enabled):
    c = CoreDumpsCollector(LIMITS)
    c.configure({"reason": "  crash on bed 4, password=abcdef123456  "})
    fields = c.audit_fields()
    assert fields["core_dumps_reason"].startswith("crash on bed 4")
    assert "abcdef123456" not in fields["core_dumps_reason"]
    assert fields["core_dumps_host_path"] == "/var/crash"


def test_registered():
    from app.collectors.registry import registry
    assert "core_dumps" in registry.names()


# --- finding the folders behind /var/corefiles ---------------------------------------

def test_finds_emptydir_and_hostpath_folders(enabled):
    found = container_sources([VIEW_POD, SOURCE_POD], "pm", "/var/corefiles")
    paths = {(s.pod, s.container): s for s in found.sources}
    assert set(paths) == {("view-pod-7f9", "view"), ("source-pod-1", "source")}
    assert paths["view-pod-7f9", "view"].host_path == \
        "/var/lib/kubelet/pods/uid-view/volumes/kubernetes.io~empty-dir/cores"
    assert paths["source-pod-1", "source"].host_path == "/data/cores/source"      # subPath kept
    assert paths["view-pod-7f9", "view"].rel == "pods/pm/view-pod-7f9/view"
    assert found.notes == []                       # the sidecar has no /var/corefiles: nothing to say


def test_a_mount_above_the_folder_is_followed(enabled):
    p = pod("p", containers=[container("c", mount("var", "/var"))], volumes=[host_vol("var", "/host/var")])
    assert container_sources([p], "pm", "/var/corefiles").sources[0].host_path == "/host/var/corefiles"


def test_unreadable_volumes_are_noted_not_collected(enabled):
    pv = pod("db-0", containers=[container("db", mount("data", "/var/corefiles"))], volumes=[pvc_vol("data")])
    pending = pod("new", node=None, containers=[container("c", mount("v", "/var/corefiles"))],
                  volumes=[empty_vol("v")])
    stopped = pod("old", phase="Succeeded", containers=[container("c", mount("v", "/var/corefiles"))],
                  volumes=[empty_vol("v")])
    found = container_sources([pv, pending, stopped], "pm", "/var/corefiles")
    assert found.sources == []
    assert any("pm/db-0/db" in n and "not a hostPath or emptyDir" in n for n in found.notes)
    assert any("pm/new/c" in n and "not on a node" in n for n in found.notes)


def test_a_subpath_cannot_climb_out(enabled):
    p = pod("p", containers=[container("c", mount("v", "/var/corefiles", sub_path="../../etc"))],
            volumes=[host_vol("v", "/data/cores")])
    found = container_sources([p], "pm", "/var/corefiles")
    assert found.sources == [] and "not usable" in found.notes[0]


@pytest.mark.parametrize("raw,clean", [("view-pod-7f9", "view-pod-7f9"), ("a/b", "a_b"), ("..", "unnamed"),
                                       ("", "unnamed"), ("x y", "x_y")])
def test_safe_names(raw, clean):
    assert safe_name(raw) == clean


def test_listing_ignores_odd_lines_and_paths_that_climb():
    entries, done = parse_listing(
        "copied\t-\t10\t1\thost/var-crash/a\nnoise\nskip\tover_file_cap\t9\t1\tpods/pm/p/c/core\n"
        "copied\t-\t5\t1\t../../etc/passwd\ncopied\t-\tx\t1\tbad\n__END__\n")
    assert [e["path"] for e in entries] == ["host/var-crash/a", "pods/pm/p/c/core"]
    assert done


# --- a run -----------------------------------------------------------------------------

def test_collects_host_and_container_files_labelled_by_source(tmp_path, enabled, cluster):
    root, api = cluster
    runner = FakeRunner(api, root)
    c = collector(tmp_path, runner)
    result = c.run("192.0.2.3")
    out = c.output_dir

    expected = {
        "node-a/host/var-crash/_usr_bin_portrait.0.crash",
        "node-a/host/var-crash/127.0.0.1-2026-11-30/vmcore-dmesg.txt",
        "node-a/pods/pm/view-pod-7f9/view/core.view.123",
        "node-a/pods/pm/source-pod-1/source/core.source.9",
    }
    got = {Path(p).relative_to(out).as_posix() for p in result.artifact_paths}
    assert got == expected | {"core_dumps.json"}
    assert (out / "node-a/pods/pm/view-pod-7f9/view/core.view.123").read_bytes() == b"\x7fELF view core"

    manifest = json.loads((out / "core_dumps.json").read_text())
    view = next(f for f in manifest["files"] if f["container"] == "view")
    assert view == {"file": "node-a/pods/pm/view-pod-7f9/view/core.view.123", "node": "node-a",
                    "source": "container", "namespace": "pm", "pod": "view-pod-7f9", "container": "view",
                    "original_path": "/var/corefiles/core.view.123", "size": 14, "mtime": 1700000000}
    host = next(f for f in manifest["files"] if f["file"].endswith(".crash"))
    assert host["original_path"] == "/var/crash/_usr_bin_portrait.0.crash" and host["pod"] is None

    assert result.summary.startswith("4 core dump files collected")
    assert "2 from the host's crash folder, 2 from 2 containers" in result.summary
    assert any("patient data" in w for w in result.warnings)


def test_reader_pod_is_read_only_pinned_and_cleaned_up(tmp_path, enabled, cluster):
    root, api = cluster
    runner = FakeRunner(api, root)
    c = collector(tmp_path, runner)
    c.run("192.0.2.3")
    kw = runner.created[0]
    assert kw["node_name"] == "node-a" and kw["run_as_user"] == 0
    assert kw["add_capabilities"] == ("DAC_OVERRIDE",)
    src_mounts = [m for m in kw["extra_mounts"] if m["mountPath"].startswith("/src/")]
    assert len(src_mounts) == 3 and all(m["readOnly"] for m in src_mounts)
    assert {m["mountPath"] for m in src_mounts} == {
        "/src/host/var-crash", "/src/pods/pm/view-pod-7f9/view", "/src/pods/pm/source-pod-1/source"}
    host_paths = {v["hostPath"]["path"] for v in kw["extra_volumes"] if "hostPath" in v}
    assert "/var/crash" in host_paths and all(v["hostPath"]["type"] == "Directory"
                                               for v in kw["extra_volumes"] if "hostPath" in v)
    c.cleanup()
    assert runner.deleted == [kw["name"]]


def test_only_reads_cluster_state(tmp_path, enabled, cluster):
    """Lists nodes and the configured namespaces' pods; never execs into anything but its own pod."""
    root, api = cluster
    runner = FakeRunner(api, root)
    collector(tmp_path, runner).run("192.0.2.3")
    assert api.calls == [("list_node", None), ("list_namespaced_pod", "portrait-iq"), ("list_namespaced_pod", "pm")]
    assert len(runner.created) == 1


def test_one_reader_per_node(tmp_path, enabled, cluster, monkeypatch):
    root, api = cluster
    api.nodes = ("node-a", "node-b")
    node_file(root, "node-b", "/var/crash/b.crash", b"ProblemType: Crash\n")
    runner = FakeRunner(api, root)
    c = collector(tmp_path, runner)
    result = c.run("192.0.2.3")
    assert {kw["node_name"] for kw in runner.created} == {"node-a", "node-b"}
    assert any(p.endswith("node-b/host/var-crash/b.crash") for p in result.artifact_paths)
    c.cleanup()
    assert len(runner.deleted) == 2


def test_size_caps_skip_files_and_say_so(tmp_path, enabled, cluster, monkeypatch):
    root, api = cluster
    node_file(root, "node-a", "/var/crash/huge.core", b"x" * (2 * 1024 * 1024))     # over the 1 MB per-file cap
    runner = FakeRunner(api, root)
    c = collector(tmp_path, runner)
    result = c.run("192.0.2.3")
    assert not (c.output_dir / "node-a/host/var-crash/huge.core").exists()
    assert "1 core dump file skipped: larger than the per-file limit." in result.warnings
    manifest = json.loads((c.output_dir / "core_dumps.json").read_text())
    assert manifest["skipped"][0]["original_path"] == "/var/crash/huge.core"
    assert f"MAXF={1024 * 1024}" in runner.scripts[0]


def test_total_cap_is_bounded_by_the_runs_output_limit(tmp_path, enabled, cluster, monkeypatch):
    root, api = cluster
    monkeypatch.setattr(settings, "core_dumps_max_total_mb", 100000)
    runner = FakeRunner(api, root)
    collector(tmp_path, runner).run("192.0.2.3")
    assert f"LEFT={LIMITS.max_output_mb * 1024 * 1024}" in runner.scripts[0]


def test_nothing_found_is_a_success(tmp_path, enabled):
    root = tmp_path / "nodes"
    (root / "node-a" / "var" / "crash").mkdir(parents=True)
    runner = FakeRunner(FakeApi({}), root)
    c = collector(tmp_path, runner)
    result = c.run("192.0.2.3")
    assert result.summary == "No core dump files found."
    assert [Path(p).name for p in result.artifact_paths] == ["core_dumps.json"]


def test_a_forbidden_namespace_is_a_warning(tmp_path, enabled, cluster):
    root, api = cluster
    api.forbidden = {"pm"}
    result = collector(tmp_path, FakeRunner(api, root)).run("192.0.2.3")
    assert any("Could not read the pods in pm (no permission)" in w for w in result.warnings)
    assert result.summary.startswith("2 core dump files collected")             # the host's files still come


def test_host_folder_can_be_turned_off(tmp_path, enabled, cluster, monkeypatch):
    root, api = cluster
    monkeypatch.setattr(settings, "core_dumps_host_path", "")
    runner = FakeRunner(api, root)
    result = collector(tmp_path, runner).run("192.0.2.3")
    assert not any("/var-crash/" in p for p in result.artifact_paths)
    assert not any(m["mountPath"] == "/src/host/var-crash" for m in runner.created[0]["extra_mounts"])


def test_a_reader_that_cannot_start_fails_with_a_safe_reason(tmp_path, enabled, cluster):
    root, api = cluster
    runner = FakeRunner(api, root, fail_start=True)
    c = collector(tmp_path, runner)
    with pytest.raises(PluginError) as e:
        c.run("192.0.2.3")
    assert "folder may be missing" in e.value.safe_reason
    # It tried once more without the host folder; both pods are removed.
    assert len(runner.created) == 2
    assert not any(m["mountPath"] == "/src/host/var-crash" for m in runner.created[1]["extra_mounts"])
    c.cleanup()
    assert sorted(runner.deleted) == sorted(kw["name"] for kw in runner.created)


def test_a_missing_host_folder_is_skipped_and_containers_are_still_read(tmp_path, enabled, cluster):
    """SUSE Linux Enterprise Micro may have no /var/crash: the tool still collects the container dumps."""
    root, api = cluster
    shutil.rmtree(root / "node-a" / "var" / "crash")
    runner = FakeRunner(api, root)
    c = collector(tmp_path, runner)
    result = c.run("192.0.2.3")
    got = {Path(p).relative_to(c.output_dir).as_posix() for p in result.artifact_paths}
    assert got == {"node-a/pods/pm/view-pod-7f9/view/core.view.123",
                   "node-a/pods/pm/source-pod-1/source/core.source.9", "core_dumps.json"}
    assert any("/var/crash" in w and "skipped" in w for w in result.warnings)
    assert "0 from the host's crash folder, 2 from 2 containers" in result.summary
    # The first pod (with the host folder) was removed before the second started.
    first, second = runner.created
    assert runner.deleted == [first["name"]]
    assert {m["mountPath"] for m in second["extra_mounts"] if m["mountPath"].startswith("/src/")} == {
        "/src/pods/pm/view-pod-7f9/view", "/src/pods/pm/source-pod-1/source"}
    c.cleanup()
    assert sorted(runner.deleted) == sorted([first["name"], second["name"]])


def test_a_node_with_only_a_missing_host_folder_finds_nothing(tmp_path, enabled):
    root = tmp_path / "nodes"
    (root / "node-a").mkdir(parents=True)
    runner = FakeRunner(FakeApi({}), root)
    c = collector(tmp_path, runner)
    result = c.run("192.0.2.3")
    assert result.summary == "No core dump files found."
    assert any("/var/crash" in w and "skipped" in w for w in result.warnings)
    assert len(runner.created) == 1 and runner.deleted == [runner.created[0]["name"]]


def test_an_unfinished_copy_keeps_what_was_copied(tmp_path, enabled, cluster):
    root, api = cluster
    result = collector(tmp_path, FakeRunner(api, root, exit_code=None)).run("192.0.2.3")
    assert any("did not finish" in w for w in result.warnings)
    assert result.summary.startswith("4 core dump files collected")


def test_never_collects_pod_secrets_or_env(tmp_path, enabled, cluster):
    """Only file contents from the core folders: nothing from the pod specs beyond names."""
    root, api = cluster
    VIEW_POD.spec.containers[0].env = [NS(name="DB_PASSWORD", value="hunter2-secret")]
    try:
        c = collector(tmp_path, FakeRunner(api, root))
        result = c.run("192.0.2.3")
    finally:
        VIEW_POD.spec.containers[0].env = None
    blob = (c.output_dir / "core_dumps.json").read_text() + json.dumps(result.warnings) + result.summary
    assert "hunter2-secret" not in blob and "DB_PASSWORD" not in blob
