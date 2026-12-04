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
from app.collectors.prometheus_tsdb import PrometheusTsdbCollector, _window_minutes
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
    monkeypatch.setattr(settings, "prometheus_tsdb_scope", "full")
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

    def create(self, **kw):
        self.created.append(kw)

    def wait_running(self, name, timeout_s):
        return ""

    def exec(self, name, argv, timeout_s):
        self.execs.append(argv)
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


def test_rejects_unknown_option(enabled):
    with pytest.raises(PluginConfigError, match="unexpected options"):
        PrometheusTsdbCollector(LIMITS).configure({"window": "7d"})


def test_scope_defaults_to_the_setting(enabled):
    c = PrometheusTsdbCollector(LIMITS)
    c.configure({})
    assert c.options == {"scope": "full"}


@pytest.mark.parametrize("scope", ["full", "7d", "30d", "24h", "1h"])
def test_accepts_full_and_window_scopes(enabled, scope):
    c = PrometheusTsdbCollector(LIMITS)
    c.configure({"scope": scope})
    assert c.options["scope"] == scope


@pytest.mark.parametrize("scope", ["week", "7", "7m", "-3d", "0x", "full "])
def test_rejects_bad_scope(enabled, scope):
    with pytest.raises(PluginConfigError, match="must be 'full' or a window"):
        PrometheusTsdbCollector(LIMITS).configure({"scope": scope})


def test_window_minutes():
    assert _window_minutes("full") == 0
    assert _window_minutes("7d") == 7 * 1440
    assert _window_minutes("24h") == 24 * 60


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


def test_window_scope_in_summary(tmp_path, monkeypatch, enabled):
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    result = configured(tmp_path, monkeypatch, runner, scope="7d").run("192.0.2.3")
    assert "last 7d" in result.summary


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
    assert "WIN=0" in script                                        # full: no window
    assert 'ls -d "$SRC"/[0-9A-Z]*' in script                      # full: all blocks
    assert "ionice -c3" in script and "nice -n 19" in script       # throttled for etcd
    assert "zstd -T0 -3 -q" in script and "disk guard" in script and "over cap" in script
    assert 'rm -rf "$SRC"' in script                               # self-clean the snapshot
    assert str(artifact) in script


def test_windowed_export_selects_blocks_by_sample_time_not_mtime(tmp_path, monkeypatch, enabled):
    artifact = tmp_path / "prometheus_tsdb.tar.zst"
    runner = FakeRunner(write_to=artifact)
    configured(tmp_path, monkeypatch, runner, scope="7d").run("192.0.2.3")

    script = runner.execs[0][2]
    assert "WIN=10080" in script                                    # 7 * 1440 minutes
    # Blocks are chosen by their data's time range (meta.json maxTime vs a
    # cutoff), NOT by directory mtime -- `-mmin` would mis-select on restore.
    assert "-mmin" not in script
    assert "CUTOFF_MS=$(( ( $(date +%s) - WIN * 60 ) * 1000 ))" in script
    assert '"maxTime"' in script and 'meta.json' in script
    assert "$MAXT" in script and "$CUTOFF_MS" in script
    # A snapshot has no live head, so there is no wal/chunks_head to copy.
    assert "chunks_head" not in script and "$DB/wal" not in script
    assert 'SEL="$SEL ${d%/}"' in script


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
    assert '[ "$TAR_RC" -gt 1 ]' in script           # tar 0/1 ok, >=2 is fatal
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


def test_empty_window_is_a_safe_error(tmp_path, monkeypatch, enabled):
    runner = FakeRunner(exit_code=7, stderr="no blocks in the selected window")
    with pytest.raises(PluginError) as ei:
        configured(tmp_path, monkeypatch, runner, scope="1h").run("192.0.2.3")
    assert "within the selected time window" in (ei.value.safe_reason or "")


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


def test_audit_records_scope_and_read(enabled):
    c = PrometheusTsdbCollector(LIMITS)
    c.configure({"scope": "24h"})
    assert c.audit_fields() == {"prometheus_tsdb_scope": "24h",
                                "prometheus_tsdb_hostpath": HOSTPATH}
