import { describe, expect, it } from "vitest";
import type { LogEvent } from "../logs/logsApi";
import { clampOffset, formatOffset, initialView, mergeRows, skewHeadline, ticks, xOf, type Timeline } from "./timeline";

const log = (id: number, timestamp: string, severity: LogEvent["severity"] = "INFO"): LogEvent => ({
  id, timestamp, severity, device_id: "hub-1", source: "portrait", category: null, process: "svc",
  message: "hello", source_file: null, source_line: null, job_id: "job-1",
});

function timeline(over: Partial<Timeline> = {}): Timeline {
  return {
    job_id: "job-1", offset_s: 0, margin_s: 60,
    capture: {
      packets: 3, clock: "capture host",
      first_packet: "2024-06-02T10:00:00.000Z", last_packet: "2024-06-02T10:00:40.000Z",
      first_packet_raw: "2024-06-02T10:00:00.000Z", last_packet_raw: "2024-06-02T10:00:40.000Z",
      bucket_s: 1, buckets: [], events_total: 2, truncated: false,
      events: [
        { time: "2024-06-02T10:00:05.000Z", kind: "reset", label: "TCP reset", conversation: "a <-> b" },
        { time: "2024-06-02T10:00:08.000Z", end: "2024-06-02T10:00:20.000Z", kind: "dds_gap", label: "DDS domain 12 (source pod) quiet for 12.0s", host: "192.0.2.20" },
      ],
    },
    logs: { first: "2024-06-02T09:58:00.000Z", last: "2024-06-02T10:00:30.000Z", total: 2, shown: 2,
      items: [log(1, "2024-06-02T10:00:05.000Z", "ERROR"), log(2, "2024-06-02T10:02:30.000Z")] },
    window: { start: "2024-06-02T09:59:00.000Z", end: "2024-06-02T10:01:40.000Z" },
    skew: { overlap: true, start_difference_s: -120, gap_s: 0, suggested_offset_s: null, notes: [] },
    ...over,
  };
}

describe("capture and logs timeline", () => {
  it("merges both sides oldest first, capture before a log at the same instant", () => {
    const rows = mergeRows(timeline());
    expect(rows.map((r) => r.side)).toEqual(["capture", "log", "capture", "log"]);
    expect(rows[0]).toMatchObject({ tone: "error", where: "a <-> b", what: "TCP reset" });
    expect(rows[1]).toMatchObject({ tone: "error", where: "hub-1" });
    expect(rows[2].what).toMatch(/^DDS domain 12 .* \(until /);
    expect(rows[2].tone).toBe("warn");
  });

  it("starts the view on the capture window, widened to any log shown", () => {
    const [a, b] = initialView(timeline())!;
    expect(new Date(a).toISOString()).toBe("2024-06-02T09:59:00.000Z");
    expect(new Date(b).toISOString()).toBe("2024-06-02T10:02:30.000Z");
    expect(initialView(timeline({ window: null }))).toBeNull();
  });

  it("formats and bounds the offset", () => {
    expect(formatOffset(0)).toBe("0 s");
    expect(formatOffset(30)).toBe("+30 s");
    expect(formatOffset(7200)).toBe("+7200 s (2 h)");
    expect(formatOffset(-90)).toBe("-90 s (1 min 30 s)");
    expect(clampOffset(100000)).toBe(86400);
    expect(clampOffset(Number.NaN)).toBe(0);
    expect(clampOffset(1.6)).toBe(2);
  });

  it("says how the clocks compare", () => {
    expect(skewHeadline(timeline()).tone).toBe("ok");
    expect(skewHeadline(timeline({ offset_s: 7200 })).text).toContain("+7200 s (2 h)");
    const off = timeline({ skew: { overlap: false, start_difference_s: 7200, gap_s: 7160, suggested_offset_s: 7200, notes: [] } });
    expect(skewHeadline(off)).toEqual({ tone: "warn", text: "The clocks look out of step. Suggested shift: +7200 s (2 h)." });
    const noLogs = timeline({ logs: { first: null, last: null, items: [], total: 0, shown: 0 } });
    expect(skewHeadline(noLogs).text).toContain("no stored logs");
  });

  it("places times on the axis and picks readable ticks", () => {
    expect(xOf(50, 0, 100, 1000)).toBe(500);
    expect(xOf(-5, 0, 100, 1000)).toBe(0);
    expect(xOf(500, 0, 100, 1000)).toBe(1000);
    expect(xOf(5, 5, 5, 1000)).toBe(500);
    const t = ticks(0, 60_000);
    expect(t[0]).toBe(0);
    expect(t.length).toBeLessThanOrEqual(7);
    expect(new Set(t.slice(1).map((v, i) => v - t[i])).size).toBe(1);
  });
});
