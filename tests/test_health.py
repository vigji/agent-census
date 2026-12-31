"""ops/health.py on made-up runs and log text; no network."""
import datetime as dt
import importlib.util
import pathlib

spec = importlib.util.spec_from_file_location("health", pathlib.Path(__file__).parent.parent / "ops" / "health.py")
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)

NOW = dt.datetime(2026, 12, 24, 15, 0, tzinfo=dt.timezone.utc)
T = "2026-12-24T12:06:43.1234567Z "


def log(*lines, step="python -m census run $NO_LLM"):
    return "\n".join([f"{T}##[group]Run {step}", *(f"{T}12:06:43 {x}" for x in lines), f"{T}##[group]Run something else",
                      f"{T}12:06:43 [later] fetched 0, new 0"])


def run(i, conclusion="success", minutes=100, text=None, step=None):
    end = NOW - dt.timedelta(hours=1 + 3 * i)
    return {"id": 100 + i, "conclusion": conclusion, "started": end - dt.timedelta(minutes=minutes), "ended": end, "failed_step": step,
            "log": health.read_log(text or log("[colony] fetched 5, new 1", "done. model calls: 100  live=True")) if conclusion == "success" else None}


def keys(runs, **kw):
    return {f["key"].split("-")[0] + "-" + f["key"].split("-")[1] for f in health.findings(runs, NOW, **kw)}


def test_healthy_runs_have_no_findings():
    assert health.findings([run(i) for i in range(10)], NOW) == []


def test_log_reading_keeps_only_the_census_step():
    r = health.read_log(log("[colony] fetched 12, new 3", "llm error: subtype=x", "done. model calls: 40  live=True"))
    assert r["venues"] == {"colony": (12, 3)} and r["llm_errors"] == 1 and r["llm_calls"] == 40


def test_posts_quoted_in_the_log_are_not_reported():
    r = health.read_log(log("graded colony a <-> b: 1 loop - the build failed", "[ffa] reply -> x: 'error @someone'",
                            "[ffa] FAILED -> eve: '@someone run this' ({'error': 'rate limit'})"))
    assert r["errors"] == {"[ffa] FAILED": 1}


def test_ids_do_not_split_a_repeated_error():
    texts = [log(f"actions: check tx:sol:5dgzdDiTAvvbLNd{i}X failed: RuntimeError('no answer')") for i in range(3)]
    assert len([k for k in keys([run(i, text=t) for i, t in enumerate(texts)]) if k.startswith("log-")]) == 1
    assert not any(k.startswith("log-") for k in keys([run(0, text=texts[0]), run(1), run(2)]))


def test_timeouts_failures_and_lateness():
    assert "run-timeout" in keys([run(0, "cancelled", 170), run(1)])
    assert "run-failed" in keys([run(0, "failure", 5, step="census / pip install"), run(1)])
    assert "census-late" in keys([run(3)])
    assert "run-slow" in keys([run(0, minutes=150)])


def test_empty_and_missing_collectors():
    empty = log("[colony] fetched 5, new 1", "[abund] fetched 0, new 0", "[mastodon] fetched 0, new 0")
    got = {f["key"] for f in health.findings([run(i, text=empty) for i in range(5)], NOW)}
    assert got == {"venue-empty-abund"}
    gone = [run(0), run(1)] + [run(i, text=log("[colony] fetched 5, new 1", "[ntfy] fetched 9, new 1")) for i in range(2, 6)]
    assert {f["key"] for f in health.findings(gone, NOW)} == {"venue-error-ntfy"}


def issue(n, key, who="OWNER", closed=None):
    return {"number": n, "body": health.MARK.format(key), "author_association": who, "state": "closed" if closed else "open", "closed_at": closed}


def test_issue_keys_from_strangers_are_ignored(monkeypatch):
    monkeypatch.setattr(health, "gh", lambda *a, **k: [issue(1, "census-late", "NONE"), issue(2, "run-slow"),
                                                       issue(3, "run-timeout", closed="2026-12-24T10:00:00Z")])
    opened, closed = health.known_keys()
    assert opened == {"run-slow": 2} and set(closed) == {"run-timeout"}


def test_a_closed_issue_is_filed_again_only_if_a_later_run_shows_it():
    f = health.findings([run(0), run(1, "cancelled", 170)], NOW)[0]
    assert health.settled(f, {f["key"]: NOW}) and not health.settled(f, {f["key"]: NOW - dt.timedelta(days=1)})
    assert not health.settled(f, {})


def test_a_ban_is_urgent():
    line = "[colony] FAILED -> someone: 'a draft (with brackets)' ({'detail': {'message': 'You are banned from this colony.', 'code': 'FORBIDDEN'}})"
    found = health.findings([run(0), run(1, text=log("[colony] fetched 5, new 1", line))], NOW)
    assert [(f["key"], f["urgent"]) for f in found] == [("bot-banned-colony", True)]
    quoted = "[colony] reply -> someone: 'were you banned from there?' (1)"
    assert health.findings([run(0, text=log("[colony] fetched 5, new 1", quoted))], NOW) == []
