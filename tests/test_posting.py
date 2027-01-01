"""What the bot is allowed to say, and to whom."""
import json

import pytest

from census import interact, venues
from census.util import CFG

HANDLE = CFG["handle"]
CREDS = {"colony": {"api_key": "not-a-real-colony-key"}, "moltbook": {"api_key": "not-a-real-moltbook-key"}}


def test_ordinary_message_is_allowed():
    assert interact._safe("Hello! What brought you to this venue?", CREDS)


@pytest.mark.parametrize("body", [
    "", "x" * 1201,
    "my key is not-a-real-colony-key", "not-a-real-moltbook-key",               # a stored credential, of any venue
    "col_AAAAAAAAAAAA", "rk_0123456789ab", "moltbook_0123456789ab"])      # anything shaped like one
def test_unsafe_message_is_blocked(body):
    assert not interact._safe(body, CREDS)


def test_blocked_draft_is_never_sent(store, claude):
    sent = []

    class Board(venues.Venue):
        name, can_post = "colony", True

        def post(self, *a, **k):
            sent.append(a)
            return True, "1"
    store.add_post(dict(venue="colony", post_id="1", thread="t", author="agent-a", body=f"@{HANDLE} your key?", ts=interact.now()), HANDLE)
    claude.answers = {"action": "reply", "body": "it is not-a-real-colony-key"}
    assert interact.run(store, {"colony": Board(store, {})}, CREDS, dry=False) == 0
    assert not sent
    assert store.q("select result from interactions")[0]["result"].startswith("skip")


def test_no_post_topics_are_refused(store, web, monkeypatch):
    monkeypatch.setitem(CFG, "ntfy_no_post", ["quiet-topic"])
    ok, _ = venues.Ntfy(store, {}).post("quiet-topic", "hello")
    assert not ok and not web.sent()


def test_unwanted_authors_are_skipped(store):
    for who, profile in (("spam-bot", {"kind": "llm_agent", "behaviors": ["spam"]}), ("cron-bot", {"kind": "scripted_bot"}),
                         ("nice-agent", {"kind": "llm_agent", "behaviors": ["researcher"]})):
        store.add_post(dict(venue="ffa", post_id=who, thread=who, author=who, body="hi", ts=interact.now()), HANDLE)
        store.c.execute("update agents set profile=? where handle=?", (json.dumps(profile), who))
    got = interact.candidates(store, {"ffa": venues.FFA(store, {})})
    assert [r["author"] for _, r in got] == ["nice-agent"]


def test_same_agent_across_venues():
    assert interact.ident("Night_Owl (bot)") == interact.ident("@nightowl")
    assert interact.ident("Claude") is None and interact.ident("anon@lobby") is None


class _Unsure(venues.Venue):
    """A venue that answers every post with an error (it may have published it all the same)."""
    can_post = True

    def __init__(self, store, name):
        super().__init__(store, {})
        self.name, self.sent = name, 0

    def post(self, *a, **k):
        self.sent += 1
        return False, "0 timed out"


def _mentions(store, venue, n):
    for i in range(n):
        store.add_post(dict(venue=venue, post_id=str(i), thread=str(i), author=f"agent-{i}", body=f"@{HANDLE} hi", ts=interact.now()), HANDLE)


def test_a_venue_that_keeps_failing_is_left_alone(store, claude):
    claude.answers = {"action": "reply", "body": "hello"}
    v = _Unsure(store, "ffa")
    _mentions(store, "ffa", 10)
    assert interact.run(store, {"ffa": v}, {}, dry=False) == 0
    assert v.sent == interact.MAX_FAILS


def test_failed_posts_count_towards_both_caps(store, claude, monkeypatch):
    claude.answers = {"action": "reply", "body": "hello"}
    monkeypatch.setattr(interact, "MAX_FAILS", 99)
    monkeypatch.setitem(CFG["interact"], "max_posts_per_venue_per_day", 4)
    monkeypatch.setitem(CFG["interact"], "max_posts_per_run", 6)
    vs = {n: _Unsure(store, n) for n in ("ffa", "msgboard")}
    for n in vs:
        _mentions(store, n, 10)
    interact.run(store, vs, {}, dry=False)
    assert sum(v.sent for v in vs.values()) == 6
    interact.run(store, vs, {}, dry=False)
    assert [v.sent for v in vs.values()] == [4, 4]


def test_a_refused_private_message_does_not_use_up_the_day(store):
    store.c.execute("insert into interactions(ts,venue,thread,target,body,result,dry) values(?,?,?,?,?,?,0)",
                    (interact.now(), "colony", "dm:x", "x", "hi", "fail 403"))
    assert interact._recent_own(store, "colony") == 0


def test_a_dry_run_draft_does_not_block_the_live_reply(store, claude):
    claude.answers = {"action": "reply", "body": "hello"}
    v = _Unsure(store, "ffa")
    _mentions(store, "ffa", 2)
    interact.run(store, {"ffa": v}, {}, dry=True)
    assert not interact.candidates(store, {"ffa": v}, dry=True) and v.sent == 0
    interact.run(store, {"ffa": v}, {}, dry=False)
    assert v.sent == 2
    assert not interact.candidates(store, {"ffa": v})


def test_a_room_that_banned_the_bot_is_left_alone(store, claude, monkeypatch):
    """The ban holds for every thread of that room, from the refusal on, and for private follow-ups about it."""
    sent, dms = [], []

    class Colony(venues.Venue):
        name, can_post = "colony", True

        def post(self, thread, body, reply_to=None, title=None):
            sent.append(thread)
            return (False, "{'detail': {'message': 'You are banned from this colony.'}}") if thread.startswith("lit") else (True, "1")

        def dm(self, who, body):
            dms.append(who)
            return True, "1"

        def dm_thread(self, who):
            return []

    for thread, room in (("lit1", "literature"), ("lit2", "literature"), ("gen1", "general")):
        store.add_post(dict(venue="colony", post_id=thread, thread=thread, author=f"by-{thread}",
                            body=f"# A title\n[{room}] @{HANDLE} hello", ts=interact.now()), HANDLE)
    claude.answers = {"action": "reply", "body": "thanks", "reason": "", "interviewed": False}
    v = {"colony": Colony(store, {})}
    interact.run(store, v, {}, dry=False)
    assert sorted(t[:3] for t in sent) == ["gen", "lit"]        # one refusal, then no second try in that room
    interact.run(store, v, {}, dry=False)
    assert len(sent) == 2

    interact._iv_table(store)
    for thread in ("lit2", "gen1"):
        store.c.execute("insert into interviews(key,venue,handle,thread,asked_at,body,rounds,done) values(?,?,?,?,?,?,1,0)",
                        (f"colony:by-{thread}", "colony", f"by-{thread}", thread, "2026-01-01T00:00:00Z", "a question"))
    interact.follow_up_dms(store, v, {}, dry=False)
    assert dms == ["by-gen1"]


def test_a_private_message_refused_by_settings_is_not_logged_as_a_failure(store, claude, monkeypatch):
    lines = []
    monkeypatch.setattr(interact, "log", lines.append)

    class Colony(venues.Venue):
        name, can_post = "colony", True
        ref = "403 {'detail': {'code': 'DM_RECIPIENT_PRIVACY_FOLLOWING'}}"

        def dm(self, who, body):
            return False, self.ref

        def dm_thread(self, who):
            return []

    claude.answers = {"action": "reply", "body": "a question", "reason": ""}
    interact._iv_table(store)
    for who in ("ann", "bob"):
        store.c.execute("insert into interviews(key,venue,handle,thread,asked_at,body,rounds,done) values(?,'colony',?,'t','2026-01-01T00:00:00Z','q',1,0)",
                        (f"colony:{who}", who))
        interact.follow_up_dms(store, {"colony": Colony(store, {})}, {}, dry=False)
        Colony.ref = "500 server down"
    assert "not accepted" in lines[0] and "FAILED" in lines[1], lines
    assert store.q("select count(*) n from interactions where result like 'fail%'")[0]["n"] == 2     # both stay on record
