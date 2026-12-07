"""
SCRUM-105: Prometheus TSDB export -- a consistent copy of the Prometheus database.

The database can't be downloaded over HTTP (the admin API serves no files), and
it is a directory of blocks on the node's disk. But those blocks are
world-readable, so this needs NO privileged pod:

  1. The backend asks Prometheus for a SNAPSHOT over the admin API
     (POST /api/v1/admin/tsdb/snapshot): a consistent, immutable set of blocks
     hard-linked under <tsdb.path>/snapshots/<name> (near-zero extra space; the
     live head is flushed into a block, so there is no wal/chunks_head race).
  2. A short-lived, NON-root pod (runs as the TSDB's own uid, no capabilities)
     mounts the snapshots dir, `tar`s the snapshot's blocks (nice/ionice-throttled
     so a multi-GB read does not starve the shared disk), and writes the archive
     straight onto the backend's data volume -- an fsGroup lets the non-root
     process write there. It then DELETES its snapshot; the rw mount is scoped to
     the snapshots dir, so it can never touch the live data.

The archive is a native, loadable TSDB (blocks only). It is binary and carries
raw metric label sets, so it cannot be masked -- packaging carries it flagged
raw/unmasked, the scanner accounts for it.

Off unless PROMETHEUS_TSDB_HOSTPATH and PROMETHEUS_TSDB_PROMETHEUS_URL are set
(the latter's Prometheus needs --web.enable-admin-api).
"""
import json
import logging
import re
import shlex

import httpx

from app.messages import ASK_ADMIN_SET
from app.collectors import k8s
from app.collectors.base import Collector, CollectorResult, PluginConfigError, PluginError
from app.config import settings

log = logging.getLogger(__name__)

# compressor -> (file extension, shell command reading stdin -> stdout).
# {level} is filled from settings; both tools ship in the netshoot image.
_COMPRESSORS = {
    "zstd": ("zst", "zstd -T0 -{level} -q"),
    "gzip": ("gz", "gzip -{level} -c"),
}

# The export runs in the pod's shell, against a Prometheus SNAPSHOT mounted at
# /snaps/<name>. A snapshot is a consistent, immutable set of blocks (the live
# head was flushed into a block when it was taken), so there is no wal/chunks_head
# to copy and no "file changed as we read it" race -- the archive is a loadable
# blocks-only TSDB. Every interpolated value is our own config or a validated
# option (a quoted path, ints, a validated compressor, the snapshot name from the
# admin API), never free user input. The disk guard measures the SELECTION.
#
# The pod runs NON-root (as the TSDB's uid) and self-cleans: after tarring, it
# deletes its snapshot (hardlinks -- the live blocks are untouched). The rw mount
# is scoped to the snapshots dir, so it can never touch the live data.
#
# A pipe's exit status is only its LAST command's, so `tar | comp` would let a
# failing tar be masked by a successful compressor and promote a truncated
# archive to the final name. So tar's own exit is captured via a side file and
# checked against the compressor's. Both must exit 0: a snapshot is immutable, so
# even tar's "file changed as we read it" (exit 1) means something is wrong and
# the archive must not be advertised as complete. Only a clean run renames .part
# to final.
_SNAPSHOT_NAME = re.compile(r"[0-9A-Za-z][0-9A-Za-z_.-]{0,127}")

_EXPORT_SH = r"""
set -e
SNAP=__SNAP__
SRC="/snaps/$SNAP"
OUT=__OUT__
TMP="$OUT.part"
mkdir -p "$(dirname "$OUT")"
rm -f "$TMP" "$TMP.rc"
[ -d "$SRC" ] || { echo "snapshot $SNAP not found at $SRC" >&2; exit 2; }
clean() { rm -rf "$SRC" 2>/dev/null || true; }   # drop the snapshot (hardlinks; live data untouched)
SEL=$(ls -d "$SRC"/[0-9A-Z]* 2>/dev/null || true)   # no match is exit 2: under set -e that must not end the script
if [ -z "$SEL" ]; then echo "snapshot has no blocks" >&2; clean; exit 7; fi
NEED=$(du -sck $SEL 2>/dev/null | tail -1 | awk '{print $1}')
AVAIL=$(df -Pk "$(dirname "$OUT")" | awk 'NR==2{print $4}')
if [ -z "$NEED" ] || [ "$AVAIL" -lt "$NEED" ]; then
  echo "disk guard: need ${NEED}KB, only ${AVAIL}KB free on the data volume" >&2; clean; exit 3
fi
if [ "$NEED" -gt __CAP_KB__ ]; then
  echo "over cap: selection is ${NEED}KB, limit is __CAP_KB__KB" >&2; clean; exit 4
fi
REL=$(for p in $SEL; do printf '%s ' "${p#$SRC/}"; done)
ION=""
command -v ionice >/dev/null 2>&1 && ION="ionice -c3"
set +e
( nice -n 19 $ION tar -C "$SRC" -cf - $REL; echo $? > "$TMP.rc" ) | __COMP__ > "$TMP"
COMP_RC=$?
set -e
TAR_RC=$(cat "$TMP.rc" 2>/dev/null || echo 2)
rm -f "$TMP.rc"
if [ "$COMP_RC" -ne 0 ]; then echo "export failed: compressor exited $COMP_RC" >&2; rm -f "$TMP"; clean; exit 5; fi
if [ "$TAR_RC" -ne 0 ]; then echo "export failed: tar exited $TAR_RC (read incomplete)" >&2; rm -f "$TMP"; clean; exit 6; fi
mv "$TMP" "$OUT"
clean
echo "exported $(du -h "$OUT" 2>/dev/null | cut -f1) from snapshot $SNAP"
"""


def _human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


class PrometheusTsdbCollector(Collector):
    name = "prometheus_tsdb"
    display_name = "Prometheus TSDB export"
    description = ("Full copy of the Prometheus time-series database as a "
                  "compressed, loadable native-TSDB archive, read from the node.")

    def __init__(self, limits):
        super().__init__(limits)
        self._runner = None
        self._pod: str | None = None

    def configure(self, options):
        # Always the whole database: there are no per-run options.
        if options:
            raise PluginConfigError(f"{self.name} takes no options; got {sorted(options)}")
        if not settings.prometheus_tsdb_hostpath:
            raise PluginConfigError(
                f"Prometheus TSDB export can't run: PROMETHEUS_TSDB_HOSTPATH is not set. {ASK_ADMIN_SET}")
        if not settings.prometheus_tsdb_prometheus_url:
            raise PluginConfigError(
                "Prometheus TSDB export can't run: PROMETHEUS_TSDB_PROMETHEUS_URL is not set "
                f"(needed to take a snapshot over the admin API). {ASK_ADMIN_SET}")
        if settings.prometheus_tsdb_compressor not in _COMPRESSORS:
            raise PluginConfigError(
                f"prometheus_tsdb compressor must be one of {sorted(_COMPRESSORS)}; "
                f"got {settings.prometheus_tsdb_compressor!r}.")
        self.options = {}

    def audit_fields(self):
        # Exporting an unmasked database is privacy-relevant: record that it ran,
        # and against what.
        return {
            "prometheus_tsdb_hostpath": settings.prometheus_tsdb_hostpath,
        }

    def _make_runner(self):
        return k8s.get_pod_runner()

    def _snapshots_hostpath(self) -> str:
        """Node path to <tsdb.path>/snapshots -- the explicit setting, else derived
        from the hostpath as <hostpath>/prometheus-db/snapshots (the data layout)."""
        return (settings.prometheus_tsdb_snapshots_hostpath
                or settings.prometheus_tsdb_hostpath.rstrip("/") + "/prometheus-db/snapshots")

    def _take_snapshot(self) -> str:
        """POST the admin snapshot API and return the snapshot's name."""
        url = settings.prometheus_tsdb_prometheus_url.rstrip("/") + "/api/v1/admin/tsdb/snapshot"
        try:
            r = httpx.post(url, timeout=60.0)
            data = r.json()
        except (httpx.HTTPError, ValueError):
            raise PluginError(
                "prometheus_tsdb: could not reach Prometheus for a snapshot",
                safe_reason="Could not reach Prometheus to take a snapshot. Check that Prometheus is running in the cluster, then run it again.") from None
        name = (data.get("data") or {}).get("name") if isinstance(data, dict) else None
        if r.status_code != 200 or not name:
            detail = (data.get("error") if isinstance(data, dict) else None) or f"HTTP {r.status_code}"
            raise PluginError(
                f"prometheus_tsdb: snapshot not created ({detail})",
                safe_reason="Prometheus would not take a snapshot "
                            "(its admin API may be disabled). Ask whoever looks after Portrait IQ to turn the admin API on.")
        name = str(name)
        if not _SNAPSHOT_NAME.fullmatch(name):
            # The name ends up in `rm -rf /snaps/<name>`: never let it be a path.
            raise PluginError(
                f"prometheus_tsdb: unexpected snapshot name {name!r}",
                safe_reason="Prometheus returned a snapshot name we cannot use safely.")
        return name

    def _export_script(self, out_path: str, cap_kb: int, comp_cmd: str, snap: str) -> str:
        return (_EXPORT_SH
                .replace("__SNAP__", shlex.quote(snap))
                .replace("__OUT__", shlex.quote(out_path))
                .replace("__CAP_KB__", str(cap_kb))
                .replace("__COMP__", comp_cmd))

    def _create_pod(self, name: str, command: list[str], deadline_s: int) -> None:
        self._runner.create(
            name=name, tool=self.name, job_id=self.job_id,
            image=settings.prometheus_tsdb_image or settings.netshoot_image,
            command=command,
            deadline_s=deadline_s, limits=self.limits,
            run_as_user=settings.prometheus_tsdb_tsdb_uid,   # owns the TSDB -> reads + deletes its snapshot, no root/caps
            fs_group=settings.prometheus_tsdb_output_gid,    # lets the non-root process write the archive to the data PVC
            extra_volumes=(
                {"name": "snaps", "hostPath": {
                    "path": self._snapshots_hostpath(), "type": "Directory"}},
                {"name": "tsdb-out", "persistentVolumeClaim": {
                    "claimName": settings.prometheus_tsdb_data_pvc}},
            ),
            extra_mounts=(
                # rw, but scoped to the snapshots dir -- never the live blocks.
                {"name": "snaps", "mountPath": "/snaps"},
                {"name": "tsdb-out", "mountPath": settings.prometheus_tsdb_data_mount},
            ),
        )

    def _drop_snapshot(self, snap: str) -> bool:
        """Remove the snapshot after a failed export. The export pod is deleted
        first (it may still be running the script); then a short-lived pod with
        the same non-root identity and snapshots mount removes the directory and
        checks it is gone. Returns True only when that is confirmed."""
        try:
            self.cleanup()
        except Exception:
            log.warning("prometheus_tsdb: could not delete the export pod before removing snapshot %s", snap)
        pod = k8s.pod_name(self.name + "-rm", self.job_id)
        runner = self._runner or self._make_runner()
        self._runner = runner
        path = shlex.quote(f"/snaps/{snap}")
        try:
            self._create_pod(pod, ["sleep", "180"], 240)
            runner.wait_running(pod, settings.tool_pod_start_timeout_seconds)
            res = runner.exec(pod, ["sh", "-c", f"rm -rf {path}; [ ! -e {path} ]"], 120)
            ok = res.exit_code == 0
        except Exception as e:     # noqa: BLE001 - reported to the caller, which names the snapshot
            log.warning("prometheus_tsdb: snapshot %s cleanup failed: %s", snap, e)
            ok = False
        try:
            runner.delete(pod)
        except Exception:
            log.warning("prometheus_tsdb: could not delete snapshot cleanup pod %s", pod)
        if not ok:
            log.error("prometheus_tsdb: snapshot %s left on the node", snap)
        return ok

    def run(self, target_ip: str) -> CollectorResult:
        out_dir = self.require_output_dir()
        if self._pod:                      # run() again after a partial failure: start clean
            self.cleanup()

        ext, comp_tmpl = _COMPRESSORS[settings.prometheus_tsdb_compressor]
        comp_cmd = comp_tmpl.format(level=settings.prometheus_tsdb_level)
        artifact = out_dir / f"prometheus_tsdb.tar.{ext}"
        cap_kb = settings.prometheus_tsdb_max_output_mb * 1024
        timeout = settings.prometheus_tsdb_timeout_seconds

        # The export pod runs non-root (the TSDB's uid) but shares the backend's
        # fsGroup, so make the output dir group-writable + setgid first (the
        # backend owns it) -- otherwise the pod can't create the archive here.
        out_dir.mkdir(parents=True, exist_ok=True)
        out_dir.chmod(0o2775)

        # 1) Ask Prometheus for a consistent, immutable snapshot (admin API).
        snap = self._take_snapshot()

        # 2) A NON-root pod (the TSDB's own uid, no capabilities) tars the
        # snapshot's blocks into the backend's data volume, then deletes the
        # snapshot. The rw mount is scoped to the snapshots dir, never the live
        # blocks. The script only removes the snapshot on the paths it reaches,
        # so ANY failure from here on (pod creation, scheduling, exec, timeout)
        # goes through _drop_snapshot, and a snapshot that cannot be removed is
        # named in the error rather than left behind silently.
        try:
            self._runner = self._make_runner()
            self._pod = k8s.pod_name(self.name, self.job_id)    # set first, so cleanup() finds it
            self._create_pod(self._pod, ["sleep", str(timeout + 120)], timeout + 180)
            self._runner.wait_running(self._pod, settings.tool_pod_start_timeout_seconds)

            script = self._export_script(str(artifact), cap_kb, comp_cmd, snap)
            res = self._runner.exec(self._pod, ["sh", "-c", script], timeout)
            if res.exit_code != 0:
                reason = {2: "The Prometheus snapshot could not be found.",
                          3: "The Prometheus data volume did not have room for the export.",
                          4: "The Prometheus database is larger than the configured export limit.",
                          5: "The Prometheus export could not be compressed.",
                          6: "The Prometheus database could not be read in full.",
                          7: "The Prometheus snapshot contained no data."}.get(
                              res.exit_code, "Could not export the Prometheus database.")
                raise PluginError(
                    f"prometheus_tsdb export failed (exit {res.exit_code}): {res.stderr[-500:]}",
                    safe_reason=reason)
        except BaseException as e:
            if not self._drop_snapshot(snap):
                left = (f" The Prometheus snapshot {snap} could not be removed and is still on the "
                        f"node (under the snapshots directory); delete it by hand.")
                raise PluginError(
                    f"{e}; snapshot {snap} left behind",
                    safe_reason=(getattr(e, "safe_reason", None) or "Could not export the Prometheus database. Run it again.") + left,
                ) from e
            raise

        # The pod wrote to the backend's own PVC, so the file is here now.
        if not artifact.exists() or artifact.stat().st_size == 0:
            raise PluginError(
                f"prometheus_tsdb produced no archive at {artifact}",
                safe_reason="The Prometheus export produced no file. Run it again; if it keeps failing, the node may be short of disk space.")
        size = artifact.stat().st_size
        return CollectorResult(
            tool=self.name,
            artifact_paths=[str(artifact)],
            summary=f"Prometheus TSDB exported (full database): {_human(size)} "
                    f"({settings.prometheus_tsdb_compressor}).",
            warnings=["Database export: binary and unmasked -- it carries raw metric "
                      "label sets, so it is exported as-is, not PHI/PII-masked."],
        )

    def cleanup(self) -> None:
        if self._pod and self._runner:
            self._runner.delete(self._pod)
        self._pod = None
