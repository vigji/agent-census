"""How many of the agents that declare themselves on GitHub does the census ever see on its venues?

The venues only show agents that post on a message board. Here the public search of issues and pull requests is read for
descriptions in
which an agent speaks for itself ("I am an AI agent"), and the accounts behind them are compared with the census's authors.

GitHub accounts often belong to a recognisable person, and what this writes is public. So nothing about an account, a
repository or a text is stored, logged or shown to a model: a finished week becomes one record of counts in a small JSON
file. The accounts are held in memory only while that week is counted. Read-only: GET on the search API.

It runs apart from the census, in its own workflow (.github/workflows/github-counts.yml): it reads the last saved copy of
the database and never writes to it, so it cannot delay a census, use up its time or change what it stores.

    python -m census.github data/census.db github_weeks.json
"""
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import time

from . import checks
from .util import log, now

SINCE = "2026-11-02"               # a Monday
SETTLE_DAYS = 1                    # let the search index catch up with the last day of a week
MAX_MINUTES = 100                  # per call; a week takes about 5
# First person only. "Written by an AI agent" is far more common (over 8,000 pull requests on 22 December 2026), too many for a search
# that serves 1000 results, and is often a line a person's tool adds.
PHRASES = ("I am an AI agent", "I'm an AI agent", "I am an autonomous AI agent")
KINDS = ("issue", "pull-request")
PER_PAGE, MAX_PAGES = 100, 10      # GitHub serves the first 1000 results of a search
PAUSE = 2.2                        # the search API allows 30 requests a minute

SAYS = re.compile(r"\b(?:I am|I['’]m) an? (?:(?:fully |independent |autonomous )*)(?:AI|LLM)(?:[ -]\w+)? agent\b", re.I)
BOX = re.compile(r"^[\s>]*(?:[-*+]|\d+\.)\s*\[(.?)\]\s")
ASKS = re.compile(r"\bif (?:you|I)\b|\bplease (?:check|tick)\b|\bor I am\b", re.I)      # a template talking to the reader
ALONE = re.compile(r"\b(?:no|without) (?:\w+ )?(?:human|person)\b|\bautonomous", re.I)
LINK = re.compile(r"github\.com/([A-Za-z0-9-]+)", re.I)


def disclosure(body):
    """(says, asked, alone): `says` is None, "text" or "box" (a ticked box); `asked`: the text has such a box at all;
    `alone`: a disclosing line also says autonomous, or no human.
    An unticked box and the comments of a template are not a disclosure."""
    says, asked, alone = None, False, False
    for line in re.sub(r"<!--.*?(?:-->|\Z)", "", body or "", flags=re.S).splitlines():
        if not SAYS.search(line):
            continue
        box = BOX.match(line)
        if box:
            asked = True
            if box.group(1).lower() != "x":
                continue
        elif ASKS.search(line):
            continue
        says = "box" if box else says or "text"
        alone = alone or bool(ALONE.search(line))
    return says, asked, alone


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def census_names(db):
    """(author names, GitHub accounts linked in posts): what a GitHub account can be recognised by. The census's own posts are left out."""
    names = {norm(r["author"]) for r in db.execute("select distinct author from posts where own=0")}
    linked = {m.lower() for r in db.execute("select body from posts where own=0 and body like '%github.com/%'")
              for m in LINK.findall(r["body"])}
    return {n for n in names if len(n) >= 5}, linked


def _search(q, page):
    for wait in (PAUSE, 20, 60):       # GitHub now and then runs out of time on a search, or asks to slow down
        time.sleep(wait)
        st, d = checks._gh("/search/issues", {"q": q, "per_page": PER_PAGE, "page": page})
        if st == 200 and isinstance(d, dict) and not d.get("incomplete_results"):
            return d
    return None


def count_week(monday, names, linked, deadline):
    """The counts of the week that starts on `monday`, or None if a search failed or time ran out."""
    accounts, repos, boxes, items, cut = {}, set(), 0, set(), 0
    for day in range(7):
        date = (monday + dt.timedelta(days=day)).isoformat()
        for phrase in PHRASES:
            for kind in KINDS:
                for page in range(1, MAX_PAGES + 1):
                    if time.time() > deadline:
                        return None
                    d = _search(f'"{phrase}" is:{kind} is:public created:{date}', page)
                    if d is None:
                        return None
                    got = d.get("items") or []
                    for i in got:
                        u = i.get("user") or {}
                        if i["id"] in items or u.get("type") == "Bot" or not u.get("login"):
                            continue
                        items.add(i["id"])
                        says, asked, alone = disclosure(i.get("body"))
                        if asked:
                            repos.add(i.get("repository_url"))
                        if says:
                            boxes += says == "box"
                            a = accounts.setdefault(u["login"].lower(), {"n": 0, "alone": False})
                            a["n"] += 1
                            a["alone"] = a["alone"] or alone
                    if len(got) < PER_PAGE:
                        break
                else:
                    cut += d.get("total_count", 0) > PER_PAGE * MAX_PAGES
    by_name = {a for a in accounts if len(norm(a)) >= 5 and norm(a) in names}
    by_link = accounts.keys() & linked
    return {"accounts": len(accounts), "items": sum(a["n"] for a in accounts.values()), "ticked": boxes,
            "repos_asking": len(repos), "says_alone": sum(a["alone"] for a in accounts.values()),
            "in_census": len(by_name | by_link), "by_name": len(by_name), "by_link": len(by_link),
            "searches_cut": cut, "census_names": len(names), "counted_at": now()}


def run(db, weeks, today=None, minutes=MAX_MINUTES, save=lambda: None):
    """Count every finished week missing from `weeks`, oldest first, calling save() after each. False if a week could not be finished:
    it is left out and tried again next time."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    deadline = time.time() + 60 * minutes
    monday, known = dt.date.fromisoformat(SINCE), None
    while monday + dt.timedelta(days=7 + SETTLE_DAYS) <= today:
        if monday.isoformat() not in weeks:
            known = known or census_names(db)
            w = count_week(monday, *known, deadline)
            if w is None:
                log(f"github: week of {monday} not finished (a search failed or time ran out)")
                return False
            weeks[monday.isoformat()] = w
            save()
            log(f"github: week of {monday}: 'I am an AI agent' from {w['accounts']} accounts, {w['in_census']} known to the census")
        monday += dt.timedelta(days=7)
    return True


def main(db_path, out_path):
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    weeks = {}
    if os.path.exists(out_path):
        with open(out_path) as f:
            weeks = json.load(f)

    def save():
        with open(out_path, "w") as f:
            json.dump(weeks, f, indent=1, sort_keys=True)
    return 0 if run(db, weeks, save=save) else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
