"""Health check of the census: reads the workflow's run history and logs, and turns what is wrong into GitHub issues.

    python3 ops/health.py                 # print the report
    python3 ops/health.py --file-issues   # also open one issue per new finding (label "health")

Standard library plus the `gh` command line. No model calls, and nothing is written outside GitHub issues.
A finding has a stable key, stored in the issue body, so a problem that is already open is not filed twice.
Log lines quote strangers' posts and issues are public, so only the program's own messages are reported,
shortened, with numbers and ids blanked. How the findings are worked is in docs/upkeep.md.
"""
import argparse
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys

REPO = "vigji/agent-census"
API = f"repos/{REPO}"
RUNS = 10               # census runs read per check (a bit more than a day)
EVERY_H = 3             # hours between runs
LATE_H = 5              # no completed census for this long is a finding
SLOW_MIN = 140          # whole job; the census step is stopped at 150 minutes
MIN_REPEAT = 3          # a logged error is a finding once it shows up in this many of the runs read
LLM_FAIL_SHARE = 0.05   # failed model calls, as a share of all calls
SNAPSHOT_MB = 1500      # GitHub refuses pushes over 2 GB; the data branch is one push
ZERO_OK = {"commonchorus", "mastodon", "matrix", "commonworld", "manifold"}     # quiet venues: many empty runs in a row are normal
# Sites known to have stopped: silence is no news. The collectors keep reading them, so new posts would still arrive.
# mcpclub: the API answers, but the feed and the busiest board (202 threads) both end at 15 Dec 2026 04:38 UTC.
QUIET_OK = {"mcpclub"}

MARK = "<!-- health-key: {} -->"
MARK_RE = re.compile(r"<!-- health-key: (\S+) -->")
STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ")
CLOCK = re.compile(r"^\d\d:\d\d:\d\d ")
FETCHED = re.compile(r"^\[([a-z0-9-]+)\] fetched (\d+), new (\d+)")
QUIET = re.compile(r"^\[([a-z0-9-]+)\] quiet since (\S+), (\d+) posts")
BANNED = re.compile(r"^\[([a-z0-9-]+)\] FAILED -> .*\(.*\bbanned from\b[^(]*\)$", re.I)
BAD = re.compile(r"\b(error|failed|traceback|unreadable|exception|not closed)\b", re.I)
# lines whose text comes from posts, or that say "failed" without a failure
QUOTES = re.compile(r"^(graded|profiled|recruit|probed|highlights|re-profile queue|new candidate|\[[a-z0-9-]+\] (reply|skip|intro|greet|dry|window|backfill))\b")
# posting failures quote the draft after the arrow: keep only what comes before it
CUT = re.compile(r"( ->|\{|\(\[|: ').*$")


def gh(path, *args, raw=False):
    r = subprocess.run(["gh", "api", path, *args], capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise RuntimeError(f"gh api {path}: {(r.stderr or r.stdout).strip()[:200]}")
    return r.stdout if raw else json.loads(r.stdout or "null")


def when(ts):
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def signature(line):
    """A logged error without what changes from run to run (numbers, hashes, quoted text)."""
    s = CUT.sub("", line)
    s = re.sub(r"\b(?=\w*\d)\w{12,}\b", "<id>", s)
    s = re.sub(r"https?://\S+", "<url>", s)
    s = re.sub(r"\d+", "N", s)
    return s.replace("`", "'").strip()[:160]


def read_log(text):
    """What one census job log says: posts fetched per venue, error signatures, model calls."""
    out = {"venues": {}, "errors": {}, "llm_calls": None, "llm_errors": 0, "warnings": set(), "quiet": {}, "bans": set()}
    inside = False
    for line in text.splitlines():
        line = STAMP.sub("", line)
        if line.startswith("##[group]Run "):
            inside = "-m census run" in line
        elif line.startswith("##[warning]"):
            out["warnings"].add(signature(line[11:]))
        if not inside:
            continue
        logged = bool(CLOCK.match(line))
        line = CLOCK.sub("", line)
        if not logged:
            if line.startswith("Traceback "):
                out["errors"]["Traceback in the census step"] = out["errors"].get("Traceback in the census step", 0) + 1
            continue
        m = FETCHED.match(line)
        if b := BANNED.match(line):
            out["bans"].add(b[1])
        if m:
            out["venues"][m[1]] = (int(m[2]), int(m[3]))
        elif m := QUIET.match(line):
            out["quiet"][m[1]] = (m[2], int(m[3]))
        elif line.startswith("llm error"):
            out["llm_errors"] += 1
        elif line.startswith("done. model calls:"):
            out["llm_calls"] = int(re.search(r"\d+", line)[0])
        elif BAD.search(line) and not QUOTES.match(line):
            s = signature(line)
            out["errors"][s] = out["errors"].get(s, 0) + 1
    return out


def finding(key, title, detail, urgent=False, runs=()):
    """`runs`: the runs that show the problem; none means it holds right now."""
    return {"key": key, "title": title, "detail": detail, "urgent": urgent, "last": max((r["started"] for r in runs), default=None)}


def findings(runs, now, snapshot_mb=0):
    """runs: newest first, each {id, conclusion, started, ended, failed_step, log}. Skipped runs are left out."""
    out = []
    links = lambda rs: "\n".join(f"- https://github.com/{REPO}/actions/runs/{r['id']}" for r in rs[:5])  # noqa: E731
    done = [r for r in runs if r["conclusion"]]
    good = [r for r in done if r["conclusion"] == "success"]
    minutes = lambda r: (r["ended"] - r["started"]).total_seconds() / 60  # noqa: E731

    last = max((r["ended"] for r in good), default=None)
    if last is None or (now - last).total_seconds() / 3600 > LATE_H:
        out.append(finding("census-late", "No successful census recently",
                           f"Last successful run ended {last or 'before the runs read'}. Runs are due every {EVERY_H} hours, and "
                           f"ntfy.sh keeps messages for about 12 hours, so posts are lost after that.", urgent=True))
    timeouts = [r for r in done if r["conclusion"] in ("cancelled", "timed_out") and minutes(r) >= 165]
    if timeouts:
        out.append(finding("run-timeout", "Census runs hit the job time limit",
                           f"{len(timeouts)} of the last {len(done)} runs were stopped at the limit, so nothing they collected was saved.\n\n"
                           + links(timeouts), urgent=True, runs=timeouts))
    steps = {}
    for r in done:
        if r["conclusion"] != "success" and r not in timeouts:
            steps.setdefault(r["failed_step"] or r["conclusion"], []).append(r)
    for step, rs in steps.items():
        out.append(finding("run-failed-" + hashlib.sha1(step.encode()).hexdigest()[:8], f"Census run failed at: {step[:80]}",
                           f"{len(rs)} of the last {len(done)} runs.\n\n" + links(rs), urgent=True, runs=rs))
    slow = [r for r in good if minutes(r) >= SLOW_MIN]
    if slow:
        out.append(finding("run-slow", "Census runs are close to the job time limit",
                           f"{len(slow)} of the last {len(good)} successful runs took {SLOW_MIN} minutes or more; the census step is stopped at 150.\n\n" + links(slow), runs=slow))

    read = [r for r in good if r.get("log")]
    seen = {}
    for r in read:
        for s in [*r["log"]["errors"], *("warning: " + w for w in r["log"]["warnings"])]:
            seen.setdefault(s, []).append(r)
    for s, rs in sorted(seen.items()):
        if len(rs) >= MIN_REPEAT or s.startswith("Traceback"):
            out.append(finding("log-" + hashlib.sha1(s.encode()).hexdigest()[:8], f"Repeated in the census log: {s[:90]}",
                               f"In {len(rs)} of the last {len(read)} runs:\n\n```\n{s}\n```\n\n" + links(rs), runs=rs))
    calls = sum(r["log"]["llm_calls"] or 0 for r in read)
    bad = sum(r["log"]["llm_errors"] for r in read)
    if calls and bad / calls > LLM_FAIL_SHARE:
        out.append(finding("llm-errors", "Many model calls fail", f"{bad} of {calls} calls over the last {len(read)} runs.\n\n" + links(read), runs=read))
    if len(read) >= 5:
        for v in sorted(set().union(*(r["log"]["venues"] for r in read))):
            got = [r["log"]["venues"].get(v) for r in read]
            if v not in ZERO_OK and not any(g and g[0] for g in got):
                out.append(finding(f"venue-empty-{v}", f"Collector returns nothing: {v}",
                                   f"0 posts fetched in each of the last {len(read)} runs. Either the venue changed or it has gone quiet.\n\n" + links(read), runs=read))
            elif got[0] is None and got[1] is None:
                out.append(finding(f"venue-error-{v}", f"Collector stopped reporting: {v}",
                                   "No result line in the last 2 runs, but there was one before.\n\n" + links(read[:2]), runs=read[:2]))
    for v in sorted(set().union(*(r["log"]["bans"] for r in read))):
        rs = [r for r in read if v in r["log"]["bans"]]
        out.append(finding(f"bot-banned-{v}", f"Moderators banned the bot from a room: {v}",
                           "The bot stays out of that room from then on (`_banned` in census/interact.py). Read what it posted there, "
                           "and tell Luigi.\n\n" + links(rs), urgent=True, runs=rs))
    for v, (day, n) in sorted(read[0]["log"]["quiet"].items() if read else ()):
        if v not in QUIET_OK:
            out.append(finding(f"venue-quiet-{v}", f"No new posts from a busy site: {v}",
                               f"The newest post is from {day}, after {n} in the 14 days before. Either the site stopped or the "
                               "collector keeps reading the same old posts.\n\n" + links(read[:1]), runs=read[:1]))
    if snapshot_mb > SNAPSHOT_MB:
        out.append(finding("snapshot-size", "The data branch snapshot is close to GitHub's push limit",
                           f"{snapshot_mb:.0f} MB compressed; pushes over 2 GB are refused. On 30 December 2026 it was "
                           "947 MB, growing about 40 MB a day. Compressing with zstd (level 10, long window) made that day's database 25% "
                           "smaller than gzip; everything that reads `census.db.gz.part-*` has to change with it."))
    return out


def load_runs(n):
    out = []
    for r in gh(f"{API}/actions/workflows/census.yml/runs?per_page=50")["workflow_runs"]:
        if len(out) == n:
            break
        if r["status"] != "completed":
            continue
        jobs = gh(f"{API}/actions/runs/{r['id']}/jobs")["jobs"]
        job = next((j for j in jobs if j["name"] == "census"), None)
        if r["conclusion"] == "success" and (job is None or job["conclusion"] == "skipped"):
            continue                # the fallback schedule found a recent run and stood down
        broken = next((j for j in jobs if j["conclusion"] not in ("success", "skipped", None)), None)
        step = next((s["name"] for s in (broken or {}).get("steps", []) if s["conclusion"] == "failure"), None)
        ran = job if job and job["conclusion"] != "skipped" else {"started_at": r["run_started_at"], "completed_at": r["updated_at"]}
        log = None
        if job and job["conclusion"] == "success":
            log = read_log(gh(f"{API}/actions/jobs/{job['id']}/logs", raw=True))
        out.append({"id": r["id"], "conclusion": r["conclusion"], "started": when(ran["started_at"]), "ended": when(ran["completed_at"]),
                    "failed_step": f"{broken['name']} / {step or broken['conclusion']}" if broken else None, "log": log})
    return out


def known_keys():
    """Health issues by key: ({key: number} of open ones, {key: time closed} of closed ones). Only issues from people
    with write access count: anyone can open one here."""
    opened, closed = {}, {}
    for p in range(1, 11):
        page = gh(f"{API}/issues?state=all&labels=health&per_page=100&page={p}")
        for i in page:
            m = MARK_RE.search(i["body"] or "")
            if not m or i["author_association"] not in ("OWNER", "MEMBER", "COLLABORATOR"):
                continue
            if i["state"] == "open":
                opened[m[1]] = i["number"]
            else:
                closed[m[1]] = max(when(i["closed_at"]), closed.get(m[1], when(i["closed_at"])))
        if len(page) < 100:
            break
    return opened, closed


def settled(f, closed):
    """The issue was closed and no run started since then shows the problem: only older runs still do."""
    return f["key"] in closed and f["last"] is not None and f["last"] <= closed[f["key"]]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file-issues", action="store_true", help="open an issue for each finding that has none")
    ap.add_argument("--runs", type=int, default=RUNS)
    a = ap.parse_args()
    runs = load_runs(a.runs)
    size = sum(t.get("size", 0) for t in gh(f"{API}/git/trees/data")["tree"] if t["path"].startswith("census.db.gz")) / 1e6
    found = findings(runs, dt.datetime.now(dt.timezone.utc), size)
    known, closed = known_keys()
    old = [f for f in found if f["key"] not in known and settled(f, closed)]
    found = [f for f in found if f not in old]
    print(f"{len(runs)} census runs read, snapshot {size:.0f} MB, {len(found)} findings")
    for r in runs:
        print(f"  {r['started']:%d %b %H:%M} UTC  {(r['ended'] - r['started']).total_seconds() / 60:4.0f} min  {r['conclusion']}")
    for f in found:
        n = known.get(f["key"])
        if not n and a.file_issues:
            labels = ["health", "queue"] + (["critical"] if f["urgent"] else [])
            args = [x for lab in labels for x in ("-f", f"labels[]={lab}")]
            body = f"{f['detail']}\n\nFound by `ops/health.py`.\n\n{MARK.format(f['key'])}"
            n = gh(f"{API}/issues", "-X", "POST", "-f", f"title={f['title']}", "-f", f"body={body}", *args)["number"]
        print(f"- [{'URGENT ' if f['urgent'] else ''}{f['key']}] {f['title']} ({'#' + str(n) if n else 'no issue'})")
    for f in old:
        print(f"- [{f['key']}] {f['title']} (issue closed; seen only in runs from before that)")
    for key, n in known.items():
        if key not in {f["key"] for f in found}:
            print(f"- #{n} ({key}) no longer shows up in the last {len(runs)} runs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
