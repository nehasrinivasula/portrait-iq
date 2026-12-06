import { Link, useLocation, useParams } from "react-router-dom";
import TsdbViewer from "./TsdbViewer";
import "./jobResults.css";

/** The Grafana viewer for one run's Prometheus TSDB export (SCRUM-131), on its own page. */
export default function TsdbViewerPage() {
  const { jobId = "" } = useParams<{ jobId: string }>();
  const state = useLocation().state as { autoStart?: boolean; from?: string } | null;
  const arrivedByButton = state?.autoStart === true;
  return (
    <div className="job-results">
      {state?.from === "grafana"
        ? <Link to="/grafana">Back to Grafana Viewer</Link>
        : <Link to={`/jobs/${encodeURIComponent(jobId)}/results/prometheus_tsdb`}>Back to the TSDB export results</Link>}
      <h1>Grafana Viewer</h1>
      <p className="muted">Run <code>{jobId.slice(0, 8)}</code> · Prometheus TSDB export.</p>
      <TsdbViewer jobId={jobId} autoStart={arrivedByButton} />
    </div>
  );
}
