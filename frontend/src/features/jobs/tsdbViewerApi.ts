import { apiFetch } from "../../api";

// SCRUM-131: the backend launches a short-lived Prometheus+Grafana pod for the
// exported TSDB and reverse-proxies Grafana under the app's own origin, so the
// page can iframe `view_url` directly (a signed cookie that `start` sets guards
// the proxy, since the iframe's own requests carry no bearer token).

export interface ViewerHandle {
  job_id: string;
  view_url: string;        // e.g. /api/tsdb-view/<job>/
  from_ms: number | null;  // capture window, for the dashboard deep-link
  to_ms: number | null;
}

export interface ViewerStatus {
  active: boolean;
  job_id?: string;
  view_url?: string;
  from_ms?: number | null;
  to_ms?: number | null;
}

export interface TsdbExport { job_id: string; created_at: string | null; summary: string }

/** Runs with a finished Prometheus TSDB export, newest first. */
export const listExports = () => apiFetch<TsdbExport[]>("/api/tsdb-viewer/exports");

export const startViewer = (jobId: string) =>
  apiFetch<ViewerHandle>(`/api/tsdb-viewer/start/${encodeURIComponent(jobId)}`, { method: "POST" });

export const stopViewer = () =>
  apiFetch<{ stopped: boolean }>(`/api/tsdb-viewer/stop`, { method: "POST" });

export const viewerStatus = () => apiFetch<ViewerStatus>(`/api/tsdb-viewer/status`);

/** The dashboard deep-link inside the proxied Grafana, with the capture window
 *  pre-set (the #1 "it's blank" cause is Grafana's default range vs old data). */
export function dashboardSrc(h: { view_url: string; from_ms: number | null; to_ms: number | null }): string {
  const p = new URLSearchParams({ kiosk: "1" });
  if (h.from_ms) p.set("from", String(h.from_ms));
  if (h.to_ms) p.set("to", String(h.to_ms));
  return `${h.view_url}d/tsdb-node-health?${p.toString()}`;
}
