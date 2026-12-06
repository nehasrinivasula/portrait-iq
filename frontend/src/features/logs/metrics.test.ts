import { describe, expect, it } from "vitest";
import { bucketLabel, percent, segmentHeights } from "./metrics";

describe("metrics helpers", () => {
  it("rounds percentages and never shows a real count as 0%", () => {
    expect(percent(1, 1000)).toBe(1);
    expect(percent(0, 1000)).toBe(0);
    expect(percent(1, 3)).toBe(33);
    expect(percent(5, 0)).toBe(0);
  });
  it("scales segments to the busiest bar", () => {
    const h = segmentHeights({ ERROR: 5, WARN: 5 }, 20);
    expect(h.ERROR).toBe(25);
    expect(h.WARN).toBe(25);
    expect(h.INFO).toBe(0);
    expect(segmentHeights({ ERROR: 1 }, 0).ERROR).toBe(0);
  });
  it("labels buckets from the API's UTC times without producing Invalid Date", () => {
    for (const b of ["minute", "hour", "day"] as const) {
      expect(bucketLabel("2024-06-02T10:00:00Z", b)).not.toMatch(/Invalid/);
    }
    expect(bucketLabel("garbage", "hour")).toBe("garbage");
  });
  it("labels a day bucket with its UTC date in any time zone", () => {
    // 2024-06-02 00:00 UTC is still June 1 in Central time; the label must say Jun 2.
    expect(bucketLabel("2024-06-02T00:00:00Z", "day")).toMatch(/2/);
    expect(bucketLabel("2024-06-02T00:00:00Z", "day")).not.toMatch(/\b1\b/);
  });
});
