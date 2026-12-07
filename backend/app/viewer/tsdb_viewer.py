"""
SCRUM-131: view an exported prometheus_tsdb archive in Grafana, inside the app.

An exported archive (SCRUM-105) is a native, loadable TSDB, but Grafana can't
read raw blocks -- it only talks to a datasource. So the viewer runs ONE
short-lived pod with two containers that share the extracted blocks:

  * an init container (netshoot: tar + gzip + zstd) extracts the archive from
    the backend's own data PVC into an emptyDir,
  * a throwaway **Prometheus** (version-matched to the lab, so the blocks
    replay) serves that emptyDir with retention disabled, listening on the pod
    network only,
  * a provisioned **Grafana** (datasource + starter dashboard, fully offline)
    reaches Prometheus over localhost (same pod) and serves the UI.

The pod needs no Service and no new RBAC: the backend reads the pod's IP and
reverse-proxies Grafana under the app's own origin (see app/viewer/routes.py),
so the frontend only ever talks to the app. The pod mounts only the one job's
sub-dir of the data PVC, read-only -- the same PVC the export already shares on
the node -- so nothing streams over exec and no other job's data is exposed.

Memory on the MiniEdge is tight, so the pod is capped, auto-exits on a deadline,
and only one viewer runs at a time (a new view replaces the old).
"""
from __future__ import annotations

import json
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.messages import ASK_ADMIN
from app.collectors import k8s
from app.collectors.base import PluginConfigError, PluginError
from app.config import settings
from app.orchestrator.jobs import job_output_dir

_ASSETS = Path(__file__).parent / "assets"

# Fixed in-pod paths (the pod mounts only this job's sub-dir of the data PVC).
_P_CONFIG = "/etc/prometheus/prometheus.yml"
_P_DATA = "/prometheus"                      # emptyDir: the extracted TSDB
_G_PROVISIONING = "/etc/grafana/provisioning"
_G_DASHBOARDS = "/dashboards"                # dashboards.yml points here
_G_DATA = "/var/lib/grafana"                 # emptyDir: Grafana's own db
_JOB_MOUNT = "/job"                          # init: PVC subPath jobs/<id>, read-only

# Container users: match the stock images so the shared files are owned right.
_PROM_UID = 65534
_GRAFANA_UID = 472

_lock = threading.Lock()


@dataclass
class ViewerHandle:
    job_id: str
    pod: str
    pod_ip: str
    from_ms: int | None
    to_ms: int | None

    def grafana_base(self) -> str:
        return f"http://{self.pod_ip}:3000"


# The single active viewer (MiniEdge memory: one at a time).
_active: ViewerHandle | None = None


def is_enabled() -> bool:
    return settings.tsdb_viewer_enabled


def current() -> ViewerHandle | None:
    return _active


def _find_archive(job_id: str) -> Path:
    """The prometheus_tsdb archive the export wrote for this job."""
    d = job_output_dir(job_id) / "prometheus_tsdb"
    for ext in ("gz", "zst"):
        p = d / f"prometheus_tsdb.tar.{ext}"
        if p.exists():
            return p
    raise PluginConfigError(
        f"no prometheus_tsdb archive for job {job_id} -- run the Prometheus TSDB export first.")


def _render_config(job_id: str) -> Path:
    """Write the (small) Prometheus + Grafana config into the job's viewer dir on
    the data PVC, which the viewer pod mounts read-only. Returns the dir."""
    out = job_output_dir(job_id) / "tsdb_viewer"
    (out / "grafana" / "provisioning" / "datasources").mkdir(parents=True, exist_ok=True)
    (out / "grafana" / "provisioning" / "dashboards").mkdir(parents=True, exist_ok=True)
    (out / "grafana" / "dashboards").mkdir(parents=True, exist_ok=True)

    (out / "prometheus.yml").write_text((_ASSETS / "prometheus.yml").read_text())
    (out / "grafana" / "provisioning" / "datasources" / "datasource.yml").write_text(
        (_ASSETS / "grafana" / "provisioning" / "datasources" / "datasource.yml").read_text())
    (out / "grafana" / "provisioning" / "dashboards" / "dashboards.yml").write_text(
        (_ASSETS / "grafana" / "provisioning" / "dashboards" / "dashboards.yml")
        .read_text().replace("__DASHBOARDS_PATH__", _G_DASHBOARDS))
    (out / "grafana" / "dashboards" / "tsdb-node-health.json").write_text(
        (_ASSETS / "grafana" / "dashboards" / "tsdb-node-health.json").read_text())
    return out


def _archive_window(archive: Path) -> tuple[int | None, int | None]:
    """min(minTime) .. max(maxTime) across the archive's block meta.json, in ms.
    Works for a gzip archive (tarfile auto-detects); a zstd one (or a head-only
    archive with no blocks) returns (None, None) and the live head is used."""
    lo: int | None = None
    hi: int | None = None
    try:
        with tarfile.open(archive) as tf:
            for m in tf:
                if not m.name.endswith("meta.json"):
                    continue
                f = tf.extractfile(m)
                if f is None:
                    continue
                try:
                    d = json.load(f)
                except (ValueError, OSError):
                    continue
                mn, mx = d.get("minTime"), d.get("maxTime")
                if isinstance(mn, int):
                    lo = mn if lo is None else min(lo, mn)
                if isinstance(mx, int):
                    hi = mx if hi is None else max(hi, mx)
    except (tarfile.TarError, OSError):
        return None, None
    return lo, hi


def _init_script() -> str:
    """Extract the archive (PVC, read-only) into the shared emptyDir and leave a
    clean TSDB: normalise a prometheus-db/ wrapper and drop the live lock file."""
    return r"""
set -e
SRC=$(ls /job/prometheus_tsdb/prometheus_tsdb.tar.* 2>/dev/null | head -1)
[ -n "$SRC" ] || { echo "no prometheus_tsdb archive under /job" >&2; exit 1; }
echo "extracting $SRC"
case "$SRC" in
  *.zst) zstd -dc "$SRC" | tar -xf - -C /prometheus ;;
  *)     tar -xzf "$SRC" -C /prometheus ;;
esac
# Normalise: the archive wraps the data dir as prometheus-db/.
if [ -d /prometheus/prometheus-db ]; then
  mv /prometheus/prometheus-db/* /prometheus/ 2>/dev/null || true
  rmdir /prometheus/prometheus-db 2>/dev/null || true
fi
# The archive is tarred from a LIVE dir: drop the stale lock + query log.
rm -f /prometheus/lock /prometheus/queries.active
echo "extracted:"; ls -1 /prometheus
"""


def _pod_spec(job_id: str) -> dict:
    job_sub = f"jobs/{job_id}"
    init_image = settings.tsdb_viewer_init_image or settings.netshoot_image
    prefix = settings.tsdb_viewer_route_prefix.rstrip("/")
    root_url = f"http://localhost{prefix}/{job_id}/"

    data_volume = {
        "name": "data",
        "persistentVolumeClaim": {"claimName": settings.prometheus_tsdb_data_pvc, "readOnly": True},
    }
    volumes = [
        data_volume,
        {"name": "tsdb", "emptyDir": {}},        # extracted blocks: init -> prometheus
        {"name": "gf-data", "emptyDir": {}},     # Grafana's own db
        {"name": "ptmp", "emptyDir": {}},
        {"name": "gtmp", "emptyDir": {}},
    ]
    hardened = {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    init = {
        "name": "extract",
        "image": init_image,
        "imagePullPolicy": settings.tool_image_pull_policy,
        "command": ["sh", "-c", _init_script()],
        "securityContext": {**hardened, "runAsUser": _PROM_UID, "runAsNonRoot": True},
        "volumeMounts": [
            {"name": "data", "mountPath": _JOB_MOUNT, "subPath": job_sub, "readOnly": True},
            {"name": "tsdb", "mountPath": _P_DATA},
            {"name": "ptmp", "mountPath": "/tmp"},
        ],
    }
    prometheus = {
        "name": "prometheus",
        "image": settings.tsdb_viewer_prometheus_image,
        "imagePullPolicy": settings.tool_image_pull_policy,
        "command": [
            "/bin/prometheus",
            f"--config.file={_P_CONFIG}",
            f"--storage.tsdb.path={_P_DATA}",
            "--storage.tsdb.retention.time=10y",   # never prune the captured blocks
            "--storage.tsdb.retention.size=0",
            "--query.lookback-delta=10m",
            "--web.listen-address=0.0.0.0:9090",
        ],
        "securityContext": {**hardened, "runAsUser": _PROM_UID, "runAsNonRoot": True},
        "resources": {
            "requests": {"cpu": "100m", "memory": "256Mi"},
            "limits": {"cpu": "1", "memory": f"{settings.tsdb_viewer_prometheus_mem_mb}Mi"},
        },
        "volumeMounts": [
            {"name": "data", "mountPath": _P_CONFIG,
             "subPath": f"{job_sub}/tsdb_viewer/prometheus.yml", "readOnly": True},
            {"name": "tsdb", "mountPath": _P_DATA},
            {"name": "ptmp", "mountPath": "/tmp"},
        ],
    }
    grafana_env = {
        "GF_SERVER_SERVE_FROM_SUB_PATH": "true",
        "GF_SERVER_ROOT_URL": root_url,
        "GF_SECURITY_ALLOW_EMBEDDING": "true",
        "GF_AUTH_ANONYMOUS_ENABLED": "true",
        "GF_AUTH_ANONYMOUS_ORG_ROLE": "Editor",
        "GF_AUTH_DISABLE_LOGIN_FORM": "true",
        "GF_ANALYTICS_REPORTING_ENABLED": "false",
        "GF_ANALYTICS_CHECK_FOR_UPDATES": "false",
        "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES": "false",
        "GF_NEWS_NEWS_FEED_ENABLED": "false",
        "GF_USERS_DEFAULT_THEME": "light",
        "GF_PATHS_PROVISIONING": _G_PROVISIONING,
        "GF_PATHS_DATA": _G_DATA,
        "GF_LOG_MODE": "console",
        "GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH": f"{_G_DASHBOARDS}/tsdb-node-health.json",
    }
    grafana = {
        "name": "grafana",
        "image": settings.tsdb_viewer_grafana_image,
        "imagePullPolicy": settings.tool_image_pull_policy,
        "env": [{"name": k, "value": v} for k, v in grafana_env.items()],
        # Grafana writes to a few places under its root; keep it non-root but not
        # read-only-root (its data + logs go to emptyDirs regardless).
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "runAsUser": _GRAFANA_UID,
            "runAsNonRoot": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "resources": {
            "requests": {"cpu": "100m", "memory": "128Mi"},
            "limits": {"cpu": "1", "memory": f"{settings.tsdb_viewer_grafana_mem_mb}Mi"},
        },
        "volumeMounts": [
            {"name": "data", "mountPath": _G_PROVISIONING,
             "subPath": f"{job_sub}/tsdb_viewer/grafana/provisioning", "readOnly": True},
            {"name": "data", "mountPath": _G_DASHBOARDS,
             "subPath": f"{job_sub}/tsdb_viewer/grafana/dashboards", "readOnly": True},
            {"name": "gf-data", "mountPath": _G_DATA},
            {"name": "gtmp", "mountPath": "/tmp"},
        ],
    }
    return {
        "securityContext": {"fsGroup": _GRAFANA_UID},   # emptyDirs group-writable for both users
        "initContainers": [init],
        "containers": [prometheus, grafana],
        "volumes": volumes,
    }


def _wait_http_ok(url: str, timeout_s: int) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            r = httpx.get(url, timeout=3.0)
            if r.status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(1.0)
    return False


def _head_window(prom_base: str) -> tuple[int | None, int | None]:
    """The replay Prometheus's head min/max (for a head-only/zstd archive)."""
    try:
        r = httpx.get(f"{prom_base}/api/v1/status/tsdb", timeout=5.0)
        head = r.json().get("data", {}).get("headStats", {})
        mn, mx = head.get("minTime"), head.get("maxTime")
        return (mn if isinstance(mn, int) else None), (mx if isinstance(mx, int) else None)
    except (httpx.HTTPError, ValueError, AttributeError):
        return None, None


def _delete_viewer_pods(runner) -> None:
    """Delete every tsdb-viewer pod in the namespace, found by LABEL, and
    confirm each is gone. The pod name carries a unique suffix, so the
    in-memory handle is the only record of a given pod's name -- and it is lost
    on a backend restart. Finding pods by the tool label instead clears an
    orphan (from a restart, or a stop that raced a restart) regardless of its
    name.

    Fails closed: if the pods cannot be listed, a delete fails, or a pod is
    still there after the wait, this raises. A second viewer must never start
    beside one we could not remove (one-pod memory budget on the node), and a
    stop must never report success while the pod runs."""
    names = [p.name for p in runner.list_tool_pods() if p.tool == "tsdb-viewer"]
    for name in names:
        runner.delete(name)
    still = [n for n in names if not runner.wait_gone(n, 30)]
    if still:
        raise PluginError(f"viewer pod(s) still present: {still}",
                          safe_reason="The previous viewer is still shutting down. Try again in a minute.")


def start(job_id: str) -> ViewerHandle:
    """Launch (or relaunch) the viewer for a job that has a prometheus_tsdb
    archive. Replaces any running viewer. Returns the handle once Grafana and
    Prometheus are ready."""
    global _active
    if not is_enabled():
        raise PluginConfigError(f"The metrics viewer is turned off on this server (TSDB_VIEWER_ENABLED). {ASK_ADMIN}")
    archive = _find_archive(job_id)

    with _lock:
        runner = k8s.get_pod_runner()
        # Clear any running or orphaned viewer first (by label), so only one
        # viewer runs at a time on the memory-tight node.
        # Raises if the old pod cannot be confirmed gone; _active is kept then.
        _delete_viewer_pods(runner)
        _active = None

        _render_config(job_id)
        blk_lo, blk_hi = _archive_window(archive)

        pod = k8s.pod_name("tsdb-viewer", job_id)
        runner.create_manifest(
            name=pod, tool="tsdb_viewer", job_id=job_id,
            spec=_pod_spec(job_id), deadline_s=settings.tsdb_viewer_deadline_seconds,
        )
        try:
            runner.wait_running(pod, settings.tool_pod_start_timeout_seconds)
            pod_ip = None
            for _ in range(30):
                pod_ip = runner.read_pod_ip(pod)
                if pod_ip:
                    break
                time.sleep(1.0)
            if not pod_ip:
                raise PluginError(f"viewer pod {pod} never got an IP",
                                  safe_reason="The viewer pod did not get a network address. Try Start again in a minute; the system may be busy.")

            if not _wait_http_ok(f"http://{pod_ip}:9090/-/ready", 60):
                raise PluginError("viewer Prometheus did not become ready",
                                  safe_reason="The viewer's Prometheus did not start in time. A large metrics export can take a few minutes and the system may be busy. Try Start again; if it still fails, export a shorter time range.")
            if not _wait_http_ok(f"http://{pod_ip}:3000/api/health", 60):
                raise PluginError("viewer Grafana did not become ready",
                                  safe_reason="The viewer's Grafana did not start in time. The system may be busy. Try Start again in a minute.")

            # Combine block window (from the archive) with the live head.
            head_lo, head_hi = _head_window(f"http://{pod_ip}:9090")
            lo = min(x for x in (blk_lo, head_lo) if x is not None) if any(
                x is not None for x in (blk_lo, head_lo)) else None
            hi = max(x for x in (blk_hi, head_hi) if x is not None) if any(
                x is not None for x in (blk_hi, head_hi)) else None

            _active = ViewerHandle(job_id=job_id, pod=pod, pod_ip=pod_ip, from_ms=lo, to_ms=hi)
            return _active
        except Exception:
            runner.delete(pod)
            raise


def _stop_locked() -> None:
    global _active
    # Delete by label, not just the handle's pod: stop must clear an orphan even
    # when the in-memory handle was lost (e.g. the backend restarted since start).
    _delete_viewer_pods(k8s.get_pod_runner())
    _active = None


def stop() -> None:
    with _lock:
        _stop_locked()
