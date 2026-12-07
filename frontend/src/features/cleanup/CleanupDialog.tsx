import { useCallback, useEffect, useId, useRef, useState } from "react";
import { ApiError } from "../../api";
import {
  banner, chooseCleanup, countSelection, describeSelection, getCleanup, groupTitle, hasPendingPods, outcomeSummary,
  pendingIds,
  type CleanupOutcome, type CleanupStatus,
} from "./cleanupApi";
import { cleanupCmsSnaps, getCmsStatus } from "../logs/logsApi";
import "./cleanup.css";

interface Props {
  /** "logout": the engineer is ending the session; everything is wiped (backend cleanup/wipe.py).
   *  "restart": leftovers found after a crash or restart. */
  context: "logout" | "restart";
  /** Close without signing out (logout) or decide later (restart). */
  onClose: () => void;
  /** Logout only: called when the engineer finishes and signs out. */
  onSignOut?: (leftoversUndecided: number) => void;
}

/** The cleanup choice: what is left on the system, per run, and what to do with it (requirement: known clean state). */
export default function CleanupDialog({ context, onClose, onSignOut }: Props) {
  const ref = useRef<HTMLDialogElement>(null);
  const uid = useId();
  const [status, setStatus] = useState<CleanupStatus | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<string[] | null>(null);   // ids waiting for "Yes, remove"
  const [outcomes, setOutcomes] = useState<CleanupOutcome[] | null>(null);
  const logout = context === "logout";
  // Snaps this app built on the CMS: signing out wipes the record of them, so the engineer decides now.
  const [snaps, setSnaps] = useState<string[]>([]);
  const [snapBusy, setSnapBusy] = useState(false);
  const [snapError, setSnapError] = useState<string | null>(null);

  useEffect(() => {
    if (!logout) return;
    getCmsStatus().then((c) => setSnaps(c.generate_enabled ? c.built_snaps : [])).catch(() => undefined);
  }, [logout]);

  async function deleteSnapsAndSignOut() {
    setSnapBusy(true);
    setSnapError(null);
    try {
      const r = await cleanupCmsSnaps();
      if (r.failed.length) {
        setSnaps(r.failed);
        setSnapError(`Deleted ${r.deleted.length}; ${r.failed.length} could not be deleted. ${r.problem ?? ""}`);
        return;
      }
      onSignOut?.(0);
    } catch (e) {
      setSnapError(e instanceof ApiError && e.status !== 0 ? e.message : "Can't reach the server.");
    } finally {
      setSnapBusy(false);
    }
  }

  const load = useCallback(async () => {
    setLoadError(false);
    try {
      const s = await getCleanup();
      setStatus(s);
      setPicked(new Set(pendingIds(s)));
    } catch {
      setLoadError(true);
    }
  }, []);

  useEffect(() => { if (!logout) void load(); }, [load, logout]);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (typeof el.showModal === "function") { if (!el.open) el.showModal(); } else el.setAttribute("open", "");
  }, []);

  async function run(action: "remove" | "keep", ids: string[]) {
    if (!ids.length) return;
    setBusy(true);
    setError(null);
    setConfirm(null);
    try {
      const r = await chooseCleanup(action, context, ids);
      setOutcomes(r.outcomes);
      setStatus(r.status);
      setPicked(new Set(pendingIds(r.status)));
    } catch (e) {
      setError(e instanceof ApiError && e.status !== 0 ? e.message : "Can't reach the server.");
    } finally {
      setBusy(false);
    }
  }

  const toggle = (id: string) =>
    setPicked((p) => { const n = new Set(p); if (n.has(id)) n.delete(id); else n.add(id); return n; });

  const b = status && banner(status);
  const pending = status?.state === "pending";
  const chosen = [...picked];
  const title = logout ? "Before you sign out" : "Leftovers from an interrupted run";

  return (
    <dialog ref={ref} className="cleanup-dialog" aria-labelledby={`${uid}-t`}
      onCancel={(e) => { e.preventDefault(); if (!busy) onClose(); }}>
      <h2 id={`${uid}-t`}>{title}</h2>
      {logout ? (
        <>
          <p>
            Signing out removes everything Portrait IQ put on this system: the diagnostic tools it deployed, the logs
            it pulled, your runs and findings, and your exports. Nothing is kept on the server.
          </p>
          <p className="muted">
            Download any export you need first. A run that is still going finishes before anything is removed.
          </p>
          {snaps.length > 0 && (
            <div className="alert warn" role="group" aria-label="CMS snaps left on the CMS">
              <strong>{snaps.length} CMS log snap{snaps.length === 1 ? "" : "s"} built by this app {snaps.length === 1 ? "is" : "are"} still on the CMS</strong>
              About 63 MB per 5 minutes each. Signing out forgets that this app built {snaps.length === 1 ? "it" : "them"}, so
              {" "}{snaps.length === 1 ? "it" : "they"} would stay on the customer system until someone deletes {snaps.length === 1 ? "it" : "them"} there.
              {snapError && <span className="error-text" role="alert"> {snapError}</span>}
            </div>
          )}
          <div className="cleanup-actions">
            {snaps.length > 0 ? (
              <>
                <button type="button" className="btn" autoFocus disabled={snapBusy} onClick={() => void deleteSnapsAndSignOut()}>
                  {snapBusy ? "Deleting…" : "Delete the snaps, sign out and remove everything"}
                </button>
                <button type="button" className="btn ghost" disabled={snapBusy} onClick={() => onSignOut?.(0)}>
                  Keep the snaps on the CMS and sign out
                </button>
              </>
            ) : (
              <button type="button" className="btn" autoFocus onClick={() => onSignOut?.(0)}>Sign out and remove everything</button>
            )}
            <button type="button" className="btn ghost" disabled={snapBusy} onClick={onClose}>Cancel</button>
          </div>
        </>
      ) : (
        <p className="muted">
          The backend restarted while a run was going. These were left behind. Remove them or keep them; nothing is removed unless you choose it.
        </p>
      )}

      {!logout && !status && !loadError && <p role="status">Checking what is left on the system…</p>}
      {loadError && (
        <div className="alert error" role="alert">
          <strong>Couldn't check what is left</strong>
          Check the connection to the server. <button type="button" className="btn ghost" onClick={() => void load()}>Try again</button>
        </div>
      )}

      {status && b && (
        <>
          <div className={`alert ${b.kind}`} role="status">
            <strong>{b.title}</strong>{b.body}
          </div>

          {status.groups.length > 0 && (
            <div className="cleanup-groups">
              {status.groups.map((g) => (
                <section key={g.job_id} aria-label={groupTitle(g)}>
                  <h3>{groupTitle(g)}</h3>
                  <ul>
                    {g.items.map((i) => (
                      <li key={i.id}>
                        <label>
                          {!i.kept && !i.active ? (
                            <input type="checkbox" checked={picked.has(i.id)} onChange={() => toggle(i.id)} disabled={busy} />
                          ) : null}
                          <span className="cleanup-label">{i.label}</span>
                          <span className="muted"> {i.detail}</span>
                          {i.kept && <span className="chip">Kept</span>}
                          {i.active && <span className="chip" title="Still running, so it can't be removed">In use</span>}
                        </label>
                      </li>
                    ))}
                  </ul>
                </section>
              ))}
              {status.groups.some((g) => g.items.some((i) => i.kind === "files" && !i.kept)) && (
                <p className="muted">
                  Removing collected files deletes that run's partial results from this machine. Its export
                  (the zip under Export) and logs already imported into the Logs page stay.
                </p>
              )}
            </div>
          )}

          {outcomes && <p role="status">{outcomeSummary(outcomes)}</p>}
          {outcomes?.filter((o) => o.result === "failed").map((o) => (
            <div className="alert error" role="alert" key={o.id}><strong>{o.id.split(":")[1]}</strong>{o.reason ?? "Could not be removed."}</div>
          ))}
          {error && <div className="alert error" role="alert"><strong>Nothing was changed</strong>{error}</div>}

          {confirm && (
            <div className="alert warn" role="alertdialog" aria-label="Confirm removal">
              <strong>Remove {describeSelection(countSelection(status, confirm))}?</strong>
              This can't be undone.
              <div className="cleanup-actions">
                <button type="button" className="btn" autoFocus disabled={busy} onClick={() => void run("remove", confirm)}>Yes, remove</button>
                <button type="button" className="btn ghost" disabled={busy} onClick={() => setConfirm(null)}>Back</button>
              </div>
            </div>
          )}

          {pending && !confirm && hasPendingPods(status) && (
            <p className="muted">
              Pods you keep still stop by themselves when their time limit runs out (about 20 minutes for a packet
              capture), and anything still inside them is lost then. Files on this machine stay until you remove them.
            </p>
          )}

          {!confirm && (
            <div className="cleanup-actions">
              {pending && (
                <>
                  <button type="button" className="btn" disabled={busy || !chosen.length} onClick={() => setConfirm(chosen)}>
                    Remove selected ({chosen.length})
                  </button>
                  <button type="button" className="btn ghost" disabled={busy || !chosen.length} onClick={() => void run("keep", chosen)}>
                    Keep selected for later
                  </button>
                </>
              )}
              <button type="button" className="btn ghost" disabled={busy} onClick={onClose}>{pending ? "Decide later" : "Close"}</button>
            </div>
          )}
        </>
      )}
    </dialog>
  );
}
