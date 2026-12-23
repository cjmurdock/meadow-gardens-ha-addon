// Runs the built web app against a small in-memory stand-in for Supabase.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:http";
import { chmod, mkdir, mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout } from "node:timers/promises";

const KEY = "sb_publishable_test";
const temp = await mkdtemp(join(tmpdir(), "meadow-test-"));
const cookies = join(temp, "cookies.json");

// A fake python3 records the worker commands instead of running them.
const bin = join(temp, "bin");
const workerLog = join(temp, "worker.log");
await mkdir(bin);
await writeFile(join(bin, "python3"), `#!/bin/sh\necho "$@" >> ${workerLog}\necho "[CHECK] fake"\n`);
await chmod(join(bin, "python3"), 0o755);

const tables = {
  booking_queue: [],
  app_settings: [{ key: "default_player_count", value: "2" }],
  session_state: [{ id: 1, is_healthy: false, is_paused: false }],
};
const matches = (row, params) => [...params].every(([k, v]) => {
  if (k === "order") return true;
  const [, op, arg] = v.match(/^(eq|in)\.(.*)$/);
  return op === "eq" ? String(row[k]) === arg : arg.slice(1, -1).split(",").includes(String(row[k]));
});
const mock = createServer(async (req, res) => {
  const url = new URL(req.url, "http://localhost");
  const table = url.pathname.split("/").pop();
  let body = "";
  for await (const chunk of req) body += chunk;
  res.setHeader("Content-Type", "application/json");
  if (req.headers.apikey !== KEY || req.headers.authorization) {
    res.statusCode = 401;
    return res.end(JSON.stringify({ message: "Invalid JWT" }));
  }
  let rows = tables[table].filter((row) => matches(row, url.searchParams));
  if (req.method === "POST") {
    rows = [{ id: randomUUID(), ...JSON.parse(body) }];
    tables[table].push(...rows);
  } else if (req.method === "PATCH") {
    rows.forEach((row) => Object.assign(row, JSON.parse(body)));
  } else if (req.method === "DELETE") {
    tables[table] = tables[table].filter((row) => !rows.includes(row));
  }
  res.end(JSON.stringify(rows));
});
await new Promise((resolve) => mock.listen(0, "127.0.0.1", resolve));
const portFinder = createServer();
await new Promise((resolve) => portFinder.listen(0, "127.0.0.1", resolve));
const port = portFinder.address().port;
await new Promise((resolve) => portFinder.close(resolve));
const app = spawn(process.execPath, ["app/dist/index.cjs"], {
  env: { ...process.env, NODE_ENV: "production", PORT: String(port), HOST: "127.0.0.1", WORKER_DIR: temp,
    PATH: `${bin}:${process.env.PATH}`, SUPABASE_URL: `http://127.0.0.1:${mock.address().port}`, SUPABASE_KEY: KEY,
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
  for (const path of ["queue", "history", "settings", "session"]) {
    assert.equal((await call("GET", path)).status, 200);
  }

  // Settings really save, both existing and new keys
  for (const [key, value] of [["default_player_count", "4"], ["default_time_start", "10:00"]]) {
    assert.equal((await call("PATCH", "settings", { key, value })).status, 200);
    assert.equal(tables.app_settings.find((s) => s.key === key).value, value);
  }

  // Queue: past releases and bad windows are refused
  const date = { play_date: day(20), time_window_start: "10:00", time_window_end: "14:00", player_count: 2 };
  let r = await call("POST", "queue", { ...date, play_date: day(5) });
  assert.equal(r.status, 400);
  assert.match(r.body.error, /already opened/);
  r = await call("POST", "queue", { ...date, time_window_end: "09:00" });
  assert.match(r.body.error, /must end after/);
  assert.equal(tables.booking_queue.length, 0);

  // Add, edit, cancel, then queue the same date again on the same row
  const id = (await call("POST", "queue", date)).body[0].id;
  assert.equal((await call("POST", "queue", date)).status, 409);
  assert.equal((await call("PATCH", `queue/${id}`, { player_count: 3 })).body[0].player_count, 3);
  assert.equal((await call("PATCH", `queue/${id}`, { status: "booked" })).status, 400);
  assert.equal((await call("PATCH", `queue/${id}`, { status: "cancelled" })).status, 200);
  assert.equal((await call("PATCH", `queue/${id}`, { player_count: 1 })).status, 409);
  r = await call("POST", "queue", date);
  assert.equal(r.body[0].id, id);
  assert.equal(r.body[0].status, "pending");
  assert.equal(tables.booking_queue.length, 1);

  // A booked date can only be marked cancelled, which removes its calendar event
  Object.assign(tables.booking_queue[0], { status: "booked", booked_time: "10:08 AM" });
  assert.match((await call("POST", "queue", date)).body.error, /Already booked at 10:08 AM/);
  assert.equal((await call("PATCH", `queue/${id}`, { notes: "x" })).status, 409);
  assert.equal((await call("PATCH", `queue/${id}`, { status: "cancelled" })).status, 200);
  assert.match(await readFile(workerLog, "utf8"), new RegExp(`calendar_sync.py --remove ${id}`));
  assert.equal((await call("POST", "queue", date)).body[0].booked_time, null);

  // Session check runs the read-only worker (refused close to 7 PM)
  r = await call("POST", "session/check");
  if (r.status !== 409) {
    assert.equal(r.body.ok, true);
    assert.equal(tables.session_state[0].is_healthy, true);
    assert.match(await readFile(workerLog, "utf8"), /^check_login\.py$/m);
  }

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
  await new Promise((resolve) => mock.close(resolve));
  await rm(temp, { force: true, recursive: true });
}
