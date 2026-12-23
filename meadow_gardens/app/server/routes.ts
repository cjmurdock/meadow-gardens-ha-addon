import type { Express, Request, Response, NextFunction } from "express";
import type { Server } from "http";
import { execFile } from "child_process";
import fs from "fs";
import path from "path";
import {
  insertBookingSchema,
  updateBookingSchema,
  upsertSettingSchema,
  updateSessionSchema,
} from "@shared/schema";
import { bcToday, bcInstant, missedRelease } from "@shared/schedule";
import { ZodError } from "zod";

const SUPABASE_URL = process.env.SUPABASE_URL;
const SUPABASE_KEY = process.env.SUPABASE_KEY;
const APP_PASSWORD = process.env.APP_PASSWORD;
if (!APP_PASSWORD || !SUPABASE_URL || !SUPABASE_KEY || !process.env.CHRONOGOLF_COOKIES_FILE) {
  throw new Error("Configure APP_PASSWORD, SUPABASE_URL, SUPABASE_KEY and CHRONOGOLF_COOKIES_FILE");
}
const supabaseAuth: Record<string, string> = SUPABASE_KEY.startsWith("sb_") ? {} : { Authorization: `Bearer ${SUPABASE_KEY}` };

// --- Supabase REST helpers ---

async function supabaseGet(table: string, params: Record<string, string> = {}) {
  const url = new URL(`${SUPABASE_URL}/rest/v1/${table}`);
  Object.entries(params).forEach(([k, v]) => url.searchParams.set(k, v));
  const res = await fetch(url.toString(), {
    headers: {
      apikey: SUPABASE_KEY!,
      ...supabaseAuth,
    },
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`Supabase GET ${table}: ${res.status} ${text}`);
  }
  return res.json();
}

async function supabasePost(table: string, body: Record<string, unknown>) {
  const url = new URL(`${SUPABASE_URL}/rest/v1/${table}`);
  const res = await fetch(url.toString(), {
    method: "POST",
    headers: {
      apikey: SUPABASE_KEY!,
      ...supabaseAuth,
      "Content-Type": "application/json",
      Prefer: "return=representation",
    },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`Supabase POST ${table}: ${res.status} ${text}`);
  }
  return res.json();
}

async function supabasePatch(
  table: string,
  params: Record<string, string>,
  body: Record<string, unknown>
) {
  const url = new URL(`${SUPABASE_URL}/rest/v1/${table}`);
  Object.entries(params).forEach(([k, v]) => url.searchParams.set(k, v));
  const res = await fetch(url.toString(), {
    method: "PATCH",
    headers: {
      apikey: SUPABASE_KEY!,
      ...supabaseAuth,
      "Content-Type": "application/json",
      Prefer: "return=representation",
    },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`Supabase PATCH ${table}: ${res.status} ${text}`);
  }
  return res.json();
}

async function supabaseDelete(table: string, params: Record<string, string>) {
  const url = new URL(`${SUPABASE_URL}/rest/v1/${table}`);
  Object.entries(params).forEach(([k, v]) => url.searchParams.set(k, v));
  const res = await fetch(url.toString(), {
    method: "DELETE",
    headers: {
      apikey: SUPABASE_KEY!,
      ...supabaseAuth,
      Prefer: "return=representation",
    },
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`Supabase DELETE ${table}: ${res.status} ${text}`);
  }
  return res.json();
}

// --- Helpers ---

const WORKER_DIR = process.env.WORKER_DIR || "/opt/meadow/worker";

function runWorker(args: string[], timeout = 60000): Promise<{ ok: boolean; output: string }> {
  return new Promise((resolve) => {
    execFile("python3", args, { cwd: WORKER_DIR, timeout }, (err, stdout, stderr) => {
      const output = (stdout + stderr).trim();
      if (output) console.log(output);
      resolve({ ok: !err, output });
    });
  });
}

class Refused extends Error {
  constructor(message: string, public status = 400) { super(message); }
}

function sendError(res: Response, err: any) {
  if (err instanceof ZodError) return res.status(400).json({ error: err.issues.map((i) => i.message).join("; ") });
  if (err instanceof Refused) return res.status(err.status).json({ error: err.message });
  console.error(err);
  res.status(500).json({ error: err.message });
}

// --- Auth middleware ---

// Home Assistant Ingress: the Supervisor proxy (172.30.32.2) has already
// authenticated the HA user. Only trusted when INGRESS_TRUST=1 (add-on mode).
function isTrustedIngress(req: Request) {
  if (process.env.INGRESS_TRUST !== "1") return false;
  const ip = (req.socket.remoteAddress || "").replace(/^::ffff:/, "");
  return ip === "172.30.32.2";
}

function authMiddleware(req: Request, res: Response, next: NextFunction) {
  if (isTrustedIngress(req)) return next();
  const password = req.headers["x-app-password"] as string;
  if (!password || password !== APP_PASSWORD) {
    return res.status(401).json({ error: "Unauthorized" });
  }
  next();
}

export async function registerRoutes(
  httpServer: Server,
  app: Express
): Promise<Server> {
  // --- Auth ---
  app.post("/api/auth/login", (req, res) => {
    const { password } = req.body;
    if (password === APP_PASSWORD) {
      return res.json({ authenticated: true });
    }
    return res.status(401).json({ error: "Invalid password" });
  });

  app.get("/api/auth/session", (req, res) => {
    res.json({ authenticated: isTrustedIngress(req) });
  });

  // All other API routes require auth
  app.use("/api", (req, res, next) => {
    if (req.path === "/auth/login" || req.path === "/auth/session") return next();
    authMiddleware(req, res, next);
  });

  // Calendar connection test: creates and deletes a labelled test event.
  app.post("/api/calendar/test", async (_req, res) => {
    const result = await runWorker(["calendar_sync.py", "--test"]);
    res.status(result.ok ? 200 : 500).json(result);
  });

  // Read-only session check. Kept clear of the nightly run.
  app.post("/api/session/check", async (_req, res) => {
    const today = bcToday();
    const now = new Date();
    if (now >= bcInstant(today, 0, 18, 25) && now < bcInstant(today, 0, 19, 16)) {
      return res.status(409).json({ error: "The nightly run is close or under way. Try again after 7:16 PM." });
    }
    const result = await runWorker(["check_login.py"], 120000);
    if (result.ok) {
      const at = new Date().toISOString();
      await supabasePatch("session_state", { id: "eq.1" }, { is_healthy: true, last_login: at, updated_at: at })
        .catch((err) => console.error(err.message));
    }
    res.json(result);
  });

  // --- Queue ---
  app.get("/api/queue", async (_req, res) => {
    try {
      const data = await supabaseGet("booking_queue", {
        "status": "in.(pending,processing)",
        order: "play_date.asc",
      });
      res.json(data);
    } catch (err: any) {
      res.status(500).json({ error: err.message });
    }
  });

  app.post("/api/queue", async (req, res) => {
    try {
      const { notes, ...booking } = insertBookingSchema.parse(req.body);
      if (missedRelease(booking.play_date)) {
        throw new Refused("Chronogolf has already opened this date, so the 7 PM run won't try it. Book it on Chronogolf.");
      }
      const fields = { ...booking, notes: notes || null, status: "pending" };
      // One row per date: queueing a cancelled or failed date again reuses its row.
      const [existing] = await supabaseGet("booking_queue", { play_date: `eq.${booking.play_date}` });
      if (!existing) return res.json(await supabasePost("booking_queue", fields));
      if (!["cancelled", "failed"].includes(existing.status)) {
        throw new Refused(existing.status === "booked"
          ? `Already booked at ${existing.booked_time}. If you cancelled it on Chronogolf, mark it cancelled in History first.`
          : "This date is already in the queue.", 409);
      }
      res.json(await supabasePatch("booking_queue", { id: `eq.${existing.id}`, status: `eq.${existing.status}` },
        { ...fields, processed_at: null, booked_time: null, booked_ref: null, failure_reason: null }));
    } catch (err: any) {
      sendError(res, err);
    }
  });

  app.patch("/api/queue/:id", async (req, res) => {
    try {
      const parsed = updateBookingSchema.parse(req.body);
      const [booking] = await supabaseGet("booking_queue", { id: `eq.${req.params.id}` });
      if (!booking) throw new Refused("Booking not found", 404);
      const cancelling = parsed.status === "cancelled";
      if (booking.status !== "pending" && !(cancelling && booking.status === "booked")) {
        throw new Refused(`This date is ${booking.status}, so it can't be changed.`, 409);
      }
      const data = await supabasePatch("booking_queue",
        { id: `eq.${booking.id}`, status: `eq.${booking.status}` }, parsed as Record<string, unknown>);
      if (!data.length) throw new Refused("This date just changed. Reload and try again.", 409);
      if (cancelling && booking.status === "booked") await runWorker(["calendar_sync.py", "--remove", booking.id]);
      res.json(data);
    } catch (err: any) {
      sendError(res, err);
    }
  });

  app.delete("/api/queue/:id", async (req, res) => {
    try {
      // First get the booking to check status
      const rows = await supabaseGet("booking_queue", {
        id: `eq.${req.params.id}`,
      });
      if (!rows || rows.length === 0) {
        return res.status(404).json({ error: "Booking not found" });
      }
      const booking = rows[0];
      if (booking.status !== "pending" && booking.status !== "cancelled") {
        return res
          .status(400)
          .json({ error: "Can only delete pending or cancelled bookings" });
      }
      const data = await supabaseDelete("booking_queue", {
        id: `eq.${req.params.id}`,
      });
      res.json(data);
    } catch (err: any) {
      res.status(500).json({ error: err.message });
    }
  });

  // --- History ---
  app.get("/api/history", async (_req, res) => {
    try {
      const data = await supabaseGet("booking_queue", {
        "status": "in.(booked,failed,cancelled)",
        order: "processed_at.desc.nullslast,created_at.desc",
      });
      res.json(data);
    } catch (err: any) {
      res.status(500).json({ error: err.message });
    }
  });

  // --- Settings ---
  app.get("/api/settings", async (_req, res) => {
    try {
      const data = await supabaseGet("app_settings");
      res.json(data);
    } catch (err: any) {
      res.status(500).json({ error: err.message });
    }
  });

  app.patch("/api/settings", async (req, res) => {
    try {
      const parsed = upsertSettingSchema.parse(req.body);
      const row = { value: parsed.value, updated_at: new Date().toISOString() };
      const updated = await supabasePatch("app_settings", { key: `eq.${parsed.key}` }, row);
      res.json(updated.length ? updated : await supabasePost("app_settings", { key: parsed.key, ...row }));
    } catch (err: any) {
      sendError(res, err);
    }
  });

  // --- Session ---
  app.get("/api/session", async (_req, res) => {
    try {
      const data = await supabaseGet("session_state", {
        id: "eq.1",
      });
      res.json(data?.[0] || null);
    } catch (err: any) {
      res.status(500).json({ error: err.message });
    }
  });

  app.patch("/api/session", async (req, res) => {
    try {
      const parsed = updateSessionSchema.parse(req.body);
      const body: Record<string, unknown> = {
        ...parsed,
        updated_at: new Date().toISOString(),
      };
      const data = await supabasePatch(
        "session_state",
        { id: "eq.1" },
        body
      );
      res.json(data?.[0] || data);
    } catch (err: any) {
      res.status(500).json({ error: err.message });
    }
  });

  // --- Private session file shared with the worker ---
  const COOKIES_PATH = path.resolve(process.env.CHRONOGOLF_COOKIES_FILE!);

  app.get("/api/cookies/status", async (_req, res) => {
    try {
      const exists = fs.existsSync(COOKIES_PATH);
      if (!exists) return res.json({ exists: false });
      const stat = fs.statSync(COOKIES_PATH);
      const raw = fs.readFileSync(COOKIES_PATH, "utf8");
      const parsed = JSON.parse(raw);
      const cookies = Array.isArray(parsed) ? parsed : parsed.cookies || [];
      // Find the expiry of the soonest-expiring auth cookie
      const authCookies = cookies.filter((c: any) =>
        c.name?.includes("auth") || c.name?.includes("session") || c.name?.includes("token") || c.name?.includes("_cg")
      );
      return res.json({
        exists: true,
        count: cookies.length,
        updated_at: stat.mtime.toISOString(),
        auth_cookie_count: authCookies.length,
      });
    } catch (err: any) {
      res.status(500).json({ error: err.message });
    }
  });

  app.post("/api/cookies", async (req, res) => {
    try {
      const { cookies } = req.body;
      if (!cookies || typeof cookies !== "string") {
        return res.status(400).json({ error: "cookies field (JSON string) is required" });
      }
      // Accept a JSON cookie export, or a raw "Cookie:" request header copied
      // from the browser's DevTools Network tab ("name=value; name2=value2").
      let parsed: any;
      const text = cookies.trim();
      if (text.startsWith("[") || text.startsWith("{")) {
        parsed = JSON.parse(text);
      } else {
        const header = text.replace(/^cookie:\s*/i, "");
        parsed = header.split(";").map((part) => part.trim()).filter(Boolean).map((part) => {
          const i = part.indexOf("=");
          return i > 0
            ? { name: part.slice(0, i).trim(), value: part.slice(i + 1).trim(), domain: ".chronogolf.com", path: "/", secure: true }
            : null;
        }).filter(Boolean);
      }
      if (!Array.isArray(parsed) && !Array.isArray(parsed?.cookies)) {
        return res.status(400).json({ error: "cookies must be a JSON array" });
      }
      const arr = Array.isArray(parsed) ? parsed : parsed.cookies;
      const allowed = arr.filter((c: any) =>
        typeof c?.name === "string" && typeof c?.value === "string" &&
        /(^|\.)chronogolf\.com$/i.test(c.domain || "") &&
        !/^(cf_|__cf|_cfuvid)/i.test(c.name)
      );
      if (!allowed.length) return res.status(400).json({ error: "No Chronogolf session cookies found" });
      const temp = `${COOKIES_PATH}.${process.pid}.tmp`;
      fs.writeFileSync(temp, JSON.stringify(allowed), { mode: 0o600 });
      fs.renameSync(temp, COOKIES_PATH);
      res.json({ success: true, count: allowed.length });
    } catch (err: any) {
      res.status(400).json({ error: err.message });
    }
  });

  return httpServer;
}
