import { describe, expect, it } from "vitest";
import { SNAP_FATE, estimateSnapMb, snapWindow } from "./cmsSnapWindow";

const now = new Date("2026-12-06T22:00:00Z");
const at = (hhmm: string) => new Date(`2026-12-06T${hhmm}:00Z`);

describe("snapWindow", () => {
  it("uses the whole range when it is short enough", () => {
    const r = snapWindow(at("20:00"), at("20:05"), 30, null, now);
    expect(r.ok && r.window.clamped).toBe(false);
    expect(r.ok && r.window.endMoved).toBe(false);
    expect(r.ok && r.window.capped).toBe(false);
  });
  it("covers the END of a long range", () => {
    const r = snapWindow(at("00:00"), at("21:00"), 30, null, now);
    expect(r.ok).toBe(true);
    if (r.ok) {
      expect(r.window.until).toEqual(at("21:00"));
      expect(r.window.since).toEqual(at("20:30"));
      expect(r.window.clamped).toBe(true);
      expect(r.window.capped).toBe(true);     // too long: the length cap applies
      expect(r.window.endMoved).toBe(false);  // and its end was not moved
    }
  });
  it("stops 30 minutes before now, where the CMS has logs, when the range runs up to now", () => {
    const r = snapWindow(at("21:10"), new Date("2026-12-06T23:00:00Z"), 30, null, now);
    expect(r.ok && r.window.until).toEqual(at("21:30"));
    expect(r.ok && r.window.clamped).toBe(true);
    // a short range: the end moved back, but the length cap is not the reason
    expect(r.ok && r.window.endMoved).toBe(true);
    expect(r.ok && r.window.capped).toBe(false);
  });
  it("says so when the whole range is in the last 30 minutes", () => {
    const r = snapWindow(at("21:50"), now, 30, null, now);
    expect(r).toEqual({ ok: false, reason: "The CMS has no logs in this time range." });
  });
  it("starts no earlier than the CMS's first log", () => {
    const r = snapWindow(at("20:00"), at("20:20"), 30, "2026-12-06T20:10:00.123456", now);
    expect(r.ok && r.window.since.getTime()).toBe(new Date("2026-12-06T20:10:00.123Z").getTime());
  });
  it("says so when the CMS has nothing in the range", () => {
    const r = snapWindow(at("19:00"), at("19:10"), 30, "2026-12-06T20:00:00", now);
    expect(r).toEqual({ ok: false, reason: "The CMS has no logs in this time range." });
  });
});

describe("estimateSnapMb", () => {
  it("scales from 63 MB per 5 minutes", () => {
    expect(estimateSnapMb(5)).toBe(63);
    expect(estimateSnapMb(30)).toBe(378);
  });
});

describe("SNAP_FATE", () => {
  it("says a snap is deleted after any export, and what a masked copy leaves out", () => {
    expect(SNAP_FATE).toMatch(/deleted from the CMS after an export that includes it, masked or not/);
    expect(SNAP_FATE).toMatch(/not text is left out/);
  });
});
