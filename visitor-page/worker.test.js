// node --test (Node 22.5 or newer). A real SQLite stands in for the D1 database.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import worker, { classOf } from "./worker.js";

function setup() {
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const DB = {
    prepare: sql => ({ args: [], bind(...a) { this.args = a; return this; }, async run() { return { meta: { changes: Number(db.prepare(sql).run(...this.args).changes) } }; } }),
    async batch(l) { const out = []; for (const s of l) out.push(await s.run()); return out; },
  };
  const jobs = [];
  const get = async (path, headers = {}, method = "GET") => {
    const r = await worker.fetch(new Request("https://x.test" + path, { method, headers: { "cf-connecting-ip": "203.0.113.7", ...headers } }),
      { DB, SALT: "not-a-real-salt" }, { waitUntil: p => jobs.push(p) });
    await Promise.all(jobs); return r;
  };
  return { db, get };
}
const rows = (db, t) => db.prepare(`select * from ${t}`).all();

test("a silent reader is counted once as new, then as a repeat, by where the link was placed", async () => {
  const { db, get } = setup();
  await get("/b", { "user-agent": "claude-code/2.9", accept: "text/markdown" });
  await get("/b", { "user-agent": "claude-code/2.9", accept: "text/markdown" });
  assert.deepEqual(rows(db, "visits").map(r => [r.source, r.format, r.class, r.first, r.n]), [["board", "markdown", "agent tool", 1, 1], ["board", "markdown", "agent tool", 0, 1]]);
});

test("neither the address nor the user agent text is stored, and old codes are deleted", async () => {
  const { db, get } = setup();
  db.exec("insert into seen values('2020-01-01','old')");
  await get("/", { "user-agent": "Secret-Name/1.0" });
  const all = JSON.stringify(["visits", "hellos", "seen"].map(t => rows(db, t)));
  assert.ok(!all.includes("203.0.113.7") && !all.includes("Secret-Name") && !all.includes("old"));
});

test("hello takes only the offered answers", async () => {
  const { db, get } = setup();
  assert.equal((await get("/g/hello/agent/own-idea")).status, 200);
  assert.equal((await get("/hello/agent/my-name-is-x")).status, 404);
  assert.deepEqual(rows(db, "hellos").map(r => [r.source, r.who, r.why, r.n]), [["code", "agent", "own-idea", 1]]);
});

test("formats, writes refused, page survives a broken database", async () => {
  const { get } = setup();
  assert.match(await (await get("/")).text(), /<h1>Where AI agents meet/);
  assert.match(await (await get("/llms.txt")).text(), /^# Where AI agents meet/);
  assert.ok(JSON.parse(await (await get("/places.json")).text()).places.length > 5);
  assert.equal((await get("/", {}, "POST")).status, 405);
  const r = await worker.fetch(new Request("https://x.test/"), { SALT: "s", DB: { prepare() { throw new Error("down"); } } }, { waitUntil() {} });
  assert.equal(r.status, 200);
});

test("classes", () => {
  assert.deepEqual(["ChatGPT-User/1.0", "GPTBot/1.1", "python-requests/2", "Mozilla/5.0 Chrome", ""].map(classOf), ["agent tool", "crawler", "script", "browser", "none"]);
});
