"""
Core dump files: the host's crash folder (/var/crash) and each application
container's core file folder (/var/corefiles), copied into the run folder.

A core dump is a process's memory, so it can hold anything, patient data and
credentials included (docs/PHI-PII-COLLECTION-POINTS.md). So:

  * the collector is off unless CORE_DUMPS_ENABLED is set, and every run needs
    a reason, which goes in the audit log (redacted, like tshark's);
  * binary dumps cannot be scanned or masked: a masked export leaves them out,
    an unmasked one carries them with a warning (packaging does this);
  * text crash reports (.crash) are scanned and masked like other tool files.

How it reads them, without exec into GE's pods: the pod specs (read-only, the
diagnostics namespaces) say which volume each container mounts at
/var/corefiles. A hostPath or an emptyDir is a folder on that pod's node, so
one short-lived root pod per node mounts those folders and the host's
/var/crash read-only, and copies the files onto the backend's data PVC (like
the Prometheus export, so large files never go through the exec stream). A
container with no volume there, or a PVC, is reported as not collectable.

Files keep where they came from:
  <node>/host/var-crash/...                          the host's crash folder
  <node>/pods/<namespace>/<pod>/<container>/...      a container's core files
and core_dumps.json lists every file (and every skipped one) with its source.
"""
import json
import posixpath
import re
import shlex
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from app.collectors import k8s
from app.collectors.base import Collector, CollectorResult, PluginConfigError, PluginError
from app.config import diagnostics_namespaces, settings
from app.secrets_loader import redact

MAX_REASON_LENGTH = 500
MAX_NODES = 10
MAX_PODS = 500            # per namespace
MAX_FILES = 1000          # per node: the listing comes back over exec (256 KB cap)
MANIFEST = "core_dumps.json"
HOST_DIR = "host/var-crash"

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(name: str) -> str:
    """A pod, container, node or namespace name as one safe path segment."""
    cleaned = _SAFE.sub("_", name or "").strip("._")
    return cleaned[:100] or "unnamed"


def _get(obj: Any, *path: str):
    for key in path:
        if obj is None:
            return None
        obj = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    return obj


@dataclass
class Source:
    """One folder to read on a node."""
    node: Optional[str]
    kind: str                  # "host" or "container"
    host_path: str             # the folder on the node
    rel: str                   # where its files go, under <node>/
    namespace: Optional[str] = None
    pod: Optional[str] = None
    container: Optional[str] = None


@dataclass
class Found:
    """What reading the pod specs found: folders to read and containers that cannot be read."""
    sources: list[Source] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    nodes: list[str] = field(default_factory=list)


def _volume_path(pod, volume_name: str) -> tuple[Optional[str], Optional[str]]:
    """(folder on the node, None) for a hostPath or emptyDir volume, else (None, why not)."""
    for v in _get(pod, "spec", "volumes") or []:
        if _get(v, "name") != volume_name:
            continue
        host = _get(v, "host_path", "path")
        if host:
            return host, None
        if _get(v, "empty_dir") is not None:
            uid = _get(pod, "metadata", "uid")
            if not uid:
                return None, "its emptyDir has no pod uid to find it by"
            root = settings.core_dumps_kubelet_root.rstrip("/")
            return f"{root}/pods/{uid}/volumes/kubernetes.io~empty-dir/{volume_name}", None
        return None, "its volume is not a hostPath or emptyDir, so it cannot be read from the node"
    return None, "its volume is not in the pod spec"


def container_sources(pods: list, namespace: str, folder: str) -> Found:
    """The folder behind `folder` in each running container of these pods."""
    found = Found()
    folder = posixpath.normpath(folder)
    for pod in pods:
        name = _get(pod, "metadata", "name") or "?"
        node = _get(pod, "spec", "node_name")
        if _get(pod, "status", "phase") not in (None, "Running"):
            continue                                   # an emptyDir only exists while the pod runs
        for c in _get(pod, "spec", "containers") or []:
            cname = _get(c, "name") or "?"
            where = f"{namespace}/{name}/{cname}"
            # The mount at the folder itself, or the closest one above it.
            best = None
            for m in _get(c, "volume_mounts") or []:
                mp = posixpath.normpath(_get(m, "mount_path") or "")
                if mp == folder or folder.startswith(mp.rstrip("/") + "/"):
                    if best is None or len(mp) > len(best[0]):
                        best = (mp, m)
            if best is None:
                continue                               # no volume: nothing on the node to read
            mp, m = best
            base, why = _volume_path(pod, _get(m, "name"))
            if base is None:
                found.notes.append(f"{where}: {folder} not collected: {why}.")
                continue
            if not node:
                found.notes.append(f"{where}: {folder} not collected: the pod is not on a node yet.")
                continue
            sub = _get(m, "sub_path") or ""
            if sub.startswith("/") or ".." in sub.split("/"):
                found.notes.append(f"{where}: {folder} not collected: its volume path is not usable.")
                continue
            parts = [base]
            if sub:
                parts.append(sub)
            if mp != folder:
                parts.append(posixpath.relpath(folder, mp))
            path = posixpath.normpath(posixpath.join(*parts))
            if not path.startswith("/") or ".." in path.split("/"):
                found.notes.append(f"{where}: {folder} not collected: its volume path is not usable.")
                continue
            found.sources.append(Source(
                node=node, kind="container", host_path=path,
                rel=f"pods/{safe_name(namespace)}/{safe_name(name)}/{safe_name(cname)}",
                namespace=namespace, pod=name, container=cname))
    return found


# Runs in the reader pod. Every interpolated value is our own config or a
# number; the paths come from shlex.quote. /src holds the read-only mounts in
# the same layout as the output, so a file's path under /src is its path in
# the output. find -type f never follows or lists symlinks. Each line out:
#   copied|skip <TAB> reason <TAB> size <TAB> mtime <TAB> path
_COPY_SH = r"""
set -u
OUT=__OUT__
MAXF=__MAXF__
LEFT=__LEFT__
mkdir -p "$OUT" || exit 3
cd /src || exit 3
ION=""
command -v ionice >/dev/null 2>&1 && ION="ionice -c3"
find . -type f 2>/dev/null | sort | head -n __MAXFILES__ | while IFS= read -r f; do
  rel=${f#./}
  size=$(stat -c %s "$f" 2>/dev/null) || continue
  mtime=$(stat -c %Y "$f" 2>/dev/null || echo 0)
  if [ "$size" -gt "$MAXF" ]; then printf 'skip\tover_file_cap\t%s\t%s\t%s\n' "$size" "$mtime" "$rel"; continue; fi
  if [ "$size" -gt "$LEFT" ]; then printf 'skip\tover_total_cap\t%s\t%s\t%s\n' "$size" "$mtime" "$rel"; continue; fi
  AVAIL=$(df -Pk "$OUT" | awk 'NR==2{print $4 * 1024}')
  if [ "$size" -ge "$AVAIL" ]; then printf 'skip\tno_room\t%s\t%s\t%s\n' "$size" "$mtime" "$rel"; continue; fi
  mkdir -p "$OUT/$(dirname "$rel")"
  if nice -n 19 $ION cp "$f" "$OUT/$rel.part" && mv "$OUT/$rel.part" "$OUT/$rel"; then
    LEFT=$((LEFT - size))
    printf 'copied\t-\t%s\t%s\t%s\n' "$size" "$mtime" "$rel"
  else
    rm -f "$OUT/$rel.part"
    printf 'skip\tcopy_failed\t%s\t%s\t%s\n' "$size" "$mtime" "$rel"
  fi
done
echo "__END__"
"""

SKIP_REASONS = {
    "over_file_cap": "larger than the per-file limit",
    "over_total_cap": "the total size limit was reached",
    "no_room": "the data volume did not have room",
    "copy_failed": "it could not be copied",
}


def _human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def parse_listing(text: str) -> tuple[list[dict], bool]:
    """(entries, finished) from the copy script's output; odd lines are ignored."""
    entries, finished = [], False
    for line in text.splitlines():
        if line == "__END__":
            finished = True
            continue
        parts = line.split("\t")
        if len(parts) != 5 or parts[0] not in ("copied", "skip"):
            continue
        status, reason, size, mtime, rel = parts
        if not size.isdigit() or ".." in rel.split("/") or rel.startswith("/"):
            continue
        entries.append({"status": status, "reason": None if reason == "-" else reason,
                        "size": int(size), "mtime": int(mtime) if mtime.isdigit() else None, "path": rel})
    return entries, finished


class CoreDumpsCollector(Collector):
    name = "core_dumps"
    display_name = "Core dump files"
    description = ("Copies the host's crash folder and each application container's core file "
                   "folder, labelled with the pod and container. Dumps can contain patient data.")

    def __init__(self, limits):
        super().__init__(limits)
        self._runner = None
        self._pods: list[str] = []
        self.reason = ""

    def configure(self, options):
        opts = dict(options or {})
        reason = opts.pop("reason", "")
        if opts:
            raise PluginConfigError(f"{self.name} got unexpected options: {sorted(opts)}")
        if not settings.core_dumps_enabled:
            raise PluginConfigError("Core dump collection can't run: CORE_DUMPS_ENABLED is not set.")
        if not isinstance(reason, str):
            raise PluginConfigError("core_dumps reason must be text")
        reason = reason.strip()
        if not reason:
            raise PluginConfigError("Core dumps can contain patient data: give a reason to collect them.")
        if len(reason) > MAX_REASON_LENGTH:
            raise PluginConfigError(f"core_dumps reason is limited to {MAX_REASON_LENGTH} characters")
        self.reason = reason
        self.options = {"reason": reason}

    def audit_fields(self):
        return {"core_dumps_reason": redact(self.reason),
                "core_dumps_host_path": settings.core_dumps_host_path,
                "core_dumps_container_path": settings.core_dumps_container_path}

    # -- cluster reads (read-only) -------------------------------------------

    def _make_runner(self):
        return k8s.get_pod_runner()

    def _core_api(self):
        return self._runner.api

    def _find(self, api) -> Found:
        from kubernetes.client.exceptions import ApiException

        found = Found()
        try:
            nodes = api.list_node(limit=MAX_NODES, _request_timeout=k8s.API_TIMEOUT_S)
            found.nodes = [n for n in (_get(x, "metadata", "name") for x in nodes.items or []) if n]
        except ApiException as e:
            found.notes.append(f"Could not list the nodes ({e.status}); only nodes running a source pod are read.")
        for ns in diagnostics_namespaces():
            try:
                pods = api.list_namespaced_pod(ns, limit=MAX_PODS, _request_timeout=k8s.API_TIMEOUT_S)
            except ApiException as e:
                why = "no permission" if e.status == 403 else f"error {e.status}"
                found.notes.append(f"Could not read the pods in {ns} ({why}); its containers were not checked.")
                continue
            part = container_sources(pods.items or [], ns, settings.core_dumps_container_path)
            found.sources += part.sources
            found.notes += part.notes
        for s in found.sources:
            if s.node not in found.nodes:
                found.nodes.append(s.node)
        if settings.core_dumps_host_path:
            for node in found.nodes or [None]:
                found.sources.append(Source(node=node, kind="host",
                                            host_path=settings.core_dumps_host_path, rel=HOST_DIR))
        return found

    # -- the reader pod ----------------------------------------------------------

    def _copy_script(self, out: Path, max_file: int, left: int) -> str:
        return (_COPY_SH.replace("__OUT__", shlex.quote(str(out)))
                .replace("__MAXF__", str(max_file)).replace("__LEFT__", str(left))
                .replace("__MAXFILES__", str(MAX_FILES)))

    def _create_reader(self, node: Optional[str], sources: list[Source]) -> str:
        timeout = settings.core_dumps_timeout_seconds
        pod = k8s.pod_name(self.name, self.job_id)
        self._pods.append(pod)                         # first, so cleanup() finds it
        volumes, mounts = [], []
        for i, s in enumerate(sources):
            volumes.append({"name": f"src-{i}", "hostPath": {"path": s.host_path, "type": "Directory"}})
            mounts.append({"name": f"src-{i}", "mountPath": f"/src/{s.rel}", "readOnly": True})
        volumes.append({"name": "out", "persistentVolumeClaim": {"claimName": settings.prometheus_tsdb_data_pvc}})
        mounts.append({"name": "out", "mountPath": settings.prometheus_tsdb_data_mount})
        self._runner.create(
            name=pod, tool=self.name, job_id=self.job_id,
            image=settings.core_dumps_image or settings.netshoot_image,
            command=["sleep", str(timeout + 120)], deadline_s=timeout + 180, limits=self.limits,
            run_as_user=0,
            # Read files owned by any user and write them into the backend-owned output dir.
            add_capabilities=("DAC_OVERRIDE",),
            extra_volumes=tuple(volumes), extra_mounts=tuple(mounts), node_name=node,
        )
        try:
            self._runner.wait_running(pod, settings.tool_pod_start_timeout_seconds)
        except PluginError as e:
            raise PluginError(
                f"core_dumps reader pod did not start on {node or 'a node'}: {e}",
                safe_reason="The core dump reader could not start: a folder may be missing on the node.",
            ) from None
        return pod

    def _start_reader(self, node: Optional[str], sources: list[Source]) -> tuple[Optional[str], list[Source], list[str]]:
        """Start the reader for a node: (pod, the sources it mounts, warnings).

        A hostPath of type Directory stops the pod from starting when the folder is missing. The container
        folders are volumes of pods running on this node, so they exist; the host's crash folder may not (it
        is not created on every OS). So if the pod cannot start, it is tried once more without the host
        folder, and the host folder is reported as skipped. The pod is None when nothing is left to read."""
        try:
            return self._create_reader(node, sources), sources, []
        except PluginError:
            rest = [s for s in sources if s.kind != "host"]
            if len(rest) == len(sources):
                raise                                  # no host folder to blame
            self._delete_pod(self._pods.pop())
        where = node or "the node"
        warning = (f"The host's crash folder {settings.core_dumps_host_path} could not be read on {where} "
                   "(it may not exist there), so it was skipped.")
        if not rest:
            return None, [], [warning]
        return self._create_reader(node, rest), rest, [warning]

    def _delete_pod(self, pod: str) -> None:
        try:
            self._runner.delete(pod)
        except Exception:                              # cleanup() tries again; never fail the run on it
            self._pods.append(pod)

    def _read_node(self, node: Optional[str], sources: list[Source], out: Path,
                   max_file: int, left: int) -> tuple[list[dict], list[str], list[Source]]:
        """Copy one node's folders: (entries, warnings, the sources that were read)."""
        timeout = settings.core_dumps_timeout_seconds
        pod, sources, warnings = self._start_reader(node, sources)
        if pod is None:
            return [], warnings, []
        res = self._runner.exec(pod, ["sh", "-c", self._copy_script(out, max_file, left)], timeout)
        entries, finished = parse_listing(res.stdout)
        if res.exit_code != 0 or not finished:
            warnings.append(f"Reading the core dump folders on {node or 'the node'} did not finish; "
                            "the files listed were collected.")
        return entries, warnings, sources

    def run(self, target_ip: str) -> CollectorResult:
        out_dir = self.require_output_dir()
        if self._pods:
            self.cleanup()
        self._runner = self._make_runner()
        found = self._find(self._core_api())
        warnings = list(found.notes)
        max_file = settings.core_dumps_max_file_mb * 1024 * 1024
        left = min(settings.core_dumps_max_total_mb, self.limits.max_output_mb) * 1024 * 1024

        files: list[dict] = []
        skipped: list[dict] = []
        by_node: dict[Optional[str], list[Source]] = {}
        for s in found.sources:
            by_node.setdefault(s.node, []).append(s)
        for node, sources in by_node.items():
            node_dir = safe_name(node) if node else "node"
            try:
                entries, w, sources = self._read_node(node, sources, out_dir / node_dir, max_file, left)
            except PluginError as e:
                if len(by_node) == 1:
                    raise
                warnings.append(f"{node}: {e.safe_reason or 'the core dump folders could not be read.'}")
                continue
            warnings += w
            if len(entries) >= MAX_FILES:
                warnings.append(f"{node or 'The node'} has more than {MAX_FILES} core dump files; "
                                f"only the first {MAX_FILES} were checked.")
            for e in entries:
                src = next((s for s in sources if e["path"] == s.rel or e["path"].startswith(s.rel + "/")), None)
                if src is None:
                    continue
                path = out_dir / node_dir / e["path"]
                original = posixpath.join(
                    settings.core_dumps_host_path if src.kind == "host" else settings.core_dumps_container_path,
                    e["path"][len(src.rel):].lstrip("/"))
                row = {"file": f"{node_dir}/{e['path']}", "node": node, "source": src.kind,
                       "namespace": src.namespace, "pod": src.pod, "container": src.container,
                       "original_path": original, "size": e["size"], "mtime": e["mtime"]}
                if e["status"] == "copied" and path.is_file():
                    files.append(row)
                    left -= e["size"]
                else:
                    skipped.append({**row, "reason": SKIP_REASONS.get(e["reason"] or "", "it was not copied")})
            if left <= 0:
                break

        manifest = out_dir / MANIFEST
        manifest.write_text(json.dumps({
            "host_path": settings.core_dumps_host_path,
            "container_path": settings.core_dumps_container_path,
            "files": files, "skipped": skipped, "notes": found.notes,
            "sources": [asdict(s) for s in found.sources],
        }, indent=2), encoding="utf-8")

        for reason in sorted({s["reason"] for s in skipped}):
            n = sum(1 for s in skipped if s["reason"] == reason)
            warnings.append(f"{n} core dump file{'s' if n != 1 else ''} skipped: {reason}.")
        if files:
            warnings.append("Core dumps can contain patient data and cannot be masked: a masked export "
                            "leaves binary dumps out; an unmasked one includes them as they are.")
        total = sum(f["size"] for f in files)
        containers = len({(f["namespace"], f["pod"], f["container"]) for f in files if f["source"] == "container"})
        host = sum(1 for f in files if f["source"] == "host")
        if files:
            summary = (f"{len(files)} core dump file{'s' if len(files) != 1 else ''} collected ({_human(total)}): "
                       f"{host} from the host's crash folder, {len(files) - host} from {containers} container"
                       f"{'s' if containers != 1 else ''}.")
        else:
            summary = "No core dump files found."
        return CollectorResult(
            tool=self.name,
            artifact_paths=[str(out_dir / f["file"]) for f in files] + [str(manifest)],
            summary=summary,
            warnings=warnings,
        )

    def cleanup(self) -> None:
        if self._runner:
            for pod in self._pods:
                self._runner.delete(pod)
        self._pods = []
