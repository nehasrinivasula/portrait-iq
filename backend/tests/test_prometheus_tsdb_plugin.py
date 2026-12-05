"""
SCRUM-105: the Prometheus TSDB export collector. The cluster, the pod and the
`tar`/compress inside it are faked -- the FakeRunner's exec() writes a small
stand-in file where the real pod would write the archive onto the data volume,
and the Prometheus snapshot admin API is mocked. No real Prometheus, node or
kubectl is touched.
"""
import pytest

from app.collectors import k8s
from app.collectors.base import PluginConfigError, PluginError, ResourceLimits
from app.collectors.prometheus_tsdb import PrometheusTsdbCollector
from app.config import settings

LIMITS = ResourceLimits(cpu_pct=50, mem_mb=1024, max_output_mb=30000)
HOSTPATH = "/opt/local-path-provisioner/pvc-abc_compute_prometheus-db-0"


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "prometheus_tsdb_hostpath", HOSTPATH)
    monkeypatch.setattr(settings, "prometheus_tsdb_prometheus_url", "http://prom.compute:9090")
    monkeypatch.setattr(settings, "prometheus_tsdb_snapshots_hostpath", "")   # derive from hostpath
    monkeypatch.setattr(settings, "prometheus_tsdb_tsdb_uid", 1000)
    monkeypatch.setattr(settings, "prometheus_tsdb_output_gid", 10001)
    monkeypatch.setattr(settings, "prometheus_tsdb_compressor", "zstd")
    monkeypatch.setattr(settings, "prometheus_tsdb_data_pvc", "portrait-iq-data")
    monkeypatch.setattr(settings, "prometheus_tsdb_data_mount", "/data")


class FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {"status": "success", "data": {"name": "SNAP-1"}}

    def json(self):
        return self._body


@pytest.fixture(autouse=True)
def fake_snapshot(monkeypatch):
    """Mock the admin snapshot POST so run() gets a snapshot name without HTTP."""
    posts = []

    def _post(url, *a, **k):
        posts.append(url)
        return FakeResp()

    monkeypatch.setattr("app.collectors.prometheus_tsdb.httpx.post", _post)
    return posts


class FakeRunner:
    """Stands in for k8s.PodRunner. On a 0-exit exec it writes `content` to
    `write_to`, imitating the pod writing the archive onto the shared PVC."""
    def __init__(self, *, exit_code=0, stderr="", write_to=None, content=b"PROM-TSDB-ARCHIVE"):
        self.exit_code, self.stderr = exit_code, stderr
        self.write_to, self.content = write_to, content
        self.created, self.execs, self.deleted = [], [], []
        self.fail_create_for = None        # substring of a pod name whose create() raises
        self.fail_wait_for = None
        self.exec_raises = False
        self.removals, self.removal_exit = [], 0

    def create(self, **kw):
        if self.fail_create_for and self.fail_create_for in kw["name"]:
            raise PluginError("create refused", safe_reason="pod refused")
        self.created.append(kw)

    def wait_running(self, name, timeout_s):
        if self.fail_wait_for and self.fail_wait_for in name:
            raise PluginError("never scheduled", safe_reason="pod never started")
        return ""

    def exec(self, name, argv, timeout_s):
        if argv[-1].startswith("rm -rf"):             # the snapshot cleanup pod, not the export
            self.removals.append(argv[-1])
            return k8s.ExecResult(self.removal_exit, "", "")
        self.execs.append(argv)
        if self.exec_raises:
            raise PluginError("exec timed out", safe_reason="export timed out")
        if self.exit_code == 0 and self.write_to is not None:
            self.write_to.write_bytes(self.content)
        return k8s.ExecResult(self.exit_code, "", self.stderr)

    def delete(self, name):
        self.deleted.append(name)


def configured(tmp_path, monkeypatch, runner, **options) -> PrometheusTsdbCollector:
    monkeypatch.setattr(k8s, "get_pod_runner", lambda: runner)
    c = PrometheusTsdbCollector(LIMITS)
    c.configure(options)
    c.bind_job("job-1", tmp_path)
    return c


# --- configure gating -----------------------------------------------------

def test_off_unless_hostpath_set(monkeypatch):
    monkeypatch.setattr(settings, "prometheus_tsdb_hostpath", "")
    with pytest.raises(PluginConfigError, match="PROMETHEUS_TSDB_HOSTPATH is not set"):
        PrometheusTsdbCollector(LIMITS).configure({})


def test_off_unless_prometheus_url_set(monkeypatch):
    monkeypatch.setattr(settings, "prometheus_tsdb_hostpath", HOSTPATH)
    monkeypatch.setattr(settings, "prometheus_tsdb_prometheus_url", "")
    with pytest.raises(PluginConfigError, match="PROMETHEUS_TSDB_PROMETHEUS_URL is not set"):
        PrometheusTsdbCollector(LIMITS).configure({})


def test_takes_no_options_the_whole_database_is_always_exported(enabled):
    c = PrometheusTsdbCollector(LIMITS)
    c.configure({})
    assert c.options == {}
    for bad in ({"scope": "7d"}, {"scope": "full"}, {"window": "7d"}):
        with pytest.raises(PluginConfigError, match="takes no options"):
            PrometheusTsdbCollector(LIMITS).configure(bad)


def test_rejects_bad_compressor(enabled, monkeypatch):
    monkeypatch.setattr(settings, "prometheus_tsdb_compressor", "lzma")
    with pytest.raises(PluginConfigError, match="compressor must be one of"):
        PrometheusTsdbCollector(LIMITS).configure({})


# --- a successful export --------------------------------------------------

def test_exports_and_returns_a_native_archive(tmp_path, monkeypatch, enabled):
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    result = configured(tmp_path, monkeypatch, runner).run("192.0.2.3")

    assert result.tool == "prometheus_tsdb"
    assert result.artifact_paths == [str(artifact)]
    assert artifact.read_bytes() == b"PROM-TSDB-ARCHIVE"
    assert "exported" in result.summary.lower() and "full database" in result.summary
    assert any("unmasked" in w for w in result.warnings)


def test_takes_a_snapshot_before_exporting(tmp_path, monkeypatch, enabled, fake_snapshot):
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert fake_snapshot == ["http://prom.compute:9090/api/v1/admin/tsdb/snapshot"]


def test_snapshot_refusal_is_a_safe_error(tmp_path, monkeypatch, enabled):
    # Admin API disabled -> non-200 with an error body; the run fails safely.
    monkeypatch.setattr("app.collectors.prometheus_tsdb.httpx.post",
                        lambda *a, **k: FakeResp(status=500, body={"status": "error", "error": "admin APIs disabled"}))
    runner = FakeRunner()
    with pytest.raises(PluginError) as ei:
        configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert "would not take a snapshot" in (ei.value.safe_reason or "")
    assert runner.created == []          # no pod started if the snapshot failed


def test_summary_says_full_database(tmp_path, monkeypatch, enabled):
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    result = configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert "full database" in result.summary


def test_pod_is_nonroot_with_scoped_snapshot_mount_and_pvc_write(tmp_path, monkeypatch, enabled):
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    configured(tmp_path, monkeypatch, runner).run("192.0.2.3")

    kw = runner.created[0]
    assert kw["run_as_user"] == 1000 and kw["run_as_user"] != 0      # non-root (the TSDB's uid)
    assert "add_capabilities" not in kw                              # no DAC_OVERRIDE, no caps
    assert kw["fs_group"] == 10001                                   # so non-root can write the archive to the PVC
    vols = {v["name"]: v for v in kw["extra_volumes"]}
    assert vols["snaps"]["hostPath"]["path"] == HOSTPATH + "/prometheus-db/snapshots"
    assert vols["tsdb-out"]["persistentVolumeClaim"]["claimName"] == "portrait-iq-data"
    mounts = {m["name"]: m for m in kw["extra_mounts"]}
    assert mounts["snaps"]["mountPath"] == "/snaps"
    assert mounts["snaps"].get("readOnly") is not True               # rw, but scoped to the snapshots dir
    assert mounts["tsdb-out"]["mountPath"] == "/data"


def test_full_export_script(tmp_path, monkeypatch, enabled):
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    configured(tmp_path, monkeypatch, runner).run("192.0.2.3")

    argv = runner.execs[0]
    assert argv[0] == "sh" and argv[1] == "-c"
    script = argv[2]
    assert "SNAP=" in script and 'SRC="/snaps/$SNAP"' in script    # tar the snapshot, not the live dir
    assert 'ls -d "$SRC"/[0-9A-Z]*' in script                      # every block in the snapshot
    assert "WIN" not in script and "CUTOFF" not in script           # no time window
    assert "ionice -c3" in script and "nice -n 19" in script       # throttled for etcd
    assert "zstd -T0 -3 -q" in script and "disk guard" in script and "over cap" in script
    assert 'rm -rf "$SRC"' in script                               # self-clean the snapshot
    assert str(artifact) in script


def test_snapshot_has_no_live_head_to_copy(tmp_path, monkeypatch, enabled):
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    script = runner.execs[0][2]
    assert "chunks_head" not in script and "$DB/wal" not in script
    assert "maxTime" not in script and "-mmin" not in script


def test_export_script_does_not_mask_a_failed_tar(tmp_path, monkeypatch, enabled):
    """A pipe's exit is only the compressor's, so the script must capture tar's
    own exit and refuse to promote the archive when tar failed (allen #1)."""
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    configured(tmp_path, monkeypatch, runner).run("192.0.2.3")

    script = runner.execs[0][2]
    assert 'echo $? > "$TMP.rc"' in script
    assert "COMP_RC=$?" in script and "TAR_RC=" in script
    assert '[ "$COMP_RC" -ne 0 ]' in script          # compressor must succeed
    assert '[ "$TAR_RC" -ne 0 ]' in script           # tar must exit 0 (a snapshot is immutable)
    # the promote happens after the checks, not straight off the pipe
    assert script.index("COMP_RC=$?") < script.index('mv "$TMP" "$OUT"')


def test_gzip_changes_the_extension(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(settings, "prometheus_tsdb_compressor", "gzip")
    artifact = tmp_path / "prometheus_tsdb.tar.gz"
    runner = FakeRunner(write_to=artifact)
    result = configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert result.artifact_paths == [str(artifact)]
    assert "gzip -3 -c" in runner.execs[0][2]


# --- failure paths --------------------------------------------------------

def test_disk_guard_failure_is_a_safe_error(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(exit_code=3, stderr="disk guard: need 14000000KB, only 500KB free")
    c = configured(tmp_path, monkeypatch, runner)
    with pytest.raises(PluginError) as ei:
        c.run("192.0.2.3")
    assert "did not have room" in (ei.value.safe_reason or "")
    assert "KB" not in (ei.value.safe_reason or "")               # raw stderr stays out of the UI
    assert not (tmp_path / "prometheus_tsdb.tar.zst").exists()


def test_over_cap_failure_is_a_safe_error(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(exit_code=4, stderr="over cap")
    with pytest.raises(PluginError) as ei:
        configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert "larger than the configured export limit" in (ei.value.safe_reason or "")


def test_compressor_failure_is_a_safe_error(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(exit_code=5, stderr="export failed: compressor exited 1")
    with pytest.raises(PluginError) as ei:
        configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert "could not be compressed" in (ei.value.safe_reason or "")
    assert not (tmp_path / "prometheus_tsdb.tar.zst").exists()


def test_incomplete_read_failure_is_a_safe_error(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(exit_code=6, stderr="export failed: tar exited 2 (read incomplete)")
    with pytest.raises(PluginError) as ei:
        configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert "could not be read in full" in (ei.value.safe_reason or "")
    assert not (tmp_path / "prometheus_tsdb.tar.zst").exists()


def test_empty_snapshot_is_a_safe_error(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(exit_code=7, stderr="snapshot has no blocks")
    with pytest.raises(PluginError) as ei:
        configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert "contained no data" in (ei.value.safe_reason or "")


def test_zero_exit_but_no_file_fails(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(exit_code=0, write_to=None)
    with pytest.raises(PluginError) as ei:
        configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert "produced no file" in (ei.value.safe_reason or "")


# --- lifecycle ------------------------------------------------------------

def test_cleanup_deletes_the_pod(tmp_path, monkeypatch, enabled):
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    c = configured(tmp_path, monkeypatch, runner)
    c.run("192.0.2.3")
    pod = c._pod
    c.cleanup()
    assert runner.deleted == [pod]
    assert c._pod is None


def test_cleanup_safe_before_run(enabled):
    PrometheusTsdbCollector(LIMITS).cleanup()


def test_audit_records_the_read(enabled):
    c = PrometheusTsdbCollector(LIMITS)
    c.configure({})
    assert c.audit_fields() == {"prometheus_tsdb_hostpath": HOSTPATH}


# --- the snapshot never outlives a failed export (allen #1) -----------------

EXPORT_POD = "prometheus-tsdb-job"      # pod names carry a random suffix: match by prefix
REMOVAL_POD = "prometheus-tsdb-rm"


@pytest.mark.parametrize("how", ["create", "wait", "exec"])
def test_snapshot_is_removed_when_the_pod_side_fails(tmp_path, monkeypatch, enabled, how):
    runner = FakeRunner()
    runner.fail_create_for = EXPORT_POD if how == "create" else None
    runner.fail_wait_for = EXPORT_POD if how == "wait" else None
    runner.exec_raises = how == "exec"
    c = configured(tmp_path, monkeypatch, runner)
    with pytest.raises(PluginError):
        c.run("192.0.2.3")
    assert len(runner.removals) == 1 and "/snaps/SNAP-1" in runner.removals[0]
    assert any(EXPORT_POD in n for n in runner.deleted)       # export pod deleted before removal runs
    assert any(REMOVAL_POD in n for n in runner.deleted)      # and the removal pod does not linger
    assert c._pod is None


def test_unremovable_snapshot_is_named_in_the_error(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(exit_code=5, stderr="compressor exited 1")
    runner.removal_exit = 1
    with pytest.raises(PluginError) as e:
        configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert "SNAP-1" in str(e.value) and "SNAP-1" in e.value.safe_reason
    assert "could not be compressed" in e.value.safe_reason   # the original reason is kept


def test_cleanup_pod_failure_is_not_silent(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(exit_code=6, stderr="tar exited 2")
    c = configured(tmp_path, monkeypatch, runner)
    runner.fail_create_for = REMOVAL_POD
    with pytest.raises(PluginError) as e:
        c.run("192.0.2.3")
    assert "SNAP-1" in e.value.safe_reason


def test_successful_export_needs_no_extra_pod(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(write_to=tmp_path / "prometheus_tsdb.tar.zst")
    configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert runner.removals == [] and len(runner.created) == 1


@pytest.mark.parametrize("name", ["../x", "a/b", "", "-rf", "x y"])
def test_snapshot_name_that_could_be_a_path_is_refused(tmp_path, monkeypatch, enabled, name):
    monkeypatch.setattr("app.collectors.prometheus_tsdb.httpx.post",
                        lambda *a, **k: FakeResp(body={"status": "success", "data": {"name": name}}))
    runner = FakeRunner()
    with pytest.raises(PluginError):
        configured(tmp_path, monkeypatch, runner).run("192.0.2.3")
    assert runner.created == [] and runner.removals == []


# --- the real script, run by a real shell (allen #2, #3) ---------------------

import shutil
import subprocess


def _run_export(tmp_path, monkeypatch, enabled, *, blocks, fake_tar_exit=None):
    """Execute the generated export script with sh against a temp snapshots
    dir (the pod's /snaps is rewritten to it)."""
    from app.collectors.prometheus_tsdb import PrometheusTsdbCollector as C
    snaps = tmp_path / "snaps"
    snap = snaps / "SNAP-1"
    snap.mkdir(parents=True)
    for b in blocks:
        (snap / b).mkdir()
        (snap / b / "meta.json").write_text("{}")
    out = tmp_path / "out" / "prometheus_tsdb.tar.gz"
    monkeypatch.setattr(settings, "prometheus_tsdb_compressor", "gzip")
    c = C(LIMITS)
    script = c._export_script(str(out), 10**9, "gzip -1 -c", "SNAP-1").replace("/snaps/", f"{snaps}/")
    env = {"PATH": "/usr/bin:/bin"}
    if fake_tar_exit is not None:
        bindir = tmp_path / "bin"
        bindir.mkdir()
        real = shutil.which("tar")
        (bindir / "tar").write_text(f'#!/bin/sh\n{real} "$@"\nexit {fake_tar_exit}\n')
        (bindir / "tar").chmod(0o755)
        env["PATH"] = f"{bindir}:/usr/bin:/bin"
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env, timeout=60)
    return r, out, snap


def test_script_empty_snapshot_reports_exit_7_and_removes_the_snapshot(tmp_path, monkeypatch, enabled):
    r, out, snap = _run_export(tmp_path, monkeypatch, enabled, blocks=[])
    assert r.returncode == 7 and "no blocks" in r.stderr
    assert not snap.exists() and not out.exists()


def test_script_tar_failure_does_not_publish_the_archive(tmp_path, monkeypatch, enabled):
    # tar exits 1 ("file changed") while the compressor succeeds.
    r, out, snap = _run_export(tmp_path, monkeypatch, enabled, blocks=["01ABC"], fake_tar_exit=1)
    assert r.returncode == 6 and "tar exited 1" in r.stderr
    assert not out.exists() and not (out.parent / (out.name + ".part")).exists()
    assert not snap.exists()


def test_script_clean_run_publishes_and_removes_the_snapshot(tmp_path, monkeypatch, enabled):
    r, out, snap = _run_export(tmp_path, monkeypatch, enabled, blocks=["01ABC", "01DEF"])
    assert r.returncode == 0, r.stderr
    assert out.exists() and out.stat().st_size > 0 and not snap.exists()
