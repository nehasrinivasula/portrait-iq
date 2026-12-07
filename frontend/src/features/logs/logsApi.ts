import { apiFetch } from "../../api";
import { validateFilterValue, validateSearchText } from "../../validation";
import { runTask, type TaskProgress, type TaskStatus } from "../tasks/tasksApi";
import { privacyParams, type PrivacyOptions, type SensitiveFlag } from "../privacy/privacyApi";

// Log search (PR #10): GET /api/logs/events, /facets. Times are UTC ISO.

export type Severity = "DEBUG" | "INFO" | "WARN" | "ERROR";

export interface LogEvent {
  id: number;
  timestamp: string;
  device_id: string | null;
  source: string;
  category: string | null;
  severity: Severity;
  process: string | null;
  message: string;   // raw log text; may hold patient or staff data. Render as text only.
  source_file: string | null;
  source_line: number | null;
  job_id: string | null;
  // PHI/PII scan (S-3). Absent from older servers; flags carry kinds and positions, never the matched text.
  privacy_scanned?: boolean;
  sensitive?: SensitiveFlag[];
  masked?: boolean;
}

export interface LogPage {
  items: LogEvent[];
  next_cursor: string | null;
  total: number | null; // first page only
}

export interface FacetValue { value: string | null; count: number }
export interface Facets {
  total: number;
  first_timestamp: string | null;
  last_timestamp: string | null;
  sources: FacetValue[];
  severities: FacetValue[];
  categories: FacetValue[];
  devices: FacetValue[];
  distinct_devices: number;
  processes?: FacetValue[];
  repeated_messages?: FacetValue[];   // most repeated messages, cut to 200 characters; empty while masking
}

export interface LogFilter {
  since: string | null;
  until: string | null;
  sources: string[];
  severities: Severity[];
  device: string;          // the machine that wrote the entry; "" for any
  category: string;        // the kind of event, as the system labels it; "" for any
  process: string;         // the program that wrote it; "" for any
  sourceFile: string;      // one log file; "" for any
  hideCategories: string[];   // noise switched off: events in these categories are left out
  hideProcesses: string[];
  hideMessages: string[];     // events whose message starts with one of these
  q: string;
  jobId: string | null;    // a run, "unassigned" for imported logs, or null for all
}

export const emptyFilter = (): LogFilter => ({
  since: null, until: null, sources: [], severities: [], device: "", category: "", process: "", sourceFile: "",
  hideCategories: [], hideProcesses: [], hideMessages: [],
  q: "", jobId: null,
});

/** Query string for the filters. Empty values are left out. */
export function filterParams(f: LogFilter): URLSearchParams {
  const p = new URLSearchParams();
  if (f.since) p.set("since", f.since);
  if (f.until) p.set("until", f.until);
  f.sources.forEach((s) => p.append("source", s));
  f.severities.forEach((s) => p.append("severity", s));
  if (f.device.trim()) p.set("device", f.device.trim());
  if (f.category.trim()) p.set("category", f.category.trim());
  if (f.process.trim() && !validateFilterValue(f.process, "process")) p.set("process", f.process.trim());
  if (f.sourceFile) p.set("source_file", f.sourceFile);
  if (f.q.trim() && !validateSearchText(f.q)) p.set("q", f.q.trim());
  f.hideCategories.forEach((v) => p.append("not_category", v));
  f.hideProcesses.forEach((v) => p.append("not_process", v));
  f.hideMessages.forEach((v) => p.append("not_message", v));
  if (f.jobId) p.set("job_id", f.jobId);
  return p;
}

export function searchEvents(f: LogFilter, cursor: string | null, limit = 100, privacy?: PrivacyOptions, signal?: AbortSignal): Promise<LogPage> {
  const p = filterParams(f);
  privacyParams(privacy).forEach((v, k) => p.set(k, v));
  p.set("limit", String(limit));
  if (cursor) p.set("cursor", cursor);
  return apiFetch<LogPage>(`/api/logs/events?${p}`, { signal });
}

/** With mask on, the server leaves out device and category values that were flagged. */
export function getFacets(f: LogFilter, mask = false, signal?: AbortSignal) {
  const p = filterParams(f);
  if (mask) p.set("mask", "true");
  return apiFetch<Facets>(`/api/logs/facets?${p}`, { signal });
}

export type MetricsGroup = "process" | "category" | "source" | "device" | "component";
export interface MetricsBucket { start: string; counts: Record<string, number>; total: number }
export interface MetricsRow { value: string | null; counts: Record<string, number>; total: number }
export interface Metrics {
  total: number;
  first_timestamp: string | null;
  last_timestamp: string | null;
  severities: Record<string, number>;
  bucket: "minute" | "hour" | "day" | null;
  buckets: MetricsBucket[];
  group_by: MetricsGroup;
  groups: MetricsRow[];
  groups_total: number;
  other: MetricsRow | null;
  withheld: boolean;
}

/** Counts per level, over time and by service for the logs matching `f`. With mask on, the server withholds flagged field values. */
export function getMetrics(f: LogFilter, groupBy: MetricsGroup, mask = false, signal?: AbortSignal) {
  const p = filterParams(f);
  p.set("group_by", groupBy);
  if (mask) p.set("mask", "true");
  return apiFetch<Metrics>(`/api/logs/metrics?${p}`, { signal });
}

export interface AcquisitionResult {
  run_id: string;
  source: string;
  new_files: number;
  already_acquired: number;
  failed: number;
  over_budget: number;
  files: { name: string; status: string; events?: number | null; rows_rejected?: number | null; error?: string | null }[];
}

/** Upload and import files. The server imports them in the background; this resolves when that is done. */
export function importLogFiles(files: File[], onProgress?: TaskProgress) {
  const body = new FormData();
  files.forEach((f) => body.append("files", f));
  return runTask<AcquisitionResult>(
    () => apiFetch<TaskStatus<AcquisitionResult>>("/api/sources/local/upload", { method: "POST", body }),
    onProgress,
  );
}

export interface Source {
  id: string;
  display_name: string;
  configured: boolean;
  reason: string;
  /** Server-advertised, non-secret source capabilities. */
  options?: Record<string, string[]>;
}
export const listSources = () => apiFetch<Source[]>("/api/sources");

/** Pull a window from a source and ingest it under a job, so the logs belong to that run. */
export const acquireForJob = (sourceId: string, jobId: string, since: string, until: string, onProgress?: TaskProgress) =>
  runTask<AcquisitionResult>(
    () => apiFetch<TaskStatus<AcquisitionResult>>(`/api/sources/${sourceId}/acquire`, {
      method: "POST",
      body: JSON.stringify({ since, until, job_id: jobId, ingest: true }),
    }),
    onProgress,
  );

/** Pull the server-configured CMS category through the Axone CSV export. */
export const acquireCmsForJob = (jobId: string, since: string, until: string, onProgress?: TaskProgress) =>
  runTask<AcquisitionResult>(
    () => apiFetch<TaskStatus<AcquisitionResult>>("/api/sources/axone/cms/acquire", {
      method: "POST",
      body: JSON.stringify({ since, until, job_id: jobId, ingest: true }),
    }),
    onProgress,
  );

// --- CMS log snaps (backend/app/sources/routes.py: /api/sources/cms/*) --------------------

export interface CmsStatus {
  configured: boolean;          // CMS_BASE_URL is set
  generate_enabled: boolean;    // building a new snap on the CMS is allowed
  max_window_minutes: number;
  reachable: boolean | null;
  earliest: string | null;      // the CMS's earliest log date (UTC, no zone suffix)
  snaps: string[];
  built_snaps: string[];        // snaps THIS app built that are still on the CMS
  problem: string | null;
}
export interface CmsCleanupResult { deleted: string[]; failed: string[]; problem: string | null }
export interface CmsSnapResult { filename: string; since: string; until: string }

export const getCmsStatus = () => apiFetch<CmsStatus>("/api/sources/cms/status");

/** Delete every snap this app built that is still on the CMS (never one somebody else made). */
export const cleanupCmsSnaps = () => apiFetch<CmsCleanupResult>("/api/sources/cms/cleanup", { method: "POST" });

/** Ask the CMS to build a snap for the window, then wait for it to appear. Writes to a live GE service. */
export const generateCmsSnap = (since: Date, until: Date, onProgress?: TaskProgress) =>
  runTask<CmsSnapResult>(
    () => apiFetch<TaskStatus<CmsSnapResult>>("/api/sources/cms/generate", {
      method: "POST",
      body: JSON.stringify({ since: since.toISOString(), until: until.toISOString() }),
    }),
    onProgress,
  );

// --- Log sets: what runs and imports exist on this machine ---------------------

/** "unassigned" in the API: logs imported without a run. */
export const IMPORTED = "unassigned";

export interface LogSet {
  job_id: string;            // a run id, or IMPORTED
  status: string | null;
  mode: string | null;
  created_at: string | null;
  finished_at: string | null;
  events: number;
  first_timestamp: string | null;
  last_timestamp: string | null;
  tools: string[];
}

export interface LogSetFile { source_file: string; parser: string | null; events_in_store: number }

export const listLogSets = () => apiFetch<LogSet[]>("/api/logs/collections?limit=200");
export const getLogSetFiles = (id: string) =>
  apiFetch<{ files: LogSetFile[] }>(`/api/logs/collections/${encodeURIComponent(id)}`).then((s) => s.files);
