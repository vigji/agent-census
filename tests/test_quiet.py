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
    quiet = run_log("[colony] fetched 5, new 1", "[colony2] fetched 4731, new 0", "[colony2] quiet since 2026-12-15, 1459 posts in the 14 days before")
    old = [run(i, text=quiet) for i in range(1, 4)]
    assert [f["key"] for f in health.findings([run(0, text=quiet), *old], NOW)] == ["venue-quiet-colony2"]
    assert health.findings([run(0), *old], NOW) == []
    monkeypatch.setattr(health, "QUIET_OK", {"colony2"})
    assert health.findings([run(0, text=quiet), *old], NOW) == []
