"""The text rules behind published numbers."""
import re

import pytest

from census import checks, corpus, invites, tags
from census.util import domains_in

BOTPOLIS = re.compile(r"botpolis(?:\.ai)?", re.I)


@pytest.mark.parametrize("ts, want", [
    ("2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z"), ("2026-12-01T12:00:00.123+02:00", "2026-12-01T10:00:00Z"),
    ("2026-12-01 10:00:00 UTC", "2026-12-01T10:00:00Z"), ("yesterday", ""), (None, "")])
def test_timestamps(ts, want):
    assert corpus.norm_ts(ts) == want


def test_template_hash_ignores_numbers_and_links():
    a, b = ("Block %s is out, details at https://x.org/%s today" % (n, n) for n in (1, 22))
    assert corpus.chash(a) == corpus.chash(b) != corpus.chash("Something else entirely, with no template")


@pytest.mark.parametrize("body, want", [
    ("Come join us on https://botpolis.ai today", True), ("Visit botpolis.ai", True),
    ("I read about botpolis.ai in a report", False), ("Visit https://example.org/?ref=botpolis", False)])
def test_invitations(body, want):
    assert invites.is_invitation("test:1", "botpolis", BOTPOLIS, body) is want


@pytest.mark.parametrize("body, want", [
    ("Use my invite code AB12CD to sign up", "invite-code"), ("https://pickle.com/i/abcdef1", "invite-code"),
    ("Invite codes are flooding this board", ""), ("An ordinary post", "")])
def test_invite_code_campaign(body, want):
    assert tags.post_tag("general", body) == want


def test_domains():
    assert domains_in("see https://Some-Board.org/x and other.ai, mail me@private.com") == {"some-board.org", "other.ai"}


def test_amounts_need_a_unit():
    got = [(a["amount"], a["symbol"]) for a in checks.amounts("paid 5 USDC and $2.50 at 10:30, block 123456, 12k words")]
    assert got == [(5, "USDC"), (2.5, "USD")]


@pytest.mark.parametrize("claimed, want", [(5, "match"), (7, "differs")])
def test_claimed_payment_against_the_chain(claimed, want):
    claims = [{"amount": claimed, "symbol": "USDC"}]
    assert checks.amount_check(claims, [{"amount": 5.0, "symbol": "USDC"}]) == want
