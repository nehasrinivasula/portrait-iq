import { apiFetch } from "../../api";
import { formatBytes } from "../export/exportView";

// Audit timeline (SCRUM-36): GET /api/audit. Oldest first; times are UTC ISO.
// The server returns only the tracked actions (backend app/audit.py TRACKED): the same story the
// export's audit.json tells. Descriptions never hold passwords, tokens, log text or search values.

export interface AuditEntry {
  id: number;
  timestamp: string;
  actor: string;
  session_id: string | null;
  action: string;
  description: string;
}

export interface AuditPage {
  items: AuditEntry[];
  total: number;
  limit: number;
  offset: number;
}

export type AuditRange = "any" | "hour" | "day";

export interface AuditFilter {
  action: string;
  range: AuditRange;
  since: string | null;     // start time worked out once, when the filter is applied (see withRange)
}

export const emptyAuditFilter = (): AuditFilter => ({ action: "", range: "any", since: null });
export const PAGE_SIZE = 50;

const RANGE_MS: Record<AuditRange, number | null> = { any: null, hour: 3_600_000, day: 86_400_000 };

/** Fix "last hour" / "last 24 hours" to an exact start time. Done once on Apply so paging doesn't shift it. */
export function withRange(f: AuditFilter, now: Date = new Date()): AuditFilter {
  const span = RANGE_MS[f.range];
  return { ...f, since: span === null ? null : new Date(now.getTime() - span).toISOString() };
}

/** Query string for a filter. Empty fields are left out. */
export function auditParams(f: AuditFilter, limit: number, offset: number, order: "asc" | "desc" = "asc"): URLSearchParams {
  const p = new URLSearchParams();
  if (f.action.trim()) p.set("action", f.action.trim());
  if (f.since) p.set("since", f.since);
  p.set("limit", String(limit));
  p.set("offset", String(offset));
  if (order === "desc") p.set("order", "desc");
  return p;
}

export const getAudit = (f: AuditFilter, limit: number, offset: number, order: "asc" | "desc" = "asc") =>
  apiFetch<AuditPage>(`/api/audit?${auditParams(f, limit, offset, order)}`);

/**
 * The newest `limit` entries in one request (the server's order=desc), put back oldest-first with the
 * offset they have in the oldest-first list, so Older and Newer keep working from them.
 */
export async function getLatestAudit(f: AuditFilter, limit: number): Promise<AuditPage> {
  const page = await getAudit(f, limit, 0, "desc");
  return { ...page, items: [...page.items].reverse(), offset: Math.max(0, page.total - page.items.length) };
}

/** The sections of the export's audit.json, in the order things happen. */
export type AuditStage = "Setup" | "Run" | "Results" | "Cleanup" | "Export";

// Exactly the server's TRACKED set (backend/tests/test_audit_actions_filterable.py checks it).
const ACTION_LABELS: Record<string, [string, AuditStage]> = {
  connect: ["Connect to system", "Setup"],
  connectivity_check: ["Connectivity check", "Setup"],
  discover: ["Device discovery", "Setup"],
  device_add: ["Device added", "Setup"],
  device_update: ["Device updated", "Setup"],
  acquire_logs: ["Pull logs", "Setup"],
  upload: ["Upload file", "Setup"],
  cms_snap_generate_request: ["CMS snap requested", "Setup"],
  cms_snap_generated: ["CMS snap built", "Setup"],
  rti_image_prepare: ["RTI tools image prepared", "Setup"],
  rti_image_remove: ["RTI tools image removed", "Cleanup"],
  cms_snap_request_refused: ["CMS snap request refused", "Setup"],
  cms_snap_deleted: ["CMS snap deleted", "Cleanup"],
  cms_snap_delete_failed: ["CMS snap delete failed", "Cleanup"],
  job_start: ["Tools deployed", "Run"],
  job_step: ["Run step", "Run"],
  job_status: ["Run status change", "Run"],
  job_interrupted: ["Run interrupted", "Run"],
  tool_result: ["Tool result", "Results"],
  plugin_cleanup_failed: ["Tool removal failed", "Cleanup"],
  cleanup_choice: ["Cleanup choice", "Cleanup"],
  cleanup_item: ["Cleanup item", "Cleanup"],
  tool_pods_swept: ["Leftover tools removed", "Cleanup"],
  package_create: ["Export started", "Export"],
  package_ready: ["Export ready", "Export"],
  package_failed: ["Export failed", "Export"],
  package_download: ["Download package", "Export"],
};

/** Every action the page can filter by, as [code, label], in label order. */
export const ACTION_OPTIONS: [string, string][] = Object.entries(ACTION_LABELS)
  .map(([code, [label]]): [string, string] => [code, label])
  .sort((a, b) => a[1].localeCompare(b[1]));

/** Readable name for an action; unknown ones are shown as stored. */
export const actionLabel = (a: string) => ACTION_LABELS[a]?.[0] ?? a.replace(/_/g, " ");

/** Which section of audit.json an action belongs to. */
export const actionStage = (a: string): AuditStage | "" => ACTION_LABELS[a]?.[1] ?? "";

// Readable details ------------------------------------------------------------------
// The server writes details as "key=value key=value" (or JSON for connecting); these turn them into a sentence.

/** "a=1 tools=['x', 'y'] b=two words" -> {a: "1", tools: "['x', 'y']", b: "two words"}; JSON objects too. */
export function parseDetail(detail: string): Record<string, string> {
  const text = detail.trim();
  if (text.startsWith("{")) {
    try {
      const o = JSON.parse(text) as Record<string, unknown>;
      return Object.fromEntries(Object.entries(o).map(([k, v]) => [k, Array.isArray(v) ? v.join(", ") : String(v)]));
    } catch { /* not JSON after all: read it as key=value */ }
  }
  const out: Record<string, string> = {};
  for (const part of text.split(/\s+(?=[a-z_0-9]+=)/)) {
    const i = part.indexOf("=");
    if (i > 0) out[part.slice(0, i)] = part.slice(i + 1);
  }
  return out;
}

/** "['netshoot', 'rti']" or '["a"]' -> "netshoot, rti"; "[]" -> "". */
const listText = (v = "") => v.replace(/[[\]'"]/g, "").split(",").map((s) => s.trim()).filter(Boolean).join(", ");
const run = (id = "") => (id === "unassigned" ? "imported logs" : id === "all" ? "all logs"
  : id.startsWith("set-") ? "a set of runs" : `run ${id.slice(0, 8)}`);
const words = (v = "") => v.replace(/_/g, " ");
const shortTime = new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "short" });
const day = (iso = "") => { const d = new Date(iso); return Number.isNaN(d.getTime()) ? iso : shortTime.format(d); };
const cap = (v: string) => v.charAt(0).toUpperCase() + v.slice(1);
const n = (v = "0") => Number(v) || 0;
const plural = (count: number, one: string) => `${count} ${one}${count === 1 ? "" : "s"}`;

const OUTCOME: Record<string, string> = { ok: "finished", warning: "finished with warnings", error: "failed" };

const DESCRIBE: Record<string, (d: Record<string, string>) => string> = {
  connect: (d) => ({ started: `Connecting to ${d.ip}`, failed: `Could not connect to ${d.ip}` }[d.event]
    ?? `Connected to ${d.ip}${d.result ? ` (${words(d.result)})` : ""}`) + (d.mode ? `, ${words(d.mode)} mode` : ""),
  connectivity_check: (d) => ({ started: `Checking ${d.target}`, failed: `Check of ${d.target} failed` }[d.event]
    ?? `Checked ${d.target}: ${words(d.result)}`) + (d.ports ? ` (ports ${d.ports})` : ""),
  discover: (d) => (d.found !== undefined
    ? `Found ${plural(n(d.found), "device")} on ${d.system}${listText(d.kinds) ? ` (${words(listText(d.kinds))})` : ""}`
    : `Searched for devices for ${d.duration_s}s${d.sweep_subnet === "True" ? ", whole subnet" : ""}`),
  device_add: (d) => `Added device ${d.device}`,
  device_update: (d) => `Changed ${words(listText(d.fields)) || "details"} of device ${d.device}${d.ip ? ` (${d.ip})` : ""}`,
  acquire_logs: (d) => `Pulled ${plural(n(d.new), "new file")} from ${d.source}, ${day(d.since)} to ${day(d.until)}`
    + (n(d.failed) ? `; ${d.failed} failed` : "") + (d.error ? `; ${d.error}` : ""),
  upload: (d) => `Uploaded a ${d.kind} file (${formatBytes(n(d.bytes))})`,
  job_start: (d) => `Started ${run(d.job)} with ${listText(d.tools) || "no tools"}`
    + (listText(d.overridden_fields) ? `; changed settings: ${words(listText(d.overridden_fields))}` : ""),
  job_step: (d) => `${cap(run(d.job))}: ${words(d.step)}`,
  job_status: (d) => `${cap(run(d.job))} is ${words(d.status)}`,
  job_interrupted: (d) => `${cap(run(d.job))} stopped${d.step && d.step !== "None" ? ` at ${words(d.step)}` : ""} (the server restarted)`,
  tool_result: (d) => `${d.tool} ${OUTCOME[d.outcome] ?? d.outcome}`,
  plugin_cleanup_failed: (d) => `Could not remove ${d.plugin} from the system (${d.error})`,
  cleanup_choice: (d) => `${d.action === "keep" ? "Kept" : "Removed"} ${plural(n(d.items), "item")}: `
    + `${d.removed} removed, ${d.kept} kept` + (n(d.failed) ? `, ${d.failed} failed` : ""),
  cleanup_item: (d) => `${cap(words(d.result))} ${(d.item ?? "").replace(/^pod:/, "tool pod ").replace(/^files:/, "files of run ")}`
    + (d.reason ? ` (${d.reason})` : ""),
  tool_pods_swept: (d) => `Removed ${plural(n(d.pods), "leftover tool pod")}`,
  package_create: (d) => `Started an export of ${run(d.job)}, ${d.masked === "False" ? "not masked" : "masked"}`,
  package_ready: (d) => `Export of ${run(d.job)} ready (${formatBytes(n(d.bytes))})`
    + (listText(d.failed_steps) ? `; failed steps: ${words(listText(d.failed_steps))}` : ""),
  package_failed: (d) => `Export of ${run(d.job)} failed`
    + (listText(d.failed_steps) ? ` at ${words(listText(d.failed_steps))}` : ""),
  package_download: (d) => `Downloaded ${d.file}`,
  rti_image_prepare: () => "Asked the system to prepare the RTI tools image for download",
  rti_image_remove: () => "Asked the system to remove the prepared RTI tools image",
};

/** One plain sentence for an audit entry; the stored text when the action has no template or the text is empty. */
export function describeEntry(action: string, detail: string): string {
  const f = DESCRIBE[action];
  if (!f || !detail.trim()) return detail;
  try {
    return f(parseDetail(detail));
  } catch {
    return detail;
  }
}
