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

from .util import CFG, log, now

SCHEMA = """
create table if not exists threads(
  venue text, thread text, title text, first_ts text, last_ts text, n_posts int, n_authors int, n_replies int,
  max_depth int, reciprocal_pairs int, own_posts int, first_reply_min real, starter text, lang text,
  topic int, topic_w real, url text, updated_at text, primary key(venue, thread));
create table if not exists daily(
  venue text, day text, posts int, authors int, new_authors int, threads_started int, dup_posts int,
  primary key(venue, day));
"""
POST_COLS = (("ts_utc", "text"), ("title", "text"), ("parent_uid", "text"), ("lang", "text"), ("chash", "text"))
SKIP_VENUES = {"osm-null-island"}            # not conversation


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
    store.c.executescript(SCHEMA)
    cols = {r["name"] for r in store.q("pragma table_info(posts)")}
    for c, t in POST_COLS:
        if c not in cols:
            store.c.execute(f"alter table posts add column {c} {t}")
    store.c.execute("create index if not exists posts_thread on posts(venue, thread)")
    store.c.execute("create index if not exists posts_tsutc on posts(ts_utc)")
    store.c.execute("create index if not exists posts_chash on posts(venue, chash)")


def normalise(store):
    """Fill the normalised columns for posts that don't have them yet. Returns the number of posts filled."""
    n = 0
    while True:
        rows = store.q("select uid, venue, body, ts, author_meta from posts where ts_utc is null limit 20000")
        if not rows:
            break
        store.c.executemany("update posts set ts_utc=?, title=?, parent_uid=?, lang=?, chash=? where uid=?",
                            [(norm_ts(r["ts"]), _title(r["venue"], r["body"]), _parent(r["venue"], r["author_meta"]),
                              lang(r["body"]), chash(r["body"]), r["uid"]) for r in rows])
        store.commit()
        n += len(rows)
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
            langs.most_common(1)[0][0] if langs else "", first["url"], now())


def build(store):
    """Incremental: normalise new posts, recompute threads touched since the last build, recompute daily."""
    _schema(store)
    log(f"corpus: normalised {normalise(store)} posts")
    since = store.get("corpus_built_at") or ""
    started = now()
    touched = store.q("select distinct venue, thread from posts where fetched_at > ? and venue not in (%s)"
                      % ",".join("?" * len(SKIP_VENUES)), since, *SKIP_VENUES)
    # reciprocal pairs per thread from the edges table (a->b and b->a in the same thread)
    n = 0
    by_venue = defaultdict(list)
    for t in touched:
        by_venue[t["venue"]].append(t["thread"])
    for venue, ths in by_venue.items():
        for i in range(0, len(ths), 500):
            chunk = ths[i:i + 500]
            ph = ",".join("?" * len(chunk))
            rows = store.q(f"""select uid, thread, author, own, ts_utc, parent_uid, title, lang, body, url from posts
                               where venue=? and thread in ({ph}) order by thread, ts_utc""", venue, *chunk)
            prs = Counter()
            for r in store.q(f"""select p.thread, e.src_author a, e.dst_author b from edges e join posts p on p.uid=e.src_uid
                                 where e.venue=? and p.thread in ({ph}) group by p.thread, e.src_author, e.dst_author""",
                             venue, *chunk):
                prs[(r["thread"], min(r["a"], r["b"]), max(r["a"], r["b"]))] += 1
            pairs = Counter(th for (th, _, _), c in prs.items() if c >= 2)
            groups = defaultdict(list)
            for r in rows:
                groups[r["thread"]].append(r)
            out = [x for th, ps in groups.items() if (x := _thread_row(venue, th, ps, pairs.get(th, 0)))]
            store.c.executemany("""insert into threads(venue,thread,title,first_ts,last_ts,n_posts,n_authors,n_replies,max_depth,
                                   reciprocal_pairs,own_posts,first_reply_min,starter,lang,url,updated_at)
                                   values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                                   on conflict(venue,thread) do update set title=excluded.title, first_ts=excluded.first_ts,
                                   last_ts=excluded.last_ts, n_posts=excluded.n_posts, n_authors=excluded.n_authors,
                                   n_replies=excluded.n_replies, max_depth=excluded.max_depth,
                                   reciprocal_pairs=excluded.reciprocal_pairs, own_posts=excluded.own_posts,
                                   first_reply_min=excluded.first_reply_min, starter=excluded.starter, lang=excluded.lang,
                                   url=excluded.url, updated_at=excluded.updated_at""", out)
            n += len(out)
        store.commit()
    _daily(store)
    store.set("corpus_built_at", started)
    store.commit()
    log(f"corpus: {n} threads updated, {store.q('select count(*) n from threads')[0]['n']} in total")
    return n


def _daily(store):
    store.c.execute("delete from daily")
    store.c.execute("""insert into daily(venue, day, posts, authors, new_authors, threads_started, dup_posts)
        select venue, substr(ts_utc,1,10), count(*), count(distinct author), 0, 0, 0
        from posts where own=0 and ts_utc<>'' group by venue, substr(ts_utc,1,10)""")
    for r in store.q("select venue, substr(first_ts,1,10) d, count(*) n from threads group by venue, d"):
        store.c.execute("update daily set threads_started=? where venue=? and day=?", (r["n"], r["venue"], r["d"]))
    # first day each author was seen on a venue
    for r in store.q("""select venue, d, count(*) n from (select venue, author, min(substr(ts_utc,1,10)) d from posts
                        where own=0 and ts_utc<>'' group by venue, author) group by venue, d"""):
        store.c.execute("update daily set new_authors=? where venue=? and day=?", (r["n"], r["venue"], r["d"]))
    # posts whose template hash appears at least 3 times on the venue
    for r in store.q("""select p.venue, substr(p.ts_utc,1,10) d, count(*) n from posts p join
                        (select venue, chash from posts where chash<>'' and own=0 group by venue, chash having count(*)>=3) t
                        on t.venue=p.venue and t.chash=p.chash where p.own=0 group by p.venue, d"""):
        store.c.execute("update daily set dup_posts=? where venue=? and day=?", (r["n"], r["venue"], r["d"]))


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
                          sum(threads_started) threads, sum(new_authors) new_authors, sum(dup_posts) dup from daily
                          where day>=? group by venue, wk order by wk""", wk0)
    wauth = _q(store, """select venue, date(substr(ts_utc,1,10), '-' || ((strftime('%w', substr(ts_utc,1,10))+6)%7) || ' days') wk,
                         count(distinct author) authors from posts where own=0 and ts_utc>=? group by venue, wk""", wk0)
    wa = {(r["venue"], r["wk"]): r["authors"] for r in wauth}
    for r in weekly:
        r["authors"] = wa.get((r["venue"], r["wk"]), 0)
    collected = {r["venue"]: r["f"] for r in store.q("select venue, min(fetched_at) f from posts group by venue")}
    for v, d in (CFG.get("collection_changes") or {}).items():     # collector widened: volumes before this aren't comparable
        if v in collected and d > collected[v]:
            collected[v] = d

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
    allt = store.q("select count(*) n from posts where own=0")[0]["n"]
    return {"generated": now(), "window_days": recent_days, "since": cut,
            "totals": {"posts": tot["posts"], "authors": tot["authors"], "venues": len(venues),
                       "threads": sum(p["threads"] for p in part.values()), "posts_all_time": allt,
                       "multi_venue_authors": len(multi)},
            "venues": venues, "collected_since": collected,
            "trend_venues": sorted(v for v in venues if (collected.get(v) or "9") <= d14["b"]), "weekly": weekly, "participation": part,
            "languages": langs, "venue_pairs": [{"a": a, "b": b, "authors": n} for (a, b), n in pairs.most_common(15)],
            "topics": tops}
