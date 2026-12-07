import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { listExports, stopViewer, viewerStatus, type TsdbExport, type ViewerStatus } from "./tsdbViewerApi";
import "./jobResults.css";

const viewerPath = (jobId: string) => `/jobs/${encodeURIComponent(jobId)}/results/prometheus_tsdb/viewer`;

/** Pick a Prometheus TSDB export and open it in the Grafana viewer, without going through a run's results page. */
export default function GrafanaViewPage() {
  const [exports, setExports] = useState<TsdbExport[] | null>(null);
  const [running, setRunning] = useState<ViewerStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [loadKey, setLoadKey] = useState(0);

  useEffect(() => {
    let live = true;
    setError(null);
    Promise.all([listExports(), viewerStatus().catch(() => ({ active: false }) as ViewerStatus)])
      .then(([e, v]) => { if (live) { setExports(e); setRunning(v); } })
      .catch(() => { if (live) setError("Couldn't load the exports. Try again."); });
    return () => { live = false; };
  }, [loadKey]);

  async function stop() {
    setBusy(true);
    try { await stopViewer(); setRunning({ active: false }); } catch { setError("Couldn't stop the viewer. Try again; it also stops by itself when its time limit runs out."); }
    finally { setBusy(false); }
  }

  const runningJob = running?.active ? running.job_id : undefined;

  return (
    <div className="job-results">
      <h1>Grafana Viewer</h1>
      <p className="muted">
        View a Prometheus TSDB export as Grafana graphs. Only one viewer runs at a time, so opening another export replaces it.
      </p>

      {error && (
        <div className="alert error" role="alert">
          <strong>{error}</strong>
          <button type="button" className="btn ghost" onClick={() => setLoadKey((k) => k + 1)}>Try again</button>
        </div>
      )}

      {runningJob && (
        <div className="alert info" role="status">
          <strong>A viewer is running for run {runningJob.slice(0, 8)}.</strong>
          <div className="job-actions">
            <Link className="btn" to={viewerPath(runningJob)}>Open it</Link>
            <button type="button" className="btn ghost" onClick={stop} disabled={busy}>{busy ? "Stopping…" : "Stop viewer"}</button>
          </div>
        </div>
      )}

      {!error && exports === null && <p className="muted" role="status">Loading…</p>}
      {exports !== null && exports.length === 0 && (
        <p className="muted">
          No TSDB exports yet. On <Link to="/run">Run diagnostics</Link>, choose Prometheus TSDB export, and it will appear here when it finishes.
        </p>
      )}
      {exports !== null && exports.length > 0 && (
        <ol className="job-results-list" aria-label="TSDB exports">
          {exports.map((x) => (
            <li key={x.job_id} className="job-check">
              <span>
                <strong style={{ color: "inherit" }}>Run <code>{x.job_id.slice(0, 8)}</code></strong>
                {x.created_at && <span className="muted"> · {new Date(x.created_at + "Z").toLocaleString()}</span>}
                {x.summary && <><br /><span className="muted">{x.summary}</span></>}
              </span>
              <Link className="btn" to={viewerPath(x.job_id)} state={{ autoStart: true, from: "grafana" }}>
                {runningJob === x.job_id ? "Open viewer" : "View in Grafana"}
              </Link>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}
