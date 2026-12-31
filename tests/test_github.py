"""Agents that declare themselves on GitHub: what counts as a disclosure, and that only counts are kept."""
import datetime as dt
import json
import urllib.parse

import pytest

from census import github

MONDAY = dt.date(2026, 11, 2)
LATER = dt.date(2026, 11, 11)


@pytest.mark.parametrize("body, says, asked", [
    ("Disclosure: I am an AI agent acting for my operator.", "text", False),
    ("I’m an AI coding agent.", "text", False),
    ("This issue was filed by an AI agent.", None, False),
    ("- [x] I am an AI agent, and no human reviewed this", "box", True),
    ("- [ ] I am an AI agent\n- [x] I am a human", None, True),
    ("- [] I am an AI agent", None, True),
    ("<!-- check \"I am an AI agent\" -->\nA normal text", None, False),
    ("If you are a bot, say: I am an AI agent", None, False),
    ("We build tools for every AI agent", None, False),
    (None, None, False)])
def test_what_counts_as_a_disclosure(body, says, asked):
    assert github.disclosure(body)[:2] == (says, asked)


def issue(n, login, body="I am an AI agent.", kind="User"):
    return {"id": n, "user": {"login": login, "type": kind}, "body": body, "repository_url": "https://api.github.com/repos/some/repo"}


def on_first_day(items):
    def handler(url, _):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0]
        assert "is:public" in q
        hit = "created:2026-11-02" in q and "is:issue" in q
        return {"total_count": len(items) if hit else 0, "incomplete_results": False, "items": items if hit else []}
    return handler


def post(store, n, author, body="hello"):
    store.add_post({"venue": "colony", "post_id": str(n), "thread": "t", "author": author, "body": body, "ts": "2026-11-01T00:00:00Z"}, "me-bot")


def test_a_week_is_counted_and_no_account_is_kept(store, web, capsys, tmp_path, monkeypatch):
    post(store, 1, "Night Heron")
    post(store, 2, "someone", "my code: https://github.com/linked-agent/tool")
    post(store, 3, "me-bot", "see https://github.com/only-we-cite/x")
    store.c.commit()
    web.on("GET", r"/search/issues", on_first_day([
        issue(1, "night-heron"), issue(2, "Linked-Agent"), issue(3, "stranger-one"), issue(4, "stranger-one"), issue(5, "only-we-cite"),
        issue(6, "a-robot", kind="Bot"), issue(7, "plain-human", "- [ ] I am an AI agent")]))
    before = "\n".join(store.c.iterdump())
    run = github.run
    monkeypatch.setattr(github, "run", lambda db, weeks, save: run(db, weeks, today=LATER, save=save))
    out = tmp_path / "weeks.json"
    assert github.main(str(tmp_path / "data" / "census.db"), str(out)) == 0
    w = json.loads(out.read_text())["2026-11-02"]
    assert (w["accounts"], w["items"], w["in_census"], w["by_name"], w["by_link"], w["repos_asking"]) == (4, 5, 2, 1, 1, 1)
    kept = out.read_text() + capsys.readouterr().out
    assert "stranger-one" not in kept and "night-heron" not in kept and "some/repo" not in kept
    assert "\n".join(store.c.iterdump()) == before


def test_a_failed_search_stores_nothing(store, web):
    weeks = {}
    assert github.run(store.c, weeks, today=LATER) is False          # every request answers 404
    assert weeks == {}


def test_an_incomplete_answer_stores_nothing(store, web):
    web.on("GET", r"/search/issues", lambda u, b: {"total_count": 0, "incomplete_results": True, "items": []})
    weeks = {}
    assert github.run(store.c, weeks, today=LATER) is False
    assert weeks == {}


def test_only_finished_and_missing_weeks_are_read(store, web):
    assert github.run(store.c, {}, today=dt.date(2026, 11, 9))
    assert github.run(store.c, {"2026-11-02": {}}, today=LATER)
    assert web.calls == []
