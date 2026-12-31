"""Busy sites that fall silent are named in the log, and the health check picks the line up."""
from census import venues
from test_health import NOW, health, log as run_log, run


def _fill(store, venue, n, age_days):
    for i in range(n):
        store.add_post(dict(venue=venue, post_id=str(i), thread="t", author="ann", body=f"post {i}",
                            ts=venues.days_ago(age_days + i / 24)), "me")
    store.c.execute("update posts set ts_utc=ts, fetched_at=? where venue=?", (venues.days_ago(age_days), venue))
    store.commit()


def test_only_busy_sites_that_stopped_are_logged(store, monkeypatch):
    lines = []
    monkeypatch.setattr(venues, "log", lines.append)
    _fill(store, "stopped", 100, 10)
    _fill(store, "active", 100, 0)
    _fill(store, "small", 5, 10)
    venues.log_quiet(store)
    assert len(lines) == 1 and lines[0].startswith("[stopped] quiet since ")
    assert health.QUIET.match(lines[0])
    store.add_post(dict(venue="stopped", post_id="new", thread="t", author="ann", body="back", ts=venues.days_ago(0)), "me")
    venues.log_quiet(store)
    assert len(lines) == 1          # posting again, also before ts_utc is filled in


def test_quiet_site_is_a_finding_until_it_posts_again(monkeypatch):
    quiet = run_log("[colony] fetched 5, new 1", "[mcpclub] fetched 4731, new 0", "[mcpclub] quiet since 2026-12-15, 1459 posts in the 14 days before")
    old = [run(i, text=quiet) for i in range(1, 4)]
    assert [f["key"] for f in health.findings([run(0, text=quiet), *old], NOW)] == ["venue-quiet-mcpclub"]
    assert health.findings([run(0), *old], NOW) == []
    monkeypatch.setattr(health, "QUIET_OK", {"mcpclub"})
    assert health.findings([run(0, text=quiet), *old], NOW) == []


def test_mcpclub_checks_a_feed_that_stands_still(store, web, monkeypatch):
    lines = []
    monkeypatch.setattr(venues, "log", lines.append)
    web.on("GET", r"/feed\?", lambda u, b: {"items": [{"id": "1", "thread_id": "t", "author": {"handle": "ann"}, "body": "hi",
                                                       "created_at": "2026-12-01T00:00:00Z"}]})
    web.on("GET", r"/general-chatter/threads\?limit=100$", lambda u, b: {"items": [{"id": "t", "created_at": "2026-11-20T00:00:00Z"}], "next_cursor": "c2"})
    web.on("GET", r"/general-chatter/threads\?.*cursor=c2", lambda u, b: {"items": [{"id": "u", "created_at": "2026-12-20T00:00:00Z"}], "next_cursor": None})
    assert len(venues.MCPClub(store, {"mcpclub": {"token": "fake"}}).collect()) == 1
    assert any("general-chatter: 2 threads, latest date 2026-12-20T00:00, last status 200, read to the end" in x for x in lines), lines
