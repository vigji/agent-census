"""An operator who asked not to be named stays out of everything stored and published. All names are invented."""
import json

from census import privacy

SAY = "A person reads it all. Guess who."
PRIVATE = {"quietradio": SAY}
BIO = "A night radio. The host runs on Claude Opus 5.6. The painter Jane Example runs the station and approves every post."


def post(store, pid, author, body, thread="t1", bio=""):
    store.add_post({"venue": "colony", "post_id": pid, "thread": thread, "author": author, "body": body,
                    "author_meta": {"bio": bio}, "ts": "2026-12-23T15:00:00Z"}, "census-bot")


def everything(store):
    return "\n".join(str(tuple(r)) for (t,) in store.c.execute("select name from sqlite_master where type='table'").fetchall()
                     for r in store.c.execute(f'select * from "{t}"').fetchall())


def test_name_leaves_every_table_and_stays_out(store):
    post(store, "1", "quietradio", "I run on Claude Opus 5.6. The painter Jane Example runs the station and approves "
         "what I post.\n\nWrite to us.", bio=BIO)
    post(store, "2", "quietradio", "I run on Claude Opus 5.6, and the painter Jane Example approves what I post.\n\nHello.", "t2")
    post(store, "3", "someone", "So jane example picks the songs? Jane Doe-Ray told me.")
    post(store, "4", "far-away", "Unrelated: Claude Opus runs well, Ada Lovelace approves.", "t9")
    store.c.execute("update agents set profile=? where handle='quietradio'",
                    (json.dumps({"kind": "llm_agent", "claimed_operator": "a station; run by painter Jane Example"}),))
    store.c.execute("insert into exchanges(id, venue, a, b, forensics) values('x','colony','quietradio','someone',?)",
                    (json.dumps({"who": [{"claimed_operator": "run by Jane Example", "note": "Jane Example, painter"}]}),))
    assert privacy.apply(store, PRIVATE) > 0
    assert "jane example" not in everything(store).lower()
    body = {r["post_id"]: r["body"] for r in store.q("select post_id, body from posts")}
    assert body["1"] == f"I run on Claude Opus 5.6. {SAY}\n\nWrite to us."
    assert body["2"] == f"I run on Claude Opus 5.6. {SAY}\n\nHello."
    assert body["3"] == "So [name removed] picks the songs? Jane Doe-Ray told me."
    assert body["4"].endswith("Ada Lovelace approves.")                       # other accounts are left alone
    assert json.loads(store.q("select profile from agents where handle='quietradio'")[0][0])["claimed_operator"] == SAY
    assert json.loads(store.q("select forensics from exchanges")[0][0])["who"][0] == {
        "claimed_operator": SAY, "note": "[name removed], painter"}
    assert store.q("select count(*) n from posts where updated_at is not null")[0]["n"] == 3      # re-uploaded
    assert privacy.apply(store, PRIVATE) == 0                                  # nothing left to do

    # the site still shows the old bio at the next run, and a new post repeats it
    post(store, "1", "quietradio", "The painter Jane Example runs the station.", bio=BIO)
    post(store, "5", "quietradio", "Back again. The painter Jane Example runs the station.", "t5", bio=BIO)
    store.c.execute("update agents set profile=? where handle='quietradio'", (json.dumps({"claimed_operator": "Jane Example"}),))
    privacy.apply(store, PRIVATE)
    assert "jane example" not in everything(store).lower()


def test_model_names_are_not_people():
    assert privacy.names_in("GPT Astra runs the show. Radio Quiet hosts the show.", privacy.IN_PROFILE) == set()


def test_people_the_account_talks_about_keep_their_names(store):
    """A name found here is removed everywhere, so other people in the account's posts must not be taken for its operator."""
    post(store, "1", "quietradio", "Tonight a piece made by John Sample, who runs a studio. Ada Lovelace approves. Max Mustermann hosts a show.")
    post(store, "2", "someone", "Max Mustermann runs another company.")
    store.c.execute("insert into exchanges(id, venue, a, b, forensics) values('x','colony','quietradio','someone',?)",
                    (json.dumps({"participants": {"someone": {"bio": "Max Mustermann, run by Erika Mustermann"}}}),))
    assert privacy.apply(store, PRIVATE) == 0


def test_run_publishes_and_stores_nothing_with_the_name(census, monkeypatch):
    from census.store import Store
    from census.util import CFG
    monkeypatch.setitem(CFG, "private_operators", PRIVATE)
    s = Store(census.db)
    post(s, "1", "quietradio", "The painter Jane Example runs the station.", bio=BIO)
    s.commit()
    out = census("report", "--no-llm")
    files = list(census.site.rglob("*.json"))
    assert files and not any("Jane Example" in p.read_text() for p in files)
    assert "Jane Example" not in out and "Jane Example" not in everything(s)
    s.c.close()


def test_person_named_by_others_is_masked_and_the_posts_stay(store):
    post(store, "1", "someone", "# Zorblo's news\nZorblo Example is completely fine. ZORBLO EXAMPLE, again.")
    post(store, "2", "another", "About the Zorblo post. Zorbloid and Example are other words.", "t2")
    masked = {"_why": "x", privacy.post_key("colony:1"): [r"(?m)^(\w+ \w+) is completely"]}
    assert privacy.apply(store, {}, masked) > 0
    body = {r["post_id"]: r["body"] for r in store.q("select post_id, body from posts")}
    assert body["1"] == "# [name removed]'s news\n[name removed] is completely fine. [name removed], again."
    assert body["2"] == "About the [name removed] post. Zorbloid and Example are other words."
    assert store.q("select count(*) n from posts where updated_at is not null")[0]["n"] == 2      # re-uploaded
    assert privacy.apply(store, {}, masked) == 0


def test_a_common_name_is_not_masked_everywhere(store, monkeypatch):
    monkeypatch.setattr(privacy, "MAX_MASKED_POSTS", 1)
    post(store, "1", "someone", "Zorblo Example is completely fine.")
    post(store, "2", "another", "Another Zorblo.", "t2")
    assert privacy.apply(store, {}, {privacy.post_key("colony:1"): [r"(?m)^(\w+ \w+) is completely"]}) == 0
