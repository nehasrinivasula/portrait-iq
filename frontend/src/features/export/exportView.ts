import type { ExportStep, Package, Preview } from "./exportApi";

// Pure helpers behind the Export page, kept apart so they can be tested.

export type AlertKind = "info" | "ok" | "warn" | "error";

/** Where the Export page was opened from, and so where "Back" goes. */
export interface ReturnTarget { to: string; label: string }

export function returnTarget(from: string | null, jobId: string): ReturnTarget {
  if (from === "logs") return { to: logsLink(jobId), label: "Back to Logs" };
  return { to: "/run", label: "Back to Run diagnostics" };
}

/** The Logs page showing the same set: "all" is the unfiltered page. */
export const logsLink = (jobId: string) => (jobId === "all" ? "/logs" : `/logs?job=${encodeURIComponent(jobId)}`);

/** Heading and one-line description of what is being exported. */
export function scopeText(scope: string, jobId: string): { heading: string; about: string } {
  if (scope === "imported") return { heading: "Export imported files", about: "Every log file imported without a run, in one zip file." };
  if (scope === "all") return { heading: "Export all logs", about: "Every log on this machine, from every run and import, in one zip file." };
  return { heading: "Export run", about: `Run ${jobId.slice(0, 8)}: all its logs, diagnostic results and findings in one zip file.` };
}

export function headline(p: Package): [AlertKind, string, string] {
  if (p.state === "preparing") {
    const running = p.steps.find((s) => s.status === "running");
    return ["info", "Preparing the zip", running ? running.label : "Starting…"];
  }
  if (p.state === "interrupted") return ["warn", "The export was interrupted", p.error ?? "Start it again."];
  if (p.state === "failed") return ["error", "The export failed", p.error ?? "Start it again."];
  if (p.run_status === "cleanup_failed") {
    return ["warn", "Export ready, but cleanup failed",
      "A diagnostic may still be running on the system. Check the run's cleanup error before leaving the site."];
  }
  const failed = p.steps.filter((s) => s.status === "failed").length;
  if (failed) {
    return ["warn", "Export ready, but something is missing",
      `${failed} part${failed === 1 ? "" : "s"} could not be added. Open the steps below to see why.`];
  }
  if (p.partial) {
    return ["warn", "Export ready with partial results",
      "The run did not finish every diagnostic. Available results are in the zip; open the steps below for the failure reason."];
  }
  // Notes on a step (a diagnostic that did not run, a file left out) mean the zip is not
  // "everything", even when nothing failed.
  // The server records every warning as a note on its step too, so notes are counted once, from the steps.
  const notes = issueCount(p.steps) || p.warnings.length;
  if (notes) {
    return ["warn", "Export ready, with notes", `${notes} thing${notes === 1 ? "" : "s"} to check before sharing it. They are listed below.`];
  }
  return ["ok", "Export ready", "Everything is in the zip."];
}

export function issueCount(steps: ExportStep[]): number {
  return steps.reduce((n, s) => n + s.issues.length, 0);
}

export function formatBytes(n: number | null): string {
  if (n === null) return "—";
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB"];
  let v = n / 1024;
  let u = 0;
  while (v >= 1024 && u < units.length - 1) { v /= 1024; u += 1; }
  return `${v < 10 ? v.toFixed(1) : Math.round(v)} ${units[u]}`;
}

/** Shown where a full hash would not fit; the full value is always one click away. */
export const shortHash = (h: string | null) => (h ? `${h.slice(0, 12)}…` : "—");

export const isPreparing = (p: Package | null) => p?.state === "preparing";

/** What the zip will hold of the original log files, said from what is on the server now (never "plus the original
 *  files" when there are none, or when a masked export would leave them all out). */
export function rawFilesNote(previews: Pick<Preview, "raw_files" | "raw_bytes" | "raw_masked_out" | "raw_scan_seconds">[], mask: boolean): string {
  const files = previews.reduce((n, p) => n + p.raw_files, 0);
  if (files === 0) return "No original log files are on the server any more, so none are included.";
  const bytes = previews.reduce((n, p) => n + p.raw_bytes, 0);
  const out = mask ? previews.reduce((n, p) => n + p.raw_masked_out, 0) : 0;
  const kept = files - out;
  const secs = previews.reduce((n, p) => n + p.raw_scan_seconds, 0);
  const parts = [kept === 0
    ? `None of the original log files can be included (${formatBytes(bytes)} on the server).`
    : `${mask ? "Up to " : ""}${kept} original log file${kept === 1 ? "" : "s"} included (${formatBytes(bytes)} on the server).`];
  if (out > 0) parts.push(`A masked export keeps plain-text originals only; at least ${out} compressed or archive file${out === 1 ? "" : "s"} (.gz, .zip) ${out === 1 ? "is" : "are"} left out, and so is any other file that is not text. Turn masking off to include ${out === 1 ? "it" : "them"}.`);
  if (secs >= 60) parts.push(`Scanning them takes about ${Math.round(secs / 60)} minute${Math.round(secs / 60) === 1 ? "" : "s"}.`);
  return parts.join(" ");
}
