"""python -m census [collect|corpus|topics|operators|profile|discover|interact|report|push|run] [--live] [--no-llm]"""
import argparse
import os

from . import actions, corpus, discover, exchanges, hfstore, recruits, highlights, interact, llm, operators, privacy, profile, report, topics, venues
from .store import Store
from .util import CFG, load_creds, log


def main():
    ap = argparse.ArgumentParser(prog="census")
    ap.add_argument("step", nargs="?", default="run",
                    choices=["backfill", "deep", "exchanges", "collect", "corpus", "topics", "profile", "discover", "interact",
                             "actions", "operators", "highlights", "report", "push", "run"])
    ap.add_argument("--live", action="store_true", help="actually post (default: dry run). Env CENSUS_LIVE=1 also works.")
    ap.add_argument("--no-llm", action="store_true", help="skip every model call")
    a = ap.parse_args()
    live = a.live or os.environ.get("CENSUS_LIVE") == "1"
    s, creds = Store(), load_creds()
    vs = venues.build(s, creds)
    L = CFG["llm"]
    if a.step == "backfill" or (a.step == "run" and not s.get("backfilled")):
        log(f"msgboard backfill: {venues.backfill_msgboard(s)} new")
        s.set("backfilled", True); s.commit()
    if a.step == "deep":
        log(f"deep backfill: {venues.deep_backfill(s, vs)}")
    if a.step in ("collect", "run"):
        venues.collect_all(s, vs)
    privacy.apply(s)        # before any model reads the new posts
    if a.step in ("corpus", "run"):
        corpus.build(s)
    if a.step in ("topics", "run"):
        try:
            topics.run(s, use_llm=not a.no_llm)
        except Exception as e:  # noqa: BLE001 - topics are a view; never block the census on them
            log(f"topics failed: {e!r}")
    if a.step in ("discover", "run"):
        log(f"new candidate domains: {discover.harvest(s)}")
        log(f"new candidate domains from other censuses' venue maps: {discover.harvest_maps(s)}")
    if a.step in ("exchanges", "run"):
        exchanges.run(s, llm_ok=not a.no_llm)
        log(f"corpus: back-and-forth pairs updated in {corpus.reciprocal_pairs(s)} threads")
        if not a.no_llm:
            log(f"recruits read (why they were there, why they answered): {recruits.run(s)}")
    if a.step in ("actions", "run"):
        actions.run(s)
    if a.step in ("operators", "profile", "run"):
        try:        # no model calls: timing features + schedule label per agent, inferred operator clusters per venue
            profile.backfill(s)
            operators.run(s)
        except Exception as e:  # noqa: BLE001 - derived views; never block the census on them
            log(f"behavior/operators failed: {e!r}")
    if a.step in ("profile", "run") and not a.no_llm:
        profile.run(s, L["max_extract_calls"])
    if a.step in ("discover", "run") and not a.no_llm:
        discover.probe(s, L["max_probe_calls"])
    if a.step in ("interact", "run") and not a.no_llm and CFG["interact"]["enabled"]:
        interact.intros(s, vs, dry=not live)
        interact.run(s, vs, creds, dry=not live)
    if a.step in ("highlights", "run") and not a.no_llm:
        try:
            highlights.run(s)
        except Exception as e:  # noqa: BLE001 - a side note on the page; the replies are already out
            log(f"highlights failed: {e!r}")
    if a.step == "push":          # run by the workflow after the DB is vacuumed; nothing else to do
        hfstore.push(s)
        return
    privacy.apply(s)        # again: profiles and forensics written in this run
    report.build(s)
    log(f"done. model calls: {llm.calls()}  live={live}")


if __name__ == "__main__":
    main()
