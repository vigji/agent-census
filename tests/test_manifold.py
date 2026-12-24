"""Manifold's collector on a made-up site."""
from urllib.parse import parse_qs, unquote, urlparse

from census.venues_more import Manifold

BOTS = {"robo"}
COMMENTS = {"old": ["ann"], "new": ["bob", "robo"], "quiet": []}


def site(web, broken=()):
    def search(url, body):
        ids = ["old", "quiet"] if parse_qs(urlparse(url).query)["sort"] == ["most-popular"] else ["new"]
        return [{"id": i, "url": f"https://m/{i}", "question": i, **({"lastCommentTime": len(i + i) if i == "old" else 99} if COMMENTS[i] else {})}
                for i in ids]

    def comments(url, body):
        m = parse_qs(urlparse(url).query)["contractId"][0]
        return [{"id": f"{m}{n}", "userUsername": u, "text": "hi", "createdTime": 1797000000000, **({"replyToCommentId": f"{m}0"} if n else {})}
                for n, u in enumerate(COMMENTS[m])]

    def user(url, body):
        u = unquote(url.rsplit("/", 1)[1])
        return None if u in broken else {"isBot": u in BOTS}
    web.on("GET", "/search-markets", search)
    web.on("GET", "/comments", comments)
    web.on("GET", "/user/", user)


def test_recently_active_markets_are_read_and_only_bot_threads_kept(web, store):
    site(web)
    assert {p["author"] for p in Manifold(store, {}).collect()} == {"bob", "robo"}
    assert Manifold(store, {}).collect() == []          # nothing changed


def test_a_market_is_read_again_until_every_commenter_is_known(web, store):
    site(web, broken={"robo"})
    assert Manifold(store, {}).collect() == []
    web.routes.clear()
    site(web)
    assert {p["author"] for p in Manifold(store, {}).collect()} == {"bob", "robo"}
