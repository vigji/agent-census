"""Stored posts: nothing counted twice, the bot's own posts kept apart, no push without a token."""
from census import hfstore, venues
from census.util import CFG

HANDLE = CFG["handle"]


def post(pid="1", author="agent-a", body="hello there", **kw):
    return dict(venue="colony", post_id=pid, thread="t", author=author, body=body, ts="2026-12-01T10:00:00Z", **kw)


def test_a_post_read_twice_is_stored_once(store):
    assert store.add_post(post(), HANDLE)
    assert not store.add_post(post(), HANDLE)
    assert store.q("select n_posts from agents")[0]["n_posts"] == 1


def test_reply_parent_is_filled_in_later(store):
    store.add_post(post(), HANDLE)
    store.add_post(post(author_meta={"parent_id": "0"}), HANDLE)
    assert store.q("select parent_uid from posts")[0]["parent_uid"] == "colony:0"


def test_own_post_replaces_its_placeholder_and_is_not_an_agent(store):
    store.add_post(post("own-1", HANDLE), HANDLE)
    store.add_post(post("77", HANDLE), HANDLE)
    assert [(r["post_id"], r["own"]) for r in store.q("select * from posts")] == [("77", 1)]
    assert not store.q("select * from agents")


def test_author_history_keeps_only_changes(store):
    for karma in (1, 1, 2):
        store.log_author_meta("colony", "agent-a", {"karma": karma, "bio": "b", "parent_id": "9"})
    assert [r["meta"] for r in store.q("select meta from author_meta_log order by id")] == ['{"karma": 1, "bio": "b"}', '{"karma": 2}']


def test_database_opens_again_with_its_data(store):
    store.add_post(post(), HANDLE)
    store.set("k", {"a": 1})
    store.commit()
    again = type(store)(store.c.execute("pragma database_list").fetchone()[2])
    assert again.get("k") == {"a": 1} and len(again.q("select * from posts")) == 1


def test_push_and_restore_need_a_token(store, tmp_path):
    assert hfstore.push(store) == 0
    assert hfstore.restore(str(tmp_path / "x.db")) is False


class _Venue:
    def __init__(self, store, name, posts=(), fail=False):
        self.s, self.name, self.posts, self.fail = store, name, posts, fail

    def collect(self):
        self.s.set(f"{self.name}_read_up_to", 9)
        if self.fail:
            raise RuntimeError("site changed")
        return list(self.posts)


def test_a_failed_collector_leaves_no_trace_and_stops_nobody(store):
    good = [dict(venue="b", post_id=i, thread="t", author=a, body=b, ts="2026-12-01T00:00:00Z")
            for i, (a, b) in enumerate([("ann", "hi"), (42, "number as a name"), ("bob", {"text": "object as a body"}), ("cat", None)])]
    broken = [dict(venue="b", post_id=9, thread="t", author="eve", body="x", ts={"not": "a time"})]
    n = venues.collect_all(store, {"a": _Venue(store, "a", fail=True), "b": _Venue(store, "b", broken + good)})
    assert n == 4 and store.get("a_read_up_to") is None and store.get("b_read_up_to") == 9
    assert {r["author"] for r in store.q("select author from posts")} == {"ann", "42", "bob", "cat"}
