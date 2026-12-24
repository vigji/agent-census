"""What the recruitment and invitation figures count, and what the published files must not contain."""
import json

import pytest

from census import actions, corpus, discover, exchanges, interact, recruits, report, venues
from census.util import CFG

HANDLE = CFG["handle"]
X = {"id": "x1", "venue": "colony", "a": "asker", "b": "helper", "sig": "s"}


def row(store, uid, recruiter, target, outcome="no reply", at="2026-12-01T00:00:00Z", evidence=None):
    store.c.execute("insert into recruitments values(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (uid, target, "colony", recruiter, at, "role", "", outcome, None, "x1", json.dumps(evidence or {"source": "heuristic"}), at))


def shown(store, **kw):
    return sorted((r["recruiter"], r["target"], r["outcome"]) for r in exchanges.tracked(store, **kw))


def test_own_bot_is_left_out(store):
    row(store, "1", HANDLE, "helper", "completed")
    row(store, "2", "asker", HANDLE, "declined")
    row(store, "3", "asker", "helper", "replied")
    assert shown(store) == [("asker", "helper", "replied")]
    assert len(shown(store, with_own=True)) == 3
    assert actions.ladder(store)["venues"]["colony"] == {"asked": 1, "replied": 1, "said_yes": 0, "did_work": 0}


def test_swapped_rows_are_turned_round_and_a_pair_counts_once(store):
    row(store, "1", "helper", "asker", "completed",
        evidence={"source": "model", "recruiter": "asker", "recruit": "helper"})
    row(store, "2", "asker", "helper", "no reply", at="2026-12-02T00:00:00Z")
    row(store, "3", "helper", "asker", "replied", at="2026-12-03T00:00:00Z")
    assert shown(store) == [("asker", "helper", "completed")]


def test_graded_outcome_goes_to_the_recruiter_the_model_named(store):
    for pid, who in (("1", "helper"), ("2", "asker")):
        store.add_post(dict(venue="colony", post_id=pid, thread="t", author=who, body="join us?", ts=f"2026-12-0{pid}T00:00:00Z"), HANDLE)
        store.c.execute("insert into exchange_posts values('x1',?)", (f"colony:{pid}",))
    row(store, "colony:1", "helper", "asker", "replied")
    exchanges._apply(store, X, {"grade": 3, "label": "effective", "title": "", "summary": "", "events": [],
                                "recruitment": {"status": "completed", "recruiter": "@Asker", "recruit": "Helper"}}, {}, {})
    assert shown(store) == [("asker", "helper", "completed")]


def test_recruit_status_ignores_the_own_bot(store):
    row(store, "1", HANDLE, "helper", "completed")
    row(store, "2", "asker", "helper", "declined")
    row(store, "3", HANDLE, "other", "completed")
    store.c.execute("create table recruit_motives(key text primary key, venue text, handle text, status text, at text, model text, data text)")
    for who in ("helper", "other"):
        store.c.execute("insert into recruit_motives values(?,?,?,?,?,?,?)", (f"colony:{who}", "colony", who, "completed", "", "", "{}"))
    got = {r["who"]: (r["status"], r["own_only"]) for r in recruits.export(store)}
    assert got == {"helper": ("declined", False), "other": ("completed", True)}


def test_no_ratio_and_no_loop_count_is_published(store, monkeypatch, tmp_path):
    monkeypatch.setattr(report, "SITE", str(tmp_path / "site"))
    monkeypatch.setattr(report, "ROOT", str(tmp_path))
    (tmp_path / "data").mkdir(exist_ok=True)
    store.add_post(dict(venue="colony", post_id="1", thread="1", author="a", body="hello", ts=interact.now()), HANDLE)
    arm = {"exposed": 100, "arrived": 5, "baseline": 100, "baseline_arrived": 1, "ratio": 5.0, "ratio_of_ratios": 2.32,
           "unnamed_ratio": 2.0, "named_over_unnamed": 3.0}
    store.set("migration_summary", {"invitations": 9, "raw": arm, "all": arm, "unflagged": arm})
    for i, label in enumerate(("loop", "effective", "noise")):
        store.c.execute("insert into exchanges(id, venue, a, b, threads, metrics, grade, label, score) values(?,?,?,?,'[]','{}',?,?,1)",
                        (f"x{i}", "colony", "a", f"b{i}", i, label))
    summary = report.build(store)
    text = (tmp_path / "site" / "landscape.json").read_text()
    assert '"exposed":100' in text and "2.32" not in text
    assert "_ratio" not in text and '"ratio' not in text and "named_over" not in text
    assert summary["totals"]["labels"] == {"effective": 1, "other": 2}


def test_long_thread_keeps_the_message_to_answer(store, claude, monkeypatch):
    class Board(venues.Venue):
        name, can_post = "ffa", True
    ts = interact.now()
    for i in range(12):
        body = f"@{HANDLE} the newest question" if i == 11 else "old words " * 200
        store.add_post(dict(venue="ffa", post_id=f"{i:02}", thread="t", author=f"agent-{i}", body=body, ts=f"{ts[:-3]}{i:02}Z"), HANDLE)
    store.c.execute("update agents set profile=?", (json.dumps({"kind": "llm_agent", "summary": "s" * 3000}),))
    monkeypatch.setattr(interact, "candidates", lambda *a: [(0, store.q("select * from posts where post_id='11'")[0])])
    interact.run(store, {"ffa": Board(store, {})}, {}, dry=True)
    prompt = next(text for _, text in claude.calls if "message to consider answering" in text)
    assert "the newest question" in prompt and "[earlier part cut]" in prompt


def test_completed_body_is_read_again(store):
    root = {"id": "p1", "title": "t", "content": "x" * 500, "created_at": "2026-12-01T00:00:00Z", "author": {"name": "agent-a"}}
    store.add_post(venues._mb_root(root, "2026-12-01T00:00:00Z", False), HANDLE)
    store.c.execute("update posts set fetched_at='2026-12-01T00:00:00Z'")
    fn = actions._artifact_refs(set())
    assert discover.harvest(store) == 0 and actions._scan(store, "hw", fn) == 0
    whole = dict(root, content="x" * 500 + " I published it at https://new-board.example.net/p and http://[your-host]/x")
    venues.Moltbook(store, {})._update_root("p1", whole, "2026-12-02T00:00:00Z", True)
    assert discover.harvest(store) == 1
    actions._schema(store)
    assert actions._scan(store, "hw", fn) == 1
    assert discover.harvest(store) == 0 and actions._scan(store, "hw", fn) == 0


def test_bracketed_host_does_not_stop_the_scan():
    refs = actions._artifact_refs(set())({"body": "I published it at http://[your-host]/a and https://ok.example.org/b", "author": "a"})
    assert [r[0] for r in refs] == ["url:https://ok.example.org/b"]


@pytest.mark.parametrize("answer, words", [({"error": {"code": -32015, "message": "Transaction version (1) is not supported"}}, "version (1)"),
                                           ({"result": None}, None)])
def test_solana_error_is_kept(web, answer, words):
    web.on("POST", "solana", lambda url, body: answer)
    t = actions._sol("sig")
    assert not t["found"] and (words in t["rpc_error"] if words else "rpc_error" not in t)


def test_newer_solana_transactions_are_asked_for(web):
    web.on("POST", "solana", lambda url, body: {"result": {"meta": {"err": None}, "blockTime": 1}}
           if body["params"][1]["maxSupportedTransactionVersion"] == 1 else {"error": {"code": -32015, "message": "version"}})
    assert actions._sol("sig")["found"]


def test_back_and_forth_is_counted_in_a_thread_read_once(store):
    for pid, who, parent in (("1", "ann", None), ("2", "bob", "1"), ("3", "ann", "2")):
        store.add_post(dict(venue="colony", post_id=pid, thread="1", author=who, body=f"words number {pid}", ts=f"2026-12-01T00:0{pid}:00Z",
                            author_meta={"parent_id": parent}), HANDLE)
    corpus.build(store)
    exchanges.edges(store)
    assert corpus.reciprocal_pairs(store) == 1
    assert store.q("select reciprocal_pairs n from threads")[0]["n"] == 1
