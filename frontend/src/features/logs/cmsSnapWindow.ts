// The time range a run collects logs for can be a day; a CMS snap is capped (it gets very large), so the
// snap covers the END of the range. Pure, so it can be tested; the server applies the same limits.

export interface SnapWindow { since: Date; until: Date; clamped: boolean }

/** The part of [since, until] a snap will cover, or a reason there is none. */
export function snapWindow(
  since: Date, until: Date, maxMinutes: number, earliest: string | null, now: Date = new Date(),
): { ok: true; window: SnapWindow } | { ok: false; reason: string } {
  const end = until > now ? now : until;
  let start = since;
  const limit = new Date(end.getTime() - maxMinutes * 60_000);
  if (start < limit) start = limit;
  if (earliest) {
    const first = new Date(earliest.endsWith("Z") ? earliest : `${earliest}Z`);
    if (!Number.isNaN(first.getTime()) && start < first) start = first;
  }
  if (start >= end) return { ok: false, reason: "The CMS has no logs in this time range." };
  return { ok: true, window: { since: start, until: end, clamped: start.getTime() !== since.getTime() || end.getTime() !== until.getTime() } };
}

/** Rough size of a snap, from the one measurement we have: 5 minutes was about 63 MB (2026-12-06). */
export const estimateSnapMb = (minutes: number) => Math.max(1, Math.round((minutes / 5) * 63));
