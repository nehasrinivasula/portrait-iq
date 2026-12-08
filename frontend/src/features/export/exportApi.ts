import { apiDownload, apiFetch } from "../../api";

// Contract: backend/app/packaging/routes.py (SCRUM-61).

export type StepStatus = "pending" | "running" | "done" | "warn" | "partial" | "failed";
export type PackageState = "preparing" | "ready" | "failed" | "interrupted";

export interface ExportIssue { item: string; reason: string }

export interface ExportStep {
  id: string;
  label: string;
  status: StepStatus;
  detail: string | null;
  issues: ExportIssue[];
  started_at?: string | null;
  finished_at?: string | null;
}

export interface ContentEntry {
  path: string;
  description: string;
  files: number;
  events: number | null;
  masked: boolean | null;
}

export interface Package {
  export_id: string;
  job_id: string;              // the set of logs: a run id, "unassigned", "all" or a set id
  scope: ExportScope | "runs";
  title: string;
  runs: string[];              // a set's run ids
  state: PackageState;
  masked: boolean;
  partial: boolean;
  run_status: string | null;
  requested_by: string;
  started_at: string;
  finished_at: string | null;
  steps: ExportStep[];
  file_name: string | null;
  size_bytes: number | null;
  sha256: string | null;
  contents: ContentEntry[];
  warnings: string[];
  error: string | null;
  downloadable: boolean;
}

export type ExportScope = "run" | "imported" | "all";

export interface Preview {
  job_id: string;
  scope: ExportScope;
  title: string;               // "Run", "Imported logs" or "All logs"
  job_status: string | null;   // null unless a run
  finished: boolean;
  events: number;
  raw_files: number;           // original log files an export would hold
  raw_bytes: number;
  raw_masked_out: number;      // of those, how many a masked export leaves out (compressed or archive files)
  raw_scan_seconds: number;    // rough time to scan them
  tools: { tool: string; ok: boolean; files: number; error: string | null }[];
  system: { key: string; label: string; available: boolean; needed: string | null }[];
  findings: number;
  privacy: {
    complete_for_packaging: boolean;
    all_scanned: boolean;
    ingest_complete: boolean;
    flagged_events: number;
    unscanned_events: number;
  };
  warnings: string[];
  steps: ExportStep[];
  package: Package | null;
}

const base = (jobId: string) => `/api/jobs/${encodeURIComponent(jobId)}/package`;
const one = (exportId: string) => `/api/exports/${encodeURIComponent(exportId)}`;

export const getPreview = (jobId: string) => apiFetch<Preview>(`${base(jobId)}/preview`);

/** What to export: one or more runs (two or more share one zip), the imported files, or every log. */
export type Selection = { kind: "runs"; runs: string[] } | { kind: "imported" } | { kind: "all" };

/** The set of logs a single-scope selection means, for its preview; null for none or several runs. */
export const selectionScope = (s: Selection): string | null =>
  s.kind === "imported" ? "unassigned" : s.kind === "all" ? "all" : s.runs.length === 1 ? s.runs[0] : null;

export const startExport = (s: Selection, mask: boolean) =>
  apiFetch<Package>("/api/exports", {
    method: "POST",
    body: JSON.stringify(s.kind === "runs" ? { runs: s.runs, mask } : { scope: s.kind === "imported" ? "unassigned" : "all", mask }),
  });
export const getExport = (exportId: string) => apiFetch<Package>(one(exportId));
export const listExports = () => apiFetch<{ exports: Package[]; total_bytes: number }>("/api/exports");
export const deleteExport = (exportId: string) => apiFetch<{ deleted: string }>(one(exportId), { method: "DELETE" });

/** Fetch the zip with the session's token and hand it to the browser as a download. */
export async function downloadPackage(exportId: string, fallbackName: string): Promise<string> {
  const { blob, fileName } = await apiDownload(`${one(exportId)}/download`);
  const name = fileName ?? fallbackName;
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
  return name;
}
