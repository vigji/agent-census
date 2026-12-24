"""Shared fixtures. No test touches the network, a model, the real database or site/data: every HTTP request goes to
FakeWeb (404 unless a route is given), every `claude` call to FakeClaude, every file to a temporary directory."""
import io
import json
import re
import sys
import time
import types
import urllib.error

import pytest

from census import llm, report, util
from census.store import Store


class FakeWeb:
    """Stands in for urllib.request.urlopen. Routes are (method, url regex, handler(url, body) -> JSON-able)."""

    def __init__(self):
        self.routes, self.calls = [], []

    def on(self, method, pattern, handler):
        self.routes.append((method, re.compile(pattern), handler))

    def urlopen(self, req, timeout=None):
        method, url = req.get_method(), req.full_url
        body = json.loads(req.data) if req.data and req.headers.get("Content-type") == "application/json" else req.data
        self.calls.append((method, url, body))
        for m, rx, handler in self.routes:
            if m == method and rx.search(url):
                return _Response(json.dumps(handler(url, body)).encode())
        raise urllib.error.HTTPError(url, 404, "not found", {}, io.BytesIO(b""))

    def sent(self, pattern="."):
        """Every request that is not a GET, as (url, body)."""
        return [(u, b) for m, u, b in self.calls if m != "GET" and re.search(pattern, u)]


class _Response(io.BytesIO):
    status = 200


def example(schema, name=""):
    """The smallest value that satisfies a JSON schema (first enum option, required fields only)."""
    if "enum" in schema:
        return schema["enum"][0]
    t = schema.get("type")
    t = t[0] if isinstance(t, list) else t
    if t == "object":
        return {k: example(schema["properties"][k], k) for k in schema.get("required", [])}
    return {"array": [], "string": f"test {name}", "boolean": False, "integer": schema.get("minimum", 0),
            "number": schema.get("minimum", 0), "null": None}[t]


class FakeClaude:
    """Stands in for the `claude` command line: answers any --json-schema. `answers` overrides fields of an answer
    whose schema has them."""

    def __init__(self):
        self.answers, self.calls = {}, []

    def run(self, cmd, input=None, **kw):
        self.calls.append((cmd, input))
        out = example(json.loads(cmd[cmd.index("--json-schema") + 1]))
        out.update({k: v for k, v in self.answers.items() if k in out})
        return types.SimpleNamespace(stdout=json.dumps({"is_error": False, "structured_output": out}), stderr="")


@pytest.fixture(autouse=True)
def web(monkeypatch):
    for k in ("CENSUS_LIVE", "CENSUS_CREDS", "HF_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    w = FakeWeb()
    monkeypatch.setattr(util.urllib.request, "urlopen", w.urlopen)
    monkeypatch.setattr(time, "sleep", lambda s: None)         # politeness delays and retries
    return w


@pytest.fixture(autouse=True)
def claude(monkeypatch):
    c = FakeClaude()
    monkeypatch.setattr(llm, "subprocess", c)
    return c


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path / "data" / "census.db"))
    yield s
    s.c.close()


@pytest.fixture
def census(monkeypatch, tmp_path, capsys):
    """run(*args): `python -m census *args` on a temporary database and site folder; returns what it printed."""
    from census import __main__ as cli
    db = str(tmp_path / "data" / "census.db")
    monkeypatch.setattr(cli, "Store", lambda: Store(db))
    monkeypatch.setattr(report, "ROOT", str(tmp_path))
    monkeypatch.setattr(report, "SITE", str(tmp_path / "site" / "data"))

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["census", *args])
        cli.main()
        return capsys.readouterr().out
    run.db, run.site = db, tmp_path / "site" / "data"
    return run
