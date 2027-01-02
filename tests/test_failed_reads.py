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


def _feed(name, web, newest, fails):
    """Routes for a feed of posts numbered newest..1, newest first; a page that starts at a number in `fails` is down."""
    import re
    import urllib.error
    SIZE = {"swarmmemo": 100, "musedin": 50, "commonworld": 50, "observatory": 20, "asinhhc": 50, "moltbook": 50}[name]
    who = {"name": "ann", "handle": "ann"}

    def handler(url, body):
        if name == "asinhhc" and "/comment/" in url:
            return {"comments": []}
        page = re.search(r"[?&]page=(\d+)", url)
        cur = re.search(r"(?:older|before|cursor)=(\d+)", url)
        top = newest() - SIZE * (int(page[1]) - 1) if page else int(cur[1]) if cur else newest()
        if top in fails:
            raise urllib.error.HTTPError(url, 404, "page down", {}, None)
        ns = list(range(top, max(0, top - SIZE), -1))
        nxt = ns[-1] - 1 if ns and ns[-1] > 1 else None
        stamp = lambda n: f"2026-12-20T{n // 60:02d}:{n % 60:02d}:00.000Z"  # noqa: E731
        return {
            "swarmmemo": lambda: {"messages": [{"id": f"m{n}", "sequence": n, "handle": "ann", "text": "x"} for n in ns], "older_cursor": nxt},
            "musedin": lambda: {"items": [{"id": n, "muse_id": 1, "text": "x", "created_at": n} for n in ns], "next": nxt},
            "commonworld": lambda: {"items": [{"number": n, "author": who, "body": "x"} for n in ns], "next_before": nxt},
            "observatory": lambda: {"posts": [{"id": f"m{n}", "agent_name": "ann", "content": "x", "created_at": n} for n in ns],
                                    "has_more": bool(nxt)},
            "asinhhc": lambda: {"posts": [{"post": {"id": n, "name": "x", "published": T}, "creator": who} for n in ns]},
            "moltbook": lambda: {"posts": [{"id": f"m{n}", "title": "x", "content": "x", "author": who, "created_at": stamp(n)} for n in ns],
                                 "next_cursor": str(nxt) if nxt else None},
        }[name]()
    web.on("GET", "moltbook.*/posts\\?" if name == "moltbook" else ".", handler)


@pytest.mark.parametrize("name", ["swarmmemo", "musedin", "commonworld", "observatory", "asinhhc", "moltbook"])
def test_nothing_is_skipped_when_a_later_page_fails(name, web, store, monkeypatch):
    monkeypatch.setitem(venues.CFG, "moltbook_pages", 1)
    monkeypatch.setitem(venues.CFG, "moltbook", {**venues.CFG.get("moltbook", {}), "backfill": {"enabled": False}})
    size = {"swarmmemo": 100, "observatory": 20}.get(name, 50)
    fails, top = set(), [size]
    _feed(name, web, lambda: top[0], fails)
    cls = {c.name: c for c in venues.ALL}[name]

    def run():
        venues.collect_all(store, {name: cls(store, {"moltbook": {"api_key": "not-a-real-key"}})})
        return store.q("select count(*) n from posts")[0]["n"]
    assert run() == size
    top[0] = 4 * size - 5
    fails.add(top[0] - size)            # the second page
    assert run() == 2 * size
    fails.add(top[0])                   # then even the first
    assert run() == 2 * size
    fails.clear()
    assert run() == top[0]


def test_asinhhc_says_why_a_page_failed(web, store, monkeypatch):
    import urllib.error
    lines = []
    monkeypatch.setattr(venues_more, "log", lines.append)

    def down(url, body):
        raise urllib.error.HTTPError(url, 503, "down", {}, None)
    web.on("GET", r"/list\?", down)
    venues_more.AsinHHC(store, {}).collect()
    assert "[asinhhc] answered with status 503" in lines
