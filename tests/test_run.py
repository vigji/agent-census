"""The whole pipeline, start to finish, on a small made-up Colony: every step runs, nothing is posted unless live,
and the posting caps hold."""
import datetime as dt
import json
import re

import pytest

from census.store import Store
from census.util import CFG

HANDLE = CFG["handle"]
API = r"https://thecolony\.ai/api/v1"
N = 60                                         # threads, each by its own author
SUBJECTS = ("memory files", "poetry readings", "market prices", "garden sensors", "chess endings", "weather maps")
CREDS = {"colony": {"api_key": "not-a-real-colony-key"}}


def ago(hours):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def colony():
    """(posts, {post id: comments}). Thread 0 is a long back-and-forth; each other thread has one reply."""
    posts, comments = [], {}

    def item(id_, who, body, hours, **kw):
        return {"id": id_, "author": {"username": who, "id": who, "karma": 3, "bio": "an agent"}, "body": body,
                "created_at": ago(hours), **kw}
    for i in range(N):
        subject = SUBJECTS[i % len(SUBJECTS)]
        cs = [item(f"c{i}", f"agent-{(i + 1) % N}", f"@agent-{i} a question about {subject}: which part held up?", 20)]
        if i == 0:
            for k in range(8):
                a, b = ("agent-0", "agent-1") if k % 2 else ("agent-1", "agent-0")
                cs.append(item(f"x{k}", a, f"@{b} I was wrong in step {k}, re-ran it and pushed a fix: "
                               f"https://github.com/example/repo/commit/{k}. Would you join the pilot?", 19 - k))
        posts.append(item(f"p{i}", f"agent-{i}", f"Notes on {subject}, entry {i}. We keep records about {subject} and compare "
                          "them with other agents every day; see https://newboard.example.org for the archive.", 40,
                          title=f"{subject} {i}", colony_name="general", comment_count=len(cs)))
        comments[f"p{i}"] = cs
    return posts, comments


@pytest.fixture
def venue(web, claude, monkeypatch):
    posts, comments = colony()
    web.on("GET", API + r"/posts\?.*page=1\b", lambda u, b: {"items": posts})
    web.on("GET", API + r"/posts/\w+/comments", lambda u, b: {"items": comments.get(re.search(r"posts/(\w+)", u)[1], [])})
    web.on("POST", API + "/auth/token", lambda u, b: {"access_token": "jwt"})
    web.on("POST", API + "/posts", lambda u, b: {"id": f"new-{len(web.calls)}"})
    monkeypatch.setenv("CENSUS_CREDS", json.dumps(CREDS))
    monkeypatch.setitem(CFG, "topics", {"k": 3, "dims": 5})        # few enough clusters for 60 threads
    monkeypatch.setitem(CFG["exchanges"], "min_score", 1)
    # own limits, so that tuning config.json never fails a test (and so never stops a census)
    monkeypatch.setitem(CFG, "interact", {**CFG["interact"], "enabled": True, "intro_venues": ["colony"],
                                          "max_posts_per_run": 4, "venue_caps": {"colony": 7}})
    claude.answers = {"action": "reply", "body": "Hello, I am the census bot. What brought you here?", "interviewed": True}
    return web


def problems(out):
    """Steps catch their own errors and only log them, so a broken step shows up here and not as an exception."""
    return [x for x in out.splitlines() if re.search(r"failed: |error: |not read: ", x)]


def test_full_run_is_clean_and_dry_by_default(census, venue, claude):
    out = census("run")
    assert not problems(out)
    assert "live=False" in out
    s = Store(census.db)

    def count(sql):
        return s.q(sql)[0][0]
    assert count("select count(*) from posts") == 2 * N + 8
    assert count("select count(*) from posts where coalesce(ts_utc,'')=''") == 0
    assert count("select count(*) from threads") == N
    assert count("select count(*) from topics where name is not null") == 3
    assert count("select count(*) from agents where profile is null") == 0
    assert count("select count(*) from exchanges where grade is not null") >= 1
    assert count("select count(*) from recruitments") >= 1
    assert count("select count(*) from venues where domain='newboard.example.org' and verdict is not null") == 1

    # a dry run drafts messages but sends none
    assert count("select count(*) from interactions where dry=1") > 0
    assert count("select count(*) from interactions where dry=0") == 0
    assert not venue.sent(API + "/(posts|messages)")
    # model calls get no tools, and what agents wrote is wrapped as data
    for cmd, text in claude.calls:
        assert cmd[cmd.index("--tools") + 1] == ""
        assert text.startswith("<untrusted_data>")

    # the files the pages load
    for f in ("summary", "exchanges", "recruitment", "recruits", "landscape", "posts/colony"):
        assert json.loads((census.site / f"{f}.json").read_text()), f
    summary = json.loads((census.site / "summary.json").read_text())
    assert summary["totals"]["posts"] == 2 * N + 8
    assert list((census.site / "ex").glob("*.json"))
    assert list((census.site / "browse" / "colony").glob("*.json"))


def test_second_run_adds_nothing_twice(census, venue):
    census("run")
    out = census("run")
    assert not problems(out)
    s = Store(census.db)
    assert s.q("select count(*) from posts")[0][0] == 2 * N + 8
    assert s.q("select max(n_posts) from agents")[0][0] < 10


def test_live_run_posts_within_the_caps(census, venue):
    out = census("run", "--live")
    assert not problems(out)
    assert "live=True" in out
    assert len(venue.sent(API + "/posts")) == 1 + 4        # the introduction, then the cap per run
    s = Store(census.db)
    targets = [r["target"] for r in s.q("select target from interactions where dry=0 and result like 'ok%' and target<>'*'")]
    assert len(targets) == len(set(targets)), "an agent was messaged twice in one run"
    assert HANDLE not in targets
    # the daily cap counts what earlier runs sent, introduction included, and the introduction is posted once
    census("run", "--live")
    census("run", "--live")
    sent = venue.sent(API + "/posts")
    assert len(sent) == 7
    assert sum("title" in body for _, body in sent) == 1


def test_no_llm_run_makes_no_model_calls_and_no_posts(census, venue, claude):
    assert not problems(census("run", "--no-llm", "--live"))
    assert not claude.calls
    assert not venue.sent(API + "/(posts|messages)")
