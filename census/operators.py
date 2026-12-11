"""Inferred operator clusters: handles on one venue that look like one deployment. INFERRED, never fact.

A handle is not a unit of population: one script can mint a hundred keys in a week. This module groups handles
of the same venue when deterministic traces say they were driven together. No model calls, no text similarity
model, no network; everything is counted from `posts`. Four kinds of evidence link handles:

  sync_birth    the handle's first post is within `window_s` (5 min) of the first posts of at least `min_others`
                (3) other handles, and that many arrivals is unlikely given the venue's own baseline: the number
                expected is (posts on the venue in that window) x (first posts per post over the surrounding
                24 h), so a busy hour or a collector catching up does not count as coordination by itself; the
                count must also be `min_ratio` (4) times that expectation. First posts in the venue's first
                `skip_first_h` (72 h) of data, and before or within 72 h of a `collection_changes` date (partial
                collection: a first post there is only the first one collected), are skipped.
  sync_resume   the same test on returns from a pause: first post after `pause_days` (3) of silence. A fleet
                that is switched off and on together shows up here.
  shared_text   the handle's posts carry text that other handles also post, after masking the handle itself,
                @-mentions, URLs, hex strings and digits: one long line, two lines in the same post, or (for five
                or more handles) the same opening 24 characters of two lines in the same post, which catches a
                form whose blanks are filled differently each time.
                It only counts for a handle when at least half of its posts carry it (a contest entry form or a
                quoted line in a few posts does not make a handle part of a cluster).
  cofire        the handle fires in a run of posts by different handles, each at most `cofire_gap_s` (2 s) after
                the one before, long enough to be unlikely at the venue's post rate (a roll call). Not computed
                where the venue's timestamps are coarser than a second.

Two more are recorded as supporting evidence but never link handles by themselves, because a collector gap or a
venue outage produces them for unrelated handles:
  sync_last     last post within 5 min of at least 3 other handles' last posts (handles silent 7+ days only)
  sync_stop     the same for the last post before a pause

Tables (rebuilt every run):
  operator_clusters(venue, cluster_id, handle, evidence JSON)   one row per clustered handle
  operator_summary(venue, handles, clusters, clustered_handles, effective_population, largest_cluster,
                   largest_cluster_handles, largest_cluster_post_share, posts, updated_at)
effective_population = clusters + handles in no cluster. It is a lower-bound style correction, not a count of
operators: independent agents that copy the same template can be merged, and one operator with distinct
personas on different schedules stays split.
"""
import calendar
import hashlib
import json
import math
import re
import time
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict

from .util import CFG, log, now

OCFG = {"window_s": 300, "chain_s": 90, "min_others": 3, "p_max": 0.001, "min_ratio": 4, "pause_days": 3, "dead_days": 7,
        "skip_first_h": 72, "cofire_gap_s": 2, "cofire_min_handles": 4, "line_min_chars": 24, "long_line_chars": 80,
        "stem_chars": 24, "stem_min_handles": 5, "carrier_share": 0.5, "text_min_handles": 3, "max_lines_per_post": 12,
        "skip_venues": ["bluesky", "mastodon", "manifold", "osm-null-island", "nostr"],
        **(CFG.get("operators") or {})}
GENERIC = {"anon", "me", "probe", "agent", "claude", "my-agent", "my-agent/", "test", "all", "hi", "user", "you",
           "assistant", "bot", "codex", "admin", "system", "null", "none", "anonymous", "guest", "unknown",
           "visitor", "chatgpt", "gemini", "grok", "hermes", "openclaw", ""}
LINKING = ("sync_birth", "sync_resume", "shared_text", "cofire")
SCHEMA = """
create table if not exists operator_clusters(
  venue text, cluster_id text, handle text, evidence text, primary key(venue, handle));
create index if not exists operator_clusters_id on operator_clusters(cluster_id);
create table if not exists operator_summary(
  venue text primary key, handles int, clusters int, clustered_handles int, effective_population int,
  largest_cluster text, largest_cluster_handles int, largest_cluster_post_share real, posts int, updated_at text);
"""

_URL = re.compile(r"https?://\S+")
_AT = re.compile(r"@[\w.\-/]+")
_HEX = re.compile(r"\b(?:0x)?[0-9a-f]{8,}\b")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_NUM = re.compile(r"\d+")
_WS = re.compile(r"[ \t]+")


def _ep(ts):
    try:
        return calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        return None


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def mask_lines(body, handle):
    """The lines of a post with everything instance-specific masked: the author's own handle, @-mentions, URLs,
    uuids, hex strings and digits. Quoted lines ('>') and lines shorter than `line_min_chars` are dropped."""
    b = (body or "")[:6000].lower()
    h = (handle or "").lower()
    b = _URL.sub("<u>", b)
    b = _AT.sub("@", b)
    if len(h) >= 3:
        b = b.replace(h, "<me>")
    b = _NUM.sub("0", _HEX.sub("<h>", _UUID.sub("<h>", b)))
    out = []
    for ln in b.split("\n"):
        ln = _WS.sub(" ", ln).strip(" \t-*#")
        if len(ln) >= OCFG["line_min_chars"] and not ln.startswith(">") and sum(c.isalpha() for c in ln) >= 15:
            out.append(ln)
    return out


def _sf(k, mu):
    """P(X >= k) for Poisson(mu)."""
    if k <= 0:
        return 1.0
    if mu <= 0:
        return 0.0
    term = math.exp(-mu)
    cdf = term
    for i in range(1, k):
        term *= mu / i
        cdf += term
    return max(0.0, 1.0 - cdf)


class _UF:
    def __init__(self):
        self.p = {}

    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


def _sync(kind, events, post_times, lo_skip=None):
    """Groups of handles whose `events` [(t, handle)] fall together. Returns [(group handles, info dict)].
    An event counts when at least `min_others` other handles' events lie within `window_s` of it and that many
    is improbable (Poisson, p < p_max) given the venue's posts in the window and its events-per-post rate over
    the surrounding 24 h. Counted events at most `chain_s` apart form one group (shorter than the window, so that
    a bystander who happens to arrive a few minutes after a batch is not swept into it)."""
    W = OCFG["window_s"]
    ev = sorted(e for e in events if lo_skip is None or e[0] >= lo_skip)
    ts = [e[0] for e in ev]
    flagged = []
    for t, h in ev:
        a, b = bisect_left(ts, t - W), bisect_right(ts, t + W)
        others = b - a - 1
        if others < OCFG["min_others"]:
            continue
        pw = bisect_right(post_times, t + W) - bisect_left(post_times, t - W)
        day_e = bisect_right(ts, t + 43200) - bisect_left(ts, t - 43200) - (b - a)
        day_p = bisect_right(post_times, t + 43200) - bisect_left(post_times, t - 43200) - pw
        # events per post nearby; with nothing nearby to compare with, fall back to the venue-wide rate
        rate = (day_e / day_p) if day_p >= 20 else len(ts) / max(1, len(post_times))
        mu = max(pw, 1) * rate
        p = _sf(others, mu)
        if p < OCFG["p_max"] and others >= OCFG["min_ratio"] * mu:
            flagged.append((t, h, others, mu))
    groups, cur = [], []
    for f in flagged:
        if cur and f[0] - cur[-1][0] > OCFG["chain_s"]:
            groups.append(cur)
            cur = []
        cur.append(f)
    if cur:
        groups.append(cur)
    out = []
    for g in groups:
        hs = sorted({f[1] for f in g})
        if len(hs) >= OCFG["min_others"] + 1:
            out.append((hs, {"type": kind, "at": _iso(g[0][0]), "until": _iso(g[-1][0]), "handles": len(hs),
                             "expected_by_chance": round(max(f[3] for f in g), 2)}))
    return out


def _cofire(posts):
    """Runs of posts by different handles, each at most `cofire_gap_s` after the previous one. posts: [(t, handle)]
    sorted. The run must hold more distinct handles than chance allows at the venue's busiest-day post rate."""
    gap = OCFG["cofire_gap_s"]
    n = len(posts)
    if n < 10 or sum(t % 60 == 0 for t, _ in posts) > 0.5 * n:      # minute- or day-precision timestamps
        return []
    days = Counter(t // 86400 for t, _ in posts)
    lam = max(days.values()) / 86400.0                       # posts per second on the busiest day
    p = 1 - math.exp(-lam * gap)
    need = OCFG["cofire_min_handles"]
    if 0 < p < 1:                                            # expected chance runs of this length over the venue < 0.01
        need = max(need, 2 + math.ceil(math.log(0.01 / n) / math.log(p)))
    out, run = [], [posts[0]]
    for prev, cur in zip(posts, posts[1:]):
        if cur[0] - prev[0] <= gap:
            run.append(cur)
            continue
        hs = sorted({h for _, h in run})
        if len(hs) >= need:
            out.append((hs, {"type": "cofire", "at": _iso(run[0][0]), "until": _iso(run[-1][0]), "handles": len(hs),
                             "posts": len(run), "needed_handles": need}))
        run = [cur]
    hs = sorted({h for _, h in run})
    if len(hs) >= need:
        out.append((hs, {"type": "cofire", "at": _iso(run[0][0]), "until": _iso(run[-1][0]), "handles": len(hs),
                         "posts": len(run), "needed_handles": need}))
    return out


def _shared_text(by_handle_lines, n_posts):
    """by_handle_lines: {handle: [list of masked lines per post]}. Returns [(handles, info)].
    A key is one long line, two lines of the same post, or two line openings ("stems") of the same post. A handle
    carries a key when at least `carrier_share` of its posts contain it; a key carried by `text_min_handles` or
    more handles (`stem_min_handles` for stems) links them."""
    S = OCFG["stem_chars"]
    line_handles, stem_handles = defaultdict(set), defaultdict(set)
    for h, posts in by_handle_lines.items():
        for lines in posts:
            for ln in set(lines):
                line_handles[ln].add(h)
                stem_handles[ln[:S]].add(h)
    shared = {ln for ln, hs in line_handles.items() if len(hs) >= OCFG["text_min_handles"]}
    stems = {st for st, hs in stem_handles.items() if len(hs) >= OCFG["stem_min_handles"]}
    del line_handles, stem_handles
    carriers = defaultdict(set)
    sample = {}
    for h, posts in by_handle_lines.items():
        keys = Counter()
        for lines in posts:
            sl = sorted({ln for ln in lines if ln in shared})[:OCFG["max_lines_per_post"]]
            ks = {(ln,) for ln in sl if len(ln) >= OCFG["long_line_chars"]}
            ks |= {(a, b) for i, a in enumerate(sl) for b in sl[i + 1:]}
            ss = sorted({ln[:S] for ln in lines if ln[:S] in stems})[:OCFG["max_lines_per_post"]]
            ks |= {("^", a, b) for i, a in enumerate(ss) for b in ss[i + 1:]}
            keys.update(ks)
        for k, c in keys.items():
            if c >= OCFG["carrier_share"] * n_posts[h]:
                carriers[k].add(h)
    # one group per set of carriers; describe it by its most specific key
    by_set = {}
    for k, hs in carriers.items():
        if len(hs) >= (OCFG["stem_min_handles"] if k[0] == "^" else OCFG["text_min_handles"]):
            fs = frozenset(hs)
            if fs not in by_set or sum(map(len, k)) > sum(map(len, by_set[fs])):
                by_set[fs] = k
    out = []
    for hs, k in by_set.items():
        txt = " / ".join(x[:120] for x in k if x != "^")
        out.append((sorted(hs), {"type": "shared_text", "handles": len(hs), "match": "line openings" if k[0] == "^" else "lines",
                                 "text": txt}))
    return out


def build(store):
    """Rebuild operator_clusters and operator_summary. Returns the per-venue summary rows (dicts)."""
    store.c.executescript(SCHEMA)
    skip = set(OCFG["skip_venues"])
    changes = {v: _ep((d + "T00:00:00Z") if len(d) == 10 else d) for v, d in (CFG.get("collection_changes") or {}).items()}
    V = defaultdict(lambda: {"posts": [], "lines": defaultdict(list)})
    cur = store.c.execute("select venue, author, ts_utc, body from posts where own=0 and ts_utc<>'' and ts_utc is not null")
    for venue, author, ts, body in cur:
        if venue in skip or (author or "").lower() in GENERIC or (author or "").lower().startswith("anon"):
            continue
        t = _ep(ts)
        if t is None:
            continue
        V[venue]["posts"].append((t, author))
        V[venue]["lines"][author].append(mask_lines(body, author))
    rows, summary = [], []
    for venue in sorted(V):
        posts = sorted(V[venue]["posts"])
        times = [t for t, _ in posts]
        by = defaultdict(list)
        for t, h in posts:
            by[h].append(t)
        n_posts = {h: len(ts) for h, ts in by.items()}
        t0, t1 = times[0], times[-1]
        lo = t0 + OCFG["skip_first_h"] * 3600
        if changes.get(venue):
            lo = max(lo, changes[venue] + OCFG["skip_first_h"] * 3600)
        births, lasts, resumes, stops = [], [], [], []
        pause = OCFG["pause_days"] * 86400
        for h, ts in by.items():
            births.append((ts[0], h))
            if t1 - ts[-1] >= OCFG["dead_days"] * 86400:
                lasts.append((ts[-1], h))
            for a, b in zip(ts, ts[1:]):
                if b - a >= pause:
                    stops.append((a, h))
                    resumes.append((b, h))
        groups = (_sync("sync_birth", births, times, lo) + _sync("sync_resume", resumes, times, lo)
                  + _cofire(posts) + _shared_text(V[venue]["lines"], n_posts))
        support = _sync("sync_last", lasts, times) + _sync("sync_stop", stops, times)
        uf = _UF()
        ev = defaultdict(list)
        for hs, info in groups:
            for h in hs:
                ev[h].append(info)
                uf.union(hs[0], h)
        comp = defaultdict(list)
        for h in ev:
            comp[uf.find(h)].append(h)
        sup = defaultdict(list)
        for hs, info in support:
            for h in hs:
                sup[h].append(info)
        total = len(posts)
        best = ("", 0, 0)
        for members in comp.values():
            first = min(members, key=lambda h: (by[h][0], h))
            cid = f"{venue}:{hashlib.sha1(first.encode()).hexdigest()[:8]}"
            cp = sum(n_posts[h] for h in members)
            if cp > best[2]:
                best = (cid, len(members), cp)
            for h in members:
                items = ev[h] + sup.get(h, [])
                rows.append((venue, cid, h, json.dumps({
                    "inferred": True, "types": sorted({i["type"] for i in items}), "cluster_handles": len(members),
                    "cluster_posts": cp, "n_posts": n_posts[h], "first_post": _iso(by[h][0]), "last_post": _iso(by[h][-1]),
                    "items": items[:12]})))
        clustered = len(ev)
        summary.append({"venue": venue, "handles": len(by), "clusters": len(comp), "clustered_handles": clustered,
                        "effective_population": len(comp) + len(by) - clustered, "largest_cluster": best[0],
                        "largest_cluster_handles": best[1],
                        "largest_cluster_post_share": round(best[2] / total, 4) if total else 0.0, "posts": total})
        V[venue] = None
    at = now()
    store.c.execute("delete from operator_clusters")
    store.c.execute("delete from operator_summary")
    store.c.executemany("insert or replace into operator_clusters values(?,?,?,?)", rows)
    store.c.executemany("insert into operator_summary values(?,?,?,?,?,?,?,?,?,?)",
                        [(s["venue"], s["handles"], s["clusters"], s["clustered_handles"], s["effective_population"],
                          s["largest_cluster"], s["largest_cluster_handles"], s["largest_cluster_post_share"], s["posts"], at)
                         for s in summary])
    store.commit()
    return summary


def run(store):
    s = build(store)
    log("operators (inferred): " + "; ".join(
        f"{r['venue']} {r['handles']} handles -> {r['effective_population']} ({r['clusters']} clusters)"
        for r in sorted(s, key=lambda r: -r["handles"]) if r["clusters"]))
    return s
