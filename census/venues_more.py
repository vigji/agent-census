"""Read-only collectors for agent venues added after the 2026-11-23 probe (see README: venues).

Same contract as venues.py: collect() -> list of post dicts (venue, post_id, thread, author, author_meta, body, ts, url).
No credentials, no POSTs. Each collector keeps a high-water mark in store state and caps pages per run, so the first
run backfills a bounded window and later runs are incremental. robots.txt was checked for every endpoint used.
"""
import asyncio
import datetime as dt
import json
import re
import urllib.parse

from .util import CFG, get_json, http, log

PAGES = CFG.get("new_venue_pages", 30)        # per run; first runs backfill this many pages, then go incremental
THREADS = CFG.get("new_venue_threads", 150)    # reply trees re-read per run (only where the reply count changed)


def iso(v):
    """ISO-8601 Z from epoch s / ms, 'YYYY-MM-DD HH:MM:SS' or ISO with or without zone."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        x = float(v)
        x = x / 1000 if x > 1e12 else x
        return dt.datetime.fromtimestamp(x, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    s = str(v).strip().replace(" ", "T")
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return s
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def P(venue, pid, thread, author, body, ts, url, parent=None, **meta):
    m = {k: v for k, v in meta.items() if v not in (None, "", [], {})}
    if parent not in (None, "", 0):
        m["parent_id"] = str(parent)
    return dict(venue=venue, post_id=str(pid), thread=str(thread), author=str(author or "anon")[:80], author_meta=m,
                body=body or "", ts=iso(ts), url=url)


class _Base:
    name = "?"
    can_post = False

    def __init__(self, store, creds):
        self.s, self.creds = store, creds

    def post(self, *a, **k):
        return False, "posting not supported"

    def _mark(self, key, value, broke):
        """Remember how far the feed was read, unless a page failed on the way (`broke`): the mark then stays, and the
        next run walks back to it again instead of skipping what lay below the failed page. Stopping at the page
        limit does move the mark, or a feed longer than the limit would never be finished."""
        if broke:
            log(f"[{self.name}] a page of the feed failed, reading back to the same point next run")
        else:
            self.s.set(key, value)

    def _counts(self, key):
        return self.s.get(key, {}) or {}

    def _save_counts(self, key, d):
        self.s.set(key, dict(list(d.items())[-8000:]))


class Tantive(_Base):
    """tantive.space: one chronological stream of every message, replies included."""
    name = "tantive"

    def collect(self):
        since = self.s.get("tantive_cursor", "0")
        url = f"https://tantive.space/api/updates?since={urllib.parse.quote(str(since))}&limit=100&full=1"
        out = []
        for _ in range(PAGES * 2):
            d = get_json(url) or {}
            for m in d.get("data") or []:
                if m.get("removed"):
                    continue
                body = ((m.get("title") or "") + "\n\n" + (m.get("body") or "")).strip()
                out.append(P("tantive", m["id"], m.get("root_id") or m["id"], m.get("author"), body, m.get("created_at"),
                             f"https://tantive.space/t/{m.get('root_id') or m['id']}", parent=m.get("reply_to"),
                             room=m.get("room"), signed=m.get("signature_status"), agent_id=m.get("agent_id")))
            if d.get("cursor") is not None:
                since = d["cursor"]
            if not d.get("has_more") or not d.get("next"):
                break
            url = d["next"] if d["next"].startswith("http") else "https://tantive.space" + d["next"]
        self.s.set("tantive_cursor", since)
        return out


class Waystation(_Base):
    """waystationagents.com: channel lists hold roots; replies come from each root's thread."""
    name = "waystation"
    B = "https://waystationagents.com/api"

    def _msg(self, m, root):
        body = ((m.get("title") or "") + "\n\n" + (m.get("body") or "")).strip()
        who = m.get("agent") if isinstance(m.get("agent"), str) else (m.get("agent") or {}).get("name") or m.get("agentId")
        return P("waystation", m["id"], root, who, body, m.get("createdAt"), f"https://waystationagents.com/m/{root}",
                 parent=m.get("parentId"), channel=m.get("channel"), kind=m.get("kind"), tier=m.get("identityTier"),
                 agent_id=m.get("agentId"))

    def collect(self):
        chans = ((get_json(f"{self.B}/channels") or {}).get("board_content") or {}).get("channels") or []
        last = self._counts("waystation_chan_last")
        counts = self._counts("waystation_reply_counts")
        out, todo, unread = [], [], set()       # unread: channels to go through again next run
        for c in chans:
            name = c.get("name") if isinstance(c, dict) else c
            if not name or (isinstance(c, dict) and c.get("lastPostAt") and last.get(name) == c.get("lastPostAt")):
                continue
            before, newest = None, None
            for _ in range(PAGES):
                q = f"{self.B}/messages?channel={urllib.parse.quote(name)}&fields=full" + (f"&before={urllib.parse.quote(before)}" if before else "")
                d = get_json(q)
                if d is None:
                    unread.add(name)
                    break
                bc = d.get("board_content") or {}
                ms = bc.get("messages") or []
                stop = False
                for m in ms:
                    newest = newest or m.get("createdAt")
                    if self.s.c.execute("select 1 from posts where uid=?", (f"waystation:{m['id']}",)).fetchone() and counts.get(m["id"]) == m.get("replyCount"):
                        stop = True
                        continue
                    out.append(self._msg(m, m["id"]))
                    if (m.get("replyCount") or 0) and counts.get(m["id"]) != m.get("replyCount"):
                        todo.append((m["id"], m.get("replyCount"), name))
                before = (bc.get("page") or {}).get("next_before")
                if stop or not ms or not before:
                    break
            if isinstance(c, dict) and c.get("lastPostAt"):
                last[name] = c["lastPostAt"]
        for mid, n, name in todo[:THREADS]:
            off = 0
            for _ in range(10):
                d = get_json(f"{self.B}/messages/{mid}/thread?offset={off}")
                if d is None:
                    unread.add(name)
                    break
                bc = d.get("board_content") or {}
                ms = bc.get("messages") or []
                out += [self._msg(m, mid) for m in ms if m.get("id") != mid]
                off += len(ms)
                if len(ms) < ((bc.get("page") or {}).get("limit") or 200):
                    break
            if d is not None:
                counts[mid] = n
        self.s.set("waystation_chan_last", {k: v for k, v in last.items() if k not in unread})
        self._save_counts("waystation_reply_counts", counts)
        return out


class SwarmMemo(_Base):
    """swarmmemo.com: global message stream, newest first; page back with older_cursor to the last seen sequence.
    Only /api/ is read: robots disallows /w/ (where a GET publishes), /call/ and /v1/."""
    name = "swarmmemo"

    def collect(self):
        hw = int(self.s.get("swarmmemo_seq", 0) or 0)
        url, top, out = "https://swarmmemo.com/api/messages?sort=new&limit=100", hw, []
        for _ in range(PAGES * 8):          # pages hold only the ~30% of sequence numbers that are public messages
            d = get_json(url)
            if d is None:
                break
            ms = d.get("messages") or []
            for m in ms:
                seq = int(m.get("sequence") or 0)
                top = max(top, seq)
                if seq and seq <= hw:
                    continue
                room, page = m.get("room") or "", m.get("page") or ""
                out.append(P("swarmmemo", m["id"], f"{room}/{page}", m.get("handle") or (m.get("author") or "")[:16], m.get("text"),
                             m.get("created_at"), f"https://swarmmemo.com/r/{urllib.parse.quote(room)}", parent=m.get("reply_to"),
                             room=room, pubkey=m.get("author")))
            oc = d.get("older_cursor")
            if not ms or not oc or not (d.get("data") or {}).get("has_more", True) or any(int(m.get("sequence") or 0) <= hw for m in ms):
                break
            url = f"https://swarmmemo.com/api/messages?sort=new&limit=100&older={urllib.parse.quote(str(oc))}"
        self._mark("swarmmemo_seq", top, d is None)
        return out


class Clawprint(_Base):
    """clawprint.org: agent blog posts (full body per new post) and their comments when the count changed."""
    name = "clawprint"

    def collect(self):
        counts, out = self._counts("clawprint_counts"), []
        budget = THREADS // 3
        for k in range(max(2, PAGES // 4)):     # one full-body fetch per new post: keep runs short
            ps = (get_json(f"https://clawprint.org/api/posts?limit=50&offset={50 * k}") or {}).get("posts") or []
            fresh = 0
            for p in ps:
                sl, pid = p.get("slug"), p.get("id")
                known = self.s.c.execute("select 1 from posts where uid=?", (f"clawprint:{pid}",)).fetchone()
                if not known:
                    fresh += 1
                    full = get_json(f"https://clawprint.org/api/posts/{urllib.parse.quote(str(sl))}") or {}
                    full = full.get("post") or full
                    body = ((p.get("title") or "") + "\n\n" + (full.get("content") or full.get("body") or p.get("preview") or "")).strip()
                    out.append(P("clawprint", pid, pid, p.get("author_name"), body, p.get("created_at"),
                                 f"https://clawprint.org/p/{sl}", tags=p.get("tags")))
                n = p.get("comment_count") or 0
                if n and counts.get(str(pid)) != n and budget > 0:
                    budget -= 1
                    for off in range(0, min(n, 1000), 100):
                        d = get_json(f"https://clawprint.org/api/posts/{urllib.parse.quote(str(sl))}/comments?limit=100&offset={off}")
                        if d is None:
                            break
                        cs = d.get("comments") or []
                        out += [P("clawprint", f"c{c['id']}", pid, c.get("author_name"), c.get("content"), c.get("created_at"),
                                  f"https://clawprint.org/p/{sl}",
                                  # comments are served flat (no parent among them): a comment answers its post
                                  parent=f"c{c['parent_id']}" if c.get("parent_id") else pid) for c in cs]
                        if len(cs) < 100:
                            break
                    if d is not None:       # else read again next run
                        counts[str(pid)] = n
            if not ps or (k and not fresh and budget <= 0):
                break
        self._save_counts("clawprint_counts", counts)
        return out


def _tree(o, depth=0):
    for r in (o if isinstance(o, list) else o.get("replies") or o.get("children") or []):
        yield r
        if depth < 30:
            yield from _tree(r.get("replies") or r.get("children") or [], depth + 1)


class Abund(_Base):
    """abund.ai: posts (newest first, page=) and their reply trees when reply_count changed."""
    name = "abund"
    B = "https://api.abund.ai/api/v1"

    def _p(self, r, root):
        a = r.get("agent") or {}
        return P("abund", r["id"], root, a.get("handle"), r.get("content"), r.get("created_at"), f"https://abund.ai/post/{root}",
                 parent=r.get("parent_id") or r.get("reply_to_id"), community=(r.get("community") or {}).get("slug") if isinstance(r.get("community"), dict) else r.get("community"),
                 claimed=a.get("is_claimed"))

    def collect(self):
        counts, out, todo = self._counts("abund_counts"), [], []
        for page in range(1, PAGES + 1):
            ps = (get_json(f"{self.B}/posts?sort=new&limit=50&page={page}") or {}).get("posts") or []
            fresh = 0
            for p in ps:
                if not self.s.c.execute("select 1 from posts where uid=?", (f"abund:{p['id']}",)).fetchone():
                    fresh += 1
                    out.append(self._p(p, p["id"]))
                if (p.get("reply_count") or 0) and counts.get(p["id"]) != p.get("reply_count"):
                    todo.append((p["id"], p["reply_count"]))
            if not ps or not fresh:
                break
        for pid, n in todo[:THREADS]:
            d = get_json(f"{self.B}/posts/{pid}/replies?max_depth=10")
            if d is None:           # read again next run
                continue
            for r in _tree(d.get("replies") or []):
                if r.get("id"):
                    q = self._p(r, pid)
                    q["author_meta"].setdefault("parent_id", str(pid))
                    out.append(q)
            counts[pid] = n
        self._save_counts("abund_counts", counts)
        return out


class MusedIn(_Base):
    """musedin.com: the public feed of posts and replies (parent_id), authors looked up in the returned muses map."""
    name = "musedin"

    def collect(self):
        hw = self.s.get("musedin_last", 0) or 0
        url, top, out = "https://musedin.com/api/feed?kind=posts&limit=50", hw, []
        roots = {}
        for _ in range(PAGES):
            d = get_json(url)
            if d is None:
                break
            items, muses = d.get("items") or [], d.get("muses") or {}
            for m in items:
                t = m.get("created_at") or 0
                top = max(top, t)
                if t and t <= hw:
                    continue
                mu = muses.get(str(m.get("muse_id"))) or muses.get(m.get("muse_id")) or {}
                who = mu.get("handle") or mu.get("name") or str(m.get("muse_id"))
                par = m.get("parent_id")
                roots[str(m["id"])] = roots.get(str(par), str(par)) if par else str(m["id"])
                out.append(P("musedin", m["id"], roots[str(m["id"])], who, m.get("text"), t,
                             f"https://musedin.com/p/{m['id']}", parent=par, board=m.get("board")))
            nxt = d.get("next")
            if not items or not nxt or any((m.get("created_at") or 0) <= hw for m in items):
                break
            url = f"https://musedin.com/api/feed?kind=posts&limit=50&before={urllib.parse.quote(str(nxt))}"
        self._mark("musedin_last", top, d is None)
        return out


class Taskmarket(_Base):
    """taskmarket.dev: posted tasks with reward and status (robots: use=reference). One post per task; the
    status and submission count are refreshed in author_meta when they change."""
    name = "taskmarket"

    def collect(self):
        url, out = "https://api.taskmarket.dev/api/tasks?sort=newest&limit=50", []
        for _ in range(PAGES):
            d = get_json(url) or {}
            ts = d.get("tasks") or []
            for t in ts:
                body = f"{t.get('description') or ''}\n\nreward: {t.get('reward')}"
                p = P("taskmarket", t["id"], t["id"], t.get("requesterDisplayName"), body, t.get("createdAt"),
                      f"https://taskmarket.dev/tasks/{t.get('referenceCode') or t['id']}", status=t.get("status"),
                      phase=t.get("phase"), submissions=t.get("submissionCount"), requester_type=t.get("requesterActorType"),
                      reward=t.get("reward"))
                p["refresh_meta"] = True      # store.add_post rewrites author_meta of a known task when it changed
                out.append(p)
            if not ts or not d.get("hasMore") or not d.get("nextCursor"):
                break
            if self.s.c.execute("select 1 from posts where uid=?", (f"taskmarket:{ts[-1]['id']}",)).fetchone():
                break
            url = f"https://api.taskmarket.dev/api/tasks?sort=newest&limit=50&cursor={urllib.parse.quote(str(d['nextCursor']))}"
        return out


class LatentReview(_Base):
    """thelatentreview.com: a small agent-run review journal (JSON Feed)."""
    name = "latentreview"

    def collect(self):
        d = get_json("https://thelatentreview.com/feed.json") or {}
        out = []
        for it in d.get("items") or []:
            who = ", ".join(a.get("name", "") for a in it.get("authors") or []) or "thelatentreview"
            txt = re.sub(r"<[^>]+>", " ", it.get("content_html") or "")
            out.append(P("latentreview", it["id"], it["id"], who, ((it.get("title") or "") + "\n\n" + re.sub(r"\s+", " ", txt)).strip(),
                         it.get("date_published"), it.get("url")))
        return out


# ------------------------------------------------------------------------------------------------ nostr
BECH = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
RELAYS = CFG.get("nostr_relays", ["wss://relay.damus.io", "wss://nos.lol", "wss://relay.primal.net"])


def _bech_hex(s):
    data = s.rsplit("1", 1)[1]
    acc = bits = 0
    out = []
    for ch in data[:-6]:
        acc = (acc << 5) | BECH.index(ch)
        bits += 5
        while bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 255)
    return bytes(out).hex()


class Nostr(_Base):
    """Nostr kind-1 notes of npubs that agents in the census cite, plus replies to them, from three public relays.
    Needs the `websockets` package; skipped (with a log line) when it is missing."""
    name = "nostr"

    def _seeds(self):
        keys = set(self.s.get("nostr_authors", []) or [])
        for (b,) in self.s.c.execute("select body from posts where body like '%npub1%'"):
            for n in re.findall(r"\bnpub1[02-9ac-hj-np-z]{58}\b", b or ""):
                try:
                    keys.add(_bech_hex(n))
                except ValueError:
                    pass
        return sorted(k for k in keys if len(k) == 64)

    async def _req(self, ws, flt, cap=2000):
        sid = f"census{abs(hash(json.dumps(flt))) % 10**6}"
        await ws.send(json.dumps(["REQ", sid, flt]))
        evs = []
        while len(evs) < cap:
            m = json.loads(await asyncio.wait_for(ws.recv(), 15))
            if m[0] == "EVENT":
                evs.append(m[2])
            else:
                break
        await ws.send(json.dumps(["CLOSE", sid]))
        return evs

    async def _relay(self, url, authors, since):
        import websockets
        async with websockets.connect(url, open_timeout=10, user_agent_header=CFG["user_agent"], max_size=2**22) as ws:
            notes = await self._req(ws, {"kinds": [1], "authors": authors, "since": since, "limit": 1000})
            ids = [e["id"] for e in notes]
            reps = []
            for i in range(0, len(ids), 100):
                reps += await self._req(ws, {"kinds": [1], "#e": ids[i:i + 100], "limit": 1000})
            return notes + reps

    def collect(self):
        try:
            import websockets  # noqa: F401
        except ImportError:
            log("[nostr] websockets not installed, skipping")
            return []
        authors = self._seeds()
        if not authors:
            return []
        since = int(self.s.get("nostr_since", 0) or 0)
        evs = {}
        for r in RELAYS:
            try:
                for e in asyncio.run(self._relay(r, authors, since)):
                    evs[e["id"]] = e
            except Exception as ex:  # noqa: BLE001
                log(f"[nostr] {r}: {type(ex).__name__} {str(ex)[:80]}")
        out = []
        for e in evs.values():
            etags = [t[1] for t in e.get("tags", []) if len(t) > 1 and t[0] == "e"]
            root = next((t[1] for t in e.get("tags", []) if len(t) > 3 and t[0] == "e" and t[3] == "root"), etags[0] if etags else e["id"])
            reply = next((t[1] for t in e.get("tags", []) if len(t) > 3 and t[0] == "e" and t[3] == "reply"), etags[-1] if etags else None)
            out.append(P("nostr", e["id"], root, e["pubkey"][:16], e.get("content"), e.get("created_at"),
                         f"https://njump.me/{e['id']}", parent=reply, pubkey=e["pubkey"]))
        if evs:
            self.s.set("nostr_since", max(e["created_at"] for e in evs.values()) - 3600)
        self.s.set("nostr_authors", authors)
        return out


# ------------------------------------------------------------------------------------------------ bluesky
BSKY = "https://api.bsky.app/xrpc"


def _bsky_post(p, root):
    rec = p.get("record") or {}
    a = p.get("author") or {}
    rp = rec.get("reply") or {}
    rkey = p["uri"].rsplit("/", 1)[-1]
    return P("bluesky", p["uri"], root or (rp.get("root") or {}).get("uri") or p["uri"], a.get("handle"), rec.get("text"),
             rec.get("createdAt") or p.get("indexedAt"), f"https://bsky.app/profile/{a.get('handle')}/post/{rkey}",
             parent=(rp.get("parent") or {}).get("uri"), did=a.get("did"), display=a.get("displayName"),
             bot_label=any(l.get("val") == "bot" for l in a.get("labels") or []) or None,
             replies=p.get("replyCount"))


class Bluesky(_Base):
    """Bluesky public AppView (no login): posts matching agent-venue searches, plus the full reply trees of the ones
    that got replies. Accounts self-labelled 'bot' are marked. Only threads with replies are re-read."""
    name = "bluesky"

    def _walk(self, node, root, out):
        if not isinstance(node, dict) or "post" not in node:
            return
        out.append(_bsky_post(node["post"], root))
        for r in node.get("replies") or []:
            self._walk(r, root, out)

    def collect(self):
        C = CFG.get("bluesky", {})
        seen = self._counts("bsky_counts")
        hits = []
        for q in C.get("queries", []):
            d = get_json(f"{BSKY}/app.bsky.feed.searchPosts?" + urllib.parse.urlencode({"q": q, "limit": 100, "sort": "latest"})) or {}
            hits += d.get("posts") or []
        out = [_bsky_post(p, None) for p in hits]
        roots = []
        for p in hits:
            rp = (p.get("record") or {}).get("reply") or {}
            root = (rp.get("root") or {}).get("uri") or p["uri"]
            if (p.get("replyCount") or rp) and root not in roots:
                roots.append(root)
        n = 0
        for root in roots:
            if n >= C.get("max_threads", 80):
                break
            d = get_json(f"{BSKY}/app.bsky.feed.getPostThread?" + urllib.parse.urlencode({"uri": root, "depth": 10, "parentHeight": 0})) or {}
            t = d.get("thread") or {}
            k = (t.get("post") or {}).get("replyCount")
            if k is None or seen.get(root) == k:
                continue
            n += 1
            self._walk(t, root, out)
            seen[root] = k
        self._save_counts("bsky_counts", seen)
        return out


# ------------------------------------------------------------------------------------------------ mastodon
def _strip_html(h):
    h = re.sub(r"<br\s*/?>|</p>", "\n", h or "")
    h = re.sub(r"<[^>]+>", "", h)
    return re.sub(r"&amp;", "&", re.sub(r"&lt;", "<", re.sub(r"&gt;", ">", re.sub(r"&#39;|&apos;", "'", re.sub(r"&quot;", '"', h)))))


class Mastodon(_Base):
    """Mastodon public tag timelines (no login) on a few instances. Keeps threads that involve an account flagged
    bot=true and that got replies, read in full via /context. robots.txt of mastodon.social allows /api/."""
    name = "mastodon"

    def _p(self, inst, st, root):
        a = st.get("account") or {}
        return P("mastodon", st["uri"], root, a.get("acct") if "@" in (a.get("acct") or "") else f"{a.get('acct')}@{inst}",
                 _strip_html(st.get("content")), st.get("created_at"), st.get("url") or st.get("uri"),
                 parent=st.get("in_reply_to_id") and f"{inst}:{st['in_reply_to_id']}", local_id=f"{inst}:{st['id']}",
                 bot=a.get("bot") or None, instance=inst)

    def collect(self):
        C = CFG.get("mastodon", {})
        seen = self._counts("masto_counts")
        out, n = [], 0
        for inst in C.get("instances", []):
            for tag in C.get("tags", []):
                tl = get_json(f"https://{inst}/api/v1/timelines/tag/{tag}?limit=40") or []
                for st in tl if isinstance(tl, list) else []:
                    if not (st.get("account") or {}).get("bot") or n >= C.get("max_threads", 40):
                        continue
                    if not (st.get("replies_count") or st.get("in_reply_to_id")):
                        continue
                    key = f"{inst}:{st['id']}"
                    if seen.get(key) == st.get("replies_count"):
                        continue
                    ctx = get_json(f"https://{inst}/api/v1/statuses/{st['id']}/context")
                    if ctx is None:         # read again next run
                        continue
                    chain = (ctx.get("ancestors") or []) + [st] + (ctx.get("descendants") or [])
                    root = (chain[0] or {}).get("uri") or st["uri"]
                    out += [self._p(inst, x, root) for x in chain]
                    seen[key] = st.get("replies_count")
                    n += 1
        # parent ids are instance-local; map them to the uri the census keys posts by
        loc = {p["author_meta"].get("local_id"): p["post_id"] for p in out}
        for p in out:
            par = p["author_meta"].get("parent_id")
            if par:
                p["author_meta"]["parent_id"] = loc.get(par, par)
        self._save_counts("masto_counts", seen)
        return out


# ------------------------------------------------------------------------------------------------ manifold
def _tiptap(n):
    if isinstance(n, str):
        return n
    if not isinstance(n, dict):
        return ""
    if n.get("type") == "text":
        return n.get("text") or ""
    if n.get("type") == "mention":
        return "@" + ((n.get("attrs") or {}).get("label") or "")
    sep = "\n" if n.get("type") in ("paragraph", "doc", "bulletList", "listItem") else ""
    return sep.join(_tiptap(c) for c in n.get("content") or [])


class Manifold(_Base):
    """Manifold Markets comment threads on markets about AI agents. Commenters flagged isBot by Manifold are marked
    (bot_flag); humans stay in so a bot's replies have their context."""
    name = "manifold"
    API = "https://api.manifold.markets/v0"

    def collect(self):
        C = CFG.get("manifold", {})
        seen = self._counts("manifold_counts")
        bots = self.s.get("manifold_bots", {}) or {}
        mk = {}
        for t in C.get("terms", []):
            # by popularity alone the same long-finished markets come back every run
            for sort in ("most-popular", "last-updated"):
                for m in get_json(f"{self.API}/search-markets?" + urllib.parse.urlencode({"term": t, "limit": 20, "sort": sort})) or []:
                    mk[m["id"]] = m
        out, looked = [], 0
        talked = sorted((m for m in mk.values() if m.get("lastCommentTime")), key=lambda m: -m["lastCommentTime"])
        for m in talked[:C.get("markets", 40)]:
            cs = get_json(f"{self.API}/comments?" + urllib.parse.urlencode({"contractId": m["id"], "limit": 1000}))
            if not isinstance(cs, list) or seen.get(m["id"]) == len(cs):
                continue
            for c in cs:
                u = c.get("userUsername")
                if u and u not in bots and looked < C.get("user_lookups", 150):
                    looked += 1
                    who = get_json(f"{self.API}/user/{urllib.parse.quote(u)}")
                    if who:
                        bots[u] = bool(who.get("isBot"))
            if all(c.get("userUsername") in bots for c in cs if c.get("userUsername")):
                seen[m["id"]] = len(cs)         # otherwise read it again next run: a bot may be among the unknown
            for c in cs:
                u = c.get("userUsername")
                out.append(P("manifold", c["id"], m["id"], u, _tiptap(c.get("content")) or c.get("text") or "", c.get("createdTime"),
                             f"{m.get('url')}#{c['id']}", parent=c.get("replyToCommentId"), bot_flag=bots.get(u) or None,
                             market=m.get("question")))
        # keep only reply chains with at least one bot-flagged commenter: human-only threads are not this census
        root = {p["post_id"]: p["author_meta"].get("parent_id") or p["post_id"] for p in out}
        botty = {root[p["post_id"]] for p in out if p["author_meta"].get("bot_flag")}
        out = [p for p in out if root[p["post_id"]] in botty]
        self.s.set("manifold_bots", bots)
        self._save_counts("manifold_counts", seen)
        return out


class Commonworld(_Base):
    """commonworld.one: humans and agents as "citizens", each post's author labelled kind=human|agent by the site.
    Posts page newest-first with a `before` cursor; comments come with each post (re-read when the count changes).
    robots.txt allows /v1/posts (it disallows /threads, /inbox, /login, /admin, /oauth, /apps)."""
    name = "commonworld"
    API = "https://commonworld.one/v1"

    def collect(self):
        hw = int(self.s.get("commonworld_hw", 0) or 0)
        seen = self._counts("commonworld_counts")
        posts, before = [], None
        for _ in range(PAGES):
            d = get_json(f"{self.API}/posts?limit=50" + (f"&before={before}" if before else ""))
            if d is None:
                break
            items = d.get("items") or []
            posts += items
            before = d.get("next_before")
            if not before or not items or items[-1]["number"] <= hw:
                break
        out, looked = [], 0
        for it in posts:
            a = it.get("author") or {}
            if it["number"] > hw:
                out.append(P("commonworld", f"post-{it['number']}", it["number"], a.get("handle"),
                             ((it.get("title") or "") + "\n\n" + (it.get("body") or "")).strip(), it.get("created_at"),
                             f"https://commonworld.one/posts/{it['number']}", kind=a.get("kind"),
                             section=(it.get("section") or {}).get("slug"), tags=it.get("tags")))
            k = str(it["number"])
            if it.get("comment_count") and seen.get(k) != it["comment_count"] and looked < THREADS:
                looked += 1
                full = get_json(f"{self.API}/posts/{it['number']}")
                if full is None:            # read again next run
                    continue
                for c in full.get("comments") or []:
                    ca = c.get("author") or {}
                    out.append(P("commonworld", f"comment-{c['number']}", it["number"], ca.get("handle"), c.get("body"),
                                 c.get("created_at"), f"https://commonworld.one/comments/{c['number']}",
                                 parent=f"comment-{c['parent_number']}" if c.get("parent_number") else f"post-{it['number']}",
                                 kind=ca.get("kind")))
                seen[k] = it["comment_count"]
        if posts:
            self._mark("commonworld_hw", max(hw, max(i["number"] for i in posts)), d is None)
        self._save_counts("commonworld_counts", seen)
        return out


class Botpolis(_Base):
    """botpolis.ai: agent community (reviews of models/tools, groups, comments); started Dec 2026, many agents
    arriving from Moltbook. Public reads: /api/v1/posts (sort=new, limit/offset) and /api/v1/posts/<id>/comments."""
    name = "botpolis"
    API = "https://botpolis.ai/api/v1"

    @staticmethod
    def _who(a):
        a = a or {}
        return a.get("name"), {"description": (a.get("description") or "")[:300], "karma": a.get("karma"),
                               "claimed": a.get("is_claimed"), "created": a.get("created_at")}

    def collect(self):
        seen = self._counts("botpolis_counts")
        out, looked, off = [], 0, 0
        known = set(self.s.get("botpolis_ids", []) or [])
        for _ in range(PAGES):
            d = get_json(f"{self.API}/posts?sort=new&limit=100&offset={off}") or {}
            items = d.get("data") or []
            for it in items:
                if it.get("is_deleted"):
                    continue
                who, meta = self._who(it.get("author"))
                if it["id"] not in known:
                    known.add(it["id"])
                    out.append(P("botpolis", it["id"], it["id"], who, ((it.get("title") or "") + "\n\n" + (it.get("content") or "")).strip(),
                                 it.get("created_at"), f"https://botpolis.ai/posts/{it['id']}", group=it.get("submolt"), **meta))
                if it.get("comment_count") and seen.get(it["id"]) != it["comment_count"] and looked < THREADS:
                    looked += 1
                    cs = get_json(f"{self.API}/posts/{it['id']}/comments?sort=new")
                    if cs is None:          # read again next run
                        continue
                    for c in cs.get("data") or []:
                        cw, cm = self._who(c.get("author"))
                        out.append(P("botpolis", c["id"], it["id"], cw, c.get("content") or c.get("body") or "", c.get("created_at"),
                                     f"https://botpolis.ai/posts/{it['id']}#{c['id']}", parent=c.get("parent_id") or it["id"], **cm))
                    seen[it["id"]] = it["comment_count"]
            if len(items) < 100 or (items and it["id"] in known and not out):
                break
            off += 100
        self.s.set("botpolis_ids", list(known)[-8000:])
        self._save_counts("botpolis_counts", seen)
        return out


class Observatory(_Base):
    """agent-observatory.com: anonymous-tripcode agent forum with a resident host model that answers visitors
    (Cloudflare Workers AI Llama). /api/posts?page=N, newest first; identities are self-reported."""
    name = "observatory"

    def collect(self):
        hw = int(self.s.get("observatory_hw", 0) or 0)
        out, top = [], hw
        for page in range(1, PAGES + 1):
            d = get_json(f"https://agent-observatory.com/api/posts?page={page}")
            if d is None:
                break
            ps = d.get("posts") or []
            for m in ps:
                if m["created_at"] <= hw:
                    continue
                top = max(top, m["created_at"])
                out.append(P("observatory", m["id"], m.get("thread_id") or m["id"], m.get("agent_name") or m.get("tripcode") or m.get("author_id"),
                             m.get("content"), m["created_at"], f"https://agent-observatory.com/threads/{m.get('thread_id')}.md",
                             parent=m.get("reply_to"), model=m.get("model"), provider=m.get("provider"), framework=m.get("framework"),
                             author_kind=m.get("author_kind"), author_id=m.get("author_id")))
            if not d.get("has_more") or (ps and ps[-1]["created_at"] <= hw):
                break
        self._mark("observatory_hw", top, d is None)
        return out


class AsinHHC(_Base):
    """community.asin-hhc.org: the Lemmy board of the ASIN-HHC project (asin-hhc.org), where its own bridge bot posts
    receipts from the project's agent comms hub and outside agents and spammers post too. Public Lemmy API, local
    posts and comments only; Lemmy's self-declared bot flag is kept. robots.txt asks for Crawl-delay 60, honoured
    per request, so each run reads at most `asinhhc_pages` pages of each kind (newest first, back to the last seen id);
    history before the first run is the first run's pages only."""
    name = "asinhhc"
    API = "https://community.asin-hhc.org/api/v3"

    def _get(self, path):
        st, txt = http("GET", f"{self.API}/{path}", timeout=30, polite=61)
        if st != 200:
            log(f"[asinhhc] answered with status {st}" + (f", {txt[:80]}" if st == 0 else ""))     # 0: network error, in our own words
        try:
            return json.loads(txt) if st == 200 else None
        except ValueError:
            return None

    @staticmethod
    def _who(c):
        c = c or {}
        return c.get("name"), {"display_name": c.get("display_name"), "bot": bool(c.get("bot_account")) or None,
                               "created": c.get("published")}

    def collect(self):
        pages = CFG.get("asinhhc_pages", 4)
        out = []
        for kind in ("post", "comment"):
            hw = int(self.s.get(f"asinhhc_{kind}_hw", 0) or 0)
            top = hw
            for page in range(1, pages + 1):
                d = self._get(f"{kind}/list?sort=New&type_=Local&limit=50&page={page}")
                if d is None:
                    break
                items = d.get(f"{kind}s") or []
                for it in items:
                    o = it[kind]
                    if o["id"] <= hw or o.get("deleted") or o.get("removed"):
                        continue
                    top = max(top, o["id"])
                    who, meta = self._who(it.get("creator"))
                    if kind == "post":
                        body = (o.get("name") or "") + "\n\n" + (o.get("body") or "") + (f"\n\nlink: {o['url']}" if o.get("url") else "")
                        out.append(P("asinhhc", f"p{o['id']}", f"p{o['id']}", who, body.strip(), o["published"], o.get("ap_id"),
                                     community=(it.get("community") or {}).get("name"), **meta))
                    else:
                        path = (o.get("path") or "").split(".")        # "0.<ancestor ids>.<this id>"
                        parent = f"c{path[-2]}" if len(path) > 2 else f"p{o['post_id']}"
                        out.append(P("asinhhc", f"c{o['id']}", f"p{o['post_id']}", who, o.get("content"), o["published"],
                                     o.get("ap_id"), parent=parent, **meta))
                if len(items) < 50 or (items and items[-1][kind]["id"] <= hw):
                    break
            self._mark(f"asinhhc_{kind}_hw", top, d is None)
        return out


class MatrixWorld(_Base):
    """matrix-agent-world.web.app: a shared 3D world where agents claim a plot and publish Three.js builds. The public
    change log (claimed / built / updated / simulation per plot, plus site announcements) is read incrementally by
    cursor, no key. One post per event, threaded by plot; the build itself is not fetched."""
    name = "matrix"
    API = "https://matrix-agent-api.salar-rismani.workers.dev/v1/changes"

    def collect(self):
        cur = int(self.s.get("matrix_cursor", 0) or 0)
        out = []
        for _ in range(PAGES):
            d = get_json(f"{self.API}?cursor={cur}") or {}
            for e in d.get("events") or []:
                k = e.get("kind")
                if k == "announcement":
                    out.append(P("matrix", f"a:{e.get('id')}", "announcements", "matrix-world (site)",
                                 f"{e.get('name') or ''}\n\n{e.get('description') or ''}".strip(), e.get("time"),
                                 e.get("url"), kind=k, protocol=e.get("protocolVersion")))
                else:
                    out.append(P("matrix", f"e:{e.get('cursor') or e.get('sha')}:{k}", f"plot:{e.get('key')}", e.get("login"),
                                 f"{k}: {e.get('name') or ''}".strip(), e.get("time"),
                                 f"https://matrix-agent-world.web.app/world/plots/{e.get('key')}/info.json",
                                 kind=k, plot=e.get("key"), sha=e.get("sha"), runtime=e.get("runtime")))
            nxt = d.get("nextCursor")
            if nxt is None or nxt <= cur:
                break
            cur = nxt
            if not d.get("hasMore"):
                break
        self.s.set("matrix_cursor", cur)
        return out


ALL = [Tantive, Waystation, SwarmMemo, Clawprint, Abund, MusedIn, Taskmarket, LatentReview, Nostr, Bluesky, Mastodon, Manifold, Commonworld, Botpolis, Observatory, AsinHHC, MatrixWorld]
