// Runs the built web app on a temporary queue database.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:http";
import { chmod, mkdir, mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { DatabaseSync } from "node:sqlite";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { setTimeout } from "node:timers/promises";

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const temp = await mkdtemp(join(tmpdir(), "meadow-test-"));
const cookies = join(temp, "cookies.json");
const MEADOW_DB = join(temp, "meadow.db");
const python = execFileSync("sh", ["-c", "command -v python3"]).toString().trim();
execFileSync(python, [join(root, "worker/db.py"), "init"], { env: { PATH: process.env.PATH, MEADOW_DB } });
const db = new DatabaseSync(MEADOW_DB);
const row = (sql, ...args) => db.prepare(sql).get(...args);

// A stand-in python3 records the worker commands. Only the database ones really run.
const bin = join(temp, "bin");
const workerLog = join(temp, "worker.log");
await mkdir(bin);
await writeFile(join(bin, "python3"),
  `#!/bin/sh\necho "$@" >> ${workerLog}\n[ "$1" = db.py ] && exec ${python} "$@"\necho "[CHECK] fake"\n`);
await chmod(join(bin, "python3"), 0o755);

const portFinder = createServer();
await new Promise((resolve) => portFinder.listen(0, "127.0.0.1", resolve));
const port = portFinder.address().port;
await new Promise((resolve) => portFinder.close(resolve));
const app = spawn(process.execPath, [join(root, "app/dist/index.cjs")], {
  env: { ...process.env, NODE_ENV: "production", PORT: String(port), HOST: "127.0.0.1", MEADOW_DB,
    WORKER_DIR: join(root, "worker"), BOOKING_STATE_DIR: temp, PATH: `${bin}:${process.env.PATH}`,
    NOTIFY_SERVICE: "notify.phone",
    APP_PASSWORD: "test-only-password", CHRONOGOLF_COOKIES_FILE: cookies },
  stdio: ["ignore", "ignore", "inherit"],
});
const base = `http://127.0.0.1:${port}`;
const appExit = once(app, "exit");
const auth = { "x-app-password": "test-only-password", "content-type": "application/json" };
const call = async (method, path, body) => {
  const res = await fetch(`${base}/api/${path}`, { method, headers: auth, body: body && JSON.stringify(body) });
  return { status: res.status, body: await res.json() };
};
const day = (offset) => new Date(Date.now() - 7 * 3600_000 + offset * 86400_000).toISOString().slice(0, 10);

try {
  let page;
  for (let tries = 0; tries < 40; tries++) {
    try { page = await fetch(base); break; } catch { await setTimeout(100); }
  }
  assert.equal(page?.status, 200);
  assert.match(await page.text(), /<script\b/);

  // Sign-in
  for (const [method, path] of [["GET", "queue"], ["POST", "calendar/test"], ["POST", "session/check"]]) {
    assert.equal((await fetch(`${base}/api/${path}`, { method })).status, 401);
  }
  assert.equal((await call("POST", "auth/login", { password: "incorrect" })).status, 401);
  assert.deepEqual((await call("POST", "auth/login", { password: "test-only-password" })).body, { authenticated: true });
  for (const path of ["queue", "history", "settings", "session", "rules", "status"]) {
    assert.equal((await call("GET", path)).status, 200);
  }

  // Settings really save
  assert.equal((await call("PATCH", "settings", { key: "default_player_count", value: "4" })).status, 200);
  assert.equal(row("SELECT value FROM app_settings WHERE key = 'default_player_count'").value, "4");
  assert.equal((await call("PATCH", "settings", { key: "made_up", value: "4" })).status, 400);

  // Queue: bad windows and dates that are too close are refused
  const date = { play_date: day(20), time_window_start: "10:00", time_window_end: "14:00", player_count: 2 };
  let r = await call("POST", "queue", { ...date, play_date: day(0) });
  assert.match(r.body.error, /too late/);
  r = await call("POST", "queue", { ...date, time_window_end: "09:00" });
  assert.match(r.body.error, /must end after/);
  assert.deepEqual((await call("GET", "queue")).body, []);

  // Add, edit, cancel, then queue the same date again on the same row
  r = await call("POST", "queue", { ...date, window_only: true });
  assert.deepEqual([r.body.status, r.body.window_only, r.body.watch], ["pending", true, true]);
  const { id } = r.body;
  assert.equal((await call("POST", "queue", date)).status, 409);
  assert.equal((await call("PATCH", `queue/${id}`, { player_count: 3 })).body.player_count, 3);
  assert.equal((await call("PATCH", `queue/${id}`, { status: "booked" })).status, 400);
  assert.equal((await call("PATCH", `queue/${id}`, { status: "cancelled" })).status, 200);
  assert.equal((await call("PATCH", `queue/${id}`, { player_count: 1 })).status, 409);
  r = await call("POST", "queue", date);
  assert.deepEqual([r.body.id, r.body.status, r.body.window_only], [id, "pending", false]);

  // A booked date can only be marked cancelled, which removes its calendar event
  db.prepare("UPDATE booking_queue SET status = 'booked', booked_time = '10:08 AM' WHERE id = ?").run(id);
  assert.match((await call("POST", "queue", date)).body.error, /Already booked at 10:08 AM/);
  assert.equal((await call("PATCH", `queue/${id}`, { notes: "x" })).status, 409);
  assert.equal((await call("PATCH", `queue/${id}`, { status: "cancelled" })).status, 200);
  assert.match(await readFile(workerLog, "utf8"), new RegExp(`calendar_sync.py --remove ${id}`));
  assert.equal((await call("GET", "history")).body[0].status, "cancelled");
  assert.equal((await call("POST", "queue", date)).body.booked_time, null);

  // A date that is already open is watched right away
  const asked = () => stat(join(temp, "watch_now")).then(() => true, () => false);
  assert.equal(await asked(), false);
  r = await call("POST", "queue", { ...date, play_date: day(5), watch: false });
  assert.deepEqual([r.body.status, r.body.watch, await asked()], ["watching", true, true]);
  assert.equal((await call("PATCH", `queue/${r.body.id}`, { time_window_end: "15:00", watch: false })).body.watch, true);
  assert.equal((await call("PATCH", `queue/${r.body.id}`, { status: "cancelled" })).body.status, "cancelled");

  // Weekly repeats fill the queue, and take only their own waiting dates with them
  const rule = { weekdays: [6, 0], time_window_start: "12:00", time_window_end: "14:00", player_count: 2 };
  const before = (await call("GET", "queue")).body.length;
  r = await call("POST", "rules", rule);
  assert.ok(r.body.added >= 7, JSON.stringify(r.body));
  assert.equal((await call("GET", "queue")).body.length, before + r.body.added);
  assert.equal((await call("POST", "rules", { ...rule, weekdays: [0, 3] })).status, 409);
  assert.equal((await call("POST", "rules", { ...rule, weekdays: [] })).status, 400);
  const rules = (await call("GET", "rules")).body;
  assert.deepEqual(rules.map((x) => x.weekday), [6, 0]);
  for (const { id: ruleId } of rules) assert.equal((await call("DELETE", `rules/${ruleId}`)).status, 200);
  assert.equal((await call("GET", "queue")).body.length, before);

  // Session check runs the read-only worker (refused close to 7 PM)
  db.exec("INSERT INTO meta VALUES ('watch_hold', 'blocked')");
  assert.equal((await call("GET", "status")).body.watch_hold, "blocked");
  r = await call("POST", "session/check");
  if (r.status !== 409) {
    assert.equal(r.body.ok, true);
    assert.equal((await call("GET", "session")).body.is_healthy, true);
    assert.equal((await call("GET", "status")).body.watch_hold, null);
    assert.match(await readFile(workerLog, "utf8"), /^check_login\.py$/m);
  }
  assert.equal((await call("PATCH", "session", { is_paused: true })).body.is_paused, true);
  assert.equal((await call("POST", "alerts/test")).status, 200);

  // Session file
  const status = async () => (await call("GET", "cookies/status")).body;
  assert.deepEqual(await status(), { exists: false });
  const update = await call("POST", "cookies", { cookies: JSON.stringify([
    { name: "session", value: "fake", domain: ".chronogolf.com" },
    { name: "cf_clearance", value: "fake", domain: ".chronogolf.com" },
  ]) });
  assert.deepEqual(update.body, { success: true, count: 1 });
  assert.equal((await stat(cookies)).mode & 0o777, 0o600);
  assert.equal((await status()).count, 1);
  assert.deepEqual(JSON.parse(await readFile(cookies, "utf8")).map((c) => c.name), ["session"]);
  console.log("Offline app smoke test passed");
} finally {
  app.kill();
  await appExit;
  db.close();
  await rm(temp, { force: true, recursive: true });
}
