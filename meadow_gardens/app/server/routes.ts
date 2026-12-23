import type { Express, Request, Response, NextFunction } from "express";
import type { Server } from "http";
import { execFile } from "child_process";
import fs from "fs";
import path from "path";
import {
  insertBookingSchema,
  updateBookingSchema,
  insertRulesSchema,
  upsertSettingSchema,
  updateSessionSchema,
} from "@shared/schema";
import { bcToday, bcInstant, missedRelease, watchUntil } from "@shared/schedule";
import { storage } from "./storage";
import { ZodError } from "zod";

const APP_PASSWORD = process.env.APP_PASSWORD;
if (!APP_PASSWORD || !process.env.CHRONOGOLF_COOKIES_FILE) {
  throw new Error("Configure APP_PASSWORD and CHRONOGOLF_COOKIES_FILE");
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

/** Asks the scheduler to look for openings now instead of at the next 20-minute mark. */
function watchNow() {
  fs.writeFileSync(path.join(process.env.BOOKING_STATE_DIR || "/data/state", "watch_now"), "");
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
      storage.saveSession({ is_healthy: true, last_login: new Date().toISOString() });
      storage.clearWatchHold();
    }
    res.json(result);
  });

  app.post("/api/alerts/test", async (_req, res) => {
    const result = await runWorker(["notify.py", "--test"]);
    res.status(result.ok ? 200 : 502).json(result.ok ? result : { error: "The alert was not accepted. Check ntfy_topic and notify_service on the Configuration tab.", ...result });
  });

  app.get("/api/status", (_req, res) => {
    res.json({
      alerts: [
        process.env.NTFY_TOPIC && `ntfy (${process.env.NTFY_TOPIC})`,
        process.env.NOTIFY_SERVICE && "Home Assistant app",
      ].filter(Boolean).join(", with a backup through the ") || null,
      watch_hold: storage.watchHold(),
    });
  });

  // --- Queue ---
  const QUEUED = ["pending", "watching"];

  app.get("/api/queue", (_req, res) => res.json(storage.queue()));

  app.post("/api/queue", (req, res) => {
    try {
      const booking = insertBookingSchema.parse(req.body);
      const open = missedRelease(booking.play_date);
      if (open && new Date() >= watchUntil(booking.play_date)) {
        throw new Refused("It's too late to queue this date. Book it on Chronogolf.");
      }
      const fields = {
        ...booking,
        notes: booking.notes || null,
        // Already released: there is no 7 PM run to wait for, so watch for a time in the window right away.
        status: open ? "watching" as const : "pending" as const,
        watch: open || booking.watch,
      };
      // One row per date: queueing a cancelled or failed date again reuses its row.
      const existing = storage.bookingOn(booking.play_date);
      if (existing && !["cancelled", "failed"].includes(existing.status)) {
        throw new Refused(existing.status === "booked"
          ? `Already booked at ${existing.booked_time}. If you cancelled it on Chronogolf, mark it cancelled in History first.`
          : "This date is already in the queue.", 409);
      }
      if (existing) {
        storage.updateBooking(existing.id, existing.status,
          { ...fields, rule_id: null, processed_at: null, booked_time: null, booked_ref: null, failure_reason: null });
      }
      const saved = existing ? storage.booking(existing.id) : storage.addBooking(fields);
      if (open) watchNow();
      res.json(saved);
    } catch (err: any) {
      sendError(res, err);
    }
  });

  app.patch("/api/queue/:id", async (req, res) => {
    try {
      const fields = updateBookingSchema.parse(req.body);
      const booking = storage.booking(req.params.id);
      if (!booking) throw new Refused("Booking not found", 404);
      const cancelling = fields.status === "cancelled";
      if (!QUEUED.includes(booking.status) && !(cancelling && booking.status === "booked")) {
        throw new Refused(`This date is ${booking.status}, so it can't be changed.`, 409);
      }
      if (booking.status === "watching") delete fields.watch; // to stop watching, cancel it
      if (!storage.updateBooking(booking.id, booking.status, fields)) {
        throw new Refused("This date just changed. Reload and try again.", 409);
      }
      if (cancelling && booking.status === "booked") await runWorker(["calendar_sync.py", "--remove", booking.id]);
      if (!cancelling && booking.status === "watching") watchNow();
      res.json(storage.booking(booking.id));
    } catch (err: any) {
      sendError(res, err);
    }
  });

  // --- Weekly repeats ---
  app.get("/api/rules", (_req, res) => res.json(storage.rules()));

  app.post("/api/rules", async (req, res) => {
    try {
      const { weekdays, ...rule } = insertRulesSchema.parse(req.body);
      const taken = storage.rules().filter((r) => weekdays.includes(r.weekday));
      if (taken.length) throw new Refused("One of those days already repeats. Remove it first to change it.", 409);
      storage.addRules(Array.from(new Set(weekdays)).map((weekday) => ({ weekday, ...rule })));
      const filled = await runWorker(["db.py", "apply-rules"]);
      if (!filled.ok) throw new Error("Saved, but the coming dates could not be added yet. They will be added overnight.");
      res.json(JSON.parse(filled.output));
    } catch (err: any) {
      sendError(res, err);
    }
  });

  app.delete("/api/rules/:id", (req, res) => res.json({ removed: storage.removeRule(req.params.id) }));

  // --- History ---
  app.get("/api/history", (_req, res) => res.json(storage.history()));

  // --- Settings ---
  app.get("/api/settings", (_req, res) => res.json(storage.settings()));

  app.patch("/api/settings", (req, res) => {
    try {
      const { key, value } = upsertSettingSchema.parse(req.body);
      storage.saveSetting(key, value);
      res.json({ key, value });
    } catch (err: any) {
      sendError(res, err);
    }
  });

  // --- Session ---
  app.get("/api/session", (_req, res) => res.json(storage.session()));

  app.patch("/api/session", (req, res) => {
    try {
      storage.saveSession(updateSessionSchema.parse(req.body));
      res.json(storage.session());
    } catch (err: any) {
      sendError(res, err);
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
