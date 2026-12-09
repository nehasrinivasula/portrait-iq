from sqlalchemy.orm import Session

from app.models import AuditLogEntry

# What the audit shows: the FE's setup, the logs brought in, the tools a run
# deployed and their results, their removal, and the export. The same story
# the export's audit.json tells. Page views, filters, sign-in and sign-out are
# left out: one FE per app instance, so they say nothing an export does not.
TRACKED = frozenset({
    # setup before a run
    "connect", "connectivity_check", "discover", "device_add", "device_update",
    "rti_image_prepare", "rti_image_remove",
    # logs brought in
    "acquire_logs", "upload",
    # building and removing snaps on the live CMS
    "cms_snap_generate_request", "cms_snap_generated", "cms_snap_request_refused", "cms_snap_deleted", "cms_snap_delete_failed",
    # the run: tools deployed, steps, results
    "job_start", "job_step", "job_status", "job_interrupted", "tool_result", "plugin_cleanup_failed",
    # removing the tools afterwards (spec: return the environment to its original state)
    "cleanup_choice", "cleanup_item", "tool_pods_swept",
    # the export
    "package_create", "package_ready", "package_failed", "package_download",
})


def log_action(
    db: Session,
    actor: str,
    action: str,
    detail: str = "",
    *,
    session_id: str | None = None,
) -> None:
    """Record one action. Every call is stored (the session-end wipe removes them);
    the Audit page and the export show only TRACKED ones."""
    entry = AuditLogEntry(actor=actor, session_id=session_id, action=action, detail=detail)
    db.add(entry)
    db.commit()
