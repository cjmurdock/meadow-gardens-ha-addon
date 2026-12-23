// Release times, in B.C. time (UTC-7 all year).
export const ADVANCE_DAYS = 10;
const BC_OFFSET_HOURS = 7;

/** The instant of a B.C. clock time, `days` after a yyyy-MM-dd date. */
export function bcInstant(date: string, days: number, hour: number, minute = 0): Date {
  const [y, m, d] = date.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d + days, hour + BC_OFFSET_HOURS, minute));
}

/** 7 PM, ten days before: when Chronogolf opens the date. */
export function releaseAt(playDate: string, advanceDays = ADVANCE_DAYS): Date {
  return bcInstant(playDate, -advanceDays, 19);
}

/** The booking worker reads the queue at 6:50 PM, so later additions miss the release. */
export function missedRelease(playDate: string, now = new Date(), advanceDays = ADVANCE_DAYS): boolean {
  return now >= bcInstant(playDate, -advanceDays, 18, 50);
}

/** Today's date in B.C., yyyy-MM-dd. */
export function bcToday(now = new Date()): string {
  return new Date(now.getTime() - BC_OFFSET_HOURS * 3600_000).toISOString().slice(0, 10);
}
