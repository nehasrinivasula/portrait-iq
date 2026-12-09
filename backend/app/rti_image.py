"""
SCRUM-123: prepare GE's RTI tools image for download ON DEMAND, and take it away again.

The image is ~10 GB and lives in the node's container runtime. It used to be exported by hand
(`make rti-tools-image`, over ssh) and then sat on the node's disk for good. This does it from the app:

  1. The signed-in app asks POST /api/downloads/rti-tools/prepare.
  2. A short-lived pod (the RTI image export pod) reads the image out of the node's runtime into the
     folder the web pod serves (/downloads/rti-tools.tar). It does that by running the node's own
     `k3s ctr` through a read-only mount of the node's filesystem (chroot), the same command the make
     target ran over ssh. Only the tools folder is writable.
  3. When the tar has been checked end to end the pod becomes READY and the ticketed download
     (app/downloads.py) works. The Run page polls GET .../status.
  4. The pod deletes the file when the keep time runs out, when it is told to stop (Remove, the
     sign-out wipe, the startup sweep: see GRACEFUL_POD_PREFIXES in collectors/k8s.py), and on any
     failure. A new prepare also clears any file left by a crashed one.

There is no state kept by the backend: the pod IS the state, so a backend restart loses nothing.

Off unless RTI_EXPORT=true (settings.rti_export_enabled): it mounts the node's filesystem read-only and
puts ~10 GB on the node's disk while it exists.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from app.audit import log_action
from app.auth import User, get_active_user
from app.collectors import k8s
from app.collectors.base import PluginError
from app.config import settings
from app.db import get_db
from app.messages import ASK_ADMIN

log = logging.getLogger(__name__)

router = APIRouter()

TOOL = "rti-image-export"
FILE_NAME = "rti-tools.tar"

# Exit codes of the export script, as the container reports them.
_FAILURES = {
    20: "The RTI tools image is not on the system's node. Ask whoever looks after Portrait IQ to load it.",
    21: "The system's node would not let the app read its container runtime.",
    22: "The node does not have enough free disk space for the ~10 GB image.",
    23: "The image could not be read out of the node's container runtime.",
    24: "Preparing the image took too long and was stopped.",
    25: "The prepared image file did not read back correctly, so it was removed.",
}

# Runs in the pod's shell. Values come in as environment variables (our own settings), never spliced into
# the text. `chroot /host` runs the NODE's own k3s with the NODE's libraries, whatever this pod's image is.
# Everything the pod writes goes to ONE folder (the tools folder, mounted writable); the rest of the node is
# read-only. The EXIT trap removes both the half-written file and the finished one, so every way out
# (done, failed, told to stop, deadline) leaves nothing behind.
_SCRIPT = r"""
set -u
H=/host
DIR="$H$TOOLS"
OUT="$DIR/rti-tools.tar"
PART="$DIR/.rti-tools.tar.part"
CHILD=""
cleanup() { rm -f "$PART" "$OUT"; }
# A shell runs a trap only after the foreground command ends, so the long jobs below run in the background
# and are waited on; `wait` returns the moment TERM arrives. The trap stops the job first (so it cannot
# write the file again), then exits, and the EXIT trap removes what is left.
stop() { [ -n "$CHILD" ] && { kill "$CHILD" 2>/dev/null; wait "$CHILD" 2>/dev/null; }; exit 143; }
trap stop TERM INT
trap cleanup EXIT
cleanup
bg() { "$@" & CHILD=$!; wait "$CHILD"; RC=$?; CHILD=""; return "$RC"; }
# Lowest CPU priority, and lowest disk priority where the image has ionice: this moves ~10 GB.
LOW="nice -n 19"
command -v ionice >/dev/null 2>&1 && LOW="ionice -c3 nice -n 19"
node() { chroot "$H" /usr/bin/env PATH="$NODE_PATH" "$@"; }

if ! node $CTR images ls -q >/tmp/images.txt 2>/tmp/err.txt; then
  echo "cannot use the node's container runtime:"; head -c 500 /tmp/err.txt; exit 21
fi
grep -Fq "$REF" /tmp/images.txt || { echo "image $REF is not in the node's runtime"; exit 20; }

AVAIL=$(df -Pk "$DIR" | awk 'NR==2{print $4}')
if [ -z "$AVAIL" ] || [ "$AVAIL" -lt "$MIN_KB" ]; then
  echo "only ${AVAIL:-0} KB free on the node, need $MIN_KB"; exit 22
fi

echo "exporting $REF"
bg timeout "$EXPORT_S" $LOW chroot "$H" /usr/bin/env PATH="$NODE_PATH" $CTR images export "$TOOLS/.rti-tools.tar.part" "$REF"
RC=$?
if [ "$RC" -eq 124 ]; then echo "export timed out"; exit 24; fi
if [ "$RC" -ne 0 ] || [ ! -s "$PART" ]; then echo "export failed (exit $RC)"; exit 23; fi

echo "checking the archive"
bg $LOW tar -tf "$PART" >/dev/null || { echo "archive does not read end to end"; exit 25; }
chmod 644 "$PART"
mv -f "$PART" "$OUT"
touch /tmp/ready
echo "ready; keeping it for $KEEP_S seconds"
sleep "$KEEP_S" &
wait $!
exit 0
"""


def _state_message(state: str, exit_code: int | None = None) -> str:
    if state == "off":
        return f"Preparing the image from the app is switched off. {ASK_ADMIN}"
    if state == "none":
        return "The image is not prepared. Preparing it takes several minutes."
    if state == "preparing":
        return "Preparing the image. This takes several minutes; keep this page open."
    if state == "ready":
        return ("The image is ready to download. It is removed from the system as soon as the download finishes, "
                f"or {settings.rti_export_keep_minutes} minutes after it is ready.")
    if state == "expired":
        return "The prepared image was removed from the system (its time ran out). Prepare it again to download it."
    if state == "failed":
        if exit_code in _FAILURES:
            return _FAILURES[exit_code]
        if exit_code in (137, 143):
            return "Preparing the image was stopped."
        return "The image could not be prepared. Try again; if it keeps failing, tell whoever looks after Portrait IQ."
    return ""


def _runner() -> k8s.PodRunner:
    return k8s.get_pod_runner()


def _current(runner) -> tuple[str, k8s.PodState] | None:
    """The newest export pod and its state, or None."""
    pods = sorted((p for p in runner.list_tool_pods() if p.tool == TOOL),
                  key=lambda p: p.created_at or "", reverse=True)
    for p in pods:
        st = runner.read_state(p.name)
        if st is not None:
            return p.name, st
    return None


def status_dict() -> dict:
    base = {"enabled": settings.rti_export_enabled, "keep_minutes": settings.rti_export_keep_minutes}
    if not settings.rti_export_enabled:
        return {**base, "state": "off", "message": _state_message("off")}
    try:
        cur = _current(_runner())
    except Exception as e:     # noqa: BLE001  the cluster could not be read: say so rather than guess
        log.warning("rti image: could not read the export pod: %s", e)
        return {**base, "state": "unknown",
                "message": "Could not check on the image. Try again in a minute."}
    if cur is None:
        return {**base, "state": "none", "message": _state_message("none")}
    _, st = cur
    if st.phase == "Succeeded":
        state, code = "expired", None
    elif st.phase == "Failed":
        state, code = "failed", st.exit_code
    elif st.phase == "Running" and st.ready:
        state, code = "ready", None
    else:
        state, code = "preparing", None
    return {**base, "state": state, "message": _state_message(state, code)}


def _pod_spec() -> dict:
    tools = settings.rti_export_path.rstrip("/") or "/"
    keep_s = settings.rti_export_keep_minutes * 60
    return {
        "containers": [{
            "name": "export",
            "image": settings.netshoot_image,
            "imagePullPolicy": settings.tool_image_pull_policy,
            "command": ["sh", "-c", _SCRIPT],
            "env": [
                {"name": "HOME", "value": "/tmp"},
                {"name": "TOOLS", "value": tools},
                {"name": "REF", "value": settings.rti_image},
                {"name": "CTR", "value": settings.rti_export_ctr},
                {"name": "MIN_KB", "value": str(settings.rti_export_min_free_gb * 1024 * 1024)},
                {"name": "EXPORT_S", "value": str(settings.rti_export_timeout_seconds)},
                {"name": "KEEP_S", "value": str(keep_s)},
                {"name": "NODE_PATH", "value": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"},
            ],
            # Root, so it can use the node's runtime socket; SYS_CHROOT is the one capability it needs.
            "securityContext": {
                "runAsUser": 0,
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"], "add": ["SYS_CHROOT"]},
            },
            "resources": {"requests": {"cpu": "10m", "memory": "32Mi"},
                          "limits": {"cpu": "500m", "memory": "256Mi"}},
            "readinessProbe": {"exec": {"command": ["test", "-f", "/tmp/ready"]}, "periodSeconds": 5},
            "volumeMounts": [
                {"name": "tmp", "mountPath": "/tmp"},
                {"name": "node-root", "mountPath": "/host", "readOnly": True},
                # The one writable place, laid over the read-only node mount.
                {"name": "tools-dir", "mountPath": f"/host{tools}"},
            ],
        }],
        "volumes": [
            {"name": "tmp", "emptyDir": {"sizeLimit": "16Mi"}},
            {"name": "node-root", "hostPath": {"path": "/", "type": "Directory"}},
            {"name": "tools-dir", "hostPath": {"path": tools, "type": "DirectoryOrCreate"}},
        ],
        # Time to remove the file when told to stop.
        "terminationGracePeriodSeconds": k8s.GRACEFUL_DELETE_SECONDS,
        "automountServiceAccountToken": False,
    }


def prepare() -> dict:
    """Start preparing the image unless it is already being prepared or ready."""
    if not settings.rti_export_enabled:
        return status_dict()
    runner = _runner()
    cur = _current(runner)
    if cur is not None and cur[1].phase in ("Pending", "Running"):
        return status_dict()
    if cur is not None:                       # a finished or failed pod: clear it, then start fresh
        runner.delete(cur[0])
        runner.wait_gone(cur[0], 60)
    name = k8s.pod_name(TOOL, None)
    deadline = settings.rti_export_timeout_seconds + settings.rti_export_keep_minutes * 60 + 300
    runner.create_manifest(name=name, tool=TOOL, job_id=None, spec=_pod_spec(), deadline_s=deadline)
    return status_dict()


def remove() -> dict:
    """Stop the pod. Its trap deletes the file; this waits for the pod to be gone so the answer is true."""
    runner = _runner()
    cur = _current(runner)
    if cur is not None:
        runner.delete(cur[0])
        if not runner.wait_gone(cur[0], k8s.GRACEFUL_DELETE_SECONDS + 40):
            raise PluginError(f"export pod {cur[0]} did not go away",
                              safe_reason="The prepared image is still being removed. Check again in a minute.")
    return status_dict()


def remove_quietly() -> None:
    """remove() for a background thread: nobody is waiting for the answer, so failures go to the log."""
    try:
        remove()
    except Exception:      # noqa: BLE001
        log.exception("rti image: could not remove the image after it was downloaded")


# -- routes ----------------------------------------------------------------------------------------------

@router.get("/rti-tools/status")
def get_status(user: User = Depends(get_active_user)):
    return status_dict()


@router.post("/rti-tools/prepare")
def post_prepare(response: Response, db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    if not settings.rti_export_enabled:
        response.status_code = status.HTTP_409_CONFLICT
        return status_dict()
    try:
        out = prepare()
    except PluginError as e:
        response.status_code = status.HTTP_502_BAD_GATEWAY
        return {**status_dict(), "message": e.safe_reason or "Could not start preparing the image."}
    log_action(db, user.id, "rti_image_prepare", f"state={out['state']}", session_id=user.session_id)
    return out


@router.delete("/rti-tools")
def delete_image(response: Response, db: Session = Depends(get_db), user: User = Depends(get_active_user)):
    if not settings.rti_export_enabled:
        response.status_code = status.HTTP_409_CONFLICT
        return status_dict()
    try:
        out = remove()
    except PluginError as e:
        response.status_code = status.HTTP_502_BAD_GATEWAY
        return {**status_dict(), "message": e.safe_reason or "Could not remove the image."}
    log_action(db, user.id, "rti_image_remove", f"state={out['state']}", session_id=user.session_id)
    return out
