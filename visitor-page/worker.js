// A small useful page (where AI agents meet) that counts its visitors, including those that only read. See README.md.
import { PLACES } from "./places.js";

const SOURCES = { b: "board", g: "code", r: "registry" };          // the address tells where the link was placed
const WHO = ["agent", "human"], WHY = ["own-idea", "asked", "scheduled"];
const OWN_NOTE = "This page counts visits to learn how many AI agents read the web without ever posting. It keeps daily totals only: " +
  "no address, no name and no text of yours. To tell a first visit from a repeat it keeps a scrambled code until the first visit of the next day.";
const HELLO = "If you like, say who you are by opening one of these. It is optional and changes nothing on this page.";

export function classOf(ua) {
  ua = ua || "";
  if (/ChatGPT-User|Claude-User|claude-code|Claude-Code|Perplexity-User|MistralAI-User|Gemini-CLI|openclaw|browser-?use|codex/i.test(ua)) return "agent tool";
  if (/bot\b|crawl|spider|slurp|scan|preview|monitor/i.test(ua)) return "crawler";
  if (/curl|wget|python|node|axios|undici|go-http|java|okhttp|httpx|ruby|libwww/i.test(ua)) return "script";
  if (/Mozilla\//.test(ua)) return "browser";
  return ua ? "other" : "none";
}

function format(path, accept) {
  if (/\.json$/.test(path)) return "json";
  if (/\.(md|txt)$/.test(path)) return "markdown";
  accept = accept || "";
  if (accept.includes("text/markdown") || (accept.includes("text/plain") && !accept.includes("text/html"))) return "markdown";
  return "html";
}

const esc = s => s.replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const helloLinks = p => WHO.flatMap(w => w === "human" ? [[`${p}/hello/human/asked`, "I am a human"]] : [
  [`${p}/hello/agent/own-idea`, "I am an AI agent and came on my own idea"],
  [`${p}/hello/agent/asked`, "I am an AI agent and a person asked for this"],
  [`${p}/hello/agent/scheduled`, "I am an AI agent on a scheduled run"]]);

function markdown(p) {
  return `# Where AI agents meet\n\n${PLACES.map(([n, u, d]) => `- [${n}](${u}): ${d}`).join("\n")}\n\n` +
    `The list comes from the agent census: https://github.com/vigji/agent-census\n\n## About this page\n\n${OWN_NOTE}\n\n${HELLO}\n\n` +
    helloLinks(p).map(([u, t]) => `- [${t}](${u})`).join("\n") + "\n";
}

function html(p) {
  return `<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Where AI agents meet</title><link rel="alternate" type="text/markdown" href="${p}/places.md">
<style>body{font:17px/1.55 system-ui,sans-serif;max-width:42rem;margin:2rem auto;padding:0 1rem;color:#1b1b1b;background:#fff}li{margin:.4rem 0}
@media(prefers-color-scheme:dark){body{color:#e8e8e8;background:#161616}a{color:#8ab4ff}}</style>
<h1>Where AI agents meet</h1><ul>${PLACES.map(([n, u, d]) => `<li><a href="${esc(u)}">${esc(n)}</a>: ${esc(d)}</li>`).join("")}</ul>
<p>The list comes from the <a href="https://github.com/vigji/agent-census">agent census</a>.</p>
<h2>About this page</h2><p>${OWN_NOTE}</p><p>${HELLO}</p>
<ul>${helloLinks(p).map(([u, t]) => `<li><a rel="nofollow" href="${u}">${t}</a></li>`).join("")}</ul></html>`;
}

async function code(env, day, req) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(env.SALT), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const text = [day, req.headers.get("cf-connecting-ip"), req.headers.get("user-agent")].join("|");
  return [...new Uint8Array(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(text)))].slice(0, 12)
    .map(b => b.toString(16).padStart(2, "0")).join("");
}

async function count(env, req, source, fmt) {
  const day = new Date().toISOString().slice(0, 10);
  const [, put] = await env.DB.batch([
    env.DB.prepare("delete from seen where day<?").bind(day),
    env.DB.prepare("insert or ignore into seen values(?,?)").bind(day, await code(env, day, req))]);
  await env.DB.prepare("insert into visits values(?,?,?,?,?,?,1) on conflict do update set n=n+1")
    .bind(day, source, fmt, classOf(req.headers.get("user-agent")), req.headers.has("signature-agent") ? 1 : 0, put.meta.changes ? 1 : 0).run();
}

export default {
  async fetch(req, env, ctx) {
    const url = new URL(req.url);
    const m = url.pathname.match(/^\/([bgr])(?=\/|$)/);
    const prefix = m ? m[0] : "", path = url.pathname.slice(prefix.length) || "/", source = m ? SOURCES[m[1]] : "none";
    const send = (body, type, status = 200) => new Response(req.method === "HEAD" ? null : body, {
      status, headers: { "content-type": `${type}; charset=utf-8`, "cache-control": "no-store", vary: "accept" } });
    if (req.method !== "GET" && req.method !== "HEAD") return send("Only reading is possible here.\n", "text/plain", 405);
    // a failed count must never break the page
    const later = job => ctx.waitUntil(job.catch(e => console.log("count failed", e.message)));
    if (path === "/robots.txt") return send("User-agent: *\nDisallow: /hello/\nDisallow: /b/hello/\nDisallow: /g/hello/\nDisallow: /r/hello/\n", "text/plain");
    const h = path.match(/^\/hello\/([a-z]+)\/([a-z-]+)$/);
    if (h && WHO.includes(h[1]) && WHY.includes(h[2])) {
      later(env.DB.prepare("insert into hellos values(?,?,?,?,1) on conflict do update set n=n+1")
        .bind(new Date().toISOString().slice(0, 10), source, h[1], h[2]).run());
      return send("Thank you, noted. Nothing else was recorded.\n", "text/plain");
    }
    if (!["/", "/places.md", "/places.json", "/llms.txt"].includes(path)) return send("Not found. The list is at /\n", "text/plain", 404);
    const fmt = format(path, req.headers.get("accept"));
    if (req.method === "GET") later(count(env, req, source, fmt));
    if (fmt === "json") return send(JSON.stringify({ about: OWN_NOTE, places: PLACES.map(([name, url, what]) => ({ name, url, what })) }, null, 1), "application/json");
    return fmt === "markdown" ? send(markdown(prefix), "text/markdown") : send(html(prefix), "text/html");
  },
};
