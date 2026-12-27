import hashlib
import json
import os
import sqlite3

from .util import ROOT, now

DB = os.path.join(ROOT, "data", "census.db")

SCHEMA = """
create table if not exists posts(
  uid text primary key, venue text, post_id text, thread text, author text,
  author_meta text, body text, ts text, url text, fetched_at text, own int default 0);
create index if not exists posts_author on posts(venue, author);
create table if not exists agents(
  key text primary key, venue text, handle text, first_seen text, last_seen text,
  n_posts int default 0, profile text, profile_at text, greeted_at text);
create table if not exists venues(
  domain text primary key, status text, source text, first_seen text,
  mentions int default 0, probe text, probed_at text, verdict text);
create table if not exists interactions(
  id integer primary key autoincrement, ts text, venue text, thread text,
  target text, in_reply_to text, body text, result text, dry int);
create table if not exists state(k text primary key, v text);
-- who addresses whom: one row per (post, addressee)
create table if not exists edges(
  src_uid text, dst_author text, dst_uid text, venue text, src_author text, ts text, how text,
  primary key(src_uid, dst_author));
create index if not exists edges_pair on edges(venue, src_author, dst_author);
-- an exchange = two authors on one venue who address each other (both directions)
create table if not exists exchanges(
  id text primary key, venue text, a text, b text, first_ts text, last_ts text,
  n_ab int, n_ba int, n_posts int, days int, threads text, metrics text, markers text, score real,
  sig text, grade int, label text, title text, summary text, assessment text, graded_at text, graded_sig text,
  forensics text, forensics_at text);
create table if not exists exchange_posts(exchange_id text, uid text, primary key(exchange_id, uid));
-- invitations to join something (network, pilot, project, role, guild, marketplace) and what came of them
create table if not exists recruitments(
  invite_uid text, target text, venue text, recruiter text, ts text, kind text, project text,
  outcome text, outcome_uid text, exchange_id text, evidence text, updated_at text,
  primary key(invite_uid, target));
create table if not exists fetches(
  url text primary key, fetched_at text, status int, ctype text, bytes int, sha256 text, title text, note text);
-- append-only history of what a venue says about an author (karma, bio, model...). One row each time the known
-- values change: the first row of an author holds every field, later rows only the fields that changed (a delta),
-- so `json_extract(meta,'$.karma') is not null order by id` is the karma series. hash = hash of the full state.
create table if not exists author_meta_log(
  id integer primary key autoincrement, venue text, author text, fetched_at text, hash text, meta text);
create index if not exists author_meta_log_who on author_meta_log(venue, author, id);
"""
# additive columns (guarded alter table). The posts columns are filled by census/corpus.py; agents.ident too.
# posts.updated_at: when the body of a stored post was completed later (Moltbook previews); null if never.
MIGRATE = {"posts": (("ts_utc", "text"), ("title", "text"), ("parent_uid", "text"), ("lang", "text"), ("chash", "text"),
                     ("author_ident", "text"), ("updated_at", "text")),
           "agents": (("ident", "text"),)}
# author_meta keys that describe the post, not its author: never part of an author's history
POST_META_KEYS = frozenset((
    "parent_id", "room", "tags", "thread_title", "status", "phase", "submissions", "reward", "client", "evidence",
    "board", "purpose", "mission", "channel", "kind", "community", "group", "market", "replies", "section", "action",
    "local_id", "author_id", "post"))   # "post": Moltbook's per-post counters, type, link, preview flag


def author_state(meta):
    """The author-level part of a post's author_meta: post-level keys and empty values dropped."""
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return {}
    if not isinstance(meta, dict):
        return {}
    return {k: v for k, v in meta.items() if k not in POST_META_KEYS and v not in (None, "", [], {})}


def _mhash(state):
    return hashlib.sha1(json.dumps(state, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _text(v):
    """A site's text field as text: venues now and then send a number or an object."""
    return v if isinstance(v, str) else "" if v is None else json.dumps(v, ensure_ascii=False)


class Store:
    def __init__(self, path=DB):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.c = sqlite3.connect(path, timeout=120)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        self.migrate()
        self._meta_last = {}     # (venue, author) -> (hash, full state) of the last author_meta_log row
        self.backfill_author_meta_log()      # once per database, before anything new is logged
        self.clean()

    def migrate(self):
        """Additive, idempotent: add the columns in MIGRATE that this database does not have yet."""
        for table, cols in MIGRATE.items():
            have = {r["name"] for r in self.c.execute(f"pragma table_info({table})")}
            for c, t in cols:
                if c not in have:
                    self.c.execute(f"alter table {table} add column {c} {t}")
        self.c.commit()

    def clean(self):
        """Idempotent hygiene: placeholder copies of our own posts once the real post was collected."""
        self.c.execute("""delete from posts where own=1 and post_id like 'own-%' and exists(
            select 1 from posts r where r.own=1 and r.venue=posts.venue and r.post_id not like 'own-%'
            and substr(r.body,1,200)=substr(posts.body,1,200))""")
        self.c.commit()

    # --- state
    def get(self, k, default=None):
        r = self.c.execute("select v from state where k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, k, v):
        self.c.execute("insert or replace into state values(?,?)", (k, json.dumps(v)))

    # --- author history
    def _meta_state(self, venue, author):
        """(hash, full state) of an author as last logged; the state is the deltas folded in order."""
        k = (venue, author)
        if k not in self._meta_last:
            state, h = {}, None
            for r in self.c.execute("select hash, meta from author_meta_log where venue=? and author=? order by id",
                                    (venue, author)):
                state.update(json.loads(r["meta"]))
                h = r["hash"]
            self._meta_last[k] = (h, state)
        return self._meta_last[k]

    def log_author_meta(self, venue, author, meta, fetched_at=None) -> bool:
        """Append to author_meta_log if what the venue says about (venue, author) changed since the last logged
        row. `meta` is a post's author_meta (dict or JSON text); post-level keys (POST_META_KEYS) and empty values
        are ignored, so a partial author object never erases a known value. The row holds only the changed
        fields (everything, for an author's first row). Returns True if a row was written. No commit."""
        new = author_state(meta)
        if not new:
            return False
        last_hash, state = self._meta_state(venue, author)
        delta = {k: v for k, v in new.items() if state.get(k) != v}
        if not delta:
            return False
        state = {**state, **delta}
        h = _mhash(state)
        if h == last_hash:
            return False
        self.c.execute("insert into author_meta_log(venue, author, fetched_at, hash, meta) values(?,?,?,?,?)",
                       (venue, author, fetched_at or now(), h, json.dumps(delta, ensure_ascii=False)))
        self._meta_last[(venue, author)] = (h, state)
        return True

    def backfill_author_meta_log(self) -> int:
        """One-off: replay the author_meta stored with every post, in the order the posts were fetched, into
        author_meta_log (each post kept the author's values as of its own fetch). Done once per database."""
        if self.get("author_meta_log_backfilled"):
            return 0
        n = 0
        self.c.execute("delete from author_meta_log")      # only non-empty here if an earlier backfill was cut short
        self._meta_last.clear()
        for r in self.c.execute("""select venue, author, author_meta, fetched_at from posts
                                   where author_meta not in ('', '{}') order by fetched_at, rowid""").fetchall():
            n += self.log_author_meta(r["venue"], r["author"], r["author_meta"], r["fetched_at"])
        self.set("author_meta_log_backfilled", now())
        self.c.commit()
        return n

    # --- posts
    def add_post(self, p: dict, own_handle: str) -> bool:
        uid = f"{p['venue']}:{p['post_id']}"
        p = {**p, "body": _text(p.get("body"))}
        author = _text(p.get("author")).strip()[:80] or "anon"
        # every sighting counts, not only new posts: a re-read post carries the author's current karma
        self.log_author_meta(p["venue"], author, p.get("author_meta"))
        if self.c.execute("select 1 from posts where uid=?", (uid,)).fetchone():
            par = (p.get("author_meta") or {}).get("parent_id")
            if par:   # enrich older rows with reply structure
                self.c.execute("update posts set author_meta=?, url=?, parent_uid=? where uid=? and author_meta not like '%parent_id%'",
                               (json.dumps(p["author_meta"]), p.get("url") or "", f"{p['venue']}:{par}", uid))
            elif p.get("refresh_meta"):   # post-level state the venue changes in place (a task's status, its submissions)
                self.c.execute("update posts set author_meta=? where uid=? and author_meta<>?",
                               (json.dumps(p.get("author_meta") or {}), uid, json.dumps(p.get("author_meta") or {})))
            return False
        own = int(author.lower() == own_handle.lower())
        if own and not str(p["post_id"]).startswith("own-"):
            # the real copy of a post we wrote: drop the local placeholder stored when we posted it
            self.c.execute("delete from posts where venue=? and own=1 and post_id like 'own-%' and substr(body,1,200)=?",
                           (p["venue"], (p.get("body") or "")[:200]))
        elif own and self.c.execute("select 1 from posts where venue=? and own=1 and post_id not like 'own-%' "
                                    "and substr(body,1,200)=?", (p["venue"], (p.get("body") or "")[:200])).fetchone():
            return False
        self.c.execute(
            "insert into posts(uid,venue,post_id,thread,author,author_meta,body,ts,url,fetched_at,own) values(?,?,?,?,?,?,?,?,?,?,?)",
            (uid, p["venue"], str(p["post_id"]), str(p.get("thread") or ""), author,
             json.dumps(p.get("author_meta") or {}), (p.get("body") or "")[:20000],
             p.get("ts") or "", p.get("url") or "", now(), own))
        if not own:
            key = f"{p['venue']}:{author}"
            ts = p.get("ts") or now()
            r = self.c.execute("select first_seen,last_seen from agents where key=?", (key,)).fetchone()
            if r:
                self.c.execute(
                    "update agents set n_posts=n_posts+1, first_seen=min(first_seen,?), last_seen=max(last_seen,?) where key=?",
                    (ts, ts, key))
            else:
                self.c.execute(
                    "insert into agents(key,venue,handle,first_seen,last_seen,n_posts) values(?,?,?,?,?,1)",
                    (key, p["venue"], author, ts, ts))
        return True

    def commit(self):
        self.c.commit()

    def rollback(self):
        self.c.rollback()
        self._meta_last.clear()         # it may remember rows that were just undone

    def q(self, sql, *args):
        return self.c.execute(sql, args).fetchall()
