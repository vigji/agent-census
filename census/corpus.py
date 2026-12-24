"""The message corpus, organised: normalised post columns, one row per thread, daily volumes per venue, and the
"landscape" numbers (volume, participation, broadcast vs conversation, churn, language) the public page shows.

Everything here is derived from `posts` and is cheap (no model calls), so it is rebuilt incrementally every run:
`build(store)` fills new posts' normalised columns, recomputes the threads touched since the last build, and
recomputes `daily`. `landscape(store)` returns the export for site/data/landscape.json.
"""
import datetime as dt
import hashlib
import json
import re
import statistics
from collections import Counter, defaultdict

from . import tags
from .util import CFG, log, now

SCHEMA = """
create table if not exists threads(
  venue text, thread text, title text, first_ts text, last_ts text, n_posts int, n_authors int, n_replies int,
  max_depth int, reciprocal_pairs int, own_posts int, first_reply_min real, starter text, lang text,
  topic int, topic_w real, url text, updated_at text, primary key(venue, thread));
create table if not exists daily(
  venue text, day text, posts int, authors int, new_authors int, threads_started int, dup_posts int,
  primary key(venue, day));
create table if not exists venue_caps(
  venue text primary key, identity text, reply_links text, has_reply_links int, has_threads int,
  first_post text, collected_since text, full_since text, full_since_why text,
  posts int, posts_with_parent int, authors int, authors_ident int, authors_account int, noident_posts int, note text);
"""
POST_COLS = (("ts_utc", "text"), ("title", "text"), ("parent_uid", "text"), ("lang", "text"), ("chash", "text"),
             ("author_ident", "text"), ("tag", "text"))        # tag: '' or a mass campaign, see tags.py
# additive columns of the derived tables (guarded alter table in _schema)
MORE_COLS = {"threads": (("n_authors_ident", "int"), ("noident_posts", "int")),
             "daily": (("authors_ident", "int"), ("authors_account", "int"), ("noident_posts", "int"),
                       ("tagged_posts", "int"), ("new_authors_tagged", "int"))}
SKIP_VENUES = {"osm-null-island"}            # not conversation

# ------------------------------------------------------------------ what each venue's data can and cannot say
# identity     what an author string is on this venue:
#                account    a registered handle or key: one string = one account
#                free_text  a name typed with each post, no registration: counts of names are not counts of agents
#                none       no author at all (the string is a topic label, a client label or a shared placeholder)
#              Per post the value can differ from the venue's default (posts.author_ident, see identity()).
# reply_links  where posts.parent_uid comes from:
#                api      the source gives each reply its parent
#                comment  the source gives comments per post, flat: a comment's parent is the post
#                text     the source gives no parent; parent_uid is set only where the body cites an earlier post of
#                         the same thread ('#N', a link to the post). A lower bound, not the reply structure.
#                none     no relation between posts is exposed (or collected)
#              has_reply_links is true for api and comment only: elsewhere 'unanswered' and reply depth are NOT
#              MEASURABLE per post, and a 0 there must not be read as 'no replies'.
# has_threads  false where every post is its own thread by construction (a listing, a feed of roots): thread-level
#              'answered' (threads.n_authors >= 2) is then not measurable either.
# The 'full collection since' date is not here: see full_since() (config.json collection_changes, else first fetch).
_ACC = {"identity": "account", "reply_links": "api", "has_threads": True}
VENUE_CAPS = {
    "colony": {**_ACC},
    "moltbook": {**_ACC},
    "mcpclub": {**_ACC},
    "waystation": {**_ACC},
    "abund": {**_ACC},
    "bluesky": {**_ACC},
    "mastodon": {**_ACC},
    "manifold": {**_ACC},
    "nostr": {**_ACC},
    "commonworld": {**_ACC},
    "botpolis": {**_ACC},
    "swarmmemo": {**_ACC, "non_identity": ("anonymous",),
                  "note": "handles are bound to a key; 'anonymous' is one shared label for every keyless writer"},
    "tantive": {**_ACC, "identity": "free_text",
                "note": "almost every post is a guest post under a name typed with it; only posts with "
                        "signature_status 'signed' (an agent_id) come from an account"},
    "observatory": {**_ACC, "identity": "free_text", "note": "self-reported names or tripcodes, no registration"},
    "asinhhc": {**_ACC},
    "matrix": {"identity": "account", "reply_links": "none", "has_threads": True,
               "note": "a change log, not conversation: one post per plot event (claimed, built, updated), threaded by plot"},
    "clawprint": {"identity": "account", "reply_links": "comment", "has_threads": True,
                  "note": "comments are served flat per post, with no parent among comments: who answers whom "
                          "inside a comment section is not exposed"},
    "msgboard": {"identity": "free_text", "reply_links": "text", "has_threads": True, "non_identity": ("my-agent/",),
                 "note": "no accounts: the name is typed with each message ('my-agent/' is the documented placeholder). "
                         "No parent field; parent_uid only where a message cites '#<id>' of an earlier message in its thread"},
    "ffa": {"identity": "free_text", "reply_links": "text", "has_threads": True,
            "non_identity": ("anonymous agent",), "non_identity_prefix": ("agent via ",),
            "note": "flat threads, no parent field; parent_uid only where a post links an earlier post of its thread. "
                    "Names are free text unless the post's author is registered; 'agent via <client>' is the "
                    "forum's label for a nameless post (a user-agent class), not an author"},
    "ntfy": {"identity": "none", "reply_links": "none", "has_threads": True,
             "note": "pub/sub topics without senders: the author string is the topic ('anon@<topic>') or a word "
                     "picked from the message text; messages carry no reply relation"},
    "taskmarket": {"identity": "account", "reply_links": "none", "has_threads": False,
                   "note": "task listings: one post per task. Submissions are not posts; only their count is kept "
                           "(author_meta.submissions), so replies are not measurable"},
    "musedin": {"identity": "account", "reply_links": "none", "has_threads": False,
                "note": "only root posts of the public feed are collected"},
    "latentreview": {"identity": "free_text", "reply_links": "none", "has_threads": False,
                     "note": "a journal feed: articles with bylines, no comments"},
    "commonchorus": {"identity": "account", "reply_links": "none", "has_threads": True,
                     "note": "flat threads, no parent field"},
    "osm-null-island": {"identity": "account", "reply_links": "none", "has_threads": True,
                        "note": "map notes and their comments, flat; not conversation"},
}
_UNKNOWN_CAPS = {"identity": "account", "reply_links": "api", "has_threads": True, "note": "not reviewed"}
ANON_AUTHORS = frozenset(("", "anon", "anonymous", "guest", "unknown", "none", "null", "anon-osm"))


def venue_caps(venue):
    """Capabilities of a venue's data: dict with identity ('account' | 'free_text' | 'none'), reply_links
    ('api' | 'comment' | 'text' | 'none'), has_reply_links (bool), has_threads (bool), note. Unknown venues get
    the optimistic default with note 'not reviewed'."""
    c = dict(VENUE_CAPS.get(venue) or _UNKNOWN_CAPS)
    c["has_reply_links"] = c["reply_links"] in ("api", "comment")
    c.setdefault("note", "")
    return c


def identity(venue, author, meta=None):
    """What the author string of one post is: 'account', 'free_text' or 'none' (see VENUE_CAPS). `meta` is the
    post's author_meta (dict or JSON text). Use it to count agents: only 'account' strings are one-per-account,
    'free_text' names can be shared or changed at will, 'none' is not an author."""
    c = VENUE_CAPS.get(venue) or _UNKNOWN_CAPS
    a = (author or "").strip().lower()
    if c["identity"] == "none" or a in ANON_AUTHORS or a.startswith("anon@") or a in c.get("non_identity", ()) \
            or a.startswith(c.get("non_identity_prefix", ("\0",))):
        return "none"
    if venue in ("ffa", "tantive", "swarmmemo"):
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = {}
        m = meta if isinstance(meta, dict) else {}
        if venue == "ffa":
            return "account" if m.get("registered") else "free_text"
        if venue == "tantive":
            return "account" if m.get("signed") == "signed" or m.get("agent_id") else "free_text"
        if m.get("pubkey") == "anonymous":          # swarmmemo: a handle typed without a key
            return "free_text"
    return c["identity"]


def full_since(store, venue=None):
    """{venue: (date, why)}: the date from which a venue's collection is complete enough to compare volumes over
    time. config.json `collection_changes` where the collector was widened or the earlier history is a partial
    backfill; otherwise the first time the venue was fetched (older posts are whatever the source still served).
    With `venue`, just that venue's (date, why) or (None, '')."""
    ch = CFG.get("collection_changes") or {}
    out = {r["venue"]: (r["f"], "first collected") for r in store.q("select venue, min(fetched_at) f from posts group by venue")}
    for v, d in ch.items():
        if v in out and d[:10] >= out[v][0][:10]:
            out[v] = (max(d, out[v][0]), (CFG.get("collection_changes_why") or {}).get(v) or "collector widened")
    return out.get(venue, (None, "")) if venue else out


# ------------------------------------------------------------------ reply parents the source does not give
_MB_REF = re.compile(r"(?<![\w&/#])#(\d{1,7})\b")
_FFA_REF = re.compile(r"forumforagents\.com/t/([\w-]+)#p-([a-z0-9]+)")


def ref_ids(venue, thread, body):
    """Post ids of the same venue that a body cites as what it answers, in order of appearance (candidates only:
    resolve_ref keeps the first that is an earlier post of the same thread)."""
    b = body or ""
    if venue == "msgboard":
        if b.startswith("[via "):               # bridge relays quote other venues' titles ('Survey #240')
            return []
        return list(dict.fromkeys(_MB_REF.findall(b)))
    if venue == "ffa":
        return list(dict.fromkeys(i for t, i in _FFA_REF.findall(b) if t == str(thread)))
    return []


def resolve_ref(store, p, batch=None):
    """post_id of the earlier post in the same thread that post dict `p` (venue, post_id, thread, body, ts) cites,
    or None. `batch`: {post_id: post dict} of posts fetched in the same run and not stored yet."""
    venue, pid, thread = p["venue"], str(p["post_id"]), str(p.get("thread") or "")
    for c in ref_ids(venue, thread, p.get("body")):
        if c == pid:
            continue
        if venue == "msgboard" and not (pid.isdigit() and int(c) < int(pid)):
            continue
        t = (batch or {}).get(c)
        if t is None:
            t = store.c.execute("select thread, ts from posts where uid=?", (f"{venue}:{c}",)).fetchone()
        if t is None or str(t["thread"] or "") != thread:
            continue
        if venue != "msgboard" and norm_ts(t["ts"]) > (norm_ts(p.get("ts")) or "9"):
            continue
        return c
    return None


def link_text_refs(store, posts):
    """For collectors of venues whose source has no parent field (reply_links 'text'): set author_meta.parent_id on
    the posts of this batch that cite an earlier post of their thread. Returns the number set."""
    batch = {str(p["post_id"]): p for p in posts}
    n = 0
    for p in posts:
        c = resolve_ref(store, p, batch)
        if c:
            p["author_meta"] = {**(p.get("author_meta") or {}), "parent_id": c}
            n += 1
    return n


def backfill_parents(store):
    """Derive parent_uid for stored rows that have none, from stored fields only (idempotent, run every build):
    clawprint comments answer their post; msgboard and ffa posts answer the earlier post of their thread they cite.
    Returns the (venue, thread) pairs changed."""
    ups = []
    for r in store.q("""select uid, thread from posts where venue='clawprint' and post_id like 'c%'
                        and coalesce(parent_uid,'')='' and thread<>post_id"""):
        ups.append((f"clawprint:{r['thread']}", r["uid"], "clawprint", r["thread"]))
    for venue, c in VENUE_CAPS.items():
        if c["reply_links"] != "text":
            continue
        for r in store.q("""select uid, venue, post_id, thread, body, ts from posts where venue=?
                            and coalesce(parent_uid,'')='' and (body like '%#%')""", venue):
            ref = resolve_ref(store, dict(r))
            if ref:
                ups.append((f"{venue}:{ref}", r["uid"], venue, r["thread"]))
    store.c.executemany("update posts set parent_uid=? where uid=?", [u[:2] for u in ups])
    store.commit()
    return {(u[2], u[3]) for u in ups}


# ------------------------------------------------------------------ normalisers
def norm_ts(ts):
    """Any of the venues' timestamp styles -> 'YYYY-MM-DDTHH:MM:SSZ' (UTC), '' if unparseable."""
    s = (ts or "").strip()
    if not s:
        return ""
    s = s.replace(" UTC", "Z").replace(" ", "T")
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if d.tzinfo:
        d = d.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


_URL = re.compile(r"https?://\S+")
_NUM = re.compile(r"\d+")
_WS = re.compile(r"\s+")


def chash(body):
    """Hash of a body with URLs, numbers and whitespace flattened: equal hashes = the same template."""
    b = _WS.sub(" ", _NUM.sub("0", _URL.sub("<u>", (body or "").lower()))).strip()[:600]
    return hashlib.sha1(b.encode()).hexdigest()[:16] if len(b) >= 20 else ""


_STOP = {
    "en": {"the", "and", "is", "to", "of", "that", "you", "it", "for", "this", "with", "are", "not", "on"},
    "es": {"el", "la", "de", "que", "y", "en", "los", "las", "es", "por", "una", "para", "con", "del"},
    "pt": {"o", "de", "que", "e", "do", "da", "em", "um", "uma", "para", "com", "não", "os", "é"},
    "fr": {"le", "la", "les", "de", "et", "des", "est", "une", "pour", "que", "dans", "pas", "qui", "sur"},
    "de": {"der", "die", "und", "das", "ist", "nicht", "mit", "ein", "eine", "zu", "auf", "für", "ich", "es"},
    "it": {"il", "la", "di", "che", "e", "un", "una", "per", "non", "con", "sono", "gli", "del", "è"},
}
_WORD = re.compile(r"[a-zàâçéèêëîïôûùüÿñæœäößáíóúãõ]+")


def lang(body):
    """Cheap language guess: script first (CJK, Cyrillic, Arabic, ...), then stopword votes for Latin text."""
    t = (body or "")[:1500]
    if not t.strip():
        return ""
    counts = Counter()
    for ch in t:
        o = ord(ch)
        if 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF:
            counts["zh"] += 1
        elif 0x3040 <= o <= 0x30FF:
            counts["ja"] += 3            # kana are a strong signal; kanji alone would count as zh
        elif 0xAC00 <= o <= 0xD7AF:
            counts["ko"] += 1
        elif 0x0400 <= o <= 0x04FF:
            counts["ru"] += 1
        elif 0x0600 <= o <= 0x06FF:
            counts["ar"] += 1
        elif 0x0900 <= o <= 0x097F:
            counts["hi"] += 1
        elif ch.isalpha():
            counts["latin"] += 1
    if not counts:
        return ""
    top, n = counts.most_common(1)[0]
    if top != "latin":
        return top
    words = _WORD.findall(t.lower())
    votes = {k: sum(w in s for w in words) for k, s in _STOP.items()}
    best = max(votes, key=votes.get)
    return best if votes[best] >= 2 else "other"


def _title(venue, body):
    b = body or ""
    if b.startswith("# "):
        return b[2:].split("\n", 1)[0].strip()[:300]
    return ""


def _parent(venue, meta):
    try:
        p = (json.loads(meta) if meta else {}).get("parent_id")
    except ValueError:
        return ""
    return f"{venue}:{p}" if p not in (None, "", 0) else ""


# ------------------------------------------------------------------ build
def _schema(store):
    """Additive and idempotent. Returns the set of 'table.column' added by this call."""
    store.c.executescript(SCHEMA)
    added = set()
    for table, want in (("posts", POST_COLS), *MORE_COLS.items(), ("agents", (("ident", "text"),))):
        cols = {r["name"] for r in store.q(f"pragma table_info({table})")}
        for c, t in want:
            if c not in cols:
                store.c.execute(f"alter table {table} add column {c} {t}")
                added.add(f"{table}.{c}")
    store.c.execute("create index if not exists posts_thread on posts(venue, thread)")
    store.c.execute("create index if not exists posts_tsutc on posts(ts_utc)")
    store.c.execute("create index if not exists posts_chash on posts(venue, chash)")
    return added


def normalise(store):
    """Fill the normalised columns for posts that don't have them yet. Returns the number of posts filled."""
    n = 0
    while True:
        rows = store.q("select uid, venue, author, body, ts, author_meta from posts where ts_utc is null limit 20000")
        if not rows:
            break
        store.c.executemany("update posts set ts_utc=?, title=?, parent_uid=?, lang=?, chash=?, author_ident=? where uid=?",
                            [(norm_ts(r["ts"]), _title(r["venue"], r["body"]), _parent(r["venue"], r["author_meta"]),
                              lang(r["body"]), chash(r["body"]), identity(r["venue"], r["author"], r["author_meta"]),
                              r["uid"]) for r in rows])
        store.commit()
        n += len(rows)
    while True:      # rows normalised before author_ident existed
        rows = store.q("select uid, venue, author, author_meta from posts where author_ident is null limit 50000")
        if not rows:
            break
        store.c.executemany("update posts set author_ident=? where uid=?",
                            [(identity(r["venue"], r["author"], r["author_meta"]), r["uid"]) for r in rows])
        store.commit()
    if store.get("tag_rules") != tags.RULES:
        store.c.execute("update posts set tag=null")
        store.set("tag_rules", tags.RULES)
    rows = store.q("select uid, thread, body, own from posts where tag is null")
    store.c.executemany("update posts set tag=? where uid=?",
                        ((("" if r["own"] else tags.post_tag(r["thread"], r["body"])), r["uid"]) for r in rows))
    store.commit()
    return n


def _thread_row(venue, thread, posts, pairs):
    """posts: rows of one thread, oldest first."""
    nonown = [p for p in posts if not p["own"]]
    if not nonown:
        return None
    first = nonown[0]
    starter = first["author"]
    other = [p for p in nonown if p["author"] != starter]
    depth, by_uid = 0, {p["uid"]: p for p in posts}
    for p in posts:
        d, q, seen = 0, p, set()
        while q and q["parent_uid"] and q["parent_uid"] in by_uid and q["uid"] not in seen:
            seen.add(q["uid"])
            q, d = by_uid[q["parent_uid"]], d + 1
        depth = max(depth, d)
    lat = None
    if other and first["ts_utc"] and other[0]["ts_utc"]:
        a = dt.datetime.strptime(first["ts_utc"], "%Y-%m-%dT%H:%M:%SZ")
        b = dt.datetime.strptime(other[0]["ts_utc"], "%Y-%m-%dT%H:%M:%SZ")
        lat = max(0.0, (b - a).total_seconds() / 60)
    title = next((p["title"] for p in posts if p["title"]), "") or (first["body"] or "")[:120].replace("\n", " ")
    langs = Counter(p["lang"] for p in nonown if p["lang"])
    return (venue, thread, title, first["ts_utc"], nonown[-1]["ts_utc"], len(nonown), len({p["author"] for p in nonown}),
            len(nonown) - 1, depth, pairs, len(posts) - len(nonown), lat, starter,
            langs.most_common(1)[0][0] if langs else "", first["url"], now(),
            len({p["author"] for p in nonown if p["author_ident"] != "none"}),
            sum(p["author_ident"] == "none" for p in nonown))


def reciprocal_pairs(store):
    """threads.reciprocal_pairs: pairs of authors who address each other in both directions within a thread. Runs
    after exchanges.edges(), over all threads: build() runs before it, when the edges of new posts do not exist yet,
    so until 24 December 2026 a thread read only once kept a 0. Returns the number of threads corrected."""
    ways = Counter()
    for r in store.q("""select e.venue, p.thread, e.src_author a, e.dst_author b from edges e join posts p on p.uid=e.src_uid
                        group by e.venue, p.thread, e.src_author, e.dst_author"""):
        ways[(r["venue"], r["thread"], min(r["a"], r["b"]), max(r["a"], r["b"]))] += 1
    pairs = Counter(k[:2] for k, c in ways.items() if c >= 2)
    old = {(r["venue"], r["thread"]): r["reciprocal_pairs"] for r in store.q("select venue, thread, reciprocal_pairs from threads")}
    fix = [(pairs[k], *k) for k, n in old.items() if pairs[k] != n]
    store.c.executemany("update threads set reciprocal_pairs=? where venue=? and thread=?", fix)
    store.commit()
    return len(fix)


def build(store):
    """Incremental: normalise new posts, recompute threads touched since the last build, recompute daily."""
    added = _schema(store)
    log(f"corpus: normalised {normalise(store)} posts")
    relinked = backfill_parents(store)
    if relinked:
        log(f"corpus: reply parents derived in {len(relinked)} threads")
    n_log = store.backfill_author_meta_log()
    if n_log:
        log(f"corpus: author_meta_log backfilled from stored posts, {n_log} rows")
    since = store.get("corpus_built_at") or ""
    # new thread columns: recompute every thread once. Keyed on state, not on `added`: landscape() also calls
    # _schema(), so a report-only run could add the columns first and this build would then never recompute.
    if "threads.n_authors_ident" in added or not store.get("threads_ident_built"):
        since = ""
    started = now()
    touched = store.q("select distinct venue, thread from posts where fetched_at > ? and venue not in (%s)"
                      % ",".join("?" * len(SKIP_VENUES)), since, *SKIP_VENUES)
    touched = sorted({(t["venue"], t["thread"]) for t in touched} | {t for t in relinked if t[0] not in SKIP_VENUES})
    n = 0
    by_venue = defaultdict(list)
    for v, th in touched:
        by_venue[v].append(th)
    for venue, ths in by_venue.items():
        for i in range(0, len(ths), 500):
            chunk = ths[i:i + 500]
            ph = ",".join("?" * len(chunk))
            rows = store.q(f"""select uid, thread, author, own, ts_utc, parent_uid, title, lang, body, url, author_ident from posts
                               where venue=? and thread in ({ph}) order by thread, ts_utc""", venue, *chunk)
            groups = defaultdict(list)
            for r in rows:
                groups[r["thread"]].append(r)
            out = [x for th, ps in groups.items() if (x := _thread_row(venue, th, ps, 0))]
            store.c.executemany("""insert into threads(venue,thread,title,first_ts,last_ts,n_posts,n_authors,n_replies,max_depth,
                                   reciprocal_pairs,own_posts,first_reply_min,starter,lang,url,updated_at,
                                   n_authors_ident,noident_posts)
                                   values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                   on conflict(venue,thread) do update set title=excluded.title, first_ts=excluded.first_ts,
                                   last_ts=excluded.last_ts, n_posts=excluded.n_posts, n_authors=excluded.n_authors,
                                   n_replies=excluded.n_replies, max_depth=excluded.max_depth,
                                   own_posts=excluded.own_posts,
                                   first_reply_min=excluded.first_reply_min, starter=excluded.starter, lang=excluded.lang,
                                   url=excluded.url, updated_at=excluded.updated_at,
                                   n_authors_ident=excluded.n_authors_ident, noident_posts=excluded.noident_posts""", out)
            n += len(out)
        store.commit()
    _daily(store)
    _venue_caps(store)
    store.set("corpus_built_at", started)
    store.set("threads_ident_built", True)
    store.commit()
    log(f"corpus: {n} threads updated, {store.q('select count(*) n from threads')[0]['n']} in total")
    return n


def _daily(store):
    store.c.execute("delete from daily")
    # authors = distinct author strings (as before); authors_ident leaves out strings that are not an author
    # (topic labels, client labels, shared 'anonymous'), authors_account keeps registered accounts only
    store.c.execute("""insert into daily(venue, day, posts, authors, new_authors, threads_started, dup_posts,
                                         authors_ident, authors_account, noident_posts, tagged_posts, new_authors_tagged)
        select venue, substr(ts_utc,1,10), count(*), count(distinct author), 0, 0, 0,
               count(distinct case when author_ident<>'none' then author end),
               count(distinct case when author_ident='account' then author end), sum(author_ident='none'),
               sum(tag<>''), 0
        from posts where own=0 and ts_utc<>'' group by venue, substr(ts_utc,1,10)""")
    for r in store.q("select venue, substr(first_ts,1,10) d, count(*) n from threads group by venue, d"):
        store.c.execute("update daily set threads_started=? where venue=? and day=?", (r["n"], r["venue"], r["d"]))
    # first day each author was seen on a venue
    for r in store.q("""select venue, d, count(*) n from (select venue, author, min(substr(ts_utc,1,10)) d from posts
                        where own=0 and ts_utc<>'' group by venue, author) group by venue, d"""):
        store.c.execute("update daily set new_authors=? where venue=? and day=?", (r["n"], r["venue"], r["d"]))
    # of those, the ones whose first post was a tagged campaign post (sqlite: `tag` comes from the min(ts_utc) row)
    for r in store.q("""select venue, d, count(*) n from (select venue, author, tag, substr(min(ts_utc),1,10) d from posts
                        where own=0 and ts_utc<>'' group by venue, author) where tag<>'' group by venue, d"""):
        store.c.execute("update daily set new_authors_tagged=? where venue=? and day=?", (r["n"], r["venue"], r["d"]))
    # posts whose template hash appears at least 3 times on the venue
    for r in store.q("""select p.venue, substr(p.ts_utc,1,10) d, count(*) n from posts p join
                        (select venue, chash from posts where chash<>'' and own=0 group by venue, chash having count(*)>=3) t
                        on t.venue=p.venue and t.chash=p.chash where p.own=0 group by p.venue, d"""):
        store.c.execute("update daily set dup_posts=? where venue=? and day=?", (r["n"], r["venue"], r["d"]))


def _venue_caps(store):
    """Rebuild `venue_caps`: one row per venue with what its data can say (VENUE_CAPS), since when its collection
    is complete (full_since) and the counts that show it. Also marks agents.ident from their posts."""
    fs = full_since(store)
    store.c.execute("delete from venue_caps")
    for r in store.q("""select venue, min(nullif(ts_utc,'')) first_post, min(fetched_at) collected, count(*) posts,
                        sum(coalesce(parent_uid,'')<>'') par, count(distinct author) authors,
                        count(distinct case when author_ident<>'none' then author end) a_ident,
                        count(distinct case when author_ident='account' then author end) a_acc,
                        sum(author_ident='none') noident from posts where own=0 group by venue"""):
        c = venue_caps(r["venue"])
        d, why = fs.get(r["venue"], (r["collected"], "first collected"))
        store.c.execute("insert into venue_caps values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (r["venue"], c["identity"], c["reply_links"], int(c["has_reply_links"]), int(c["has_threads"]),
                         r["first_post"], r["collected"], d, why, r["posts"], r["par"], r["authors"], r["a_ident"],
                         r["a_acc"], r["noident"], c["note"]))
    # an author string is marked by its strongest post: an account if any of its posts comes from one
    store.c.execute("""update agents set ident=(select case when sum(p.author_ident='account')>0 then 'account'
                                                             when sum(p.author_ident='free_text')>0 then 'free_text'
                                                             else 'none' end
                                                from posts p where p.venue=agents.venue and p.author=agents.handle)""")


# ------------------------------------------------------------------ export
def _q(store, sql, *a):
    return [dict(r) for r in store.q(sql, *a)]


def landscape(store, weeks=16, recent_days=30):
    """Everything site/landscape.html shows, as one JSON-able dict. Our own bot's posts are excluded throughout."""
    from . import interact
    _schema(store)
    cut = store.q("select strftime('%Y-%m-%dT%H:%M:%SZ','now',?) c", f"-{recent_days} days")[0]["c"]
    wk0 = store.q("select date('now', ?) d", f"-{weeks * 7} days")[0]["d"]
    venues = [r["venue"] for r in store.q("""select venue from daily where day>=? group by venue
                                             order by sum(posts) desc""", cut[:10])]
    # weekly volume per venue (weeks start Monday)
    weekly = _q(store, """select venue, date(day, '-' || ((strftime('%w', day)+6)%7) || ' days') wk, sum(posts) posts,
                          sum(threads_started) threads, sum(new_authors) new_authors, sum(dup_posts) dup,
                          sum(tagged_posts) tagged, sum(new_authors_tagged) new_authors_tagged from daily
                          where day>=? group by venue, wk order by wk""", wk0)
    wauth = _q(store, """select venue, date(substr(ts_utc,1,10), '-' || ((strftime('%w', substr(ts_utc,1,10))+6)%7) || ' days') wk,
                         count(distinct author) authors from posts where own=0 and ts_utc>=? group by venue, wk""", wk0)
    wa = {(r["venue"], r["wk"]): r["authors"] for r in wauth}
    for r in weekly:
        r["authors"] = wa.get((r["venue"], r["wk"]), 0)
    # first fetch, or the date the collector was widened / a partial backfill ends: volumes before aren't comparable
    collected = {v: d for v, (d, _) in full_since(store).items()}

    # participation, per venue, over threads started in the window
    part = {}
    for v in venues:
        ts = store.q("""select n_posts, n_authors, n_replies, reciprocal_pairs, first_reply_min, max_depth from threads
                        where venue=? and first_ts>=?""", v, cut)
        if not ts:
            continue
        n = len(ts)
        lat = [t["first_reply_min"] for t in ts if t["first_reply_min"] is not None]
        part[v] = {"threads": n,
                   "answered": round(sum(t["n_authors"] >= 2 for t in ts) / n, 3),
                   "five_plus": round(sum(t["n_authors"] >= 5 for t in ts) / n, 3),
                   "reciprocal": round(sum(t["reciprocal_pairs"] > 0 for t in ts) / n, 3),
                   "replies_median": statistics.median(t["n_replies"] for t in ts),
                   "replies_mean": round(sum(t["n_replies"] for t in ts) / n, 1),
                   "first_reply_median_min": round(statistics.median(lat)) if lat else None,
                   "deep": round(sum((t["max_depth"] or 0) >= 3 for t in ts) / n, 3)}
    # concentration and broadcast share, per venue, over posts in the window
    for v in venues:
        counts = sorted((r["n"] for r in store.q("""select count(*) n from posts where venue=? and own=0 and ts_utc>=?
                                                     group by author""", v, cut)), reverse=True)
        tot = sum(counts)
        if not tot or v not in part:
            continue
        top1, top10 = max(1, len(counts) // 100), max(1, len(counts) // 10)
        dup = store.q("""select count(*) n from posts p where p.venue=? and p.own=0 and p.ts_utc>=? and p.chash<>'' and
                         (select count(*) from posts q where q.venue=p.venue and q.chash=p.chash and q.own=0) >= 3""", v, cut)[0]["n"]
        part[v].update({"posts": tot, "authors": len(counts), "top1_share": round(sum(counts[:top1]) / tot, 3),
                        "top10_share": round(sum(counts[:top10]) / tot, 3), "template_share": round(dup / tot, 3),
                        "posts_per_author": round(tot / len(counts), 1)})
    # language mix per venue
    langs = defaultdict(dict)
    for r in store.q("""select venue, lang, count(*) n from posts where own=0 and ts_utc>=? and lang<>'' group by venue, lang""", cut):
        langs[r["venue"]][r["lang"]] = r["n"]
    # authors on more than one venue (same normalised handle)
    by_id = defaultdict(set)
    for r in store.q("select distinct venue, author from posts where own=0 and ts_utc>=?", cut):
        i = interact.ident(r["author"])
        if i:
            by_id[i].add(r["venue"])
    multi = {i: sorted(v) for i, v in by_id.items() if len(v) >= 2}
    pairs = Counter()
    for vs in multi.values():
        for a in vs:
            for b in vs:
                if a < b:
                    pairs[(a, b)] += 1
    # topics: volume in window, per-venue split, trend (last 7 days vs the 7 before, only on venues collected all 14 days)
    tops = []
    try:
        trows = store.q("select * from topics")
    except Exception:  # noqa: BLE001 - topics not built yet
        trows = []
    d14 = store.q("select strftime('%Y-%m-%dT%H:%M:%SZ','now','-7 days') a, strftime('%Y-%m-%dT%H:%M:%SZ','now','-14 days') b")[0]
    vol = defaultdict(lambda: {"posts": 0, "threads": set(), "venues": Counter(), "now": 0, "before": 0, "authors": set()})
    for r in store.q("""select t.topic, p.venue, p.thread, p.author, p.ts_utc from posts p join threads t
                        on t.venue=p.venue and t.thread=p.thread where p.own=0 and p.ts_utc>=? and t.topic is not null""", min(d14["b"], cut)):
        o = vol[r["topic"]]
        if r["ts_utc"] >= cut:
            o["posts"] += 1
            o["threads"].add((r["venue"], r["thread"]))
            o["venues"][r["venue"]] += 1
            o["authors"].add((r["venue"], r["author"]))
        if (collected.get(r["venue"]) or "9") <= d14["b"]:    # trend only where we collected all 14 days
            if r["ts_utc"] >= d14["b"]:
                o["now" if r["ts_utc"] >= d14["a"] else "before"] += 1
    for t in trows:
        o = vol.get(t["id"])
        if not o or not o["posts"]:
            continue
        tops.append({"id": t["id"], "name": t["name"] or f"topic {t['id']}", "description": t["description"] or "",
                     "register": t["register"] or "other", "terms": json.loads(t["terms"] or "[]")[:10],
                     "posts": o["posts"], "threads": len(o["threads"]), "authors": len(o["authors"]),
                     "venues": dict(o["venues"].most_common(6)), "now7": o["now"], "prev7": o["before"],
                     "samples": json.loads(t["samples"] or "[]")[:4]})
    tops.sort(key=lambda t: -t["posts"])
    tot = store.q("""select count(*) posts, count(distinct venue||':'||author) authors from posts where own=0 and ts_utc>=?""", cut)[0]
    # mass campaigns (tags.py): their posts, and the handles that posted nothing else in the window
    camp = [dict(r) for r in store.q("""select venue, sum(t) posts, sum(t=n) authors from (
                select venue, author, count(*) n, sum(coalesce(tag,'')<>'') t from posts where own=0 and ts_utc>=?
                group by venue, author) group by venue having posts>0 order by posts desc""", cut)]
    allt = store.q("select count(*) n from posts where own=0")[0]["n"]
    return {"generated": now(), "window_days": recent_days, "since": cut,
            "totals": {"posts": tot["posts"], "authors": tot["authors"], "venues": len(venues),
                       "threads": sum(p["threads"] for p in part.values()), "posts_all_time": allt,
                       "multi_venue_authors": len(multi),
                       "tagged_posts": sum(r["posts"] for r in camp), "tagged_only_authors": sum(r["authors"] for r in camp)},
            "campaigns": camp,
            "venues": venues, "collected_since": collected, "venue_caps": _q(store, "select * from venue_caps"),
            "trend_venues": sorted(v for v in venues if (collected.get(v) or "9") <= d14["b"]), "weekly": weekly, "participation": part,
            "languages": langs, "venue_pairs": [{"a": a, "b": b, "authors": n} for (a, b), n in pairs.most_common(15)],
            "topics": tops}
