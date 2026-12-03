import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../api";
import { dashboardSrc, startViewer, stopViewer, viewerStatus, type ViewerHandle } from "./tsdbViewerApi";

// SCRUM-131: view an exported prometheus_tsdb archive as Grafana graphs, served
// from the cluster and framed here. Runs on the MiniEdge, so one viewer at a
// time and it's torn down on Stop (and auto-exits after a while).
export default function TsdbViewer({ jobId }: { jobId: string }) {
  const [handle, setHandle] = useState<ViewerHandle | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const live = useRef(true);

  useEffect(() => {
    live.current = true;
    // Reattach if a viewer is already running for this job (e.g. after a reload).
    viewerStatus()
      .then((s) => {
        if (live.current && s.active && s.job_id === jobId && s.view_url) {
          setHandle({ job_id: jobId, view_url: s.view_url, from_ms: s.from_ms ?? null, to_ms: s.to_ms ?? null });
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
          ? (e.status === 409 ? "The TSDB viewer isn't enabled on this deployment." : e.message)
          : "Couldn't start the viewer.");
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
      if (live.current) setError("Couldn't stop the viewer.");
    } finally {
      if (live.current) setBusy(false);
    }
  }

  return (
    <section className="tsdb-viewer" style={{ marginTop: "1.5rem" }}>
      <h2 style={{ marginBottom: ".25rem" }}>View in Grafana</h2>
      <p className="muted" style={{ marginTop: 0 }}>
        Opens the exported metrics as graphs over the capture window. Runs on the cluster;
        nothing is copied to this machine. The data is unmasked — handle like the export.
      </p>

      {error && (
        <div className="alert error" role="alert"><strong>{error}</strong></div>
      )}

      {!handle ? (
        <button type="button" className="btn" onClick={start} disabled={busy}>
          {busy ? "Starting the viewer…" : "View in Grafana"}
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
            style={{ width: "100%", height: "720px", border: "1px solid var(--border, #ccc)", borderRadius: "6px", background: "#fff" }}
          />
        </>
      )}
    </section>
  );
}
