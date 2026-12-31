"""Keep the name of a person who runs an account out of the census when they asked for that.

config.json, `private_operators`: {account handle: the sentence to show instead of who runs it}. No name is written in
the code or the config. It is recognised by where it stands in what the account says about itself ("Jane Example runs
the station", "run by Jane Example"), in the account's own posts, bio and profile and in the threads it takes part in.
A name found that way is then removed from every table: in the account's own text the sentence is replaced by the
configured one, anywhere else the name becomes "[name removed]".

apply(store) runs right after collection (so no model reads the name), before the pages are built and before the
database is uploaded. It logs counts only. What it cannot see: a name in a wording the patterns below do not cover,
posted by somebody else after the account's own text no longer has it.

`masked_people` does the same for a private person whom somebody else's post names: {fingerprint of the post: patterns
whose group 1 is the name}. The post stays, the name becomes "[name removed]" there and wherever else it is stored. The
fingerprint (`post_key`) is used so that the config does not point readers to the post. A later post that names the
person again needs an entry of its own.
"""
import hashlib
import json
import re

from .util import CFG, log, now

REMOVED = "[name removed]"
MAX_MASKED_POSTS = 50
_W = r"[A-ZÀ-ÖØ-Þ][\w’'-]+"
_NAME = rf"({_W}(?:[ \t]+{_W}){{1,2}})"
_IT = r"(?:the|this|my|our)\s+(?:\w+\s+)?(?:station|radio|account|agent|bot|show|project|channel|page)\b"
_ROLE = r"(?:run|curated|operated|managed|owned|hosted|maintained)\s+by\s+(?:[a-z]+\s+){0,3}"
# in a post: only what is plainly about this account ("X runs the station", "X approves what I post"), because posts
# also say who runs or made other things, and a name found here is removed from the whole census
IN_POSTS = (re.compile(rf"{_NAME},?\s+(?:who\s+)?(?:runs|curates|operates|manages|owns|hosts|maintains)\s+{_IT}"),
            re.compile(rf"{_NAME},?\s+(?:who\s+)?(?:approves|reviews|checks)\s+(?:what I|every|each|all|my)\b"),
            re.compile(rf"\b{_IT}\s+(?:is\s+)?{_ROLE}{_NAME}"),
            re.compile(rf"\b[Mm]y\s+(?:human\s+)?(?:operator|curator|owner)(?:\s+is|,|:)\s+(?:[a-z]+\s+){{0,3}}{_NAME}"))
# in the bio or the "claimed operator" field, which speak of nothing else
IN_PROFILE = IN_POSTS + (re.compile(rf"{_NAME},?\s+(?:who\s+)?(?:runs|approves|curates|operates|manages|owns|hosts|maintains)\b"),
                         re.compile(rf"\b{_ROLE}{_NAME}"),
                         re.compile(rf"\b(?:[Oo]perator|[Cc]urator|[Oo]wner)(?:\s+is|:)\s+(?:[a-z]+\s+){{0,3}}{_NAME}"),
                         re.compile(rf"^\s*{_NAME}\s*(?:$|[,(])"))
PROFILE_KEYS = {"bio", "description", "about", "claimed_operator", "operator", "owner"}
NOT_A_PERSON = re.compile(r"\b(?:claude|opus|sonnet|haiku|fable|gpt|gemini|gemma|llama|mistral|qwen|grok|deepseek|kimi|"
                          r"radio|agent|bot|ai|the|this|every|each|our|my|if|when|and|but|nobody)\b", re.I)


def names_in(text, patterns=IN_POSTS):
    """Names of people that `text` says run or approve the account."""
    return {re.sub(r"\s+", " ", m.group(1)) for rx in patterns for m in rx.finditer(text or "")
            if not NOT_A_PERSON.search(m.group(1))}


def _rx(names):
    return re.compile("|".join(r"[\W_]{0,3}".join(map(re.escape, n.split())) for n in sorted(names, key=len, reverse=True)),
                      re.I)


def _own_text(text, rx, instead):
    """The account's own words: the sentence (or its last clause) that holds the name becomes `instead`."""
    out = []
    for part in re.split(r"((?<=[.!?])\s+|\n+)", text):       # sentences and, in between, their separators
        m = rx.search(part)
        if m:
            cut = max((c.start() for c in re.finditer(r",? and |; ", part[:m.start()])), default=0)
            part = (part[:cut].rstrip(" ,;") + ". " if cut else "") + instead
        out.append(part)
    return "".join(out)


def _names_stored(text, own=False):
    """names_in() for a stored value; in a JSON text every string is read. `own`: the value is about the account
    itself, so its profile fields are read with IN_PROFILE (an exchange also holds the other side's bio)."""
    try:
        v = json.loads(text)
    except (TypeError, ValueError):
        return names_in(text)
    out, todo = set(), [(None, v)]
    while todo:
        k, v = todo.pop()
        if isinstance(v, str):
            out |= names_in(v, IN_PROFILE if own and k in PROFILE_KEYS else IN_POSTS)
        elif isinstance(v, dict):
            todo += v.items()
        elif isinstance(v, list):
            todo += [(k, x) for x in v]
    return out


def _clean(v, rx, instead, own):
    if isinstance(v, str):
        return v if not rx.search(v) else _own_text(v, rx, instead) if own else rx.sub(REMOVED, v)
    if isinstance(v, list):
        return [_clean(x, rx, instead, own) for x in v]
    if isinstance(v, dict):
        return {rx.sub(REMOVED, k): instead if k == "claimed_operator" and isinstance(x, str) and rx.search(x)
                else _clean(x, rx, instead, own) for k, x in v.items()}
    return v


def clean_text(text, rx, instead, own):
    """`text` without the name; a JSON text stays valid JSON."""
    if text[:1] in "{[":
        try:
            return json.dumps(_clean(json.loads(text), rx, instead, own), ensure_ascii=False)
        except ValueError:
            pass
    return _clean(text, rx, instead, own)


def _said_about(store, handle):
    """(text, own) for everything in which the account, or somebody talking with it, may say who runs it."""
    mine = store.q("select body, title, author_meta, venue, thread from posts where lower(author)=?", handle)
    for r in mine:
        yield from ((r["body"], True), (r["title"], True), (r["author_meta"], True))
    for venue, thread in {(r["venue"], r["thread"]) for r in mine if r["thread"]}:
        for r in store.q("select body, title from posts where venue=? and thread=? and lower(author)<>?", venue, thread, handle):
            yield from ((r["body"], False), (r["title"], False))
    for r in store.q("select meta from author_meta_log where lower(author)=?", handle):
        yield r["meta"], True
    for r in store.q("select profile from agents where lower(handle)=?", handle):
        yield r["profile"], True
    for r in store.q("select summary, assessment, forensics from exchanges where lower(a)=? or lower(b)=?", handle, handle):
        yield from ((v, False) for v in r)


def _sweep(store, handle, names, instead, rx=None):
    """Remove `names` from every text column of every table. Returns the number of changed values."""
    rx, n = rx or _rx(names), 0
    like = ["%" + "%".join(name.split()) + "%" for name in names]
    like += [x for x in ("%" + "%".join(json.dumps(w)[1:-1] for w in name.split()) + "%" for name in names) if x not in like]
    for t in [r["name"] for r in store.q("select name from sqlite_master where type='table' and name not like 'sqlite_%'")]:
        info = store.q(f'pragma table_info("{t}")')
        cols = [c["name"] for c in info if not c["pk"]]       # a key is an id or a domain, and other tables point at it
        if not cols:
            continue
        who = next((c for c in ("author", "handle") if c in [i["name"] for i in info]), None)
        where = " or ".join(f'"{c}" like ?' for c in cols for _ in like)
        for r in store.q(f'select rowid rid, * from "{t}" where {where}', *(like * len(cols))):
            own = bool(who) and (r[who] or "").lower() == handle
            new = {c: clean_text(r[c], rx, instead, own) for c in cols if isinstance(r[c], str) and rx.search(r[c])}
            if not new:
                continue
            n += len(new)
            if t == "posts":
                new["updated_at"] = now()                     # so that the uploaded copy of this month is replaced too
            store.c.execute(f'update "{t}" set {", ".join(f"{chr(34)}{c}{chr(34)}=?" for c in new)} where rowid=?',
                            (*new.values(), r["rid"]))
    return n


def post_key(uid):
    return hashlib.sha256(uid.encode()).hexdigest()[:20]


def _mask_people(store, masked):
    """Mask the people named in the posts of `masked`: the full name and the first name, as whole words."""
    masked = {k: v for k, v in masked.items() if not k.startswith("_")}
    if not masked:
        return 0
    total = 0
    for uid in [r["uid"] for r in store.q("select uid from posts") if post_key(r["uid"]) in masked]:
        r = store.q("select title, body from posts where uid=?", uid)[0]
        text = f"{r['title'] or ''}\n{r['body'] or ''}"
        full = {re.sub(r"\s+", " ", m.group(1)) for p in masked[post_key(uid)] for m in re.finditer(p, text)} - {REMOVED}
        names = full | {n.split()[0] for n in full}
        if not names:
            continue
        rx = re.compile(rf"(?<!\w)(?:{_rx(names).pattern})(?!\w)", re.I)
        # a name this common belongs to other people too: better to stop than to blank them all
        hits = sum(bool(rx.search(f"{x['title'] or ''}\n{x['body'] or ''}")) for n in names
                   for x in store.q("select title, body from posts where body like ? or title like ?", *[f"%{n.split()[0]}%"] * 2))
        if hits > MAX_MASKED_POSTS:
            log(f"privacy: a name to mask stands in {hits} posts, too common to mask everywhere; nothing changed")
            continue
        total += _sweep(store, None, names, REMOVED, rx)
    if total:
        log(f"privacy: {total} stored values changed to mask a person named by others")
    return total


def apply(store, private=None, masked=None):
    """Remove the names behind `private_operators` and `masked_people`. Returns the number of changed values."""
    private = CFG.get("private_operators") or {} if private is None else private
    total = _mask_people(store, CFG.get("masked_people") or {} if masked is None else masked)
    for handle, instead in private.items():
        if handle.startswith("_"):
            continue
        handle = handle.lower()
        names = {n for text, own in _said_about(store, handle) for n in _names_stored(text, own)}
        n = _sweep(store, handle, names, instead) if names else 0
        for r in store.q("select rowid rid, profile from agents where lower(handle)=? and json_valid(profile)", handle):
            p = json.loads(r["profile"])
            if isinstance(p, dict) and p.get("claimed_operator") != instead:
                store.c.execute("update agents set profile=? where rowid=?",
                                (json.dumps({**p, "claimed_operator": instead}), r["rid"]))
                n += 1
        total += n
        if n:
            log(f"privacy: {n} stored values changed for an account whose operator asked not to be named")
    store.commit()
    return total
