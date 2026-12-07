import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../api";
import { dashboardSrc, startViewer, stopViewer, viewerStatus, type ViewerHandle } from "./tsdbViewerApi";

// SCRUM-131: view an exported prometheus_tsdb archive as Grafana graphs, served
// from the cluster and framed here. Runs on the MiniEdge, so one viewer at a
// time and it's torn down on Stop (and auto-exits after a while).
export default function TsdbViewer({ jobId, autoStart = false }: { jobId: string; autoStart?: boolean }) {
  const [handle, setHandle] = useState<ViewerHandle | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const live = useRef(true);
  const autoStarted = useRef(false);

  useEffect(() => {
    live.current = true;
    // Reattach if a viewer is already running for this job (e.g. after a reload).
    viewerStatus()
      .then((s) => {
        if (!live.current) return;
        if (s.active && s.job_id === jobId && s.view_url) {
          setHandle({ job_id: jobId, view_url: s.view_url, from_ms: s.from_ms ?? null, to_ms: s.to_ms ?? null });
        } else if (autoStart && !autoStarted.current) {
          // Arrived by pressing "View in Grafana": start it now (once).
          autoStarted.current = true;
          void start();
        }
      })
      .catch(() => undefined);
    return () => { live.current = false; };
  }, [jobId]);

  async function start() {
    setBusy(true); setError(null);
    try {
      const h = await startViewer(jobId);
      if (live.current) setHandle(h);
    } catch (e) {
      if (live.current) {
        setError(e instanceof ApiError
          ? (e.status === 409 ? "The metrics viewer is turned off on this server. Ask whoever looks after Portrait IQ to turn it on; your other tools still work." : e.message)
          : "Couldn't start the viewer. Try again in a minute; a large metrics export can take a few minutes to open.");
      }
    } finally {
      if (live.current) setBusy(false);
    }
  }

  async function stop() {
    setBusy(true); setError(null);
    try {
      await stopViewer();
      if (live.current) setHandle(null);
    } catch {
      if (live.current) setError("Couldn't stop the viewer. Try again; it also stops by itself when its time limit runs out.");
    } finally {
      if (live.current) setBusy(false);
    }
  }

  return (
    <section className="tsdb-viewer">
      <p className="muted" style={{ marginTop: 0 }}>
        The exported metrics as graphs over the capture window. Runs on the cluster; nothing is copied
        to this machine. The data is unmasked, so handle it like the export.
      </p>

      {error && (
        <div className="alert error" role="alert"><strong>{error}</strong></div>
      )}

      {!handle ? (
        <button type="button" className="btn" onClick={start} disabled={busy}>
          {busy ? "Starting the viewer… this can take a minute" : error ? "Try again" : "Start the viewer"}
        </button>
      ) : (
        <>
          <div style={{ display: "flex", gap: ".5rem", alignItems: "center", marginBottom: ".5rem" }}>
            <button type="button" className="btn ghost" onClick={stop} disabled={busy}>
              {busy ? "Stopping…" : "Stop viewer"}
            </button>
            <a className="btn ghost" href={dashboardSrc(handle)} target="_blank" rel="noreferrer">Open full screen</a>
          </div>
          <iframe
            title="Captured TSDB in Grafana"
            src={dashboardSrc(handle)}
            style={{ width: "100%", height: "max(560px, calc(100vh - 300px))", border: "1px solid var(--line)", borderRadius: "6px", background: "#fff" }}
          />
        </>
      )}
    </section>
  );
}
