// The time range a run collects logs for can be a day; a CMS snap is capped (it gets very large), so the
// snap covers the END of the range. Pure, so it can be tested; the server applies the same limits.

/** How long before now the newest snappable log is. Keep in step with the wording in cms_client.py. */
export const SETTLE_MINUTES = 30;

export interface SnapWindow {
  since: Date; until: Date; clamped: boolean
  /** The end was moved back because the CMS has no logs for the last 30 minutes. */
  endMoved: boolean
  /** The start was moved forward because the range is longer than a snap may be. */
  capped: boolean
}

/** The part of [since, until] a snap will cover, or a reason there is none. */
export function snapWindow(
  since: Date, until: Date, maxMinutes: number, earliest: string | null, now: Date = new Date(),
): { ok: true; window: SnapWindow } | { ok: false; reason: string } {
  // The CMS has no log files for roughly the last 10 minutes (it answers 404 CMS_1011); a window ending 30 minutes
  // ago worked on the lab. So a range that runs up to "now" gets a snap that ends 30 minutes earlier.
  const newest = new Date(now.getTime() - SETTLE_MINUTES * 60_000);
  const end = until > newest ? newest : until;
  let start = since;
  const limit = new Date(end.getTime() - maxMinutes * 60_000);
  const capped = start < limit;
  if (capped) start = limit;
  if (earliest) {
    const first = new Date(earliest.endsWith("Z") ? earliest : `${earliest}Z`);
    if (!Number.isNaN(first.getTime()) && start < first) start = first;
  }
  if (start >= end) return { ok: false, reason: "The CMS has no logs in this time range." };
  return { ok: true, window: { since: start, until: end, endMoved: end.getTime() !== until.getTime(), capped, clamped: start.getTime() !== since.getTime() || end.getTime() !== until.getTime() } };
}

/** Rough size of a snap, from the one measurement we have: 5 minutes was about 63 MB (2026-12-06). */
export const estimateSnapMb = (minutes: number) => Math.max(1, Math.round((minutes / 5) * 63));

/** What happens to a snap this app built. The same words are on the Run page and in the cleanup box; the decision
 *  (PR 94): delete it after ANY export that holds it, masked or not, so the CMS is not left holding customer logs. */
export const SNAP_FATE =
  "It is deleted from the CMS after an export that includes it, masked or not. A masked export holds a masked copy: "
  + "personal data is replaced, and any file inside the snap that is not text is left out of that copy (and warned about) "
  + "so it is not in the export at all.";
