// Capture + log timeline for one run (backend: app/timeline, GET /api/jobs/{id}/timeline).
import { apiFetch } from "../../api";
import type { LogEvent, Severity } from "../logs/logsApi";

export type CaptureKind = "first_packet" | "last_packet" | "retransmits" | "reset" | "dds_start" | "dds_stop" | "dds_gap";

export type CaptureEvent = {
  time: string;
  end?: string;
  kind: CaptureKind;
  label: string;
  conversation?: string;
  host?: string;
  domain?: number;
  count?: number;
  duration_s?: number;
};

export type Bucket = { time: string; packets: number; dds: number };

export type Skew = {
  overlap: boolean;
  start_difference_s: number;
  gap_s: number;
  suggested_offset_s: number | null;
  notes: string[];
};

export type Timeline = {
  job_id: string;
  offset_s: number;
  margin_s: number;
  capture: {
    packets: number;
    clock: string;
    first_packet: string | null;
    last_packet: string | null;
    first_packet_raw: string | null;
    last_packet_raw: string | null;
    bucket_s: number;
    buckets: Bucket[];
    events: CaptureEvent[];
    events_total: number;
    truncated: boolean;
    packets_truncated?: boolean;     // only the first packets of a very large capture were read
  };
  logs: { first: string | null; last: string | null; items: LogEvent[]; total: number; shown: number };
  window: { start: string; end: string } | null;
  skew: Skew | null;
};

export type TimelineQuery = { offsetS: number; minSeverity?: Severity | "" };

export function getTimeline(jobId: string, q: TimelineQuery): Promise<Timeline> {
  const p = new URLSearchParams({ offset_s: String(q.offsetS) });
  if (q.minSeverity) p.set("min_severity", q.minSeverity);
  return apiFetch<Timeline>(`/api/jobs/${encodeURIComponent(jobId)}/timeline?${p}`);
}

export const MAX_OFFSET_S = 24 * 3600;

/** Keeps an offset inside what the server accepts, as a whole number of seconds. */
export function clampOffset(s: number): number {
  if (!Number.isFinite(s)) return 0;
  return Math.max(-MAX_OFFSET_S, Math.min(MAX_OFFSET_S, Math.round(s)));
}

/** "+7200 s (2 h)", "-90 s (1 min 30 s)", "0 s". */
export function formatOffset(s: number): string {
  if (!s) return "0 s";
  const sign = s > 0 ? "+" : "-";
  const a = Math.abs(s);
  const h = Math.floor(a / 3600), m = Math.floor((a % 3600) / 60), sec = Math.round(a % 60);
  const parts = [h && `${h} h`, m && `${m} min`, sec && `${sec} s`].filter(Boolean).join(" ");
  return a < 60 ? `${sign}${a} s` : `${sign}${a} s (${parts})`;
}

export const ms = (iso: string) => new Date(iso).getTime();

/** x position (0..width) of a time inside [start, end]; outside times are clamped to the edges. */
export function xOf(t: number, start: number, end: number, width: number): number {
  if (end <= start) return width / 2;
  return Math.max(0, Math.min(width, ((t - start) / (end - start)) * width));
}

/** Evenly spaced tick times for an axis, at a "nice" step (1 s ... 1 h). */
export function ticks(start: number, end: number, target = 6): number[] {
  const span = end - start;
  if (span <= 0) return [start];
  const steps = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 21600].map((s) => s * 1000);
  const step = steps.find((s) => span / s <= target) ?? steps[steps.length - 1];
  const out = [];
  for (let t = Math.ceil(start / step) * step; t <= end; t += step) out.push(t);
  return out;
}

/** Clock time with seconds, plus milliseconds when the view is short. */
export function clock(t: number, withMs = false): string {
  const d = new Date(t);
  const base = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
  return withMs ? `${base}.${String(d.getMilliseconds()).padStart(3, "0")}` : base;
}

export type Row = {
  key: string;
  time: number;
  side: "capture" | "log";
  where: string;
  what: string;
  tone: "error" | "warn" | "info" | "capture";
};

const CAPTURE_TONE: Record<CaptureKind, Row["tone"]> = {
  first_packet: "capture", last_packet: "capture", dds_start: "capture",
  retransmits: "warn", dds_gap: "warn", dds_stop: "warn", reset: "error",
};

export function captureTone(kind: CaptureKind): Row["tone"] {
  return CAPTURE_TONE[kind] ?? "capture";
}

export function logTone(sev: Severity): Row["tone"] {
  return sev === "ERROR" ? "error" : sev === "WARN" ? "warn" : "info";
}

export const captureKey = (e: CaptureEvent, i: number) => `cap-${i}-${e.kind}`;
export const logKey = (e: LogEvent) => `log-${e.id}`;

/** Capture and log events in one list, oldest first; a capture event sorts before a log at the same instant. */
export function mergeRows(t: Timeline): Row[] {
  const rows: Row[] = [
    ...t.capture.events.map((e, i): Row => ({
      key: captureKey(e, i), time: ms(e.time), side: "capture",
      where: e.conversation ?? e.host ?? "Capture",
      what: e.end ? `${e.label} (until ${clock(ms(e.end), true)})` : e.label,
      tone: captureTone(e.kind),
    })),
    ...t.logs.items.map((e): Row => ({
      key: logKey(e), time: ms(e.timestamp), side: "log",
      where: e.device_id ?? e.source,
      what: `${e.severity} ${e.process ? `${e.process}: ` : ""}${e.message}`,
      tone: logTone(e.severity),
    })),
  ];
  return rows.sort((a, b) => a.time - b.time || (a.side === b.side ? 0 : a.side === "capture" ? -1 : 1));
}

/** The time range the page starts with: the capture window (with margin), widened to any log shown. */
export function initialView(t: Timeline): [number, number] | null {
  if (!t.window) return null;
  let start = ms(t.window.start), end = ms(t.window.end);
  for (const e of t.logs.items) { const x = ms(e.timestamp); start = Math.min(start, x); end = Math.max(end, x); }
  return [start, end];
}

/** One-line description of how the two clocks compare, for the page header. */
export function skewHeadline(t: Timeline): { tone: "ok" | "warn" | "info"; text: string } {
  const s = t.skew;
  if (!s || !t.capture.first_packet) return { tone: "info", text: "Nothing to line up yet." };
  if (!t.logs.first) return { tone: "info", text: "This run has no stored logs to line the capture up with." };
  if (s.overlap) {
    return t.offset_s
      ? { tone: "ok", text: `Lined up: capture times shifted ${formatOffset(t.offset_s)}.` }
      : { tone: "ok", text: "The capture and the logs overlap in time. Check the clocks if events still look out of step." };
  }
  return { tone: "warn", text: s.suggested_offset_s != null
    ? `The clocks look out of step. Suggested shift: ${formatOffset(s.suggested_offset_s)}.`
    : "The capture and the logs don't overlap in time." };
}
