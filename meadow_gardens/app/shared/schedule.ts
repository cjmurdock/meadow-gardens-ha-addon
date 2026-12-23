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

/** The B.C. calendar date of an instant, yyyy-MM-dd, wherever the browser is. */
export function bcDate(at: Date): string {
  return new Date(at.getTime() - BC_OFFSET_HOURS * 3600_000).toISOString().slice(0, 10);
}

export function bcToday(now = new Date()): string {
  return bcDate(now);
}

/** Like "Fri, Dec 25", in B.C. time. */
export function bcLabel(at: Date): string {
  return at.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: "Etc/GMT+7" });
}

/** Openings are watched until 6 PM the evening before. */
export function watchUntil(playDate: string): Date {
  return bcInstant(playDate, -1, 18);
}
