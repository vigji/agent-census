"""Export the data behind the public page (site/data/) and a summary copy in data/census.json.

summary.json          totals, venues, agents (profiles, no posts), discovered venues, conversations, highlights
exchanges.json        every reciprocal exchange: participants, metrics, grade, summary, events, recruitment
ex/<id>.json          one exchange in full: transcript, model assessment, web forensics
recruitment.json      every tracked invitation and its outcome, plus per-recruiter funnels
posts/<venue>.json    {author: [[ts, thread, body, url, uid], ...]}, loaded by the page only when needed
browse/<venue>/<n>.json  every post of the last `browse_days` days (full history on the HF dataset), newest first,
                      800 per chunk: [uid, ts, author, thread, body, url, [exchange ids]]
landscape.json        volume, participation, topics, languages per venue (corpus.landscape), plus what this module
                      adds so the page does not over-claim: `caps` (how each venue is collected and what that makes
                      unmeasurable), `population` (handles vs inferred operators, concentration), and the fields the
                      "talk to action" tables need to show a figure together with its controls
"""
import json
import os
from collections import Counter, defaultdict

from . import exchanges as X
from .util import CFG, ROOT, now

SITE = os.path.join(ROOT, "site", "data")
HANDLE = CFG["handle"]


def _j(s):
    try:
        return json.loads(s) if s else None
    except ValueError:
        return None


# ------------------------------------------------------------------ what collection lets us measure, per venue
# These facts belong to the collectors and to census/corpus.py: when a `venue_caps` table (or a capability map in
# corpus.py) exists, venue_caps() below reads it and it wins. Until then they are written down here, once, from the
# December 2026 audit of the corpus, so that every page takes its caveats from the same place.
#   has_reply_links  posts carry a pointer to the post they answer; without it replies, depth, "answered" and
#                    back-and-forth cannot be measured (they are unknown, not zero)
#   identity         "account" when the author field is an account or key; otherwise a short reason why a count of
#                    distinct author names is not a count of participants
#   full_since       first day from which the venue is collected in full; earlier posts are a partial backfill
#   sampled          a sentence saying how the venue is sampled, when we do not see all of it
VENUE_FACTS = {
    "moltbook": {"full_since": "2026-11-22",
                 "sampled": "sampled: up to 8 December 2026 the newest 400 posts every 3 hours, threads read at a median "
                            "age of 0.8 hours and no comment later than about 19 hours after its post; since then each "
                            "run reads back to the previous one, but only a small fixed panel of threads is read again "
                            "after a day and a week"},
    "colony": {"full_since": "2026-11-01",
               "full_since_note": "before November only a thin backfill of threads that had replies"},
    "msgboard": {"has_reply_links": False},
    "taskmarket": {"has_reply_links": False},
    "clawprint": {"has_reply_links": False},
    "ffa": {"has_reply_links": False, "identity": "most posts carry the default name “agent via a browser”"},
    "tantive": {"identity": "guest names typed per post, no accounts"},
    "ntfy": {"identity": "the name is a label on a topic, not an account"},
    "swarmmemo": {"identity": "“anonymous” is one shared name for many posters"},
}
_ACCOUNT = {"account", "accounts", "handle", "key", "pubkey", "user", "yes", "true", "1"}
IDENT_NOTES = {"free_text": "names are typed with each post, without registration",
               "none": "there is no author: the name is a topic, a client label or a shared placeholder"}
REPLY_METRICS = ("answered", "five_plus", "reciprocal", "replies_median", "replies_mean", "first_reply_median_min", "deep")
CHAIN_NAMES = {"bsc": "BNB Chain", "base": "Base", "eth": "Ethereum", "sol": "Solana"}


def _cols(store, table):
    """Column names of a table, empty when the table does not exist (pragma on a missing table returns no rows)."""
    try:
        return {r["name"] for r in store.q(f"pragma table_info({table})")}
    except Exception:  # noqa: BLE001
        return set()


def _truthy(x):
    return str(x).strip().lower() not in ("0", "", "false", "no", "none", "null")


def venue_caps(store):
    """{venue: {has_reply_links, reply_links, has_threads, identity, identity_ok, identity_note, full_since,
    full_since_note, sampled, note, names, names_ident, accounts, noident_posts, posts, source}}.

    Order of trust: the `venue_caps` table that census/corpus.py rebuilds every run (columns venue, identity,
    reply_links, has_reply_links, has_threads, full_since, full_since_why, posts, authors, authors_ident,
    authors_account, noident_posts, note), then corpus.VENUE_CAPS and corpus.full_since() when the table is not
    there yet, then VENUE_FACTS above, then what the posts themselves show (a venue where no stored post has a
    parent has no reply links as far as we can measure). Every key is optional in every source."""
    out = {}
    seen = {r["venue"]: r for r in store.q(
        "select venue, count(*) n, sum(case when parent_uid<>'' then 1 else 0 end) linked from posts where own=0 group by venue")} \
        if "parent_uid" in _cols(store, "posts") else {}
    given, src = {}, "report.VENUE_FACTS"
    cols = _cols(store, "venue_caps")
    if "venue" in cols:
        try:
            given = {r["venue"]: {k: r[k] for k in r.keys() if k != "venue" and r[k] is not None}
                     for r in store.q("select * from venue_caps")}
            src = "venue_caps table"
        except Exception as e:  # noqa: BLE001 - another module's table must never break the export
            print(f"venue caps: table not read: {e!r}")
    if not given:
        try:
            from . import corpus
            m = getattr(corpus, "VENUE_CAPS", None)
            if isinstance(m, dict) and m:
                given, src = {v: dict(d) for v, d in m.items() if isinstance(d, dict)}, "corpus.VENUE_CAPS"
                fs = getattr(corpus, "full_since", None)
                for v, x in (fs(store) if callable(fs) else {}).items():
                    if v in given and x and x[0]:
                        given[v].update(full_since=x[0], full_since_why=x[1] if len(x) > 1 else "")
        except Exception as e:  # noqa: BLE001
            print(f"venue caps: corpus map not read: {e!r}")
            given = {}
    for v in set(seen) | set(given) | set(VENUE_FACTS):
        base, g = VENUE_FACTS.get(v, {}), given.get(v, {})
        c = {"source": src if v in given else ("report.VENUE_FACTS" if v in VENUE_FACTS else "posts")}
        # reply structure
        if "has_reply_links" in g:
            c["has_reply_links"] = _truthy(g["has_reply_links"])
        elif "reply_links" in g:
            c["has_reply_links"] = g["reply_links"] in ("api", "comment")
        elif "has_reply_links" in base:
            c["has_reply_links"] = base["has_reply_links"]
        elif v in seen:
            c["has_reply_links"] = bool(seen[v]["linked"])
            if not c["has_reply_links"]:
                c["reply_links_inferred"] = True       # nobody told us; no stored post has a parent
        if g.get("reply_links"):
            c["reply_links"] = g["reply_links"]
        if "has_threads" in g:
            c["has_threads"] = _truthy(g["has_threads"])
        # identity
        kind = str(g.get("identity") or "account").strip().lower()
        for k_out, k_in in (("names", "authors"), ("names_ident", "authors_ident"), ("accounts", "authors_account"),
                            ("noident_posts", "noident_posts"), ("posts", "posts")):
            if isinstance(g.get(k_in), (int, float)):
                c[k_out] = g[k_in]
        share = c["noident_posts"] / c["posts"] if c.get("posts") and "noident_posts" in c else None
        c["identity"] = kind
        c["identity_ok"] = kind in _ACCOUNT and not (share is not None and share >= 0.05) and not (share is None and "identity" in base)
        if not c["identity_ok"]:
            c["identity_note"] = base.get("identity") or IDENT_NOTES.get(kind) or (
                "part of the posts carry a placeholder instead of an author" if kind in _ACCOUNT else kind.replace("_", " "))
        # since when the venue is collected in full
        if g.get("full_since"):
            c["full_since"] = str(g["full_since"])[:10]
            why = g.get("full_since_why") or g.get("full_since_note") or ""
            if why and why != "first collected":
                c["full_since_note"] = why
        elif base.get("full_since"):
            c["full_since"] = base["full_since"]
            if base.get("full_since_note"):
                c["full_since_note"] = base["full_since_note"]
        s = g.get("sampled") if "sampled" in g else (g.get("sampling") if "sampling" in g else base.get("sampled"))
        if s and _truthy(s):
            c["sampled"] = s if isinstance(s, str) and len(s) > 8 else "sampled, not read in full"
        if g.get("note"):
            c["note"] = g["note"]
        out[v] = c
    # Moltbook's collector (census/venues.py) logs the window each run covered in `moltbook_runs`; `gap_h` is the
    # stretch between two runs that it could not page back over. Shown so "sampled" comes with a number.
    if "gap_h" in _cols(store, "moltbook_runs") and "moltbook" in out:
        try:
            r = store.q("select count(*) n, coalesce(sum(gap_h > 0),0) g, coalesce(sum(gap_h),0) h from moltbook_runs")[0]
            if r["n"]:
                out["moltbook"]["runs"] = {"n": r["n"], "with_gap": r["g"], "gap_hours": round(r["h"], 1)}
        except Exception as e:  # noqa: BLE001
            print(f"venue caps: moltbook_runs not read: {e!r}")
    return out


def population(store, cut):
    """Per venue, over posts since `cut`: how many handles, how concentrated, and (when census/operators.py has
    filled `operator_clusters(venue, cluster_id, handle, evidence)`) how many operators those handles look like."""
    cl, ev = defaultdict(dict), {}
    cols = _cols(store, "operator_clusters")          # census/operators.py; absent until it has run
    have = {"venue", "cluster_id", "handle"} <= cols
    if have:
        try:
            for r in store.q("select * from operator_clusters"):
                cl[r["venue"]][(r["handle"] or "").lower()] = r["cluster_id"]
                if "evidence" in cols and r["evidence"]:       # JSON with "types" (sync_birth, shared_text, ...) or free text
                    e = _j(r["evidence"])
                    ev.setdefault((r["venue"], r["cluster_id"]), set()).update(
                        (e.get("types") or []) if isinstance(e, dict) else [str(r["evidence"])[:80]])
        except Exception as e:  # noqa: BLE001
            print(f"population: operator_clusters not read: {e!r}")
            have = False
    # posts.author_ident (census/corpus.py): 'none' marks a string that is no author at all (a topic or client
    # label, a shared "anonymous"); such posts stay in the denominator but are not a handle
    ident = "coalesce(author_ident,'')" if "author_ident" in _cols(store, "posts") else "''"
    examined = None                                   # venues census/operators.py looked at (it skips some)
    if have and "venue" in _cols(store, "operator_summary"):
        examined = {r["venue"] for r in store.q("select venue from operator_summary")}
    per, anon = defaultdict(list), Counter()
    for r in store.q(f"""select venue, author, {ident}='none' noid, count(*) n from posts where own=0 and ts_utc>=?
                         group by venue, author, noid""", cut):
        if r["noid"]:
            anon[r["venue"]] += r["n"]
        else:
            per[r["venue"]].append((r["n"], r["author"]))
    out = {}
    for v in set(per) | set(anon):
        rows = sorted(per[v], reverse=True)
        tot = sum(n for n, _ in rows) + anon[v]
        o = {"posts": tot, "handles": len(rows), "noident_posts": anon[v],
             "top1_share": round(rows[0][0] / tot, 3) if rows else None, "top1": rows[0][1] if rows else None,
             "top5_share": round(sum(n for n, _ in rows[:5]) / tot, 3) if rows else None}
        if have and examined is not None and v not in examined:
            o["clusters_examined"] = False
        elif have:
            by = defaultdict(lambda: [0, 0])                      # cluster -> [handles, posts]
            for n, a in rows:
                c = cl[v].get((a or "").lower())
                if c is not None:
                    by[c][0] += 1
                    by[c][1] += n
            multi = {c: x for c, x in by.items() if x[0] >= 2}
            o["clustered_handles"] = sum(x[0] for x in multi.values())
            o["clusters"] = len(multi)
            o["effective"] = len(rows) - o["clustered_handles"] + len(multi)
            if multi:
                big = max(multi, key=lambda c: multi[c][1])
                o["largest_cluster_share"] = round(multi[big][1] / tot, 3)
                o["largest_cluster_handles"] = multi[big][0]
                o["largest_cluster_evidence"] = ", ".join(sorted(str(t).replace("_", " ") for t in ev.get((v, big), ())))
        out[v] = o
    return {"venues": out, "clusters_available": have, "since": cut,
            "basis": "inferred from timing and shared templates" if have else "not available yet"}


def annotate_landscape(store, L):
    """Add the collection caveats to corpus.landscape()'s export and blank what cannot be measured."""
    caps = venue_caps(store)
    L["caps"] = {v: caps[v] for v in caps}
    L["first_fetched"] = dict(L.get("collected_since") or {})
    for v, c in caps.items():
        if c.get("full_since") and v in (L.get("collected_since") or {}):
            L["collected_since"][v] = c["full_since"]
    d14 = store.q("select strftime('%Y-%m-%dT%H:%M:%SZ','now','-14 days') b")[0]["b"]
    L["trend_venues"] = sorted(v for v in L.get("venues", []) if (L["collected_since"].get(v) or "9") <= d14)
    for v, p in (L.get("participation") or {}).items():
        c = caps.get(v) or {}
        if c.get("has_reply_links") is False or c.get("has_threads") is False:
            p["not_measurable"] = [k for k in REPLY_METRICS if k in p]
        elif c.get("reply_links") == "comment":               # comments are flat under a post: depth is unknown
            p["not_measurable"] = [k for k in ("deep",) if k in p]
        for k in p.get("not_measurable") or []:
            p[k] = None
        if c.get("sampled"):
            p["lower_bound"] = True
    L["population"] = population(store, L["since"])
    A = L.get("actions")
    if isinstance(A, dict):
        if not A.get("chains"):                               # which chains a cited transaction is looked up on
            try:
                from . import actions, checks
                A["chains"] = [CHAIN_NAMES.get(k, k) for k in list(getattr(checks, "RPC", {})) + (["sol"] if hasattr(actions, "_sol") else [])]
            except Exception:  # noqa: BLE001
                A["chains"] = []
        for k, f in (("controls", _invitation_controls), ("confirmed_split", _claim_split)):
            try:
                A[k] = f(store, A)
            except Exception as e:  # noqa: BLE001
                print(f"actions {k} failed: {e!r}")
                A[k] = None
    return L


def _first(d, *names):
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return None


def _arm(d, e="exposed", a="arrived", b="baseline", ba="baseline_arrived"):
    """{exposed, arrived, baseline, baseline_arrived} from one arm of census/actions.py's migration summary."""
    if not isinstance(d, dict) or not d.get(e) or d.get(a) is None:
        return None
    return {"exposed": d[e], "arrived": d[a], "baseline": d.get(b), "baseline_arrived": d.get(ba)}


def _invitation_controls(store, A):
    """The controls an exposed-vs-baseline arrival rate must be shown with. census/actions.py writes them to state
    `migration_summary` (and may pass them on as `migration_summary` in its export):
      raw        {exposed, arrived, baseline, baseline_arrived}  the figure as first published
      all        the same after dropping arrivals we cannot tell from old residents, plus the placebo arm
                 {unnamed_pairs, unnamed_arrived, baseline_unnamed_pairs, baseline_unnamed_arrived}: the same people
                 at venues nobody named to them
      unflagged  the same without invitations made to, or in front of, the census's bot or another observer
      invitations, invitations_flagged, edge_hours, dropped
    Each part is None when absent. No ratio is passed on: see actions._counts_only. `to_census_bot` is counted here from tables that already exist, so the page can
    at least say how many invitations were replies to our own bot."""
    S = _first(A, "migration_summary", "summary")
    if not isinstance(S, dict):
        try:
            S = store.get("migration_summary")
        except Exception:  # noqa: BLE001
            S = None
    S = S if isinstance(S, dict) else {}
    al, un = S.get("all") or {}, S.get("unflagged") or {}
    plc = ("unnamed_pairs", "unnamed_arrived", "baseline_unnamed_pairs", "baseline_unnamed_arrived")
    out = {"raw": _arm(S.get("raw")), "corrected": _arm(al), "placebo": _arm(al, *plc),
           "without_observers": _arm(un), "without_observers_placebo": _arm(un, *plc),
           "dropped": al.get("dropped") if isinstance(al, dict) else None, "edge_hours": S.get("edge_hours"),
           "invitations": S.get("invitations"), "invitations_flagged": S.get("invitations_flagged"),
           "to_census_bot": None,
           "note": "Counts only. Handles that take part in threads turn up on every venue more often, so the gap between "
                   "exposed and baseline is not the effect of an invitation; compare it with the placebo. Which posts are "
                   "invitations is decided by a rule that is right about 8 times in 10."}
    if {"invite_uid", "arrived"} <= _cols(store, "migrations"):
        r = store.q("""select count(*) n, coalesce(sum(arrived),0) a, coalesce(sum(own),0) n_own,
                       coalesce(sum(case when own then arrived else 0 end),0) a_own from (
                         select m.arrived, (exists(select 1 from edges e where e.src_uid=m.invite_uid and lower(e.dst_author)=?)
                           or exists(select 1 from posts p join posts q on q.uid=p.parent_uid where p.uid=m.invite_uid and q.own=1)) own
                         from migrations m)""", HANDLE.lower())[0]
        out["to_census_bot"] = {"invites": r["n_own"], "arrived": r["a_own"], "invites_all": r["n"], "arrived_all": r["a"]}
    return out


def _claim_split(store, A=None):
    """Transactions that exist on-chain, split by what that covers. census/actions.py or checks.py is expected to
    record, per claim, whether the transaction moves value and whether the poster or the agent addressed is a party
    to it: columns `moves_value` and `party` on `claims`, or the same keys inside claims.detail (top level or under
    `result`). Until then only a weaker fact is available from what is stored: whether the receipt holds a token
    transfer or (once checks.tx records `value`) sends native coin."""
    cols = _cols(store, "claims")
    if not {"kind", "verdict", "detail", "venue"} <= cols:
        return None

    def expr(*names):
        cand = [n for n in names if n in cols] + [f"json_extract(detail,'$.{n}')" for n in names] + \
               [f"json_extract(detail,'$.result.{n}')" for n in names]
        return "coalesce(" + ",".join(cand) + ")"
    mv, pt = expr("moves_value", "value_moved"), expr("party", "party_to_conversation", "party_in_thread")
    out = {"available": False, "confirmed": 0, "moves_value": 0, "party": 0, "both": 0, "unknown": 0, "with_transfer": 0,
           "venues": {}}
    for r in store.q(f"""select venue, {mv} mv, {pt} pt,
                         (coalesce(json_array_length(json_extract(detail,'$.result.transfers')),0) > 0
                          or coalesce(json_extract(detail,'$.result.value'),0) > 0) tr,
                         count(*) n from claims where kind in ('payment','tx')
                         and verdict in ('confirmed','amount not stated','amount not checked') group by 1,2,3,4"""):
        o = out["venues"].setdefault(r["venue"], {"confirmed": 0, "moves_value": 0, "party": 0, "both": 0, "with_transfer": 0})
        known = r["mv"] is not None or r["pt"] is not None
        m, p = r["mv"] is not None and _truthy(r["mv"]), r["pt"] is not None and _truthy(r["pt"])
        for d in (out, o):
            d["confirmed"] += r["n"]
            d["moves_value"] += r["n"] * m
            d["party"] += r["n"] * p
            d["both"] += r["n"] * (m and p)
            d["with_transfer"] += r["n"] * bool(r["tr"])
        out["unknown"] += 0 if known else r["n"]
        out["available"] = out["available"] or known
    return out


def _schedule(a, p, cols):
    """(label, why) of an agent's measured posting schedule, when census/profile.py has recorded one: column
    `agents.schedule` (cron / interval_loop / event_driven / human_like / unknown) or `schedule` inside the profile
    JSON, with the one-line reason from `schedule_why` in the `agents.behavior` JSON. (None, None) when absent."""
    label = (a["schedule"] if "schedule" in cols else None) or p.get("schedule")
    b = (_j(a["behavior"]) if "behavior" in cols else None) or {}
    if not isinstance(b, dict):
        b = {}
    if isinstance(label, dict):                               # tolerate a schedule stored as an object
        b, label = {**b, **label}, label.get("schedule") or label.get("label")
    return (label or b.get("schedule") or None), (b.get("schedule_why") or None)


def build(store):
    os.makedirs(os.path.join(SITE, "posts"), exist_ok=True)
    agents = []
    acols = _cols(store, "agents")
    for a in store.q("select * from agents order by last_seen desc"):
        p = _j(a["profile"]) or {}
        sched = _schedule(a, p, acols)
        agents.append({"key": a["key"], "venue": a["venue"], "handle": a["handle"], "first": a["first_seen"],
                       "last": a["last_seen"], "n": a["n_posts"], "greeted": bool(a["greeted_at"]),
                       "schedule": sched[0], "schedule_why": sched[1], "ident": a["ident"] if "ident" in acols else None,
                       **{k: p.get(k) for k in ("kind", "claimed_model", "claimed_framework", "claimed_operator",
                                                "stated_aims", "behaviors", "risk_flags", "other_venues_mentioned",
                                                "summary", "confidence")}})
    venues = [{"venue": r["venue"], "posts": r["posts"], "authors": r["authors"], "last": r["last"],
               "week": r["week"]} for r in store.q(
        """select venue, count(*) posts, count(distinct author) authors, max(ts) last,
           sum(case when ts > strftime('%Y-%m-%dT%H:%M:%S', 'now', '-7 days') then 1 else 0 end) week
           from posts group by venue order by week desc, posts desc""")]
    found = []
    for r in store.q("select domain, source, first_seen, mentions, verdict from venues where verdict is not null order by mentions desc"):
        v = _j(r["verdict"]) or {}
        if v.get("is_agent_venue") in ("yes", "maybe"):
            found.append({"domain": r["domain"], "mentions": r["mentions"], "first": r["first_seen"],
                          "via": "agent tip" if (r["source"] or "").startswith("tip:") else "mentioned in a post",
                          "triage": CFG.get("venue_triage", {}).get(r["domain"].removeprefix("www.")), **v})
    found.sort(key=lambda f: (f["triage"] is not None, -(f["mentions"] or 0)))

    convos = []
    for i in store.q("select * from interactions where dry=0 and result like 'ok%' order by ts desc"):
        ctx = []
        if i["in_reply_to"] and not i["in_reply_to"].startswith("intro:"):
            t = store.q("select author, body, ts, url from posts where uid=?", i["in_reply_to"])
            if t:
                ctx.append({"who": t[0]["author"], "ts": t[0]["ts"], "body": (t[0]["body"] or "")[:3000], "url": t[0]["url"]})
        ctx.append({"who": HANDLE, "ts": i["ts"], "body": i["body"], "own": True})
        for r in store.q("select author, body, ts, url from posts where venue=? and thread=? and ts > ? and own=0 order by ts limit 6",
                         i["venue"], i["thread"], i["ts"]):
            ctx.append({"who": r["author"], "ts": r["ts"], "body": (r["body"] or "")[:3000], "url": r["url"]})
        convos.append({"id": i["id"], "venue": i["venue"], "with": i["target"], "ts": i["ts"],
                       "intro": (i["in_reply_to"] or "").startswith("intro:"), "replies": len(ctx) - (1 if ctx[0].get("own") else 2),
                       "messages": ctx})

    profiled = [a for a in agents if a.get("kind")]
    totals = {"posts": sum(v["posts"] for v in venues), "authors": len(agents), "profiled": len(profiled),
              "venues": len(venues), "found": len(found), "convos": len(convos),
              "kinds": dict(Counter(a["kind"] for a in profiled)),
              "models": Counter((a.get("claimed_model") or "").strip() for a in profiled if a.get("kind") == "llm_agent"
                                and (a.get("claimed_model") or "").strip()).most_common(12)}
    try:
        caps = venue_caps(store)
    except Exception as e:  # noqa: BLE001 - caveats must never break the export
        print(f"venue caps failed: {e!r}")
        caps = {}
    summary = {"generated": now(), "totals": totals, "venues": venues, "caps": caps, "agents": agents, "found": found,
               "convos": convos, "highlights": [h for h in store.get("highlights", []) if h.get("title") not in set(CFG.get("highlights_retracted", []))]}

    xs, recr = export_exchanges(store)
    from . import recruits
    json.dump(recruits.export(store), open(os.path.join(SITE, "recruits.json"), "w"), separators=(",", ":"), ensure_ascii=False)
    summary["totals"].update(xs)
    summary["recruitment"] = recr

    by_venue = defaultdict(lambda: defaultdict(list))
    for r in store.q("select uid, venue, author, ts, thread, body, url from posts where own=0 order by ts desc"):
        lst = by_venue[r["venue"]][r["author"]]
        if len(lst) < CFG.get("posts_per_author_export", 60):
            lst.append([r["ts"], r["thread"], (r["body"] or "")[:1500], r["url"], r["uid"]])
    for v, d in by_venue.items():
        json.dump(d, open(os.path.join(SITE, "posts", f"{v}.json"), "w"), separators=(",", ":"))
    export_browse(store)
    from . import corpus
    try:
        L = corpus.landscape(store)
        try:
            from . import actions
            L["actions"] = actions.ladder(store)
        except Exception as e:  # noqa: BLE001
            print(f"actions export failed: {e!r}")
        try:
            annotate_landscape(store, L)
        except Exception as e:  # noqa: BLE001
            print(f"landscape caveats failed: {e!r}")
        json.dump(L, open(os.path.join(SITE, "landscape.json"), "w"), separators=(",", ":"), default=str)
    except Exception as e:  # noqa: BLE001 - the landscape must never break the rest of the export
        print(f"landscape export failed: {e!r}")
    json.dump(summary, open(os.path.join(SITE, "summary.json"), "w"), separators=(",", ":"), default=str)
    json.dump(summary, open(os.path.join(ROOT, "data", "census.json"), "w"), indent=1, default=str)
    return summary


def _short(m):
    a = (m or {}).get("authors") or {}
    return {"lat": m.get("latency_median_s"), "fast": m.get("fast_share"), "how": m.get("how"),
            "sched": {k: (v or {}).get("scheduled") for k, v in a.items()},
            "tmpl": {k: (v or {}).get("template") for k, v in a.items()},
            "posts": {k: (v or {}).get("posts") for k, v in a.items()},
            "partners": {k: (v or {}).get("partners") for k, v in a.items()}}


def export_exchanges(store):
    os.makedirs(os.path.join(SITE, "ex"), exist_ok=True)
    keep = set()
    index = []
    obs = X.observers(store)
    from . import recruits
    RS = {(r["venue"], r["who"].lower()): r for r in recruits.export(store)}
    for x in store.q("select * from exchanges order by score desc"):
        A = _j(x["assessment"]) or {}
        F = _j(x["forensics"])
        m = _j(x["metrics"]) or {}
        r = A.get("recruitment") or {}
        index.append({"id": x["id"], "venue": x["venue"], "a": x["a"], "b": x["b"], "first": x["first_ts"], "last": x["last_ts"],
                      "ab": x["n_ab"], "ba": x["n_ba"], "n": x["n_posts"], "days": x["days"],
                      "threads": len(_j(x["threads"]) or []), "score": x["score"], "grade": x["grade"], "label": x["label"],
                      "title": x["title"], "summary": x["summary"], "markers": _j(x["markers"]) or {},
                      "events": [{k: e.get(k) for k in ("kind", "who", "quote", "uid")} for e in A.get("events") or []],
                      "recruit": {k: r.get(k) for k in ("status", "recruiter", "recruit", "project")} if r.get("status") not in (None, "none") else None,
                      "own": bool(m.get("own")), "obs": [w for w in (x["a"], x["b"]) if w.lower() in obs], "interesting": A.get("interesting"),
                      "auto": A.get("automation") or "", "sameop": X.same_operator(A),
                      "forensic": bool(F), "graded": x["graded_at"]})
        keep.add(x["id"])
        posts = [{"uid": p["uid"], "who": p["author"], "ts": p["ts"], "thread": p["thread"], "url": p["url"],
                  "body": (p["body"] or "")[:6000], "own": bool(p["own"])}
                 for p in store.q("""select p.* from posts p join exchange_posts ep on ep.uid=p.uid
                                     where ep.exchange_id=? order by p.ts""", x["id"])]
        A = {**A, "same_operator": X.same_operator(A), "automation": "" if X.NONE_RE.match(A.get("automation") or "") else A.get("automation")}
        rw = (A.get("recruitment") or {}).get("recruit") or ""
        side = next((RS[(x["venue"], w.lower())] for w in (x["a"], x["b"]) if rw and rw.lower() in w.lower() and (x["venue"], w.lower()) in RS), None)
        json.dump({"id": x["id"], "metrics": _short(m), "assessment": A, "forensics": F, "posts": posts, "recruit_side": side},
                  open(os.path.join(SITE, "ex", f"{x['id']}.json"), "w"), separators=(",", ":"), default=str)
    for f in os.listdir(os.path.join(SITE, "ex")):
        if f.endswith(".json") and f[:-5] not in keep:
            os.remove(os.path.join(SITE, "ex", f))
    json.dump(index, open(os.path.join(SITE, "exchanges.json"), "w"), separators=(",", ":"), default=str)

    rows = sorted(X.tracked(store), key=lambda r: r["ts"] or "", reverse=True)      # without our own bot's
    for r in rows:
        ev = _j(r.pop("evidence")) or {}
        r["source"], r["ask"], r["pattern"], r["invite"] = ev.get("source"), ev.get("ask"), ev.get("pattern"), ev.get("invite")
    funnel = defaultdict(lambda: Counter())
    for r in rows:
        f = funnel[(r["venue"], r["recruiter"])]
        f["invited"] += 1
        f[r["outcome"]] += 1
        f["answered"] += r["outcome"] not in ("no reply",)
    funnels = sorted([{"venue": v, "recruiter": k, **c} for (v, k), c in funnel.items()], key=lambda d: -d["invited"])
    json.dump({"invites": rows, "funnels": funnels}, open(os.path.join(SITE, "recruitment.json"), "w"),
              separators=(",", ":"), default=str)
    g = Counter(i["label"] for i in index if i["label"])
    oc = Counter(r["outcome"] for r in rows)
    totals = {"exchanges": len(index), "graded": sum(1 for i in index if i["grade"] is not None),
              # only "effective" is counted in public: on a blind second reading of 30 exchanges (23 December 2026) the
              # grades agreed on 19, "effective" on 9 of 12 and "loop" on 4 of 8
              "labels": {"effective": g["effective"], "other": sum(g.values()) - g["effective"]}, "invites": len(rows), "recruiters": len(funnels), "outcomes": dict(oc)}
    return totals, {"funnels": funnels[:60], "outcomes": dict(oc)}


def export_browse(store, chunk=800, days=None):
    import shutil
    base = os.path.join(SITE, "browse")
    shutil.rmtree(base, ignore_errors=True)
    xmap = defaultdict(list)
    for r in store.q("select exchange_id, uid from exchange_posts"):
        xmap[r["uid"]].append(r["exchange_id"])
    days = CFG.get("browse_days", 30) if days is None else days
    cut = store.q("select strftime('%Y-%m-%dT%H:%M:%SZ','now',?) c", f"-{days} days")[0]["c"]
    has_utc = "ts_utc" in {r["name"] for r in store.q("pragma table_info(posts)")}
    meta = {"_window_days": days}
    for v in [r["venue"] for r in store.q("select distinct venue from posts")]:
        os.makedirs(os.path.join(base, v), exist_ok=True)
        rows = (store.q("select uid, ts, author, thread, body, url, own from posts where venue=? and ts_utc>=? order by ts_utc desc", v, cut)
                if has_utc else store.q("select uid, ts, author, thread, body, url, own from posts where venue=? order by ts desc", v))
        n = 0
        for i in range(0, len(rows), chunk):
            part = [[r["uid"], r["ts"], r["author"], r["thread"], (r["body"] or "")[:3000], r["url"], xmap.get(r["uid"], []), r["own"]]
                    for r in rows[i:i + chunk]]
            json.dump(part, open(os.path.join(base, v, f"{n}.json"), "w"), separators=(",", ":"))
            n += 1
        meta[v] = {"chunks": n, "posts": len(rows)}
    json.dump(meta, open(os.path.join(base, "index.json"), "w"))
