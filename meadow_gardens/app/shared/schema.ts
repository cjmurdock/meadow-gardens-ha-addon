import { z } from "zod";

// Tables are created by worker/db.py
export interface BookingQueue {
  id: string;
  play_date: string;
  status: "pending" | "processing" | "watching" | "booked" | "failed" | "cancelled";
  time_window_start: string;
  time_window_end: string;
  player_count: number;
  notes: string | null;
  window_only: boolean;
  watch: boolean;
  rule_id: string | null;
  created_at: string;
  processed_at: string | null;
  booked_time: string | null;
  booked_ref: string | null;
  failure_reason: string | null;
}

const time = z.string().regex(/^([01]\d|2[0-3]):[0-5]\d$/, "Use a time like 13:30");
const windowInOrder = (b: { time_window_start?: string; time_window_end?: string }) =>
  !b.time_window_start || !b.time_window_end || b.time_window_start < b.time_window_end;
const windowMessage = { message: "The window must end after it starts" };

export const insertBookingSchema = z.object({
  play_date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/, "Use a date like 2027-01-31"),
  time_window_start: time.default("12:00"),
  time_window_end: time.default("14:00"),
  player_count: z.number().int().min(1).max(4).default(2),
  notes: z.string().nullable().optional(),
  window_only: z.boolean().default(false),
  watch: z.boolean().default(true),
}).refine(windowInOrder, windowMessage);

export type InsertBooking = z.infer<typeof insertBookingSchema>;

// The page can edit a waiting date or cancel one; only the worker sets other statuses.
export const updateBookingSchema = z.object({
  status: z.literal("cancelled").optional(),
  notes: z.string().nullable().optional(),
  time_window_start: time.optional(),
  time_window_end: time.optional(),
  player_count: z.number().int().min(1).max(4).optional(),
  window_only: z.boolean().optional(),
  watch: z.boolean().optional(),
}).refine(windowInOrder, windowMessage);

export type UpdateBooking = z.infer<typeof updateBookingSchema>;

export const insertRulesSchema = z.object({
  weekdays: z.array(z.number().int().min(0).max(6)).min(1, "Pick at least one day").max(7),
  time_window_start: time,
  time_window_end: time,
  player_count: z.number().int().min(1).max(4),
  window_only: z.boolean().default(false),
  watch: z.boolean().default(true),
}).refine(windowInOrder, windowMessage);

export interface RepeatRule {
  id: string;
  weekday: number; // 0 is Sunday
  time_window_start: string;
  time_window_end: string;
  player_count: number;
  window_only: boolean;
  watch: boolean;
  created_at: string;
}

// Types for app_settings table
export interface AppSetting {
  key: string;
  value: string;
  updated_at: string;
}

export const upsertSettingSchema = z.object({
  key: z.enum(["default_time_start", "default_time_end", "default_player_count"]),
  value: z.string(),
});

export type UpsertSetting = z.infer<typeof upsertSettingSchema>;

// Types for session_state table
export interface SessionState {
  id: number;
  is_healthy: boolean;
  is_paused: boolean;
  last_login: string | null;
  last_failure: string | null;
  pause_reason: string | null;
  updated_at: string;
}

export const updateSessionSchema = z.object({
  is_healthy: z.boolean().optional(),
  is_paused: z.boolean().optional(),
  pause_reason: z.string().nullable().optional(),
});

export type UpdateSession = z.infer<typeof updateSessionSchema>;
