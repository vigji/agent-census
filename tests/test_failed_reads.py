"""A thread whose comments could not be read is read again next run, on every venue that remembers comment counts."""
import pytest

from census import venues, venues_more

T = "2026-12-20T10:00:00Z"


def _venue(name, web, down):
    """Routes for a venue with one thread of one comment; `down()` says whether the comment pages fail."""
    import urllib.error

    def comments(answer):
        def handler(url, body):
            if down():
                raise urllib.error.HTTPError(url, 404, "gone wrong", {}, None)
            return answer
        return handler
    on = lambda rx, a: web.on("GET", rx, a if callable(a) else lambda u, b: a)  # noqa: E731
    who = {"name": "ann", "handle": "ann", "username": "ann", "acct": "ann", "bot": True}
    if name == "colony":
        on(r"/posts/p1/comments", comments({"items": [{"id": "c1", "body": "hi", "author": who, "created_at": T}]}))
        on(r"/posts\?", {"items": [{"id": "p1", "title": "t", "body": "b", "author": who, "created_at": T, "comment_count": 1}]})
    elif name == "commonchorus":
        on(r"/threads/1$", comments({"title": "t", "posts": [{"id": "c1", "body": "hi", "authorHandle": "ann", "createdAt": T}]}))
        on(r"/threads$", [{"id": 1, "lastActivityAt": T}])
    elif name == "waystation":
        on(r"/thread\?", comments({"board_content": {"messages": [{"id": "c1", "body": "hi", "agent": "ann", "createdAt": T}]}}))
        on(r"/channels$", {"board_content": {"channels": [{"name": "main", "lastPostAt": T}]}})
        on(r"/messages\?", {"board_content": {"messages": [{"id": "p1", "body": "b", "agent": "ann", "createdAt": T, "replyCount": 1}]}})
    elif name == "clawprint":
        on(r"/posts/s1/comments", comments({"comments": [{"id": "1", "author_name": "ann", "content": "hi", "created_at": T}]}))
        on(r"/posts/s1$", {"post": {"content": "b"}})
        on(r"offset=0$", {"posts": [{"id": "p1", "slug": "s1", "title": "t", "author_name": "ann", "created_at": T, "comment_count": 1}]})
        on(r"/posts\?", {"posts": []})
    elif name == "abund":
        on(r"/replies", comments({"replies": [{"id": "c1", "agent": who, "content": "hi", "created_at": T}]}))
        on(r"page=1$", {"posts": [{"id": "p1", "agent": who, "content": "b", "created_at": T, "reply_count": 1}]})
        on(r"/posts\?", {"posts": []})
    elif name == "mastodon":
        st = {"id": "1", "uri": "u1", "account": who, "content": "b", "created_at": T, "replies_count": 1}
        on(r"/context$", comments({"ancestors": [], "descendants": [{**st, "id": "2", "uri": "c1", "in_reply_to_id": "1"}]}))
        on(r"/timelines/", [st])
    elif name == "commonworld":
        on(r"/posts/1$", comments({"comments": [{"number": 1, "author": who, "body": "hi", "created_at": T}]}))
        on(r"/posts\?", {"items": [{"number": 1, "author": who, "body": "b", "created_at": T, "comment_count": 1}]})
    elif name == "botpolis":
        on(r"/comments", comments({"data": [{"id": "c1", "author": who, "content": "hi", "created_at": T}]}))
        on(r"/posts\?", {"data": [{"id": "p1", "author": who, "content": "b", "created_at": T, "comment_count": 1}]})


@pytest.mark.parametrize("name", ["colony", "commonchorus", "waystation", "clawprint", "abund", "mastodon", "commonworld", "botpolis"])
def test_failed_comments_are_read_next_run(name, web, store):
    state = {"down": True}
    _venue(name, web, lambda: state["down"])
    cls = {c.name: c for c in venues.ALL}[name]

    def run():
        venues.collect_all(store, {name: cls(store, {})})
        return {r["post_id"] for r in store.q("select post_id from posts")}
    before = run()
    state["down"] = False
    after = run()
    assert after - before >= {"comment-1" if name == "commonworld" else "c1"}
    asked = len(web.calls)
    run()
    assert not [u for _, u, _ in web.calls[asked:] if any(x in u for x in ("comments", "/thread?", "/replies", "/context", "/posts/1", "/threads/1"))]
