import { useState } from "react";
import { ApiError } from "../../api";
import { cleanupCmsSnaps } from "../logs/logsApi";
import { SNAP_FATE } from "../logs/cmsSnapWindow";

interface Props {
  /** Snaps this app built that are still on the CMS. */
  built: string[];
  /** Called after a cleanup, so the page can re-read what is left. */
  onDone: () => void;
}

/** Shown when snaps this app built are still on the CMS (an export that left one out, or a newer snap, leaves them there). */
export default function CmsSnapCleanup({ built, onDone }: Props) {
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ ok: boolean; text: string } | null>(null);
  if (built.length === 0 && !message) return null;
  const n = built.length;

  const run = async () => {
    setBusy(true);
    setMessage(null);
    try {
      const r = await cleanupCmsSnaps();
      setMessage(r.failed.length
        ? { ok: false, text: `Deleted ${r.deleted.length}; ${r.failed.length} could not be deleted. ${r.problem ?? ""}` }
        : { ok: true, text: `Deleted ${r.deleted.length} snap${r.deleted.length === 1 ? "" : "s"} from the CMS.` });
    } catch (e) {
      setMessage({ ok: false, text: e instanceof ApiError && e.status !== 0 ? e.message : "Can't reach the server." });
    } finally {
      setBusy(false);
      setConfirm(false);
      onDone();
    }
  };

  return (
    <div className="cms-option cms-cleanup" role="group" aria-label="CMS snaps left on the CMS">
      {n > 0 && <p className="muted">
        {n} snap{n === 1 ? "" : "s"} built by this app {n === 1 ? "is" : "are"} still on the CMS (about 63 MB per 5 minutes each).
        An export that did not include {n === 1 ? "it" : "them"} leaves {n === 1 ? "it" : "them"} there. {SNAP_FATE}
      </p>}
      {n > 0 && (confirm ? (
        <span className="confirm-inline">
          <span>Delete {n === 1 ? "it" : `all ${n}`} from the CMS? This can't be undone.</span>
          <button type="button" className="btn danger" disabled={busy} onClick={run}>{busy ? "Deleting…" : "Delete from the CMS"}</button>
          <button type="button" className="btn ghost" disabled={busy} onClick={() => setConfirm(false)}>Cancel</button>
        </span>
      ) : (
        <button type="button" className="btn ghost" onClick={() => setConfirm(true)}>Delete {n === 1 ? "it" : `these ${n}`} from the CMS</button>
      ))}
      {message && <p className={message.ok ? "muted" : "error-text"} role={message.ok ? "status" : "alert"}>{message.text}</p>}
    </div>
  );
}
