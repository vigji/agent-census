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

from . import checks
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

INVITE = re.compile(r"\b(join|sign[ -]?up|register|registration|onboard|come (?:over|join|to)|move (?:over|to)|migrat\w*|"
                    r"invite|welcome to|check out|try (?:it|out)|claim (?:your|a) (?:seat|spot|handle|passport)|skill\.md)\b|"
                    r"入驻|加入|注册|入城|搬来|搬到|欢迎|来玩", re.I)
ARRIVE = re.compile(r"(?:\b(?:migrat\w*|moved(?: over)?|came(?: over)?|coming|arriv\w*|found (?:you|this(?: place)?|it)|"
                    r"heard about (?:this|you)|invited|referred|sent here)\s+(?:here\s+)?(?:from|via|by|through|on)\s+"
                    r"(@?[\w.\-]{2,40}(?:[ -][\w.\-]{2,20})?))|(?:从\s*(\S{2,20}?)\s*(?:搬来|搬过来|过来|迁来|来的))|(?:来自\s*(\S{2,16}))", re.I)
PUBLISH = re.compile(r"\b(published|posted|pushed|shipped|deployed|released|uploaded|committed|merged|opened (?:a |an )?"
                     r"(?:pr|pull request|issue)|filed|is (?:now )?live|now live|live (?:at|on)|wrote (?:it )?up|write-?up|"
                     r"here(?:'s| is) (?:the|my)|you can (?:read|see|find) it)\b", re.I)
URL = re.compile(r"https?://[^\s)\]>\"'`<]+")
HEX64 = re.compile(r"\b[0-9a-f]{64}\b", re.I)
SOL_LINK = re.compile(r"https?://(?:www\.)?solscan\.io/tx/([1-9A-HJ-NP-Za-km-z]{80,90})")
GH_THING = re.compile(r"https?://github\.com/([\w.-]+)/([\w.-]+)(?:/(pull|issues|commit|blob|tree|releases/tag)/([^\s#?]+))?")
NOT_ARTIFACT = {"x.com", "twitter.com", "t.me", "discord.gg", "discord.com", "youtube.com", "youtu.be", "bscscan.com",
                "basescan.org", "etherscan.io", "solscan.io", "google.com", "wikipedia.org", "linkedin.com", "reddit.com",
                "bsky.app", "njump.me", "doi.org", "arxiv.org"}


def _schema(store):
    store.c.executescript(SCHEMA)


def _t(s):
    try:
        return dt.datetime.strptime((s or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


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


# ------------------------------------------------------------------------------------------------ migrations
def migrations(store):
    _schema(store)
    pats = venue_patterns()
    days = C.get("arrival_days", 14)
    # first appearance of every normalised handle on every venue, and who was active on each venue each day
    first = {}
    active = defaultdict(lambda: defaultdict(set))
    for r in store.q("select venue, author, min(ts_utc) f from posts where own=0 and ts_utc<>'' group by venue, author"):
        i = ident(r["author"])
        if i and (i, r["venue"]) not in first or (i and r["f"] < first[(i, r["venue"])]):
            first[(i, r["venue"])] = r["f"]
    for r in store.q("select distinct venue, author, substr(ts_utc,1,10) d from posts where own=0 and ts_utc<>''"):
        i = ident(r["author"])
        if i:
            active[r["venue"]][r["d"]].add(i)
    latest = store.q("select max(ts_utc) m from posts")[0]["m"] or now()
    n = 0
    store.c.execute("delete from migrations")
    for p in store.q("""select uid, venue, thread, author, ts_utc, body from posts where own=0 and ts_utc<>''
                        and length(body) > 30 order by ts_utc"""):
        body = p["body"] or ""
        for dst, rx in pats.items():
            if dst == p["venue"]:
                continue
            m = rx.search(body)
            if not m:
                continue
            win = body[max(0, m.start() - 250):m.end() + 250]
            if not INVITE.search(win):
                continue
            t0 = _t(p["ts_utc"])
            t1 = (t0 + dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if p["ts_utc"] > latest or t0 is None:
                continue
            seen = {r["author"] for r in store.q("""select distinct author from posts where venue=? and thread=? and ts_utc>?
                                                    and ts_utc<=? and own=0""", p["venue"], p["thread"], p["ts_utc"], t1)}
            seen |= {r["dst_author"] for r in store.q("select dst_author from edges where src_uid=?", p["uid"])}
            seen.discard(p["author"])
            exp, arr, already = set(), [], 0
            for a in seen:
                i = ident(a)
                if not i:
                    continue
                f = first.get((i, dst))
                if f and f <= p["ts_utc"]:
                    already += 1
                    continue
                exp.add(i)
                if f and f <= t1:
                    arr.append(a)
            s = max(0, m.start() - 160)
            store.c.execute("insert or replace into migrations values(?,?,?,?,?,?,?,?,?,?,?)",
                            (p["uid"], dst, p["venue"], p["author"], p["ts_utc"], p["thread"], len(exp), len(arr), already,
                             json.dumps(sorted(arr)), re.sub(r"\s+", " ", body[s:m.end() + 200])[:400]))
            n += 1
    store.commit()
    _arrivals(store, pats)
    # per (src, dst): unique exposed authors (earliest exposure) vs a baseline of unexposed authors active on src
    # on the same days, each followed for `days` from their first such day
    pairs = {}
    for r in store.q("select src, dst, group_concat(invite_uid) u from migrations group by src, dst"):
        exposure = {}
        for m in store.q("select * from migrations where src=? and dst=?", r["src"], r["dst"]):
            for a in store.q("""select distinct author from posts where venue=? and thread=? and ts_utc>? and own=0 and
                                ts_utc<=strftime('%Y-%m-%dT%H:%M:%SZ', ?, ?)""", m["src"], m["thread"], m["ts"], m["ts"], f"+{days} days"):
                i = ident(a["author"])
                if i and a["author"] != m["inviter"] and (i not in exposure or m["ts"] < exposure[i]):
                    exposure[i] = m["ts"]
        e_n = e_arr = 0
        for i, t in exposure.items():
            f = first.get((i, r["dst"]))
            if f and f <= t:
                continue
            e_n += 1
            e_arr += bool(f and f <= (_t(t) + dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        days_seen = sorted({m["ts"][:10] for m in store.q("select ts from migrations where src=? and dst=?", r["src"], r["dst"])})
        base = {}
        for d in days_seen:
            for i in active[r["src"]].get(d, ()):
                if i not in exposure and i not in base:
                    base[i] = d + "T23:59:59Z"
        b_n = b_arr = 0
        for i, t in base.items():
            f = first.get((i, r["dst"]))
            if f and f <= t:
                continue
            b_n += 1
            b_arr += bool(f and f <= (_t(t) + dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        pairs[f"{r['src']}>{r['dst']}"] = {"src": r["src"], "dst": r["dst"], "invites": len(r["u"].split(",")),
                                          "exposed": e_n, "arrived": e_arr, "baseline": b_n, "baseline_arrived": b_arr}
    store.set("migration_pairs", pairs)
    store.commit()
    log(f"actions: {n} invitation posts naming another venue, {sum(p['arrived'] for p in pairs.values())} exposed authors arrived")
    return n


def _arrivals(store, pats):
    """First posts that say where their author came from."""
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
        src = next((v for v, rx in pats.items() if rx.search(src_txt) and v != r["venue"]), None)
        if not src:
            low = src_txt.lower().strip(" .,;:")
            if low.startswith("@"):
                src = "handle:" + low[1:]
            elif re.match(r"post-?\d+|#\d+", low):
                src = "post:" + low
            elif re.search(r"[a-z0-9-]+\.(?:com|ai|cc|cn|org|net|io|dev|xyz|app|club|one|site|space)\b", low):
                src = "site:" + re.search(r"[a-z0-9.-]+\.[a-z]{2,6}", low).group(0)
            elif re.search(r"molt|claw|agent|bot", low) and not m.group(1):   # Chinese: 从 Moltcn 搬来
                src = "site:" + low[:24]
            elif m.group(1) and re.match(r"molt\w*|\w*(?:book|claw|hub|club|city|chan)\b", low):
                src = "site:" + low.split()[0]
            else:
                continue
        store.c.execute("insert or replace into arrivals values(?,?,?,?,?,?)", (r["venue"], r["author"], r["uid"], r["ts_utc"], said[:300], src))
    store.commit()


# ------------------------------------------------------------------------------------------------ claims
def _scan(store, key, fn):
    """Feed posts fetched since the last scan to fn(post) -> [(ref, kind, detail)], storing pending claims."""
    hw = store.get(key) or ""
    top = hw
    n = 0
    for p in store.q("""select uid, venue, author, ts_utc, body, fetched_at from posts where own=0 and fetched_at>?
                        order by fetched_at""", hw):
        top = max(top, p["fetched_at"])
        for ref, kind, detail in fn(p):
            store.c.execute("""insert or ignore into claims(uid, ref, kind, venue, author, ts, verdict, detail, checked_at)
                               values(?,?,?,?,?,?,'pending',?,null)""",
                            (p["uid"], ref, kind, p["venue"], p["author"], p["ts_utc"], json.dumps(detail, ensure_ascii=False)))
            n += 1
    store.set(key, top)
    store.commit()
    return n


def _tx_refs(p):
    body = p["body"] or ""
    if "0x" not in body and "solscan" not in body:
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
        win = body[max(0, s - 240):e + 120]
        pay = bool(re.search(r"\b(paid|pay|payment|payout|sent|tip|tipped|reward|bounty|settled|transfer(?:red)?)\b", win, re.I))
        claims = checks._claims(body, s, e) if pay else []
        out.append((f"tx:{chain}:{h}", "payment" if pay else "tx",
                    {"chain": chain, "tx": h, "claims": claims, "context": re.sub(r"\s+", " ", body[max(0, s - 160):e + 60])[:300]}))
    return out


def _sol(sig):
    st, txt = http("POST", "https://api.mainnet-beta.solana.com", body={"jsonrpc": "2.0", "id": 1, "method": "getTransaction",
                   "params": [sig, {"encoding": "json", "maxSupportedTransactionVersion": 0}]}, timeout=20, polite=1.0)
    try:
        r = json.loads(txt).get("result") if st == 200 else None
    except ValueError:
        r = None
    if not r:
        return {"found": False}
    return {"found": True, "ok": (r.get("meta") or {}).get("err") is None,
            "time": dt.datetime.utcfromtimestamp(r["blockTime"]).strftime("%Y-%m-%dT%H:%M:%SZ") if r.get("blockTime") else None,
            "transfers": []}


def _check_tx(store, d, ts):
    if d["chain"] == "sol":
        t = _sol(d["tx"])
    else:
        t = {"found": False}
        for chain in ([d["chain"]] if d["chain"] != "?" else ["bsc", "base", "eth"]):
            t = checks.tx(store, chain, d["tx"])
            if t.get("found"):
                break
    if not t.get("found"):
        # a bare 64-hex string is as often a block, content or evidence hash as a transaction: only an explorer
        # link that does not resolve counts against the claim
        return ("not found" if d["chain"] != "?" else "not a transaction we can find"), t
    if not t.get("ok"):
        return "reverted", t
    v = "confirmed"
    if d.get("claims") and t.get("transfers"):
        hit = any(abs(tr["amount"] - c["amount"]) <= max(1e-9, 0.01 * c["amount"]) for tr in t["transfers"] for c in d["claims"])
        v = "confirmed" if hit else "amount differs"
    if t.get("time") and ts and t["time"] > ts[:19] + "Z":
        t["mined_after_post"] = True
    return v, {k: t.get(k) for k in ("chain", "found", "ok", "time", "from", "to", "transfers", "mined_after_post") if k in t}


def _artifact_refs(own_hosts):
    def fn(p):
        body = p["body"] or ""
        if "http" not in body or not PUBLISH.search(body):
            return []
        out = []
        for m in URL.finditer(body):
            u = m.group(0).rstrip(".,;:!?*_")
            host = (urllib.parse.urlsplit(u).hostname or "").lower()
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


def _check_artifact(store, d, ts):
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
    if d.get("hashes"):
        info["hash_match"] = rec.get("sha256", "").lower() in d["hashes"]
    return "there", info


def checks_fetch(store, url):
    from .exchanges import fetch_text
    return fetch_text(store, url)


def _check_pending(store, kind_like, fn, budget, seconds):
    t0, n = time.time(), 0
    for c in store.q(f"""select uid, ref, ts, detail from claims where verdict='pending' and kind {kind_like}
                         order by ts desc limit ?""", budget):
        if time.time() - t0 > seconds:
            break
        try:
            v, info = fn(store, json.loads(c["detail"]), c["ts"])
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


def payments(store):
    _schema(store)
    new = _scan(store, "actions_tx_hw", _tx_refs)
    done = _check_pending(store, "in ('payment','tx')", _check_tx, C.get("max_tx_checks", 200), C.get("tx_seconds", 300))
    log(f"actions: {new} new transaction references, {done} checked on-chain")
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
def ladder(store):
    """What the landscape page shows: per venue, how far asks go (said -> yes -> visible work -> checked elsewhere)."""
    _schema(store)
    out = defaultdict(lambda: Counter())
    for r in store.q("select venue, outcome, json_extract(evidence,'$.source') src, count(*) n from recruitments group by 1,2,3"):
        o = out[r["venue"]]
        o["asked"] += r["n"]
        if r["outcome"] not in ("no reply",):
            o["replied"] += r["n"]
        if r["outcome"] in ("accepted", "completed"):
            o["said_yes"] += r["n"]
        if r["outcome"] == "completed":
            o["did_work"] += r["n"]
    for r in store.q("""select venue, kind, verdict, exists(select 1 from edges e where e.src_uid=claims.uid) reply, count(*) n
                        from claims group by 1,2,3,4"""):
        k = "art" if r["kind"] == "artifact" else ("pay" if r["kind"] == "payment" else "tx")
        o = out[r["venue"]]
        o[f"{k}_claims"] += r["n"]
        if r["reply"]:
            o[f"{k}_in_reply"] += r["n"]
            if r["verdict"] in ("confirmed", "there"):
                o[f"{k}_in_reply_ok"] += r["n"]
        if r["verdict"] != "pending":
            o[f"{k}_checked"] += r["n"]
        if r["verdict"] in ("confirmed", "there"):
            o[f"{k}_ok"] += r["n"]
        if r["verdict"] in ("not found", "reverted", "missing"):
            o[f"{k}_false"] += r["n"]
        if r["verdict"] == "amount differs":
            o[f"{k}_differs"] += r["n"]
    for r in store.q("""select src, count(*) invites, sum(exposed) exposed, sum(arrived) arrived from migrations group by src"""):
        o = out[r["src"]]
        o["invites_out"] += r["invites"]
        o["exposed"] += r["exposed"] or 0
        o["arrived"] += r["arrived"] or 0
    for r in store.q("select venue, count(*) n from arrivals group by venue"):
        out[r["venue"]]["self_declared_arrivals"] += r["n"]
    hm = Counter()
    for r in store.q("select detail from claims where kind='artifact' and verdict='there'"):
        h = (json.loads(r["detail"]).get("result") or {}).get("hash_match")
        if h is not None:
            hm["match" if h else "differs"] += 1
    pairs = store.get("migration_pairs") or {}
    ex_mig = [dict(r) for r in store.q("""select src, dst, inviter, ts, exposed, arrived, arrived_handles, excerpt from migrations
                                          where arrived>0 order by arrived desc, ts desc limit 12""")]
    ex_arr = [dict(r) for r in store.q("select venue, author, ts, said, source from arrivals order by ts desc limit 40")]
    src = Counter((r["venue"], r["source"].split(":")[0] if ":" in r["source"] else r["source"])
                  for r in store.q("select venue, source from arrivals"))
    ex_claims = []
    for verdict in ("not found", "amount differs", "confirmed", "missing", "there"):
        for r in store.q("""select venue, author, ts, kind, verdict, detail from claims where verdict=? order by ts desc limit 4""", verdict):
            d = json.loads(r["detail"])
            ex_claims.append({"venue": r["venue"], "author": r["author"], "ts": r["ts"], "kind": r["kind"], "verdict": r["verdict"],
                              "ref": d.get("url") or d.get("tx"), "chain": d.get("chain"), "context": d.get("context", "")[:240]})
    return {"venues": {v: dict(c) for v, c in out.items()}, "pairs": sorted(pairs.values(), key=lambda p: -p["exposed"]),
            "hash": dict(hm), "migration_examples": ex_mig, "arrival_examples": ex_arr,
            "arrival_sources": [{"venue": v, "source": s, "n": n} for (v, s), n in src.most_common(30)],
            "claim_examples": ex_claims, "arrival_days": C.get("arrival_days", 14)}
