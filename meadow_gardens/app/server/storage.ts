// The queue database: one SQLite file shared with the Python worker, which creates the tables (worker/db.py).
import { DatabaseSync, type SQLInputValue } from "node:sqlite";
import { randomUUID } from "crypto";
import type { AppSetting, BookingQueue, RepeatRule, SessionState } from "@shared/schema";

const db = new DatabaseSync(process.env.MEADOW_DB || "/data/meadow.db");
db.exec("PRAGMA busy_timeout = 10000");

type Row = Record<string, SQLInputValue>;
const now = () => new Date().toISOString();
const plain = (value: unknown): SQLInputValue =>
  typeof value === "boolean" ? Number(value) : value === undefined ? null : (value as SQLInputValue);
const all = <T>(sql: string, ...args: SQLInputValue[]) => db.prepare(sql).all(...args) as unknown as T[];

function flags<T extends object>(row: T, ...names: (keyof T)[]): T {
  const copy = { ...row };
  for (const name of names) copy[name] = Boolean(copy[name]) as T[keyof T];
  return copy;
}
const toBooking = (row: BookingQueue) => flags(row, "window_only", "watch");
const toRule = (row: RepeatRule) => flags(row, "window_only", "watch");

// Column names always come from our own code or a zod schema, never straight from a request.
function insert(table: string, row: object) {
  const entries = Object.entries(row);
  db.prepare(`INSERT INTO ${table} (${entries.map(([k]) => k).join(", ")}) VALUES (${entries.map(() => "?").join(", ")})`)
    .run(...entries.map(([, v]) => plain(v)));
}
function update(table: string, fields: object, where: Row) {
  const set = Object.entries(fields).filter(([, v]) => v !== undefined);
  if (!set.length) return true;
  const cond = Object.entries(where);
  return Number(db.prepare(
    `UPDATE ${table} SET ${set.map(([k]) => `${k} = ?`).join(", ")} WHERE ${cond.map(([k]) => `${k} = ?`).join(" AND ")}`,
  ).run(...set.map(([, v]) => plain(v)), ...cond.map(([, v]) => v)).changes) > 0;
}

export const storage = {
  queue: () => all<BookingQueue>(
    "SELECT * FROM booking_queue WHERE status IN ('pending', 'processing', 'watching') ORDER BY play_date").map(toBooking),
  history: () => all<BookingQueue>(
    `SELECT * FROM booking_queue WHERE status IN ('booked', 'failed', 'cancelled')
     ORDER BY processed_at IS NULL, processed_at DESC, created_at DESC`).map(toBooking),
  booking: (id: string) => all<BookingQueue>("SELECT * FROM booking_queue WHERE id = ?", id).map(toBooking)[0],
  bookingOn: (date: string) => all<BookingQueue>("SELECT * FROM booking_queue WHERE play_date = ?", date).map(toBooking)[0],
  addBooking(fields: Partial<BookingQueue>) {
    const id = randomUUID();
    insert("booking_queue", { id, created_at: now(), ...fields });
    return this.booking(id);
  },
  /** Changes a booking only if it still has the status the caller saw. */
  updateBooking: (id: string, status: string, fields: Partial<BookingQueue>) =>
    update("booking_queue", fields, { id, status }),

  rules: () => all<RepeatRule>("SELECT * FROM repeat_rules ORDER BY (weekday + 6) % 7").map(toRule),
  addRules(rows: Omit<RepeatRule, "id" | "created_at">[]) {
    db.exec("BEGIN IMMEDIATE");
    try {
      for (const row of rows) insert("repeat_rules", { id: randomUUID(), created_at: now(), ...row });
      db.exec("COMMIT");
    } catch (err) {
      db.exec("ROLLBACK");
      throw err;
    }
  },
  /** Removes a weekly repeat and the dates it queued that are still waiting. Returns how many. */
  removeRule(id: string) {
    const removed = db.prepare("DELETE FROM booking_queue WHERE rule_id = ? AND status = 'pending'").run(id).changes;
    db.prepare("DELETE FROM repeat_rules WHERE id = ?").run(id);
    return Number(removed);
  },

  settings: () => all<AppSetting>("SELECT * FROM app_settings"),
  saveSetting(key: string, value: string) {
    db.prepare(`INSERT INTO app_settings VALUES (?, ?, ?)
      ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at`).run(key, value, now());
  },

  session: () => all<SessionState>("SELECT * FROM session_state WHERE id = 1").map((s) => flags(s, "is_healthy", "is_paused"))[0] ?? null,
  saveSession: (fields: Partial<SessionState>) => update("session_state", { ...fields, updated_at: now() }, { id: 1 }),
  watchHold: () => all<{ value: string }>("SELECT value FROM meta WHERE key = 'watch_hold'")[0]?.value ?? null,
  clearWatchHold: () => { db.prepare("DELETE FROM meta WHERE key = 'watch_hold'").run(); },
};
