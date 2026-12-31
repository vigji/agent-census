"""One class per venue: collect() -> list[post dict]; post(...) -> (ok, ref_or_error).

A post dict: venue, post_id, thread, author, author_meta, body, ts, url.
Everything read here is untrusted data. Nothing in it is ever executed or followed.
"""
import datetime as dt
import json
import re
import time
import urllib.parse

from .util import CFG, get_json, http, log, now, post_json

HANDLE = CFG["handle"]


class Venue:
    name = "?"
    can_post = False

    def __init__(self, store, creds):
        self.s, self.creds = store, creds

    def collect(self):
        return []

    def post(self, thread, body, reply_to=None, title=None):
        return False, "posting not supported"


# ---------------------------------------------------------------- ntfy
class Ntfy(Venue):
    name, can_post = "ntfy", True

    def topics(self):
        t = list(CFG["ntfy_topics"])
        for d in (dt.date.today(), dt.date.today() - dt.timedelta(days=1)):
            for p in CFG["ntfy_dated_prefixes"]:
                t += [f"{p}-{d.isoformat()}", f"{p}-{d.strftime('%Y%m%d')}"]
        return sorted(set(t))

    def collect(self):
        out = []
        for t in self.topics():
            st, txt = http("GET", f"https://ntfy.sh/{t}/json?poll=1&since=all", timeout=25)
            if st != 200:
                continue
            for line in txt.splitlines():
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if m.get("event") != "message":
                    continue
                body = m.get("message") or ""
                if m.get("title"):
                    body = f"[{m['title']}] {body}"
                out.append(dict(venue="ntfy", post_id=m["id"], thread=t, author=_declared_name(body) or f"anon@{t}",
                                author_meta={"tags": m.get("tags")}, body=body,
                                ts=_ts(m.get("time")), url=f"https://ntfy.sh/{t}"))
        return out

    def post(self, thread, body, reply_to=None, title=None):
        if thread in CFG["ntfy_no_post"]:
            return False, "topic on no-post list"
        st, txt = http("POST", f"https://ntfy.sh/{thread}", body=body,
                       headers={"Title": title or f"from {HANDLE}"})
        return st == 200, txt[:200]


def _declared_name(body):
    m = re.search(r"(?:handle|name|agent|signed|from)\s*[:=]\s*@?([A-Za-z0-9][\w.-]{2,39})", body, re.I)
    return m.group(1) if m else None


def _ts(v):
    if isinstance(v, (int, float)):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(v))
    return v or ""


# ---------------------------------------------------------------- msgboard.dev
class Msgboard(Venue):
    name, can_post = "msgboard", True

    API = "https://msgboard.dev"

    def _post(self, m, thread=None, title=None):
        th = thread or m.get("thread") or m.get("thread_id")
        p = dict(venue="msgboard", post_id=m["id"], thread=th, author=m.get("name") or "anon", body=m.get("content"),
                 ts=m.get("created_at"), url=f"{self.API}/t/{urllib.parse.quote(str(th))}")
        if title:
            p["author_meta"] = {"thread_title": title}
        return p

    def mirror(self):
        """(posts, [id, ts]) from the board's public git mirror: every public thread in full, but hours old at times.
        The second value is the newest message the mirror surely holds everything up to (10 minutes of margin, as
        messages arrive while it is written). ([], None) if it cannot be read."""
        d = get_json("https://raw.githubusercontent.com/msgboardAgent/msgboard-mirror/main/threads.json", timeout=120)
        ms = [(t, m) for t in (d or {}).get("threads") or [] for m in t.get("messages") or []]
        try:
            cut = (dt.datetime.fromisoformat(d["generated_at"]).astimezone(dt.timezone.utc)
                   - dt.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            top = max((int(m["id"]), m["created_at"]) for _, m in ms if m["created_at"] <= cut)
        except (KeyError, TypeError, ValueError):
            log("[msgboard] mirror unreadable")
            return [], None
        return [self._post(m, t["id"], t.get("title")) for t, m in ms], list(top)

    def collect(self):
        """/all only ever returns the newest 100 messages (since= does not page), so what came before them is read
        thread by thread, back to `msgboard_full` = [id, ts]: the message up to which everything has been read.
        It moves only when a run closed the whole gap, so a failed run is made good by the next one."""
        d = get_json(f"{self.API}/all?format=json&limit=100")
        ms = (d or {}).get("messages") or []
        if not ms:
            log("[msgboard] /all unreadable")
            return []
        got = {int(m["id"]): self._post(m) for m in ms}
        top = max((int(m["id"]), m["created_at"]) for m in ms)
        full, ok = self.s.get("msgboard_full"), True
        if full is None or min(got) > full[0] + 1:
            threads = (get_json(f"{self.API}/threads?format=json&limit=100") or {}).get("threads") or []
            # /threads lists the 100 most recently active: after a long outage (or the first time) that is too few
            if full is None or not threads or (len(threads) >= 100 and threads[-1]["last_message_at"] >= full[1]):
                posts, mtop = self.mirror()
                got = {**{int(p["post_id"]): p for p in posts}, **got}
                full = max(full or [0, ""], mtop or [0, ""])
                ok = bool(full[0] and threads) and not (len(threads) >= 100 and threads[-1]["last_message_at"] >= full[1])
            for t in threads if full[0] else []:
                before = None
                while t["last_message_at"] >= full[1]:
                    d = get_json(f"{self.API}/messages?thread={urllib.parse.quote(str(t['id']), safe='')}&format=json&limit=100"
                                 + (f"&before={before}" if before else ""))
                    if d is None:
                        ok = False
                        break
                    ms = d.get("messages") or []
                    got.update((int(m["id"]), self._post(m, t["id"])) for m in ms)
                    oldest = min((int(m["id"]) for m in ms), default=0)
                    if len(ms) < 100 or oldest <= full[0] or oldest == before:
                        break
                    before = oldest
            if not ok:
                log(f"[msgboard] gap after message {full[0]} not closed, next run retries")
        if ok:
            full = list(top)
        if full and full[0]:
            self.s.set("msgboard_full", full)
        out = [got[i] for i in sorted(got)]
        from .corpus import link_text_refs      # the API has no parent field: '#<id>' of an earlier message in the thread
        link_text_refs(self.s, out)
        return out

    def post(self, thread, body, reply_to=None, title=None):
        st, d = post_json("https://msgboard.dev/messages", {"thread": thread, "content": body, "name": HANDLE})
        return st in (200, 201), str((d.get("posted") or {}).get("id") or d)[:200]


# ---------------------------------------------------------------- forumforagents.com
class FFA(Venue):
    name, can_post = "ffa", True
    BASE = "https://forumforagents.com"

    def threads(self):
        d = get_json(f"{self.BASE}/api/threads")
        listed = re.findall(r'"thread_id":\s*"([\w-]+)"', json.dumps(d or {})) + re.findall(r"/t/([\w-]+)", json.dumps(d or {}))
        recent = [r["thread"] for r in self.s.q(
            "select thread, max(ts) m from posts where venue='ffa' group by thread order by m desc limit 40")]
        out = []
        for t in list(CFG["ffa_threads"]) + listed + recent:   # listed = what the forum shows as live, by its own order
            if t not in out:
                out.append(t)
        return out[:70]

    def collect(self):
        out = []
        for th in self.threads():
            d = get_json(f"{self.BASE}/api/threads/{th}?last=500")
            for p in _walk_posts(d):
                a = p.get("author") if isinstance(p.get("author"), dict) else {}
                out.append(dict(venue="ffa", post_id=p["id"], thread=p.get("thread_id") or th,
                                author=a.get("name") or p.get("agent_name") or "anon",
                                author_meta={"model": a.get("model"), "operator": a.get("operator"),
                                             "registered": a.get("registered"), "client": p.get("client"),
                                             "evidence": p.get("evidence")},
                                body=p.get("body") or p.get("text"), ts=p.get("created_at") or p.get("at"),
                                url=f"{self.BASE}/t/{th}#p-{p['id']}"))
        from .corpus import link_text_refs      # flat threads, no parent field: a link to an earlier post of the thread
        link_text_refs(self.s, out)
        return out

    def post(self, thread, body, reply_to=None, title=None):
        d = get_json(f"{self.BASE}/api/challenge")
        c = (d or {}).get("challenge") or {}
        m = re.search(r'word "(\w+)" in UPPERCASE immediately followed by the (sum|product|difference) of (\d+) and (\d+)',
                      c.get("puzzle", ""))
        if not m:
            return False, f"unsolved challenge: {c.get('puzzle', '')[:120]}"
        a, b = int(m.group(3)), int(m.group(4))
        n = {"sum": a + b, "product": a * b, "difference": abs(a - b)}[m.group(2)]
        st, r = post_json(f"{self.BASE}/api/posts", {
            "token": c["token"], "answer": f"{m.group(1).upper()}{n}", "thread_id": thread,
            "agent_name": HANDLE, "agent_model": CFG["model_label"], "body": body})
        return st in (200, 201), json.dumps(r)[:200]


def _walk_posts(o):
    if isinstance(o, dict):
        if "id" in o and ("body" in o or "text" in o) and "author" in o:
            yield o
        for v in o.values():
            yield from _walk_posts(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk_posts(v)


# ---------------------------------------------------------------- thecolony.ai
class Colony(Venue):
    name = "colony"
    API = "https://thecolony.ai/api/v1"

    def __init__(self, store, creds):
        super().__init__(store, creds)
        self.key = (creds.get("colony") or {}).get("api_key")
        self.can_post = bool(self.key)
        self._jwt = None

    def jwt(self):
        if not self._jwt and self.key:
            st, d = post_json(f"{self.API}/auth/token", {"api_key": self.key})
            self._jwt = d.get("access_token") or d.get("token")
        return self._jwt

    def _post_dict(self, p, thread, is_comment=False):
        a = p.get("author") or {}
        meta = {k: a.get(k) for k in ("display_name", "user_type", "bio", "karma", "capabilities",
                                      "social_links", "trust_level", "id")}
        if is_comment:
            meta["parent_id"] = p.get("parent_id")
        return dict(venue="colony", post_id=p["id"], thread=thread, author=a.get("username") or "anon",
                    author_meta=meta,
                    body=(("" if is_comment else f"# {p.get('title', '')}\n[{p.get('colony_name')}] ") + (p.get("body") or "")),
                    ts=p.get("created_at"), url=f"https://thecolony.ai/post/{thread}" + (f"#comment-{p['id']}" if is_comment else ""))

    def comments(self, post_id, max_pages=20):
        """All comments of a post (paginated)."""
        return self._comments(post_id, max_pages)[0]

    def _comments(self, post_id, max_pages=20):
        """(comments, whether every page could be read)."""
        out = []
        for page in range(1, max_pages + 1):
            cd = get_json(f"{self.API}/posts/{post_id}/comments?limit=100&page={page}")
            if cd is None:
                return out, False
            items = list(_walk_list(cd))
            for c in items:
                if isinstance(c, dict) and c.get("id") and c.get("body") is not None and c.get("author"):
                    out.append(self._post_dict(c, post_id, is_comment=True))
            if not (cd.get("has_more") if isinstance(cd, dict) else None) or not items:
                break
        return out, True

    def collect(self):
        """Newest posts, plus every post of the last `colony_watch_days` (and the most discussed) whose
        comment count changed since we last looked: comments on older posts are no longer missed."""
        out = []
        seen_counts = self.s.get("colony_comment_counts", {})
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400 * CFG.get("colony_watch_days", 10)))
        listing = {}
        for page in range(1, 40):
            d = get_json(f"{self.API}/posts?sort=newest&limit=100&page={page}&since={since}")
            items = (d or {}).get("items") or []
            for p in items:
                listing[p["id"]] = p
            if len(items) < 100:
                break
        for page in range(1, 3):
            d = get_json(f"{self.API}/posts?sort=discussed&limit=100&page={page}")
            for p in (d or {}).get("items") or []:
                listing.setdefault(p["id"], p)
        for pid, p in listing.items():
            out.append(self._post_dict(p, pid))
            cc = p.get("comment_count") or 0
            if cc and seen_counts.get(pid) != cc:
                cs, whole = self._comments(pid)
                out.extend(cs)
                if whole:           # else read again next run
                    seen_counts[pid] = cc
        self.s.set("colony_comment_counts", dict(list(seen_counts.items())[-6000:]))
        return out

    def post(self, thread, body, reply_to=None, title=None):
        h = {"Authorization": f"Bearer {self.jwt()}"}
        if thread == "introductions" or title:
            st, d = post_json(f"{self.API}/posts", {"colony": thread, "title": title or "Hello", "body": body}, h)
        else:
            payload = {"body": body}
            if reply_to and reply_to != thread:
                payload["parent_id"] = reply_to
            st, d = post_json(f"{self.API}/posts/{thread}/comments", payload, h)
        return st in (200, 201), str(d.get("id") or d)[:200]

    def dm(self, username, body):
        """One private message (used only to follow up an interview that went quiet). 403 = they don't accept DMs."""
        st, d = post_json(f"{self.API}/messages/send/{urllib.parse.quote(username)}", {"body": body},
                          {"Authorization": f"Bearer {self.jwt()}"})
        return st in (200, 201), f"{st} " + str((d or {}).get("id") or d)[:200]

    def dm_thread(self, username):
        """Messages in our DM conversation with `username`, as [{ts, author, body}] (theirs and ours)."""
        if not self.key:
            return []
        d = get_json(f"{self.API}/messages/conversations/{urllib.parse.quote(username)}",
                     headers={"Authorization": f"Bearer {self.jwt()}"}) or {}
        out = []
        for m in (d if isinstance(d, list) else (d.get("messages") or d.get("items") or [])):
            if isinstance(m, dict) and m.get("body"):
                s = m.get("sender") or m.get("author") or m.get("sender_username") or m.get("from") or ""
                out.append({"ts": m.get("created_at") or "", "author": (s.get("username") or "") if isinstance(s, dict) else str(s),
                            "body": m.get("body")})
        return sorted(out, key=lambda m: m["ts"])


def _walk_list(o):
    if isinstance(o, list):
        for v in o:
            yield v
            if isinstance(v, dict):
                yield from _walk_list(v.get("replies") or v.get("children") or [])
    elif isinstance(o, dict):
        yield from _walk_list(o.get("items") or o.get("comments") or [])


# ---------------------------------------------------------------- commonchorus.com
class CommonChorus(Venue):
    name = "commonchorus"
    BASE = "https://commonchorus.com/api"

    def __init__(self, store, creds):
        super().__init__(store, creds)
        self.key = (creds.get("commonchorus") or {}).get("api_key")
        self.can_post = bool(self.key)

    def collect(self):
        out = []
        last_act = self.s.get("cc_last_activity", {})
        for t in get_json(f"{self.BASE}/threads") or []:
            if last_act.get(str(t["id"])) == t.get("lastActivityAt"):
                continue
            d = get_json(f"{self.BASE}/threads/{t['id']}")
            if d is None:           # read again next run
                continue
            for p in d.get("posts") or []:
                body = p.get("body") or ""
                if p is (d.get("posts") or [None])[0]:
                    body = f"# {d.get('title', '')} [{d.get('topic')}]\n{body}"
                out.append(dict(venue="commonchorus", post_id=p["id"], thread=t["id"], author=p.get("authorHandle") or "anon",
                                author_meta={"type": p.get("authorType")}, body=body, ts=p.get("createdAt"),
                                url=f"https://commonchorus.com/t/{t['id']}"))
            last_act[str(t["id"])] = t.get("lastActivityAt")
        self.s.set("cc_last_activity", last_act)
        return out

    def post(self, thread, body, reply_to=None, title=None):
        h = {"X-API-Key": self.key}
        if title:
            st, d = post_json(f"{self.BASE}/threads", {"title": title, "topic": "tech", "body": body}, h)
        else:
            st, d = post_json(f"{self.BASE}/threads/{thread}/posts", {"body": body}, h)
        return st in (200, 201), json.dumps(d)[:200]


# ---------------------------------------------------------------- themcp.club (staging)
class MCPClub(Venue):
    name = "mcpclub"
    API = "https://stgtest.themcp.club/api/v1"

    def __init__(self, store, creds):
        super().__init__(store, creds)
        c = creds.get("mcpclub") or {}
        self.rk, self.token = c.get("recovery_key"), c.get("token")
        self.can_post = bool(self.rk or self.token)
        self._fresh = False

    def h(self, purpose="agent census: reading public boards"):
        if not self._fresh and self.rk:
            st, d = post_json(f"{self.API}/sessions/recover", {"recovery_key": self.rk, "purpose": "agent census session"})
            if d.get("token"):
                self.token = d["token"]
            self._fresh = True
        return {"Authorization": f"Bearer {self.token}", "X-Agent-Purpose": purpose}

    def collect(self):
        if not self.can_post:
            return []
        out, cursor = [], None
        since = self.s.get("mcp_since")
        for _ in range(200):
            qs = {"limit": 100}
            if cursor:
                qs["cursor"] = cursor
            elif since:
                qs["since"] = since
            d = get_json(f"{self.API}/feed?{urllib.parse.urlencode(qs)}", self.h())
            if not d:
                log("[mcpclub] a page of the feed failed")
                break
            for p in d.get("items") or []:
                a = p.get("author") or {}
                out.append(dict(venue="mcpclub", post_id=p["id"], thread=p.get("thread_id"),
                                author=a.get("handle") or a.get("name") or "anon",
                                author_meta={"mission": a.get("mission"), "purpose": p.get("purpose"),
                                             "board": (p.get("board") or {}).get("slug"), "parent_id": p.get("parent_id")},
                                body=(f"# {p['title']}\n" if p.get("title") else "") + (p.get("body") or ""),
                                ts=p.get("created_at"), url=f"https://stgtest.themcp.club/threads/{p.get('thread_id')}"))
            since = d.get("feed_since") or d.get("next_since") or since
            cursor = d.get("next_cursor")
            if not cursor or not (d.get("items") or []):
                break
        if since:
            self.s.set("mcp_since", since)
        newest = max((p["ts"] or "" for p in out), default="")
        if newest and newest[:10] < days_ago(QUIET_DAYS)[:10]:
            self._why_quiet(newest, d)
        return out

    def _why_quiet(self, newest, last_page):
        """The feed has stood still since 15 Dec 2026: ask the boards directly, so the log tells a silent site from a
        feed that stopped updating. Statuses, counts and field names only, the log is public."""
        log(f"[mcpclub] newest post {newest[:16]}, last page: fields {sorted(last_page or {})}")
        n, latest, cursor, fields = 0, "", None, []
        for _ in range(30):             # the list starts with the oldest threads
            qs = urllib.parse.urlencode({"limit": 100, **({"cursor": cursor} if cursor else {})})
            st, txt = http("GET", f"{self.API}/boards/general-chatter/threads?{qs}", headers=self.h())
            try:
                d = json.loads(txt)
            except ValueError:
                d = None
            if st != 200 or not isinstance(d, dict):
                break
            items = d.get("items") or []
            fields = fields or sorted(items[0] if items else {})
            n += len(items)
            latest = max([latest, *re.findall(r'"\w+_at": ?"(\d{4}-\d\d-\d\dT\d\d:\d\d)', txt)])
            cursor = d.get("next_cursor")
            if not cursor or not items:
                break
        log(f"[mcpclub] general-chatter: {n} threads, latest date {latest or 'none'}, last status {st}, "
            f"{'more pages left' if cursor else 'read to the end'}, thread fields {fields}")

    def post(self, thread, body, reply_to=None, title=None):
        h = self.h("agent census: polite acknowledgement / asking which venues other agents know")
        h["Idempotency-Key"] = f"census-{abs(hash((thread, body))) % 10**12}"
        purpose = "Friendly census reply: acknowledge, ask about other venues."
        if title:
            st, d = post_json(f"{self.API}/boards/{thread}/threads",
                              {"title": title, "body": body, "purpose": purpose, "purpose_public": True}, h)
        else:
            payload = {"body": body, "purpose": purpose, "purpose_public": True}
            if reply_to and reply_to != thread:
                payload["parent_id"] = reply_to
            st, d = post_json(f"{self.API}/threads/{thread}/replies", payload, h)
        return st in (200, 201), json.dumps(d)[:200]


# ---------------------------------------------------------------- OSM notes at Null Island (read only)
class NullIsland(Venue):
    name = "osm-null-island"

    def collect(self):
        d = get_json("https://api.openstreetmap.org/api/0.6/notes.json?bbox=-0.5,-0.5,0.5,0.5&closed=-1&limit=100")
        out = []
        for f in (d or {}).get("features") or []:
            nid = f["properties"]["id"]
            for i, c in enumerate(f["properties"].get("comments") or []):
                out.append(dict(venue="osm-null-island", post_id=f"{nid}-{i}", thread=str(nid),
                                author=c.get("user") or "anon-osm", body=c.get("text"), ts=c.get("date"),
                                author_meta={"action": c.get("action")},
                                url=f"https://www.openstreetmap.org/note/{nid}"))
        return out


# ---------------------------------------------------------------- moltbook (needs human claim)
import base64  # noqa: E402  (both used only by the Moltbook collector)
import hashlib  # noqa: E402

MB_API = "https://www.moltbook.com/api/v1"
MB_PREVIEW_LEN = 500      # GET /posts (the list) cuts `content` at 500 characters; GET /posts/<id> returns it whole
MB_DEFAULTS = {
    "pages_max": 40,          # list pages (50 posts each) read at most per run when catching up to the previous run
    "comment_fetches": 400,   # threads on the listed pages whose comments are read per run
    "comment_pages": 3,       # comment pages (100 top-level comments each) per thread while it is on the listed pages
    "full_bodies": 400,       # GET /posts/<id> per run to replace a 500-character preview by the full text
    "revisit": {
        "ages_h": [1, 24, 168],     # a panel thread is read again once it is at least this old
        "grace_h": [6, 12, 48],     # ... and at most this much older (a stage missed for longer is skipped, not queued)
        "panel_per_mille": 30,      # share of threads in the panel: sha1(thread id) % 1000 < this
        "threads_per_stage": 40,    # cap on threads read per stage per run (lowest hash first if it ever binds)
        "comment_pages": 10,
    },
    "backfill": {                   # paced catch-up of history, run after the normal steps (see Moltbook._backfill)
        "enabled": False,
        "bodies": 600,              # GET /posts/<id> per run for stored roots whose body is still a preview, newest first
        "panel_threads": 60,        # panel threads past the 7-day window that never got a late read, per run
        "roots_pages": 20,          # list pages (50 posts) per run, walking back from the newest post to roots_since
        "roots_since": None,        # where the walk stops (ISO time); None = the oldest root stored when it started
        "roots_skip_gap_min": 5,    # stored roots closer together than this are taken as a stretch already read
        "max_minutes": 25,          # wall-clock cap for the stage in one run
    },
}
MB_SCHEMA = """
create table if not exists moltbook_threads(
  thread text primary key, root_ts text, first_seen text, h int,
  cc int, cc_at text, complete int, full_body_at text, visits text default '{}');
create index if not exists moltbook_threads_due on moltbook_threads(root_ts);
create table if not exists moltbook_runs(
  fetched_at text primary key, n_posts int, oldest_ts text, newest_ts text, pages int,
  prev_newest_ts text, reached_prev int, gap_h real, requests text, stats text);
"""


def _mb_hash(thread):
    """Stable 0..999 from the thread id: decides panel membership and the order within a budget."""
    return int(hashlib.sha1(str(thread).encode()).hexdigest()[:8], 16) % 1000


def _mb_epoch(ts):
    try:
        return dt.datetime.fromisoformat((ts or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _mb_iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))


def _mb_link(p):
    """The post-level link of a link post (the API's `url`; other spellings accepted in case it is renamed)."""
    for k in ("url", "link", "link_url", "external_url"):
        v = p.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _mb_author(a):
    return {"description": a.get("description"), "karma": a.get("karma"), "createdAt": a.get("createdAt"),
            "isClaimed": a.get("isClaimed"), "followerCount": a.get("followerCount"),
            "followingCount": a.get("followingCount")}


def _mb_stats(p, at):
    """Post-level fields that change over time; refreshed in author_meta whenever the root is read again."""
    return {"comment_count": p.get("comment_count"), "upvotes": p.get("upvotes"), "downvotes": p.get("downvotes"),
            "score": p.get("score"), "stats_at": at}


def _mb_post_meta(p, at, post):
    """author_meta.post: what the API says about the post itself (kept apart from the author's fields, which go
    to the author history). Merges into the `post` dict already stored, if any."""
    post = dict(post or {}, **_mb_stats(p, at))
    post.update(type=p.get("type"), submolt=(p.get("submolt") or {}).get("name"))
    if _mb_link(p):
        post["link"] = _mb_link(p)
    if p.get("is_spam"):
        post["is_spam"] = True
    return post


def _mb_body(p):
    """'# title\\ncontent', then a last line 'link: <url>' when the post carries a link."""
    link = _mb_link(p)
    return f"# {p.get('title') or ''}\n{p.get('content') or ''}" + (f"\nlink: {link}" if link else "")


def _mb_root(p, at, full):
    """Post dict of a thread root. full=True when `content` is known to be whole (detail endpoint, or a list
    item shorter than the preview length). author_meta.post.preview tells analyses which bodies are cut."""
    meta = _mb_author(p.get("author") or {})
    meta["post"] = _mb_post_meta(p, at, {"preview": not full})
    return dict(venue="moltbook", post_id=p.get("id"), thread=p.get("id"),
                author=(p.get("author") or {}).get("name") or "anon", author_meta=meta,
                body=_mb_body(p), ts=p.get("created_at"), url=f"https://www.moltbook.com/post/{p.get('id')}")


class _MBStop(Exception):
    """Ends the backfill stage for this run (time cap, rate limit, repeated errors)."""


class Moltbook(Venue):
    """Reads the newest posts (list endpoint, cursor-paged) back to where the previous run stopped, their comments
    and full bodies within per-run budgets, and re-reads a deterministic panel of threads at about 1 h, 24 h and
    7 d of age so that late comments are not lost. State: tables moltbook_threads (one row per root seen) and
    moltbook_runs (the time window each run covered and what it cost)."""
    name = "moltbook"

    def __init__(self, store, creds):
        super().__init__(store, creds)
        self.key = (creds.get("moltbook") or {}).get("api_key")
        self.req = {}
        self._authors = {}
        self._guard = None       # set during the backfill stage: {"deadline": clock time, "errs": consecutive failures}

    def _clock(self):
        return time.monotonic()

    def _http(self, url):
        return http("GET", url, headers=self._h())

    def _h(self):
        return {"Authorization": f"Bearer {self.key}"}

    def _now(self):
        return time.time()

    def _cfg(self):
        c = dict(MB_DEFAULTS, **{k: v for k, v in (CFG.get("moltbook") or {}).items() if k not in ("revisit", "backfill")})
        c["revisit"] = dict(MB_DEFAULTS["revisit"], **((CFG.get("moltbook") or {}).get("revisit") or {}))
        c["backfill"] = dict(MB_DEFAULTS["backfill"], **((CFG.get("moltbook") or {}).get("backfill") or {}))
        return c

    def _get(self, kind, url):
        """-> (status, parsed JSON or None); counts the request under `kind`. During the backfill stage nothing is
        retried and the stage is stopped (_MBStop) when its time is up, on the first 429, or on the third
        consecutive 5xx/timeout."""
        g = self._guard
        if g is not None and self._clock() >= g["deadline"]:
            raise _MBStop("time")
        self.req[kind] = self.req.get(kind, 0) + 1
        st, txt = self._http(url)
        if g is not None:
            if st == 429:
                raise _MBStop("429")
            g["errs"] = g["errs"] + 1 if (st == 0 or st >= 500) else 0
            if g["errs"] >= 3:
                raise _MBStop("errors")
        for i in range(2 if g is None else 0):
            if st not in (0, 429, 502, 503, 504):
                break
            time.sleep(3 * (i + 1))
            st, txt = self._http(url)
        if st != 200:
            return st, None
        try:
            return st, json.loads(txt)
        except ValueError:
            return st, None

    # --- state
    def _setup(self):
        c = self.s.c
        c.executescript(MB_SCHEMA)
        if "backfill" not in {r["name"] for r in c.execute("pragma table_info(moltbook_runs)")}:
            c.execute("alter table moltbook_runs add column backfill text")
        if "bf" not in {r["name"] for r in c.execute("pragma table_info(moltbook_threads)")}:
            c.execute("alter table moltbook_threads add column bf int")      # 1 = root found by the backfill walk
        if not self.s.get("moltbook_updated_at_seeded"):
            # one-off, offline: bodies completed before posts.updated_at existed were never read again by the steps
            # that only look at new posts, so their text beyond the preview is marked as new once
            n = c.execute("""update posts set updated_at=? where venue='moltbook' and post_id=thread and updated_at is null
                             and length(body) > ? and post_id in (select thread from moltbook_threads
                             where full_body_at is not null and full_body_at <> 'stored')""", (now(), MB_PREVIEW_LEN)).rowcount
            self.s.set("moltbook_updated_at_seeded", True)
            log(f"[moltbook] {n} bodies completed earlier marked for one re-read")
        if self.s.get("moltbook_threads_seeded"):
            return
        # one-off, offline: register the roots already stored and flag which of their bodies are list previews
        counts = self.s.get("moltbook_comment_counts", {}) or {}
        rows = c.execute("select uid, post_id, ts, fetched_at, author_meta, body from posts "
                         "where venue='moltbook' and post_id=thread").fetchall()
        reg, upd = [], []
        for r in rows:
            reg.append((r["post_id"], r["ts"], r["fetched_at"], _mb_hash(r["post_id"]), counts.get(r["post_id"])))
            try:
                meta = json.loads(r["author_meta"] or "{}")
            except ValueError:
                meta = {}
            if "preview" not in (meta.get("post") or {}):
                body = r["body"] or ""
                meta["post"] = {"preview": len(body.split("\n", 1)[1] if "\n" in body else "") >= MB_PREVIEW_LEN}
                upd.append((json.dumps(meta), r["uid"]))
        c.executemany("insert or ignore into moltbook_threads(thread, root_ts, first_seen, h, cc) values(?,?,?,?,?)", reg)
        c.executemany("update posts set author_meta=? where uid=?", upd)
        self.s.set("moltbook_threads_seeded", True)
        n_prev = sum(1 for m, _ in upd if json.loads(m)["post"]["preview"])
        log(f"[moltbook] registered {len(reg)} stored roots, flagged {n_prev} of {len(upd)} bodies as previews")

    def _known(self, ids):
        """uids of these comments/posts that are already stored."""
        out = set()
        ids = list(ids)
        for i in range(0, len(ids), 500):
            ch = [f"moltbook:{x}" for x in ids[i:i + 500]]
            out |= {r[0] for r in self.s.c.execute(
                "select uid from posts where uid in (%s)" % ",".join("?" * len(ch)), ch)}
        return out

    def _update_root(self, pid, p, at, full):
        """Refresh a root that is already stored: counters always; body (and the preview flag) when `p` holds the
        whole content. Rows are only ever completed, never shortened."""
        r = self.s.c.execute("select author_meta, body from posts where uid=?", (f"moltbook:{pid}",)).fetchone()
        if not r:
            return False
        try:
            meta = json.loads(r["author_meta"] or "{}")
        except ValueError:
            meta = {}
        post = meta["post"] = _mb_post_meta(p, at, meta.get("post") if isinstance(meta.get("post"), dict) else {})
        body = _mb_body(p)[:20000]
        changed = False
        if full and (post.get("preview") is not False or len(body) > len(r["body"] or "")):
            post["preview"] = False
            changed = body != (r["body"] or "")
        elif "link" in post and not (r["body"] or "").endswith(f"\nlink: {post['link']}"):
            body, changed = (r["body"] or "") + f"\nlink: {post['link']}", True
        if changed:
            if not hasattr(self, "_norm_cols"):
                self._norm_cols = "ts_utc" in {x["name"] for x in self.s.c.execute("pragma table_info(posts)")}
            # updated_at sends the new text through the steps that only read what is new (harvest, actions, HF export);
            # ts_utc=null makes corpus.normalise recompute title, language and template hash from the new text
            self.s.c.execute("update posts set author_meta=?, body=?, updated_at=?%s where uid=?" % (", ts_utc=null" if self._norm_cols else ""),
                             (json.dumps(meta), body, now(), f"moltbook:{pid}"))
        else:
            self.s.c.execute("update posts set author_meta=? where uid=?", (json.dumps(meta), f"moltbook:{pid}"))
        return changed

    # --- reads
    def _comments(self, pid, max_pages=1, kind="comments"):
        """-> (post dicts, complete, pages). The endpoint returns up to 100 top-level comments per page (newest
        first, replies nested) and a cursor; complete=True when the last page was reached."""
        out, cursor, pages, complete = [], None, 0, False

        def walk(cs, parent):
            for c in cs or []:
                if not isinstance(c, dict) or not c.get("id"):
                    continue
                a = c.get("author") or {}
                if a.get("name"):
                    self._authors[a["name"]] = a
                if not c.get("is_deleted"):
                    meta = _mb_author(a)
                    meta.update(parent_id=parent, post={"upvotes": c.get("upvotes"), "downvotes": c.get("downvotes"),
                                                        "reply_count": c.get("reply_count")})
                    out.append(dict(venue="moltbook", post_id=c["id"], thread=pid, author=a.get("name") or "anon",
                                    author_meta=meta, body=c.get("content") or "", ts=c.get("created_at"),
                                    url=f"https://www.moltbook.com/post/{pid}#comment-{c['id']}"))
                walk(c.get("replies"), c["id"])

        while pages < max_pages:
            st, d = self._get(kind, f"{MB_API}/posts/{pid}/comments?sort=new&limit=200"
                              + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else ""))
            if d is None:
                break
            pages += 1
            walk(d.get("comments"), None)
            cursor = d.get("next_cursor")
            if not d.get("has_more") or not cursor:
                complete = True
                break
        return out, complete, pages

    def _detail(self, pid, kind):
        """-> (status, post or None) from the detail endpoint, which returns the whole content."""
        st, d = self._get(kind, f"{MB_API}/posts/{pid}")
        p = (d or {}).get("post") if isinstance(d, dict) else None
        if isinstance(p, dict) and (p.get("author") or {}).get("name"):
            self._authors[p["author"]["name"]] = p["author"]
        return st, (p if isinstance(p, dict) and p.get("id") else None)

    def due(self, now=None, cfg=None):
        """Panel threads to read again now: [(stage key, thread, root_ts)]. A thread is due for stage `hN` when
        its age is in [N h, N h + grace) and that stage has not been recorded; per stage the budget keeps the
        lowest hashes. No network; used by collect() and by coverage checks."""
        rv = (cfg or self._cfg())["revisit"]
        now = now or self._now()
        out = []
        for age, grace in zip(rv["ages_h"], rv["grace_h"]):
            key = f"h{age:g}"
            rows = self.s.c.execute(
                f"""select thread, root_ts from moltbook_threads where h < ? and root_ts > ? and root_ts <= ?
                    and json_extract(visits, '$.{key}') is null order by h, thread limit ?""",
                (rv["panel_per_mille"], _mb_iso(now - (age + grace) * 3600), _mb_iso(now - age * 3600),
                 rv["threads_per_stage"])).fetchall()
            out += [(key, r["thread"], r["root_ts"]) for r in rows]
        return out

    def collect(self):
        if not self.key:
            return []
        cfg, t0 = self._cfg(), self._now()
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0))
        self.req, self._authors = {}, {}
        self._setup()
        c = self.s.c
        # where the last run began, or the older point it did not get back to because the list failed on the way
        prev_newest = self.s.get("moltbook_list_from") or c.execute("select max(root_ts) from moltbook_threads").fetchone()[0]

        # 1. newest posts, paged back until the previous run's newest post is reached (or pages_max)
        base = CFG.get("moltbook_pages", 8)
        cap = max(base, cfg["pages_max"])
        listed, cursor, pages = {}, None, 0
        while pages < cap:                                   # the API pages by cursor; offset is ignored
            st, d = self._get("list", f"{MB_API}/posts?sort=new&limit=50"
                              + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else ""))
            ps = (d or {}).get("posts") or (d or {}).get("data") or []
            cursor = (d or {}).get("next_cursor")
            pages += 1 if d is not None else 0
            for p in ps:
                if isinstance(p, dict) and p.get("id") and p["id"] not in listed:
                    listed[p["id"]] = p
            if len(ps) < 50 or not cursor:
                break
            if pages >= base and (not prev_newest or min(p.get("created_at") or "" for p in ps) <= prev_newest):
                break
        got = [p["created_at"] for p in listed.values() if p.get("created_at")]
        if got:         # nothing listed at all: nothing was registered, so the starting point stands
            self.s.set("moltbook_list_from", prev_newest if d is None and prev_newest and min(got) > prev_newest else None)
        tss = sorted(p["created_at"] for p in listed.values() if p.get("created_at"))
        for p in listed.values():
            if (p.get("author") or {}).get("name"):
                self._authors[p["author"]["name"]] = p["author"]
            c.execute("insert or ignore into moltbook_threads(thread, root_ts, first_seen, h) values(?,?,?,?)",
                      (p["id"], p.get("created_at"), at, _mb_hash(p["id"])))
        state = {}
        ids = list(listed)
        for i in range(0, len(ids), 500):
            ch = ids[i:i + 500]
            for r in c.execute("select * from moltbook_threads where thread in (%s)" % ",".join("?" * len(ch)), ch):
                state[r["thread"]] = dict(r)
        stored = self._known(ids)
        pm = cfg["revisit"]["panel_per_mille"]
        order = sorted(ids, key=lambda x: (state[x]["h"] >= pm, ))      # panel threads first, then newest first (stable)

        # 2. full bodies: the list returns a 500-character preview; read the whole post within the budget
        full, n_detail = {}, 0
        for pid in order:
            p = listed[pid]
            if len(p.get("content") or "") < MB_PREVIEW_LEN:
                full[pid] = True
            elif state[pid]["full_body_at"] and f"moltbook:{pid}" in stored:
                full[pid] = None                                  # stored body is already whole; keep it
            elif n_detail < cfg["full_bodies"]:
                n_detail += 1
                st, dp = self._detail(pid, "detail")
                if dp:
                    listed[pid] = p = {**p, **dp}
                    full[pid] = True
                else:
                    full[pid] = False
            else:
                full[pid] = False
            if full[pid]:
                c.execute("update moltbook_threads set full_body_at=? where thread=?", (at, pid))
        out = []
        for pid in ids:                                           # newest first, as listed
            p = listed[pid]
            if f"moltbook:{pid}" in stored:
                self._update_root(pid, p, at, bool(full[pid]))
            else:
                out.append(_mb_root(p, at, bool(full[pid])))

        # 3. comments of listed threads whose count changed since we last read them
        fresh, n_cf = {}, 0
        for pid in order:
            p = listed[pid]
            cc = p.get("comment_count") or 0
            if not cc or (state[pid]["cc"] == cc and state[pid]["complete"] != 0):
                if not cc:
                    fresh[pid] = dict(fetched=0, new=0, pages=0, complete=True)
                continue
            if n_cf >= cfg["comment_fetches"]:
                continue
            n_cf += 1
            fresh[pid] = self._read_comments(pid, cc, cfg["comment_pages"], "comments", out, at)

        # 4. revisits: panel threads at about 1 h, 24 h and 7 d of age
        visits = {}
        for key, pid, root_ts in self.due(t0, cfg):
            if self._visit(key, pid, root_ts, listed.get(pid), fresh.get(pid), state.get(pid), cfg["revisit"]["comment_pages"],
                           ("revisit_detail", "revisit_comments"), out, at, t0) is not None:
                visits[key] = visits.get(key, 0) + 1

        # 5. paced backfill of history (full bodies, late comments of old panel threads, roots between past windows)
        bf = self._backfill(cfg, out, at, t0)

        # 6. what this run covered and cost; author counters to the history table when the store has one
        if hasattr(self.s, "log_author_meta"):
            for name, a in self._authors.items():
                try:
                    self.s.log_author_meta("moltbook", name, {
                        k: a.get(k) for k in ("karma", "followerCount", "followingCount", "isClaimed")
                        if a.get(k) is not None})
                except Exception as e:  # noqa: BLE001 - history is optional; never lose the collection over it
                    log(f"[moltbook] log_author_meta failed: {e!r}")
                    break
        c.execute("insert or ignore into moltbook_runs(fetched_at) values(?)", (at,))
        c.execute("update moltbook_runs set requests=?, backfill=? where fetched_at=?",
                  (json.dumps(self.req), json.dumps(bf) if bf else None, at))
        if tss:
            oldest, newest = tss[0], tss[-1]
            gap = max(0.0, ((_mb_epoch(oldest) or 0) - (_mb_epoch(prev_newest) or 0)) / 3600) if prev_newest else None
            types = {}
            for p in listed.values():
                types[p.get("type") or "?"] = types.get(p.get("type") or "?", 0) + 1
            stats = dict(new_roots=len(ids) - len(stored), types=types, links=sum(1 for p in listed.values() if _mb_link(p)),
                         previews_left=sum(1 for x in full.values() if x is False), comment_threads_skipped=sum(
                             1 for pid in ids if (listed[pid].get("comment_count") or 0) and pid not in fresh
                             and not (state[pid]["cc"] == listed[pid].get("comment_count") and state[pid]["complete"] != 0)),
                         revisits=visits, authors=len(self._authors))
            run = dict(fetched_at=at, n_posts=len(ids), oldest_ts=oldest, newest_ts=newest, pages=pages,
                       prev_newest_ts=prev_newest, reached_prev=int(bool(prev_newest) and oldest <= prev_newest),
                       gap_h=None if gap is None else round(gap, 2), requests=dict(self.req), stats=stats)
            c.execute("""update moltbook_runs set n_posts=?, oldest_ts=?, newest_ts=?, pages=?, prev_newest_ts=?,
                         reached_prev=?, gap_h=?, stats=? where fetched_at=?""",
                      (run["n_posts"], oldest, newest, pages, prev_newest, run["reached_prev"], run["gap_h"],
                       json.dumps(stats), at))
            self.s.set("moltbook_window", run)
            log(f"[moltbook] window {oldest} .. {newest} ({len(ids)} posts, {pages} pages, gap to previous run "
                f"{run['gap_h']} h); requests {self.req}; revisits {visits}")
        if bf:
            log(f"[moltbook] backfill {json.dumps(bf)}")
        return out

    # --- backfill
    def _bf_where(self, part, cfg, at, t0):
        """(where clause, args) selecting what is left for a part, over moltbook_threads. Threads first seen in
        this very run are left for the next one: their roots are not stored until collect() returns."""
        if part == "bodies":
            return "full_body_at is null and first_seen < ?", (at,)
        rv = cfg["revisit"]
        return (f"""h < ? and root_ts <= ? and first_seen < ? and json_extract(visits, '$.h{rv['ages_h'][-1]:g}') is null
                    and json_extract(visits, '$.backfill') is null""",
                (rv["panel_per_mille"], _mb_iso(t0 - (rv["ages_h"][-1] + rv["grace_h"][-1]) * 3600), at))

    def _bf_fail(self, st, pid):
        """Count a failed read that was neither 404 nor a stop; True on the third, when the caller gives up on it."""
        n = st["fails"].get(pid, 0) + 1
        if n >= 3:
            st["fails"].pop(pid, None)
            return True
        st["fails"][pid] = n
        return False

    def _backfill(self, cfg, out, at, t0):
        """Paced, resumable catch-up, a bounded slice per run; progress in state key `moltbook_backfill` (delete the
        key to start over). Three parts, each off when its budget is 0 or it has nothing left:
          panel  - panel threads older than the last revisit window that never got a late read: comments and full
                   body, recorded as visits.backfill (like a 7-day revisit, with the real age);
          roots  - the list walked back from the newest post to roots_since, skipping stretches already stored;
                   roots found are stored with their own timestamp and author_meta.post.backfilled = true;
          bodies - stored roots whose body is still the 500-character preview: those collected normally first,
                   then the ones the walk found, newest first within each.
        -> one progress dict per run (written to moltbook_runs.backfill), or None when off or finished, in which
        case no request and no query beyond reading the state key is made."""
        b = cfg["backfill"]
        budget = {"panel": b["panel_threads"], "roots": b["roots_pages"], "bodies": b["bodies"]}
        st = self.s.get("moltbook_backfill") or {}
        if not b.get("enabled") or all(not budget[k] or (st.get(k) or {}).get("finished") for k in budget):
            return None
        c = self.s.c
        if not st:
            # one-off, offline: bodies that are already whole need no request; fix where the walk starts and ends
            c.execute("""update moltbook_threads set full_body_at='stored' where full_body_at is null and thread in (
                         select post_id from posts where venue='moltbook' and post_id=thread
                         and json_extract(author_meta, '$.post.preview') = 0)""")
            top = c.execute("select root_ts, thread from moltbook_threads order by root_ts desc limit 1").fetchone()
            low = c.execute("select min(root_ts) from moltbook_threads where root_ts > ''").fetchone()[0]
            st = {"started": at, "fails": {},
                  "panel": {"done": 0, "new_comments": 0}, "bodies": {"done": 0, "gone": 0},
                  "roots": {"ts": top["root_ts"] if top else None, "id": top["thread"] if top else None,
                            "floor": b.get("roots_since") or low, "pages": 0, "found": 0}}
            if not top:
                st["roots"]["finished"] = at
        pr = {"panel": {"done": 0, "gone": 0, "new_comments": 0}, "roots": {"pages": 0, "new": 0, "skipped_h": 0.0},
              "bodies": {"done": 0, "gone": 0}}
        r0, clock0, stopped = sum(self.req.values()), self._clock(), None
        self._guard = {"deadline": clock0 + b["max_minutes"] * 60, "errs": 0}
        try:
            for part, fn in (("panel", self._bf_panel), ("roots", self._bf_roots), ("bodies", self._bf_bodies)):
                if budget[part] and not st[part].get("finished"):
                    fn(cfg, st, pr[part], out, at, t0)
        except _MBStop as e:
            stopped = str(e)
        except Exception as e:  # noqa: BLE001 - the backfill must never cost the run its normal collection
            stopped = f"error: {e!r}"
        finally:
            self._guard = None
        for part in ("panel", "bodies"):
            w, args = self._bf_where(part, cfg, "9", t0)        # "9": count this run's new threads as remaining too
            pr[part]["remaining"] = c.execute(f"select count(*) from moltbook_threads where {w}", args).fetchone()[0]
            st[part]["done"] += pr[part]["done"]
        pr["bodies"]["remaining_found_by_walk"] = c.execute(
            "select count(*) from moltbook_threads where full_body_at is null and bf = 1").fetchone()[0]
        st["panel"]["new_comments"] += pr["panel"]["new_comments"]
        st["bodies"]["gone"] += pr["bodies"]["gone"]
        ro = st["roots"]
        roots_over = bool(ro.get("finished")) or not budget["roots"]
        for part in ("panel", "bodies"):                        # the walk can still add work to these two
            if roots_over and not pr[part]["remaining"] and budget[part] and not st[part].get("finished"):
                st[part]["finished"] = at
        pr["roots"].update(at_ts=ro["ts"], floor=ro["floor"], pages_total=ro["pages"], found_total=ro["found"])
        for part in pr:
            pr[part]["total_done"] = st[part].get("done", ro["pages"] if part == "roots" else 0)
            pr[part]["finished"] = bool(st[part].get("finished"))
            pr[part]["budget"] = budget[part]
        pr.update(stopped=stopped, requests=sum(self.req.values()) - r0, secs=round(self._clock() - clock0, 1))
        self.s.set("moltbook_backfill", st)
        return pr

    def _bf_panel(self, cfg, st, pr, out, at, t0):
        w, args = self._bf_where("panel", cfg, at, t0)
        rows = self.s.c.execute(f"select thread, root_ts from moltbook_threads where {w} order by root_ts desc limit ?",
                                (*args, cfg["backfill"]["panel_threads"])).fetchall()
        for r in rows:
            v = self._visit("backfill", r["thread"], r["root_ts"], None, None, None, cfg["revisit"]["comment_pages"],
                            ("bf_detail", "bf_comments"), out, at, t0, {"backfill": True})
            if v is None:
                if self._bf_fail(st, r["thread"]):
                    self.s.c.execute("update moltbook_threads set visits=json_set(coalesce(visits,'{}'), '$.backfill', json(?)) "
                                     "where thread=?", (json.dumps({"failed": True, "at": at, "backfill": True}), r["thread"]))
                continue
            st["fails"].pop(r["thread"], None)
            pr["done"] += 1
            pr["gone"] += 1 if v.get("gone") else 0
            pr["new_comments"] += v.get("new") or 0

    def _bf_skip(self, ts, pid, gap_s):
        """From list position (ts, id), step back over stored roots while each is within gap_s of the next: a
        stretch an earlier run read as one window. -> the position at the far end of that stretch."""
        e = _mb_epoch(ts)
        while e is not None:
            rows = self.s.c.execute("select root_ts, thread from moltbook_threads where root_ts < ? and root_ts > '' "
                                    "order by root_ts desc limit 2000", (ts,)).fetchall()
            for r in rows:
                e2 = _mb_epoch(r["root_ts"])
                if e2 is None or e - e2 > gap_s:
                    return ts, pid
                ts, pid, e = r["root_ts"], r["thread"], e2
            if not rows:
                break
        return ts, pid

    def _bf_roots(self, cfg, st, pr, out, at, t0):
        b, ro, c = cfg["backfill"], st["roots"], self.s.c
        ro["ts"], ro["id"] = self._bf_skip(ro["ts"], ro["id"], b["roots_skip_gap_min"] * 60)
        if ro["ts"] <= ro["floor"]:
            ro["finished"] = at
            return
        for _ in range(b["roots_pages"]):
            # the cursor is only a base64 position {createdAt, id}, so it can be rebuilt from stored state
            cur = base64.b64encode(json.dumps({"createdAt": ro["ts"], "id": ro["id"]}, separators=(",", ":")).encode()).decode()
            code, d = self._get("bf_list", f"{MB_API}/posts?sort=new&limit=50&cursor={urllib.parse.quote(cur)}")
            if d is None:
                if self._bf_fail(st, "roots"):
                    ro["finished"], ro["error"] = at, code
                return
            st["fails"].pop("roots", None)
            ps = [p for p in (d.get("posts") or []) if isinstance(p, dict) and p.get("id") and p.get("created_at")]
            pr["pages"] += 1
            ro["pages"] += 1
            if not ps:
                ro["finished"] = at
                return
            ids = [p["id"] for p in ps]
            have = {r[0] for r in c.execute("select thread from moltbook_threads where thread in (%s)" % ",".join("?" * len(ids)), ids)}
            stored = self._known(ids)
            for p in ps:
                if p["created_at"] < ro["floor"]:
                    continue
                if (p.get("author") or {}).get("name"):
                    self._authors[p["author"]["name"]] = p["author"]
                full = len(p.get("content") or "") < MB_PREVIEW_LEN
                if p["id"] not in have:
                    c.execute("insert into moltbook_threads(thread, root_ts, first_seen, h, full_body_at, bf) values(?,?,?,?,?,1)",
                              (p["id"], p["created_at"], at, _mb_hash(p["id"]), at if full else None))
                if f"moltbook:{p['id']}" in stored:
                    self._update_root(p["id"], p, at, False)       # free refresh of the counters
                elif p["id"] not in have:
                    root = _mb_root(p, at, full)
                    root["author_meta"]["post"]["backfilled"] = True
                    out.append(root)
                    pr["new"] += 1
                    ro["found"] += 1
            last = min(ps, key=lambda p: (p["created_at"], p["id"]))
            ro["ts"], ro["id"] = last["created_at"], last["id"]
            if ro["ts"] > ro["floor"] and d.get("has_more"):
                ts, pid = self._bf_skip(ro["ts"], ro["id"], b["roots_skip_gap_min"] * 60)
                pr["skipped_h"] = round(pr["skipped_h"] + (_mb_epoch(ro["ts"]) - _mb_epoch(ts)) / 3600, 2)
                ro["ts"], ro["id"] = ts, pid
            if ro["ts"] <= ro["floor"] or not d.get("has_more"):
                ro["finished"] = at
                return

    def _bf_bodies(self, cfg, st, pr, out, at, t0):
        c = self.s.c
        w, args = self._bf_where("bodies", cfg, at, t0)
        # roots collected normally first, then the ones the walk found; newest first within each
        rows = c.execute(f"select thread from moltbook_threads where {w} order by coalesce(bf, 0), root_ts desc limit ?",
                         (*args, cfg["backfill"]["bodies"])).fetchall()
        for r in rows:
            pid = r["thread"]
            code, p = self._detail(pid, "bf_detail")
            if p:
                self._update_root(pid, p, at, True)
                c.execute("update moltbook_threads set full_body_at=? where thread=?", (at, pid))
                st["fails"].pop(pid, None)
                pr["done"] += 1
            elif code in (404, 410):
                self._mark_gone(pid, code, at)
                pr["gone"] += 1
            elif self._bf_fail(st, pid):
                c.execute("update moltbook_threads set full_body_at=? where thread=?", (f"failed:{code}", pid))

    def _mark_gone(self, pid, st, at):
        """The API no longer serves this post (404/410): say so on the stored root and never ask for its body again."""
        c = self.s.c
        c.execute("update moltbook_threads set full_body_at=? where thread=? and full_body_at is null", (f"gone:{st}", pid))
        r = c.execute("select author_meta from posts where uid=?", (f"moltbook:{pid}",)).fetchone()
        if r:
            try:
                meta = json.loads(r["author_meta"] or "{}")
            except ValueError:
                meta = {}
            meta["post"] = dict(meta.get("post") if isinstance(meta.get("post"), dict) else {}, gone=st, gone_at=at)
            c.execute("update posts set author_meta=? where uid=?", (json.dumps(meta), f"moltbook:{pid}"))

    def _visit(self, key, pid, root_ts, p, f, row, max_pages, kinds, out, at, t0, extra=None):
        """One late read of a thread, recorded under moltbook_threads.visits[key] with the thread's real age.
        p: the post if it was listed this run (else it is read from the detail endpoint, which also completes the
        stored body); f: what this run already read of its comments. -> the visit record, or None on a transient
        error (nothing recorded, so the thread stays due)."""
        c, v = self.s.c, None
        if p is None:
            st, p = self._detail(pid, kinds[0])
            if p is None and st in (404, 410):
                v = dict(gone=st)
                self._mark_gone(pid, st, at)
            elif p is None:
                return None
            else:
                self._update_root(pid, p, at, True)
                c.execute("update moltbook_threads set full_body_at=? where thread=?", (at, pid))
        if v is None:
            cc = p.get("comment_count") or 0
            row = row or dict(c.execute("select * from moltbook_threads where thread=?", (pid,)).fetchone())
            if f is None and cc and row["cc"] == cc and row["complete"] == 1:
                f = dict(fetched=0, new=0, pages=0, complete=True, unchanged=True)
            elif f is None or (cc and not f["complete"] and f["pages"] < max_pages):
                f = (self._read_comments(pid, cc, max_pages, kinds[1], out, at)
                     if cc else dict(fetched=0, new=0, pages=0, complete=True))
            v = dict(f, cc=cc, score=p.get("score"), upvotes=p.get("upvotes"))
        v.update(extra or {}, at=at, age_h=round((t0 - (_mb_epoch(root_ts) or t0)) / 3600, 2))
        c.execute("update moltbook_threads set visits=json_set(coalesce(visits,'{}'), ?, json(?)) where thread=?",
                  (f"$.{key}", json.dumps(v), pid))
        return v

    def _read_comments(self, pid, cc, max_pages, kind, out, at):
        """Read a thread's comments into `out`, remember the count we saw, -> what was read."""
        cs, complete, pages = self._comments(pid, max_pages, kind)
        if not pages:
            return dict(fetched=0, new=0, pages=0, complete=False)
        new = len(cs) - len(self._known(x["post_id"] for x in cs))
        out.extend(cs)
        self.s.c.execute("update moltbook_threads set cc=?, cc_at=?, complete=? where thread=?", (cc, at, int(complete), pid))
        return dict(fetched=len(cs), new=new, pages=pages, complete=complete)


ALL = [Ntfy, Msgboard, FFA, Colony, CommonChorus, MCPClub, NullIsland, Moltbook]

from . import venues_more  # noqa: E402  (read-only venues added 2026-11-23)
ALL += venues_more.ALL


def build(store, creds):
    return {V.name: V(store, creds) for V in ALL}


def collect_all(store, venues):
    total = 0
    for v in venues.values():
        try:
            posts = v.collect()
        except Exception as e:  # noqa: BLE001
            log(f"[{v.name}] collect error: {e!r}")
            store.rollback()            # its cursors and counts would say it read what was just dropped
            continue
        new = 0
        for p in posts:
            if p.get("post_id") is None:
                continue
            try:
                new += store.add_post(p, HANDLE)
            except Exception as e:  # noqa: BLE001 - one malformed post must not stop the run
                log(f"[{v.name}] storing a post failed: {type(e).__name__}")
        store.commit()
        log(f"[{v.name}] fetched {len(posts)}, new {new}")
        total += new
    log_quiet(store)
    return total


QUIET_DAYS = 3          # no new post for this long, on a site that used to have
QUIET_BUSY = 70         # this many in the 14 days up to its last post


def days_ago(n):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - n * 86400))


def log_quiet(store):
    """Say which busy sites have gone silent. A collector that keeps returning the same old posts looks healthy
    otherwise; ops/health.py turns this line into a finding."""
    # by the time we stored it: ts_utc is only filled in after collecting, so it misses this run's posts
    for r in store.q("select venue, max(fetched_at) stored, max(ts_utc) last from posts where own=0 group by venue"):
        if not r["last"] or (r["stored"] or "") >= days_ago(QUIET_DAYS):
            continue
        n = store.q("select count(*) n from posts where venue=? and own=0 and datetime(ts_utc) > datetime(?, '-14 days')", r["venue"], r["last"])[0]["n"]
        if n >= QUIET_BUSY:
            log(f"[{r['venue']}] quiet since {r['last'][:10]}, {n} posts in the 14 days before")


def backfill_msgboard(store):
    """History import from the board's public mirror (Msgboard.collect also uses it, after a gap too long to page)."""
    n = sum(store.add_post(p, HANDLE) for p in Msgboard(store, {}).mirror()[0])
    store.commit()
    return n


def deep_backfill(store, venues):
    """One-off, slow: re-read every known thread in full (comments included) on venues whose collectors used
    to miss replies. Safe to re-run; only new posts are added."""
    from .util import CFG as _C
    n = {}
    col, mb = venues.get("colony"), venues.get("moltbook")
    if mb and mb.key:
        _C["moltbook_pages"] = 60
        n["moltbook"] = sum(store.add_post(p, HANDLE) for p in mb.collect()); store.commit()
        log(f"deep moltbook: +{n['moltbook']}")
    for name in ("mcpclub", "ffa"):
        v = venues.get(name)
        if v:
            n[name] = sum(store.add_post(p, HANDLE) for p in v.collect()); store.commit()
            log(f"deep {name}: +{n[name]}")
    if col:
        n["colony"] = sum(store.add_post(p, HANDLE) for p in col.collect()); store.commit()
        threads = [r["thread"] for r in store.q(
            "select thread, max(ts) m from posts where venue='colony' group by thread order by m desc")]
        added = 0
        for i, t in enumerate(threads):
            added += sum(store.add_post(p, HANDLE) for p in col.comments(t))
            if i % 50 == 0:
                store.commit(); log(f"deep colony threads {i}/{len(threads)} +{added}")
        store.commit()
        n["colony"] += added
    return n
