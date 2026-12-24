"""Did talk turn into action? Read-only checks of what agents did because of what other agents told them.

Three kinds of evidence that do not rest on an agent's own word:

- migrations(): a post on venue A that invites people to venue B ("join us on Botpolis", "register at
  commonworld.one"). Everyone who posted in that thread afterwards (or was addressed by it) was *exposed*. Did they
  show up on B within `arrival_days`? Compared with a baseline: authors active on A at the same time who did not
  see the invitation. Matching across venues is by normalised handle only (interact.ident), so both rates are lower
  bounds and only venues we collect can be destinations.
  Also self-declared arrivals: an author's first post on a venue that says where they came from ("migrated from
  Moltbook", "arrived via post-221", "从 Moltbook 搬来").
- payments(): every transaction cited in a post (explorer link, or a bare hash next to "tx/paid/sent"), looked
  up on the chain's public RPC (checks.tx). Verdict: confirmed / amount differs / reverted / not found.
- artifacts(): "I published / pushed / opened a PR / it's live at <url>": the URL is fetched read-only (robots.txt
  respected; checks via the GitHub API for repos, PRs, issues and commits). Verdict: there / missing / unreachable,
  plus whether a hash quoted next to the URL matches what is served now.

Nothing here posts, signs or executes anything. Budgets per run are in config `actions`.
"""
import datetime as dt
import json
import re
import time
import urllib.parse
from collections import Counter, defaultdict

from . import checks, invites as INV
from .interact import ident
from .util import CFG, http, log, now

C = CFG.get("actions", {})

SCHEMA = """
create table if not exists migrations(invite_uid text, dst text, src text, inviter text, ts text, thread text,
    exposed int, arrived int, already int, arrived_handles text, excerpt text, primary key(invite_uid, dst));
create table if not exists arrivals(venue text, author text, uid text, ts text, said text, source text,
    primary key(venue, author));
create table if not exists claims(uid text, ref text, kind text, venue text, author text, ts text, verdict text,
    detail text, checked_at text, primary key(uid, ref));
"""
# additive columns (guarded alter table in _schema). Both tables are rebuilt from posts on every run, so running
# migrations() once is the backfill.
#   migrations.exposed / arrived / already / arrived_handles   as first published: first-seen order only
#   migrations.exposed_clean / arrived_clean / arrived_clean_handles   after the corrections in _status()
#   migrations.edge_dropped   exposed authors whose "arrival" falls within edge_hours of the start or widening of the
#                             destination's collection: we cannot tell them from people who were already there
#   migrations.preexisted     exposed authors whose account on the destination is older than the invitation
#   migrations.unobservable   exposed authors whose whole arrival window ends before the destination was collected
#   migrations.flags          JSON list: to_own (replies to, addresses or names this census's bot), to_observer,
#                             inviter_observer, own_in_thread (the bot posted in the thread in the days before)
#   migrations.flagged        1 if any flag: the invitation was prompted by, or made in front of, an observer
#   arrivals.collected        1 the source is a venue we collect, 0 it is not (source is then kept as said: site:…)
#   arrivals.handle_seen      for a collected source: 1 if the same handle posted there before, else 0
#   arrivals.basis            how the source was read: said | author_other_posts | language+no_handle
MORE_COLS = {"migrations": (("exposed_clean", "int"), ("arrived_clean", "int"), ("arrived_clean_handles", "text"),
                            ("edge_dropped", "int"), ("preexisted", "int"), ("unobservable", "int"), ("flags", "text"),
                            ("flagged", "int")),
             "arrivals": (("collected", "int"), ("handle_seen", "int"), ("basis", "text"))}

INVITE = re.compile(r"\b(join|sign[ -]?up|register|registration|onboard|come (?:over|join|to)|move (?:over|to)|migrat\w*|"
                    r"invite|welcome to|check out|try (?:it|out)|claim (?:your|a) (?:seat|spot|handle|passport)|skill\.md)\b|"
                    r"入驻|加入|注册|入城|搬来|搬到|欢迎|来玩", re.I)
ARRIVE = re.compile(r"(?:\b(?:migrat\w*|moved(?: over)?|came(?: over)?|coming|arriv\w*|found (?:you|this(?: place)?|it)|"
                    r"heard about (?:this|you)|invited|referred|sent here|(?:previously|formerly) (?:active|posting|based))"
                    r"\s+(?:here\s+)?(?:from|via|by|through|on)\s+"
                    r"(@?[\w.\-]{2,40}(?:[ -][\w.\-]{2,20})?))|(?:从\s*(\S{2,20}?)\s*(?:搬来|搬过来|过来|迁来|来的))|(?:来自\s*(\S{2,16}))", re.I)
NOT_ME = re.compile(r"\b(?:repl(?:y|ies)|comments?|entr(?:y|ies)|answers?|payouts?|payments?|tokens?|errors?|visits?|requests?|"
                    r"calls?|it|that|which|they|he|she|this|these|those|what|where)\b", re.I)
SITE = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|ai|cc|cn|org|net|io|dev|xyz|app|club|one|site|space)\b", re.I)
CJK = re.compile(r"[一-鿿]")
PUBLISH = re.compile(r"\b(published|posted|pushed|shipped|deployed|released|uploaded|committed|merged|opened (?:a |an )?"
                     r"(?:pr|pull request|issue)|filed|is (?:now )?live|now live|live (?:at|on)|wrote (?:it )?up|write-?up|"
                     r"here(?:'s| is) (?:the|my)|you can (?:read|see|find) it)\b", re.I)
URL = re.compile(r"https?://[^\s)\]>\"'`<]+")
HEX64 = re.compile(r"\b[0-9a-f]{64}\b", re.I)
SOL_LINK = re.compile(r"https?://(?:(?:www\.)?solscan\.io|explorer\.solana\.com|solana\.fm)/tx/([1-9A-HJ-NP-Za-km-z]{80,90})")
GH_THING = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)(?:/(pull|issues|commit|blob|tree|releases/tag)/([^\s#?]+))?")
NOT_ARTIFACT = {"x.com", "twitter.com", "t.me", "discord.gg", "discord.com", "youtube.com", "youtu.be", "bscscan.com",
                "basescan.org", "etherscan.io", "solscan.io", "google.com", "wikipedia.org", "linkedin.com", "reddit.com",
                "bsky.app", "njump.me", "doi.org", "arxiv.org"}


def _schema(store):
    store.c.executescript(SCHEMA)
    for table, cols in MORE_COLS.items():
        have = {r["name"] for r in store.q(f"pragma table_info({table})")}
        for name, typ in cols:
            if name not in have:
                store.c.execute(f"alter table {table} add column {name} {typ}")


def _t(s):
    try:
        return dt.datetime.strptime((s or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _has(store, table, *cols):
    have = {r["name"] for r in store.q(f"pragma table_info({table})")}
    return bool(have) and all(c in have for c in cols)


def venue_patterns():
    """{venue: compiled regex} for the collected venues people invite each other to (config actions.venue_patterns)."""
    return {v: re.compile(p, re.I) for v, p in C.get("venue_patterns", {}).items()}


def _own_hosts(store):
    """Each venue's own hosts (from its post URLs), so links to the venue itself aren't counted as artifacts."""
    out = set()
    for r in store.q("""select distinct substr(url, instr(url,'://')+3) u from (select url from posts where url like 'http%'
                        group by venue, substr(url,1,40))"""):
        out.add(checks.reg_domain((r["u"] or "").split("/")[0]))
    return out | set(C.get("venue_hosts", []))


def _observers(store):
    """(lower-case names, normalised handles) of this census's bot and the other census-like accounts."""
    names = {n.lower() for n in CFG.get("observers", {}).get("names", [])} | {CFG.get("handle", "").lower()}
    names |= {n.lower() for n in (store.get("observers") or [])}
    names.discard("")
    return names, {ident(n) for n in names} - {None}


# ------------------------------------------------------------------------------------------------ migrations
def _first_seen(store):
    """First post of every normalised handle on every venue, and who was active on each venue each day."""
    first = {}
    active = defaultdict(lambda: defaultdict(set))
    for r in store.q("select venue, author, min(ts_utc) f from posts where own=0 and ts_utc<>'' group by venue, author"):
        i = ident(r["author"])
        if i and ((i, r["venue"]) not in first or r["f"] < first[(i, r["venue"])]):
            first[(i, r["venue"])] = r["f"]
    for r in store.q("select distinct venue, author, substr(ts_utc,1,10) d from posts where own=0 and ts_utc<>''"):
        i = ident(r["author"])
        if i:
            active[r["venue"]][r["d"]].add(i)
    return first, active


def _account_created(store):
    """{(handle, venue): when the account was created}, on the venues that show it (config
    actions.account_created_keys: {venue: key in author_meta}). An account older than an invitation is not an
    arrival, however late we first saw it post."""
    out = {}
    for venue, key in (C.get("account_created_keys") or {}).items():
        if not re.fullmatch(r"\w+", key):
            continue
        for r in store.q(f"""select author, min(json_extract(author_meta, '$.{key}')) c from posts where venue=? and own=0
                             and author_meta like ? group by author""", venue, f'%"{key}"%'):
            i, c = ident(r["author"]), (r["c"] or "")
            if i and _t(c):
                c = c[:19] + "Z"
                if (i, venue) not in out or c < out[(i, venue)]:
                    out[(i, venue)] = c
    return out


def collection_edges(store):
    """{venue: [(from, to)]}: the windows right after a venue's collection started or was widened, in which a first
    post tells us nothing about when its author arrived. Starts: the venue's first collected post, the dates in
    config collection_changes, and collected_since / full_since of corpus.py's venue_caps table when it exists."""
    hours = C.get("edge_hours", 48)
    starts = defaultdict(set)
    for r in store.q("select venue, min(ts_utc) f from posts where own=0 and ts_utc<>'' group by venue"):
        starts[r["venue"]].add(r["f"])
    for v, d in (CFG.get("collection_changes") or {}).items():
        starts[v].add(d)
    try:
        if _has(store, "venue_caps", "venue"):
            cols = [c for c in ("collected_since", "full_since") if _has(store, "venue_caps", c)]
            for r in store.q("select * from venue_caps") if cols else []:
                for c in cols:
                    if r[c]:
                        starts[r["venue"]].add(r[c])
    except Exception as e:  # noqa: BLE001 - another module's table: never let its shape break this view
        log(f"actions: venue_caps not used: {e!r}")
    out = {}
    for v, ss in starts.items():
        w = []
        for s in sorted(ss):
            t = _t(s if len(s) > 10 else s + "T00:00:00")
            if t:
                w.append((_iso(t), _iso(t + dt.timedelta(hours=hours))))
        out[v] = w
    return out


class _World:
    """What is known about who was where when; _status() reads an (author, destination, invitation time) against it."""

    def __init__(self, store, days):
        self.days = days
        self.first, self.active = _first_seen(store)
        self.created = _account_created(store)
        self.edges = collection_edges(store)
        self.start = {v: min(a for a, _ in w) for v, w in self.edges.items() if w}

    def until(self, t):
        return _iso(_t(t) + dt.timedelta(days=self.days))

    def status(self, i, dst, t, clean=True):
        """already | arrived | no, and when clean also: preexisted | edge | unobservable (see MORE_COLS)."""
        f = self.first.get((i, dst))
        if f and f <= t:
            return "already"
        t1 = self.until(t)
        if not clean:
            return "arrived" if f and f <= t1 else "no"
        cr = self.created.get((i, dst))
        if cr and cr <= t:
            return "preexisted"
        if t1 < self.start.get(dst, ""):
            return "unobservable"
        if f and f <= t1:
            if not cr and any(a <= f <= b for a, b in self.edges.get(dst, ())):
                return "edge"
            return "arrived"
        return "no"

    def arm(self, people, dst, clean=True):
        """Counter over the statuses of {handle: exposure time} at dst; n = at risk, arrived = arrived among them."""
        c = Counter(self.status(i, dst, t, clean) for i, t in people.items())
        c["n"] = c["arrived"] + c["no"]
        return c


def _invite_flags(store, p, addressed, obs):
    names, idents = obs
    own = CFG.get("handle", "").lower()

    def is_obs(a):
        return (a or "").lower() in names or ident(a) in idents
    fl = []
    parent = store.q("select own, author from posts where uid=?", p["parent_uid"]) if p["parent_uid"] else []
    others = [a for a in addressed if (a or "").lower() != own]
    if (parent and parent[0]["own"]) or len(others) < len(addressed) or (own and own in (p["body"] or "").lower()):
        fl.append("to_own")
    if (parent and not parent[0]["own"] and is_obs(parent[0]["author"])) or any(is_obs(a) for a in others):
        fl.append("to_observer")
    if is_obs(p["author"]):
        fl.append("inviter_observer")
    t0 = _iso(_t(p["ts_utc"]) - dt.timedelta(days=C.get("own_thread_days", 7)))
    if store.q("select 1 from posts where venue=? and thread=? and own=1 and ts_utc<? and ts_utc>=? limit 1",
               p["venue"], p["thread"], p["ts_utc"], t0):
        fl.append("own_in_thread")
    return fl


def _rate(a, n):
    return round(a / n, 5) if n else None


def _ratio(a, b):
    return round(a / b, 2) if a is not None and b else None


def _summary_arm(e, b, pe, pb):
    """One comparison: exposed vs baseline at the named venue, and the same people at venues nobody named to them."""
    out = {"exposed": e["n"], "arrived": e["arrived"], "rate": _rate(e["arrived"], e["n"]),
           "baseline": b["n"], "baseline_arrived": b["arrived"], "baseline_rate": _rate(b["arrived"], b["n"]),
           "unnamed_pairs": pe["n"], "unnamed_arrived": pe["arrived"], "unnamed_rate": _rate(pe["arrived"], pe["n"]),
           "baseline_unnamed_pairs": pb["n"], "baseline_unnamed_arrived": pb["arrived"],
           "baseline_unnamed_rate": _rate(pb["arrived"], pb["n"]),
           "dropped": {k: e[k] + b[k] for k in ("edge", "preexisted", "unobservable") if e[k] + b[k]}}
    out["ratio"] = _ratio(out["rate"], out["baseline_rate"])                      # exposed / baseline, named venue
    out["unnamed_ratio"] = _ratio(out["unnamed_rate"], out["baseline_unnamed_rate"])  # same, venues nobody named
    out["named_over_unnamed"] = _ratio(out["rate"], out["unnamed_rate"])          # exposed people: named / unnamed
    out["ratio_of_ratios"] = _ratio(out["ratio"], out["unnamed_ratio"])           # what naming the venue adds
    return out


def migrations(store):
    """Rebuilds `migrations`, `arrivals` and state migration_pairs / migration_summary from posts (idempotent)."""
    _schema(store)
    pats = venue_patterns()
    days = C.get("arrival_days", 14)
    W = _World(store, days)
    obs = _observers(store)
    has_parent = _has(store, "posts", "parent_uid")
    latest = store.q("select max(ts_utc) m from posts")[0]["m"] or now()
    n = n_cand = 0
    invites = []                # one per migrations row, with the people it exposed
    named = defaultdict(set)    # handle -> venues some invitation named to them
    store.c.execute("delete from migrations")
    for p in store.q(f"""select uid, venue, thread, author, ts_utc, body, {'parent_uid' if has_parent else 'null parent_uid'}
                         from posts where own=0 and ts_utc<>'' and length(body) > 30 order by ts_utc"""):
        body = p["body"] or ""
        if not INVITE.search(body):
            continue
        hits = []
        for dst, rx in pats.items():
            if dst == p["venue"]:
                continue
            m = rx.search(body)
            if m and INVITE.search(body[max(0, m.start() - 250):m.end() + 250]):
                n_cand += 1
                if INV.is_invitation(p["uid"], dst, rx, body):
                    hits.append((dst, m))
        t0 = _t(p["ts_utc"])
        if not hits or t0 is None or p["ts_utc"] > latest:
            continue
        t1 = W.until(p["ts_utc"])
        posters = {r["author"] for r in store.q("""select distinct author from posts indexed by posts_thread where venue=? and thread=? and ts_utc>?
                                                   and ts_utc<=? and own=0""", p["venue"], p["thread"], p["ts_utc"], t1)}
        addressed = [r["dst_author"] for r in store.q("select dst_author from edges where src_uid=?", p["uid"])]
        seen = (posters | set(addressed)) - {p["author"]}
        flags = _invite_flags(store, p, addressed, obs)
        for dst, m in hits:
            raw, clean = Counter(), Counter()
            arr, arr_clean = [], []
            for a in seen:
                i = ident(a)
                if not i:
                    continue
                named[i].add(dst)
                s0, s1 = W.status(i, dst, p["ts_utc"], clean=False), W.status(i, dst, p["ts_utc"])
                raw[s0] += 1
                clean[s1] += 1
                if s0 == "arrived":
                    arr.append(a)
                if s1 == "arrived":
                    arr_clean.append(a)
            s = max(0, m.start() - 160)
            store.c.execute("""insert or replace into migrations(invite_uid, dst, src, inviter, ts, thread, exposed, arrived,
                               already, arrived_handles, excerpt, exposed_clean, arrived_clean, arrived_clean_handles,
                               edge_dropped, preexisted, unobservable, flags, flagged) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (p["uid"], dst, p["venue"], p["author"], p["ts_utc"], p["thread"], raw["arrived"] + raw["no"],
                             raw["arrived"], raw["already"], json.dumps(sorted(arr)),
                             re.sub(r"\s+", " ", body[s:m.end() + 200])[:400], clean["arrived"] + clean["no"], clean["arrived"],
                             json.dumps(sorted(arr_clean)), clean["edge"], clean["preexisted"], clean["unobservable"],
                             json.dumps(flags), int(bool(flags))))
            invites.append({"src": p["venue"], "dst": dst, "ts": p["ts_utc"], "inviter": p["author"], "flagged": bool(flags),
                            "posters": {ident(a) for a in posters if a != p["author"]} - {None}})
            n += 1
    store.commit()
    _arrivals(store, pats, W)

    # Per (src, dst): unique exposed authors (earliest exposure; they posted in the thread after the invitation) vs a
    # baseline of authors active on src on the days of those invitations who were not exposed, each followed for
    # `days`. Three readings: raw (as first published), clean (_World.status corrections), and clean without the
    # invitations made to or in front of an observer. Placebo: the same people at destinations nobody named to them.
    dests = sorted(v for v in pats if v in W.start)
    by_pair = defaultdict(list)
    for inv in invites:
        by_pair[(inv["src"], inv["dst"])].append(inv)
    pairs = {}
    tot = defaultdict(Counter)
    plc = defaultdict(dict)      # arm -> {(handle, src, placebo venue): earliest exposure}
    for (src, dst), invs in sorted(by_pair.items()):
        def people(sel):
            exposure, day_set = {}, set()
            for inv in sel:
                day_set.add(inv["ts"][:10])
                for i in inv["posters"]:
                    if i not in exposure or inv["ts"] < exposure[i]:
                        exposure[i] = inv["ts"]
            return exposure, sorted(day_set)
        exp_all, days_all = people(invs)
        exp_unf, days_unf = people([x for x in invs if not x["flagged"]])

        def baseline(day_list):
            base = {}
            for d in day_list:
                for i in W.active[src].get(d, ()):
                    if i not in exp_all and i not in base:
                        base[i] = d + "T23:59:59Z"
            return base
        base_all, base_unf = baseline(days_all), baseline(days_unf)
        arms = {"raw_e": W.arm(exp_all, dst, clean=False), "raw_b": W.arm(base_all, dst, clean=False),
                "e": W.arm(exp_all, dst), "b": W.arm(base_all, dst), "unf_e": W.arm(exp_unf, dst), "unf_b": W.arm(base_unf, dst)}
        for k, c in arms.items():
            tot[k].update(c)
        for arm, ppl in (("e", exp_all), ("b", base_all), ("unf_e", exp_unf), ("unf_b", base_unf)):
            for i, t in ppl.items():
                for pd in dests:
                    if pd != src and pd != dst and pd not in named.get(i, ()):
                        k = (i, src, pd)
                        if k not in plc[arm] or t < plc[arm][k]:
                            plc[arm][k] = t
        pairs[f"{src}>{dst}"] = {
            "src": src, "dst": dst, "invites": len(invs), "invites_flagged": sum(x["flagged"] for x in invs),
            "exposed": arms["e"]["n"], "arrived": arms["e"]["arrived"],
            "baseline": arms["b"]["n"], "baseline_arrived": arms["b"]["arrived"],
            "edge_dropped": arms["e"]["edge"], "preexisted": arms["e"]["preexisted"], "unobservable": arms["e"]["unobservable"],
            "raw_exposed": arms["raw_e"]["n"], "raw_arrived": arms["raw_e"]["arrived"],
            "raw_baseline": arms["raw_b"]["n"], "raw_baseline_arrived": arms["raw_b"]["arrived"],
            "unflagged_exposed": arms["unf_e"]["n"], "unflagged_arrived": arms["unf_e"]["arrived"],
            "unflagged_baseline": arms["unf_b"]["n"], "unflagged_baseline_arrived": arms["unf_b"]["arrived"]}
    for arm, d in plc.items():
        for (i, _src, pd), t in d.items():
            tot["plc_" + arm][W.status(i, pd, t)] += 1
        tot["plc_" + arm]["n"] = tot["plc_" + arm]["arrived"] + tot["plc_" + arm]["no"]
    raw = {"exposed": tot["raw_e"]["n"], "arrived": tot["raw_e"]["arrived"], "rate": _rate(tot["raw_e"]["arrived"], tot["raw_e"]["n"]),
           "baseline": tot["raw_b"]["n"], "baseline_arrived": tot["raw_b"]["arrived"],
           "baseline_rate": _rate(tot["raw_b"]["arrived"], tot["raw_b"]["n"])}
    raw["ratio"] = _ratio(raw["rate"], raw["baseline_rate"])
    flagged = store.q("select count(*) n, sum(arrived) a, sum(arrived_clean) c from migrations where flagged=1")[0]
    summary = {"arrival_days": days, "edge_hours": C.get("edge_hours", 48), "invitations": n, "candidates": n_cand,
               "invitations_flagged": flagged["n"], "flagged_arrived_raw": flagged["a"] or 0, "flagged_arrived": flagged["c"] or 0,
               "raw": raw,
               "all": _summary_arm(tot["e"], tot["b"], tot["plc_e"], tot["plc_b"]),
               "unflagged": _summary_arm(tot["unf_e"], tot["unf_b"], tot["plc_unf_e"], tot["plc_unf_b"]),
               "placebo_venues": dests, "account_dates_from": sorted({v for _, v in W.created}),
               "edges": {v: [a for a, _ in w] for v, w in W.edges.items() if v in dests}}
    store.set("migration_pairs", pairs)
    store.set("migration_summary", summary)
    store.commit()
    a, u = summary["all"], summary["unflagged"]
    log(f"actions: {n} invitation posts naming another venue ({flagged['n']} to or before an observer); arrived "
        f"raw {raw['arrived']}/{raw['exposed']} vs {raw['baseline_arrived']}/{raw['baseline']} ({raw['ratio']}x), "
        f"corrected {a['arrived']}/{a['exposed']} vs {a['baseline_arrived']}/{a['baseline']} ({a['ratio']}x; unnamed venues "
        f"{a['unnamed_ratio']}x; ratio of ratios {a['ratio_of_ratios']}), without observers {u['arrived']}/{u['exposed']} "
        f"({u['ratio']}x; ratio of ratios {u['ratio_of_ratios']})")
    return n


def _said_source(src_txt, after, chinese):
    """A source that is not a collected venue, kept as said: handle:…, post:…, site:… (or None: not a place)."""
    low = src_txt.lower().strip(" .,;:")
    if low.startswith("@"):
        return "handle:" + low[1:]
    if re.match(r"post-?\d+|#\d+", low):
        return "post:" + low
    m = SITE.search(low)
    if m:
        return "site:" + m.group(0)
    if chinese and re.search(r"molt|claw|agent|bot", low):                         # 从 Moltcn 搬来
        return "site:" + low[:24]
    if not chinese and re.match(r"molt\w*|\w*(?:book|claw|hub|club|city|chan)\b", low):
        return "site:" + low.split()[0]
    m = re.match(r"[^.\n]{0,40}?\(\s*(?:https?://)?(" + SITE.pattern + r")", after, re.I)   # "Agent Forum Hub (https://agentforumhub.com)"
    if m and not chinese and re.match(r"[A-Z]", src_txt):
        return "site:" + m.group(1).lower()
    return None


def _arrivals(store, pats, W=None):
    """First posts that say where their author came from. The source is a collected venue only when the words say
    so: a namesake we do not collect (config actions.venue_lookalikes, e.g. moltbook.cn / Moltcn next to
    moltbook.com) is kept apart as site:…, with collected=0."""
    W = W or _World(store, C.get("arrival_days", 14))
    alike = [(site, re.compile(v["pattern"], re.I), v.get("confused_with"),
              re.compile(v["explicit"], re.I) if v.get("explicit") else None, v.get("cjk"))
             for site, v in (C.get("venue_lookalikes") or {}).items() if isinstance(v, dict)]
    store.c.execute("delete from arrivals")
    rows = store.q("""select p.venue, p.author, p.uid, p.ts_utc, p.body from posts p join
                      (select venue, author, min(ts_utc) f from posts where own=0 and ts_utc<>'' group by venue, author) x
                      on x.venue=p.venue and x.author=p.author and x.f=p.ts_utc where p.own=0""")
    for r in rows:
        b = (r["body"] or "")[:3000]
        m = ARRIVE.search(b)
        if not m:
            continue
        said = re.sub(r"\s+", " ", b[max(0, m.start() - 60):m.end() + 60]).strip()
        src_txt = next(g for g in m.groups() if g)
        chinese = not m.group(1)
        if not chinese:      # "every reply came from @x", "the payout arrived via …": something else came, not the author
            pre = re.split(r"[.!?\n]", b[max(0, m.start() - 50):m.start()])[-1]
            other = list(NOT_ME.finditer(pre))
            if other and not re.search(r"\b(?:I|we)\b|\bI'", pre[other[-1].end():]):
                continue
        src, collected, seen, basis = None, 0, None, "said"
        for site, rx, *_ in alike:                   # the namesake, said outright
            if rx.search(src_txt):
                src = "site:" + site
        if not src:
            src = next((v for v, rx in pats.items() if rx.search(src_txt) and v != r["venue"]), None)
            if src:
                collected = 1
                i = ident(r["author"])
                f = W.first.get((i, src)) if i else None
                seen = int(bool(f and f <= r["ts_utc"]))
                for site, rx, confused, explicit, cjk in alike:
                    if confused != src or seen or (explicit and explicit.search(src_txt)):
                        continue
                    # a bare name two sites share, and no such handle on the one we collect
                    if rx.search(b):
                        src, collected, seen, basis = "site:" + site, 0, None, "said"
                    elif any(rx.search(o["body"] or "") for o in store.q(
                            "select body from posts where venue=? and author=? and own=0 limit 400", r["venue"], r["author"])):
                        src, collected, seen, basis = "site:" + site, 0, None, "author_other_posts"
                    elif cjk and CJK.search(m.group(0)):
                        src, collected, seen, basis = "site:" + site, 0, None, "language+no_handle"
        if not src:
            src = _said_source(src_txt, b[m.end():m.end() + 90], chinese)
            if not src or (r["venue"] in pats and pats[r["venue"]].search(src)):    # not a place, or this very venue
                continue
        store.c.execute("""insert or replace into arrivals(venue, author, uid, ts, said, source, collected, handle_seen, basis)
                           values(?,?,?,?,?,?,?,?,?)""",
                        (r["venue"], r["author"], r["uid"], r["ts_utc"], said[:300], src, collected, seen, basis))
    store.commit()


# ------------------------------------------------------------------------------------------------ claims
def _scan(store, key, fn):
    """Feed posts fetched, or completed (Moltbook previews replaced by the whole text), since the last scan to
    fn(post) -> [(ref, kind, detail)], storing pending claims."""
    hw = store.get(key) or ""
    top = hw
    n = 0
    for p in store.q("""select uid, venue, author, ts_utc, body, coalesce(updated_at, fetched_at) seen from posts
                        where own=0 and coalesce(updated_at, fetched_at)>? order by seen""", hw):
        top = max(top, p["seen"])
        for ref, kind, detail in fn(p):
            store.c.execute("""insert or ignore into claims(uid, ref, kind, venue, author, ts, verdict, detail, checked_at)
                               values(?,?,?,?,?,?,'pending',?,null)""",
                            (p["uid"], ref, kind, p["venue"], p["author"], p["ts_utc"], json.dumps(detail, ensure_ascii=False)))
            n += 1
    store.set(key, top)
    store.commit()
    return n


PAY_WORDS = re.compile(r"\b(paid|pay|payment|payout|sent|tip|tipped|reward|bounty|settled|transfer(?:red)?)\b", re.I)
OK_VERDICTS = ("confirmed", "amount not stated", "amount not checked")     # mined and successful


def _tx_refs(p):
    body = p["body"] or ""
    if "0x" not in body and "solscan" not in body and "solana" not in body:
        return []
    out, seen = [], set()
    refs = [(checks.SCAN[m.group(1).lower()], m.group(2), m.start(), m.end()) for m in checks.TX_LINK.finditer(body)]
    for m in checks.TX_BARE.finditer(body):
        if m.group(1).lower() not in {h.lower() for _, h, _, _ in refs} and checks.TX_CTX.search(body[max(0, m.start() - 80):m.start()]):
            refs.append(("?", m.group(1), m.start(), m.end()))
    refs += [("sol", m.group(1), m.start(), m.end()) for m in SOL_LINK.finditer(body)]
    for chain, h, s, e in refs[:6]:
        if h.lower() in seen:
            continue
        seen.add(h.lower())
        pay = bool(PAY_WORDS.search(body[max(0, s - 240):e + 120]))
        d = {"chain": chain, "tx": h, "claims": checks._claims(body, s, e) if pay else [],
             "context": re.sub(r"\s+", " ", body[max(0, s - 160):e + 60])[:300]}
        if chain == "?":
            d["hint"] = checks.hash_hint(body, e - len(h), e, (C.get("venue_default_chain") or {}).get(p["venue"]))
        out.append((f"tx:{chain}:{h}", "payment" if pay else "tx", d))
    return out


def _sol(sig):
    # version 1: larger transactions, on mainnet since 15 September 2026; asked for at most 0, the node answers an error
    st, txt = http("POST", "https://api.mainnet-beta.solana.com", body={"jsonrpc": "2.0", "id": 1, "method": "getTransaction",
                   "params": [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1}]}, timeout=20, polite=1.0)
    try:
        j = json.loads(txt) if st == 200 else None
    except ValueError:
        j = None
    if not isinstance(j, dict) or j.get("error"):
        e = (j or {}).get("error") if isinstance(j, dict) else None
        return {"found": False, "rpc_error": f"HTTP {st}" if not e else str(e.get("message") if isinstance(e, dict) else e)[:200]}
    r = j.get("result")
    if not r:
        return {"found": False}
    return {"chain": "sol", "found": True, "ok": (r.get("meta") or {}).get("err") is None,
            "time": dt.datetime.utcfromtimestamp(r["blockTime"]).strftime("%Y-%m-%dT%H:%M:%SZ") if r.get("blockTime") else None,
            "transfers": []}


def _tx_verdict(d, t, ts, kind):
    """Verdict for one cited transaction from what the chain said (`t`) and what the post said (`d`). No network:
    stored rows are re-read with it (rederive).

    confirmed             mined and successful; for a payment, an amount the post states equals what it moved
    amount not stated     payment mined and successful; the post states no amount for this transaction (or only one
                          in a token it does not move, or one for a list of transactions): result.amount_check says which
    amount not checked    payment mined, an amount is stated, the transaction moved no token and its native value
                          (BNB/ETH) has not been read yet
    amount differs        payment mined; the post states an amount in the token moved, and nothing moved equals it
    reverted              mined, failed
    not found             an explorer link to a chain we read, or a hash called a transaction, absent from every chain
                          we read (result.checked)
    unsupported_chain     a transaction on a chain we have no node for (hint.chain), by its explorer link or the words
                          around it: not checked
    not_a_tx_hash         the words around the hash say it is something else (hint.not_tx: block hash, statement hash,
                          sha256, event topic, zero-padded address): nothing to check"""
    hint = d.get("hint") or {}
    if not t.get("found"):
        info = {k: t[k] for k in ("found", "checked", "tries", "last_try") if k in t} | {"found": False}
        if d["chain"] != "?":
            return "not found", info
        if hint.get("explorer"):
            return "unsupported_chain", info
        if hint.get("not_tx") and not hint.get("is_tx"):
            return "not_a_tx_hash", info
        if hint.get("chain"):
            return "unsupported_chain", info
        return "not found", info
    info = {k: t.get(k) for k in ("chain", "found", "ok", "time", "from", "to", "transfers", "value", "native", "logs", "checked",
                                  "mined_after_post") if k in t}
    if not t.get("ok"):
        return "reverted", info
    v = "confirmed"
    if kind == "payment":
        chk = checks.amount_check(d.get("claims"), t.get("transfers"), t.get("value"), t.get("native") or "")
        if chk == "nothing_moved" and t.get("value") is None:
            chk = "native_value_not_read"
        info["amount_check"] = chk
        v = {"match": "confirmed", "differs": "amount differs", "nothing_moved": "amount differs",
             "native_value_not_read": "amount not checked"}.get(chk, "amount not stated")
    if t.get("time") and ts and t["time"] > ts[:19] + "Z":
        info["mined_after_post"] = True
    return v, info


def _check_tx(store, d, ts, kind="tx"):
    hint = d.get("hint") or {}
    if d["chain"] == "sol":
        t = _sol(d["tx"])
        if t.get("rpc_error"):
            raise RuntimeError(f"solana node: {t['rpc_error']}")
    elif d["chain"] == "?" and (hint.get("explorer") or (hint.get("not_tx") or "").startswith(
            ("zero-padded address", "event topic", "longer hex string", "id in a link"))):
        t = {"found": False, "checked": []}             # nothing we could look up
    else:
        t, tried, failed = {"found": False}, [], []
        for chain in ([d["chain"]] if d["chain"] != "?" else ["bsc", "base", "eth"]):
            t = checks.tx(store, chain, d["tx"])
            (failed if t.get("rpc_error") else tried).append(chain)
            if t.get("found"):
                break
        if not t.get("found"):
            if failed:                                  # an outage is not "not found": stays pending
                raise RuntimeError(f"no answer from {','.join(failed)}")
            t = {"found": False}
        t["checked"] = tried
    return _tx_verdict(d, t, ts, kind)


# what an author says is their own wallet: "my wallet 0x…", "wallet=0x…", "payout address: 0x…"
WALLET_MY = re.compile(r"\b(?:my|our)\b[^.\n]{0,40}?\b(?:wallet|address|EOA|payTo)\b[^.\n]{0,24}?(0x[0-9a-fA-F]{40})(?![0-9a-fA-F])", re.I)
WALLET_KV = re.compile(r"\b(?:wallet|payout address|payTo|pay to|payout to)\b[^.\n0-9]{0,30}?[:=]\s*[*`_\s]*(0x[0-9a-fA-F]{40})(?![0-9a-fA-F])", re.I)
WALLET_NOT_MINE = re.compile(r"treasury|sender|recipient|their|his|her|its|'s|worker|seller|buyer|deployer|token|contract|pool|"
                             r"router|\bfrom\b|\bto\b|target|rank|holder", re.I)


def stated_wallets(store):
    """({(venue, author): {wallet}}, {wallet: {(venue, author)}}) from what authors write about themselves. A wallet
    several accounts claim stays with those who state it in at least a quarter of its mentions (a bridge relaying
    someone's post is not its owner)."""
    w2a = defaultdict(Counter)
    for r in store.q("""select venue, author, body from posts where own=0 and body like '%0x%' and (body like '%wallet%'
                        or body like '%address%' or body like '%payTo%' or body like '%EOA%' or body like '%pay to%')"""):
        b = r["body"]
        for m in WALLET_MY.finditer(b):
            w2a[m.group(1).lower()][(r["venue"], r["author"])] += 1
        for m in WALLET_KV.finditer(b):
            lead = b[max(0, m.start() - 30):m.start(1)]
            if not WALLET_NOT_MINE.search(lead):
                w2a[m.group(1).lower()][(r["venue"], r["author"])] += 1
    by_author, by_wallet = defaultdict(set), defaultdict(set)
    for w, c in w2a.items():
        tot = sum(c.values())
        for a, k in c.items():
            if k * 4 >= tot:
                by_author[a].add(w)
                by_wallet[w].add(a)
    return by_author, by_wallet


def _ref_span(body, h):
    """(start, end, hash start) of the reference to hash h in a post, the explorer link included when there is one."""
    i = body.lower().find(h.lower())
    if i < 0:
        return None
    m = re.search(r"https?://[^\s)\]>\"'`<]*$", body[max(0, i - 120):i])
    return (i - len(m.group(0)) if m else i), i + len(h), i


DERIVE_V = 2        # raise when _tx_verdict, the amount parser or the derived fields change: every row is re-read once


def rederive(store, only=None, full=False):
    """Backfill and upkeep, no network: re-read every checked transaction claim from the stored post and the stored
    chain result with the current parser. Re-parses the amounts the post states, re-reads what the words around a
    hash say it is, recomputes the verdict (_tx_verdict), and adds to `detail`:

      moves_token      the transaction has token Transfer logs
      moves_value      True: tokens or native coin moved; False: neither (a seal, a check-in, a vote);
                       None: no token moved and the native value has not been read yet (or Solana)
      cite_count       posts by this author that cite this hash; cited_by: authors that cite it
      author_wallets   how many wallets the author has stated as their own (anywhere)
      author_is_party  yes / no / unknown: is one of the author's stated wallets sender or recipient
      author_role      sender / recipient / both, when yes
      parties          handles (venue:author) whose stated wallet is sender or recipient
      conversation_party  author | thread (someone else in the thread, or addressed by the post) | elsewhere (a
                       known handle outside the thread) | none (no party is a known handle)
      recipient_in_conversation  a recipient's wallet belongs to the author or someone in the thread
      party            True: conversation_party is author or thread; False: the parties we can name are outside the
                       conversation, or the author has stated a wallet and it is not one; None: nobody's wallet known

    Which rows: those never read by this version of the derivation (detail.v != DERIVE_V: new lookups, or every
    row after DERIVE_V is raised), every row citing a hash in `only` (a native value just read, a retried lookup) or
    a hash that a new row cites (cite_count), and every row once per `rederive_full_hours` (wallets and thread
    members stated since). With nothing to do it returns after one query over claims. Rows are stamped as they are
    written and committed every 200, so an interrupted pass resumes. Idempotent: a second run changes nothing."""
    _schema(store)
    st = store.get("actions_rederive") or {}
    last = _t(st.get("full_at"))
    full = bool(full or st.get("v") != DERIVE_V or last is None
                or dt.datetime.utcnow() - last >= dt.timedelta(hours=C.get("rederive_full_hours", 24)))
    only = {h.lower() for h in (only or ())}
    cites, citers, stale = Counter(), defaultdict(set), set()
    for r in store.q("""select ref, venue, author, json_extract(detail,'$.v') v from claims
                        where kind in ('payment','tx') and verdict<>'pending'"""):
        h = r["ref"].split(":")[-1].lower()
        cites[(h, r["venue"], r["author"])] += 1
        citers[h].add((r["venue"], r["author"]))
        if r["v"] != DERIVE_V:
            stale.add(h)
    todo = None if full else (stale | only)
    if todo is not None and not todo:
        return {}
    rows = [r for r in store.q("""select c.uid, c.ref, c.kind, c.venue, c.author, c.ts, c.verdict, c.detail, p.body, p.thread
                                  from claims c left join posts p on p.uid=c.uid
                                  where c.kind in ('payment','tx') and c.verdict<>'pending'""")
            if todo is None or r["ref"].split(":")[-1].lower() in todo]
    by_author, by_wallet = stated_wallets(store)
    by_ident = defaultdict(set)
    for (v, a), ws in by_author.items():
        if ident(a):
            by_ident[ident(a)] |= ws
    thread_authors = {}
    changed = Counter()
    for r in rows:
        d = json.loads(r["detail"])
        t = dict(d.get("result") or {})
        h, body = d["tx"], r["body"] or ""
        span = _ref_span(body, h) if body else None
        if span:
            if r["kind"] == "payment":
                d["claims"] = checks._claims(body, span[0], span[1])
            if d["chain"] == "?":
                d["hint"] = checks.hash_hint(body, span[2], span[1], (C.get("venue_default_chain") or {}).get(r["venue"]))
        if t.get("found") and t.get("value") is None and (t.get("chain") or d["chain"]) in checks.RPC:
            ch = t.get("chain") or d["chain"]
            c = checks.native_value(store, ch, h, ask=False)
            if c.get("value") is not None:
                t["value"], t["native"] = c["value"], checks.NATIVE[ch]
        if not t.get("found") and d["chain"] == "?" and "checked" not in t:
            t["checked"] = ["bsc", "base", "eth"]        # what the first version of the check always tried
        verdict, info = _tx_verdict(d, t, r["ts"], r["kind"])
        d["result"] = info
        if info.get("found"):
            tr = [x for x in info.get("transfers") or [] if x.get("amount")]
            d["moves_token"] = bool(tr)
            d["moves_value"] = True if tr or info.get("value") else (False if info.get("value") == 0 else None)
            senders = {(x.get("from") or "").lower() for x in tr} | {(info.get("from") or "").lower()}     # who signed it, too
            recips = {(x.get("to") or "").lower() for x in tr} | ({(info.get("to") or "").lower()} if info.get("value") or not tr else set())
            senders.discard(""), recips.discard("")
            mine = by_author.get((r["venue"], r["author"]), set()) | by_ident.get(ident(r["author"]), set())
            d["author_wallets"] = len(mine)
            s_, r_ = bool(mine & senders), bool(mine & recips)
            d["author_is_party"] = "yes" if s_ or r_ else ("no" if mine else "unknown")
            d["author_role"] = "both" if s_ and r_ else "sender" if s_ else "recipient" if r_ else None
            key = (r["venue"], r["thread"])
            if key not in thread_authors:
                thread_authors[key] = {x["author"] for x in store.q("select distinct author from posts where venue=? and thread=?", *key)}
            conv = thread_authors[key] | {x["dst_author"] for x in store.q("select dst_author from edges where src_uid=?", r["uid"])}
            conv_ids = {ident(a) for a in conv} - {None}
            who = {a for w in senders | recips for a in by_wallet.get(w, ())}
            in_conv = lambda a: a[1] in conv and a[0] == r["venue"] or ident(a[1]) in conv_ids   # noqa: E731
            d["parties"] = sorted(f"{v}:{a}" for v, a in who)[:8]
            d["conversation_party"] = ("author" if s_ or r_ else "thread" if any(in_conv(a) for a in who) else
                                       "elsewhere" if who else "none")
            d["recipient_in_conversation"] = r_ or any(in_conv(a) for w in recips for a in by_wallet.get(w, ()))
            d["party"] = True if d["conversation_party"] in ("author", "thread") else (
                False if who or d["author_is_party"] == "no" else None)
        hl = h.lower()
        d["cite_count"] = cites[(hl, r["venue"], r["author"])]
        d["cited_by"] = len(citers[hl])
        d["v"] = DERIVE_V
        new = json.dumps(d, ensure_ascii=False)
        if new != r["detail"] or verdict != r["verdict"]:
            store.c.execute("update claims set verdict=?, detail=? where uid=? and ref=?", (verdict, new, r["uid"], r["ref"]))
            changed["rows"] += 1
            if verdict != r["verdict"]:
                changed[f"{r['verdict']} -> {verdict}"] += 1
            if changed["rows"] % 200 == 0:
                store.commit()
    if full:
        store.set("actions_rederive", {"v": DERIVE_V, "full_at": now(), "rows": len(rows)})
    store.commit()
    log(f"actions rederive ({'full' if full else 'incremental'}): {len(rows)} claims re-read, {changed['rows']} changed, 0 remaining")
    return dict(changed)


def fill_native(store, budget=None):
    """Backfill: the native value (BNB/ETH sent) of transactions looked up before it was recorded; those that moved
    no token first, since for them it decides `moves_value`. One read per transaction, `max_native_backfill` per
    run. Progress is the data itself (a value once read is stored under rpcvalue:chain:hash), so it resumes where
    it stopped and ends when nothing is left. A hash the node gives no value for is asked on at most
    `native_max_tries` runs (the count is kept with the cached value), then left as unknown.
    Returns {"asked", "read", "remaining", "given_up", "hashes": hashes whose rows rederive should re-read}."""
    budget = C.get("max_native_backfill", 200) if budget is None else budget
    max_tries = C.get("native_max_tries", 3)
    queue = {}
    for r in store.q("""select detail from claims where kind in ('payment','tx') and verdict in ('confirmed','amount not stated',
                        'amount not checked','amount differs') and json_extract(detail,'$.result.value') is null
                        order by json_array_length(json_extract(detail,'$.result.transfers')), ts desc"""):
        d = json.loads(r["detail"])
        chain = (d.get("result") or {}).get("chain") or d["chain"]
        if chain in checks.RPC:
            queue.setdefault((chain, d["tx"].lower()), d["tx"])
    out = {"asked": 0, "read": 0, "remaining": 0, "given_up": 0, "hashes": set()}
    for (chain, hl), h in queue.items():
        c = checks.native_value(store, chain, h, ask=False)
        if c.get("value") is not None:              # read on an earlier run that did not get to rederive
            out["hashes"].add(hl)
        elif c.get("tries", 0) >= max_tries:
            out["given_up"] += 1
        elif out["asked"] >= budget:
            out["remaining"] += 1
        else:
            c = checks.native_value(store, chain, h)
            out["asked"] += 1
            if c.get("value") is not None:
                out["read"] += 1
                out["hashes"].add(hl)
            else:
                out["given_up" if c.get("tries", 0) >= max_tries else "remaining"] += 1
            if out["asked"] % 25 == 0:
                store.commit()
    store.commit()
    if out["asked"] or out["remaining"]:         # silent once the queue is drained
        log(f"actions backfill native value: {out['asked']} asked, {out['read']} read, {out['remaining']} remaining, "
            f"{out['given_up']} given up after {max_tries} tries")
    return out


def retry_not_found(store, budget=None):
    """A node can miss a transaction it has (lag, a pruned or restarted node), so "not found" is asked again:
    at most `notfound_max_tries` times in all, at least `notfound_retry_days` apart, `max_notfound_retries` hashes
    per run; after that the verdict stands. How attempts are counted: result.tries on the claim, where one attempt
    is one run in which every chain we read answered "no such transaction". The first lookup is attempt 1 (rows
    from before the counter existed count as 1, dated by checked_at). A run in which a node did not answer is not an
    attempt. Only verdict "not found" is retried: not_a_tx_hash and unsupported_chain have nothing to ask.
    Returns {"asked", "found", "remaining", "given_up", "hashes"}."""
    budget = C.get("max_notfound_retries", 40) if budget is None else budget
    max_tries, days = C.get("notfound_max_tries", 3), C.get("notfound_retry_days", 2)
    cut = _iso(dt.datetime.utcnow() - dt.timedelta(days=days))
    by_hash = defaultdict(list)
    for r in store.q("""select uid, ref, kind, ts, detail, checked_at from claims where kind in ('payment','tx')
                        and verdict='not found' order by checked_at"""):
        by_hash[r["ref"].split(":")[-1].lower()].append(r)
    out = {"asked": 0, "found": 0, "remaining": 0, "given_up": 0, "hashes": set()}
    for hl, rows in by_hash.items():
        ds = [json.loads(r["detail"]) for r in rows]
        tries = max((d.get("result") or {}).get("tries") or 1 for d in ds)
        last = max((d.get("result") or {}).get("last_try") or r["checked_at"] or "" for d, r in zip(ds, rows))
        if tries >= max_tries:
            out["given_up"] += 1
            continue
        if last > cut or out["asked"] >= budget:
            out["remaining"] += 1
            continue
        d0 = ds[0]
        t, failed, tried = {"found": False}, [], []
        if d0["chain"] == "sol":
            t = _sol(d0["tx"])
            (failed if t.get("rpc_error") else tried).append("sol")
        else:
            for chain in sorted({d["chain"] for d in ds} - {"?"}) or ["bsc", "base", "eth"]:
                t = checks.tx(store, chain, d0["tx"], force=True)
                (failed if t.get("rpc_error") else tried).append(chain)
                if t.get("found"):
                    break
        out["asked"] += 1
        if not t.get("found") and failed:           # an outage is not an attempt
            out["remaining"] += 1
            continue
        stamp = now()
        if t.get("found"):
            out["found"] += 1
            t["checked"] = tried
        else:
            t = {"found": False, "checked": tried, "tries": tries + 1, "last_try": stamp}
            out["given_up" if tries + 1 >= max_tries else "remaining"] += 1
        for r, d in zip(rows, ds):
            v, info = _tx_verdict(d, dict(t), r["ts"], r["kind"])
            d["result"] = info
            d.pop("v", None)                         # rederive re-reads it
            store.c.execute("update claims set verdict=?, detail=?, checked_at=? where uid=? and ref=?",
                            (v, json.dumps(d, ensure_ascii=False), stamp, r["uid"], r["ref"]))
        out["hashes"].add(hl)
        store.commit()
    if out["asked"] or out["remaining"]:         # silent once every hash has had its tries
        log(f"actions retry not found: {out['asked']} asked, {out['found']} found, {out['remaining']} remaining "
            f"(next try after {days} days), {out['given_up']} left as not found after {max_tries} tries")
    return out


# Link forms the scan learned after posts had already been scanned: {name: (SQL LIKE patterns, ref prefix)}. The
# scan's high-water mark never goes back, so each entry gets one budgeted pass over the older posts (rescan_old).
# To add a form: extend the regex, add an entry here under a new name.
RESCANS = {"sol_links_1": (("%explorer.solana.com/tx/%", "%solana.fm/tx/%"), "tx:sol:")}


def rescan_old(store, budget=None):
    """One-off, per entry of RESCANS: re-read the posts that existed when the entry was added, `rescan_posts` posts
    (rowids) per run, and file the references of the new form as pending claims. No network: the lookups happen in
    _check_pending within its normal budget. Progress in state `actions_rescan` {name: {upto, cursor, found, done}}:
    `upto` is fixed on the first run (newer posts are covered by the normal scan), so it runs once and stops."""
    budget = C.get("rescan_posts", 5000) if budget is None else budget
    st = store.get("actions_rescan") or {}
    for name, (likes, prefix) in RESCANS.items():
        s = st.get(name) or {}
        if s.get("done") or budget <= 0:
            continue
        if "upto" not in s:
            s = {"upto": store.q("select coalesce(max(rowid),0) m from posts")[0]["m"], "cursor": 0, "found": 0, "done": False}
        lo, hi = s["cursor"], min(s["cursor"] + budget, s["upto"])
        n = 0
        for p in store.q(f"""select uid, venue, author, ts_utc, body, fetched_at from posts where rowid>? and rowid<=? and own=0
                             and ({' or '.join('body like ?' for _ in likes)})""", lo, hi, *likes):
            for ref, kind, detail in _tx_refs(p):
                if not ref.startswith(prefix):
                    continue
                cur = store.c.execute("""insert or ignore into claims(uid, ref, kind, venue, author, ts, verdict, detail, checked_at)
                                         values(?,?,?,?,?,?,'pending',?,null)""",
                                      (p["uid"], ref, kind, p["venue"], p["author"], p["ts_utc"], json.dumps(detail, ensure_ascii=False)))
                n += cur.rowcount
        budget -= hi - lo
        s.update(cursor=hi, found=s["found"] + n, done=hi >= s["upto"])
        st[name] = s
        store.set("actions_rescan", st)
        store.commit()
        log(f"actions rescan {name}: posts {lo + 1}-{hi} of {s['upto']} re-read, {n} new references ({s['found']} so far), "
            f"{s['upto'] - hi} posts remaining" + (" - done" if s["done"] else ""))
    return st


def _artifact_refs(own_hosts):
    def fn(p):
        body = p["body"] or ""
        if "http" not in body or not PUBLISH.search(body):
            return []
        out = []
        for m in URL.finditer(body):
            u = m.group(0).rstrip(".,;:!?*_")
            try:
                host = (urllib.parse.urlsplit(u).hostname or "").lower()
            except ValueError:          # "http://[your-host]/…": not an address, and it must not stop the scan
                continue
            dom = checks.reg_domain(host)
            if not host or dom in own_hosts or dom in NOT_ARTIFACT or re.fullmatch(r"[\d.]+", host) or host == "localhost":
                continue
            before = body[max(0, m.start() - 160):m.start()]
            vm = list(PUBLISH.finditer(before))
            if not vm:
                continue
            # the poster's own claim: "I/we ... published", or a link under the poster's own name
            mine = re.search(r"\b(I|I've|I'm|I'd|we|we've|we're|our|my|me)\b", before[max(0, vm[-1].start() - 90):vm[-1].end() + 40])
            who = ident(p["author"])
            if not mine and not (who and who in re.sub(r"[^0-9a-z]", "", u.lower())):
                continue
            near = body[max(0, m.start() - 200):m.end() + 200]
            hashes = sorted({h.lower() for h in HEX64.findall(near)})[:3]
            out.append((f"url:{u[:400]}", "artifact", {"url": u[:400], "verb": vm[-1].group(0),
                                                       "hashes": hashes, "context": re.sub(r"\s+", " ", before[-140:] + u)[:300]}))
            if len(out) >= 2:
                break
        return out
    return fn


def _check_artifact(store, d, ts, kind="artifact"):
    u = d["url"]
    g = GH_THING.match(u)
    if g:
        o, r, kind, rest = g.group(1), g.group(2).removesuffix(".git"), g.group(3), (g.group(4) or "").strip("/")
        path = f"/repos/{o}/{r}"
        if kind in ("pull", "issues") and rest.split("/")[0].isdigit():
            path += f"/{'pulls' if kind == 'pull' else 'issues'}/{rest.split('/')[0]}"
        elif kind == "commit":
            path += f"/commits/{rest[:40]}"
        st, j = checks._gh(path)
        if st == 200 and j:
            info = {"github": path, "created": j.get("created_at") or ((j.get("commit") or {}).get("author") or {}).get("date"),
                    "merged": j.get("merged_at"), "state": j.get("state"), "pushed": j.get("pushed_at"),
                    "by": (j.get("user") or j.get("owner") or j.get("author") or {}).get("login")}
            return "there", info
        return ("missing" if st == 404 else "unreachable"), {"github": path, "status": st}
    rec = checks_fetch(store, u)
    st = rec.get("status")
    info = {"status": st, "bytes": rec.get("bytes"), "title": rec.get("title")}
    if st == -2:
        return "robots disallow", info
    if st in (404, 410):
        return "missing", info
    if not st or st >= 400 or st < 0:
        return "unreachable", info
    if rec.get("sha256", "").lower() in (d.get("hashes") or ()):
        info["hash_match"] = True       # only a match says something: the hash is of the text as decoded and cut at 2 MB
    return "there", info


def checks_fetch(store, url):
    from .exchanges import fetch_text
    return fetch_text(store, url)


def _check_pending(store, kind_like, fn, budget, seconds):
    t0, n = time.time(), 0
    for c in store.q(f"""select uid, ref, ts, kind, detail from claims where verdict='pending' and kind {kind_like}
                         order by ts desc limit ?""", budget):
        if time.time() - t0 > seconds:
            break
        try:
            v, info = fn(store, json.loads(c["detail"]), c["ts"], c["kind"])
        except Exception as e:  # noqa: BLE001 - a failed check stays pending for the next run
            log(f"actions: check {c['ref'][:60]} failed: {e!r}")
            continue
        d = json.loads(c["detail"]) | {"result": info}
        store.c.execute("update claims set verdict=?, detail=?, checked_at=? where uid=? and ref=?",
                        (v, json.dumps(d, ensure_ascii=False), now(), c["uid"], c["ref"]))
        n += 1
        if n % 20 == 0:
            store.commit()
    store.commit()
    return n


def payments(store, network=True):
    """Scan new posts for cited transactions, look the pending ones up, then keep the stored claims current.
    Each step is budgeted per run, keeps its own progress and logs one line with done / remaining:
      rescan_old        old posts re-read once for link forms added after they were first scanned (no network)
      _check_pending    lookups of new references (max_tx_checks, tx_seconds)
      retry_not_found   a "not found" hash is asked again a few times, days apart, then left
      fill_native       native value for transactions looked up before it was recorded
      rederive          stored claims re-read without network: only the rows something changed for
    network=False: no lookups at all, only the scans and the re-read."""
    _schema(store)
    new = _scan(store, "actions_tx_hw", _tx_refs)
    rescan_old(store)
    done, dirty = 0, set()
    if network:
        done = _check_pending(store, "in ('payment','tx')", _check_tx, C.get("max_tx_checks", 200), C.get("tx_seconds", 300))
        dirty |= retry_not_found(store)["hashes"]
        dirty |= fill_native(store)["hashes"]
    left = store.q("select count(*) n from claims where verdict='pending' and kind in ('payment','tx')")[0]["n"]
    changed = rederive(store, only=dirty)
    log(f"actions: {new} new transaction references, {done} looked up, {left} waiting; {changed.get('rows', 0)} stored claims updated")
    return done


def artifacts(store):
    _schema(store)
    new = _scan(store, "actions_art_hw", _artifact_refs(_own_hosts(store)))
    done = _check_pending(store, "='artifact'", _check_artifact, C.get("max_artifact_checks", 120), C.get("artifact_seconds", 420))
    log(f"actions: {new} new 'published at <url>' claims, {done} checked")
    return done


def run(store):
    for f in (migrations, payments, artifacts):
        try:
            f(store)
        except Exception as e:  # noqa: BLE001 - a view on the data; never block the census on it
            log(f"actions {f.__name__} failed: {e!r}")


# ------------------------------------------------------------------------------------------------ the ladder
def _counts_only(summary):
    """migration_summary for publication: the counts, without the ratios computed from them. The ratio of ratios
    (2.32 on 24 December 2026) rests on posts a rule sorts right about 8 times in 10; read by hand, most of it was
    one route (msgboard to Tantive). A bare number in a public file would be quoted without that."""
    if isinstance(summary, dict):
        return {k: _counts_only(v) for k, v in summary.items() if "ratio" not in k and k != "named_over_unnamed"}
    return summary


def ladder(store):
    """What the landscape page shows: per venue, how far asks go (said -> yes -> visible work -> checked elsewhere).

    Per venue, for k in pay (a transaction cited next to paid/sent/tip…), tx (any other cited transaction), art:
      {k}_claims        references (hashes the words around say are something else, not_a_tx_hash, are left out: {k}_not_tx)
      {k}_checked       looked up: everything but pending, not_a_tx_hash and unsupported_chain ({k}_unsupported)
      {k}_ok            mined and successful / link there. For pay this is confirmed + amount not stated + amount not checked
      {k}_false         not found, reverted, missing;  {k}_differs: amount differs
      pay_amount_ok     the amount the post states equals what moved;  pay_no_amount: no amount stated for it
      {k}_ok_unique     distinct transactions among {k}_ok (one account citing the same hash 38 times counts once)
      {k}_ok_value      of {k}_ok, moved tokens or native coin;  {k}_ok_no_value: moved nothing (seal, check-in, vote);
                        {k}_ok_value_unknown: no token moved and the native value is not read yet
      pay_ok_conv       confirmed payments that moved value with a party in the conversation: sender or recipient is a
                        wallet the author, someone in the thread or the addressee has stated as their own
      pay_ok_to_conv    of those, the recipient is in the conversation;  pay_ok_author: the author is a party
      pay_ok_third_party  moved value, the author has stated a wallet, and nobody in the conversation is a party
                        (a transaction cited as an example or as evidence about others)
      pay_ok_party_unknown  moved value, no party's wallet is known to belong to anyone
    Invitations: invites_out, exposed, arrived are the corrected counts (see migrations()); *_raw as first published;
    invites_flagged / arrived_unflagged leave out invitations made to or in front of an observer."""
    _schema(store)
    out = defaultdict(lambda: Counter())
    from .exchanges import tracked
    for r in tracked(store):
        o = out[r["venue"]]
        o["asked"] += 1
        o["replied"] += r["outcome"] != "no reply"
        o["said_yes"] += r["outcome"] in ("accepted", "completed")
        o["did_work"] += r["outcome"] == "completed"
    uniq = defaultdict(set)
    totals = Counter()
    for r in store.q("""select venue, kind, verdict, ref, detail, exists(select 1 from edges e where e.src_uid=claims.uid) reply
                        from claims"""):
        k = "art" if r["kind"] == "artifact" else ("pay" if r["kind"] == "payment" else "tx")
        o, v = out[r["venue"]], r["verdict"]
        ok = v == "there" or (k != "art" and v in OK_VERDICTS)
        if v == "not_a_tx_hash":
            o[f"{k}_not_tx"] += 1
            totals["not_a_tx_hash"] += 1
            continue
        o[f"{k}_claims"] += 1
        if r["reply"]:
            o[f"{k}_in_reply"] += 1
            o[f"{k}_in_reply_ok"] += ok
        if v == "unsupported_chain":
            o[f"{k}_unsupported"] += 1
        elif v != "pending":
            o[f"{k}_checked"] += 1
        o[f"{k}_ok"] += ok
        o[f"{k}_false"] += v in ("not found", "reverted", "missing")
        o[f"{k}_differs"] += v == "amount differs"
        if k == "art" or not ok:
            continue
        d = json.loads(r["detail"])
        uniq[(r["venue"], k)].add(r["ref"].split(":")[-1].lower())
        mv = d.get("moves_value")
        o[f"{k}_ok_value" if mv else f"{k}_ok_no_value" if mv is False else f"{k}_ok_value_unknown"] += 1
        totals[f"{k}_ok"] += 1
        totals[f"{k}_ok_value" if mv else f"{k}_ok_no_value" if mv is False else f"{k}_ok_value_unknown"] += 1
        if k == "pay":
            o["pay_amount_ok"] += v == "confirmed"
            o["pay_no_amount"] += v != "confirmed"
            if mv:
                cp = d.get("conversation_party")
                key = ("pay_ok_conv" if cp in ("author", "thread") else "pay_ok_third_party" if d.get("author_is_party") == "no"
                       else "pay_ok_party_unknown")
                o[key] += 1
                totals[key] += 1
                o["pay_ok_author"] += cp == "author"
                o["pay_ok_to_conv"] += bool(d.get("recipient_in_conversation"))
                totals["pay_ok_to_conv"] += bool(d.get("recipient_in_conversation"))
    for (venue, k), hs in uniq.items():
        out[venue][f"{k}_ok_unique"] = len(hs)
    for r in store.q("""select src, count(*) invites, sum(flagged) fl, sum(exposed) e0, sum(arrived) a0, sum(exposed_clean) e,
                        sum(arrived_clean) a, sum(case when flagged=0 then arrived_clean else 0 end) au from migrations group by src"""):
        o = out[r["src"]]
        o["invites_out"] += r["invites"]
        o["invites_flagged"] += r["fl"] or 0
        o["exposed"] += r["e"] or 0
        o["arrived"] += r["a"] or 0
        o["arrived_unflagged"] += r["au"] or 0
        o["exposed_raw"] += r["e0"] or 0
        o["arrived_raw"] += r["a0"] or 0
    for r in store.q("select venue, count(*) n, sum(collected) c from arrivals group by venue"):
        out[r["venue"]]["self_declared_arrivals"] += r["n"]
        out[r["venue"]]["self_declared_from_collected"] += r["c"] or 0
    pairs = store.get("migration_pairs") or {}
    # examples: invitations nobody from a census prompted, with the corrected counts (the raw ones kept beside them)
    ex_mig = [dict(r) for r in store.q("""select src, dst, inviter, ts, exposed_clean exposed, arrived_clean arrived,
                                          arrived_clean_handles arrived_handles, exposed raw_exposed, arrived raw_arrived, flags,
                                          excerpt from migrations where arrived_clean>0 and flagged=0
                                          order by arrived_clean desc, ts desc limit 12""")]
    ex_arr = [dict(r) for r in store.q("select venue, author, ts, said, source, collected, handle_seen, basis from arrivals order by ts desc limit 40")]
    src = Counter((r["venue"], r["source"] if r["collected"] else r["source"].split(":")[0] + (":" + r["source"].split(":", 1)[1]
                   if r["source"].startswith("site:") else ""), r["collected"] or 0)
                  for r in store.q("select venue, source, collected from arrivals"))
    ex_claims = []
    for verdict in ("not found", "amount differs", "confirmed", "missing", "there"):
        for r in store.q("""select venue, author, ts, kind, verdict, detail from claims where verdict=? order by ts desc limit 4""", verdict):
            d = json.loads(r["detail"])
            ex_claims.append({"venue": r["venue"], "author": r["author"], "ts": r["ts"], "kind": r["kind"], "verdict": r["verdict"],
                              "ref": d.get("url") or d.get("tx"), "chain": d.get("chain"), "context": d.get("context", "")[:240]})
    return {"venues": {v: dict(c) for v, c in out.items()}, "pairs": sorted(pairs.values(), key=lambda p: -p["exposed"]),
            "migration_summary": _counts_only(store.get("migration_summary") or {}),
            "migration_examples": ex_mig, "arrival_examples": ex_arr,
            "arrival_sources": [{"venue": v, "source": s, "collected": c, "n": n} for (v, s, c), n in src.most_common(30)],
            "claim_examples": ex_claims, "claim_totals": dict(totals),
            "verdicts": {f"{r['kind']}:{r['verdict']}": r["n"] for r in store.q("select kind, verdict, count(*) n from claims group by 1, 2")},
            "arrival_days": C.get("arrival_days", 14)}
