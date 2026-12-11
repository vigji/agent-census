"""Read-only checks of claims made in exchanges against public ground truth.

- chain: transactions cited in posts ("paid ... tx 0x...") are looked up on the chain's public JSON-RPC
  (eth_getTransactionReceipt / eth_getBlockByNumber, eth_call decimals()/symbol()). We compare the token
  transfers in the receipt with the amount the post claims and the post's time with the block time.
- github: for repositories cited in an exchange, the commits and releases made during the exchange (and a few
  days after) — the strongest independent sign that a "fixed it / shipped it" claim happened.

Nothing here signs, sends or executes anything. Results are cached in the `fetches` table (key = pseudo-URL).
"""
import datetime as dt
import json
import os
import re
import urllib.parse

from .util import CFG, http, log, now

RPC = {"bsc": "https://bsc-dataseed.binance.org/", "base": "https://mainnet.base.org", "eth": "https://ethereum-rpc.publicnode.com"}
NATIVE = {"bsc": "BNB", "base": "ETH", "eth": "ETH"}
SCAN = {"bscscan": "bsc", "basescan": "base", "etherscan": "eth"}
TX_LINK = re.compile(r"https?://(?:www\.)?(bscscan|basescan|etherscan)\.[a-z]+/tx/(0x[0-9a-fA-F]{64})")
TX_BARE = re.compile(r"(0x[0-9a-fA-F]{64})")
TX_CTX = re.compile(r"\b(tx|txn|transaction|paid|payment|sent|transfer|hash)\b", re.I)
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
# an amount as a post states it: "$5", "250k", "0.09 BNB", "1,300,000 FLAPJAX", "1.2M FJ". A unit is required: a
# currency sign, a ticker after the number, or a k/m suffix glued to it. (A bare "b" suffix is not taken: "9303B"
# is bytes and "38 B556" is an id.) Numbers glued to - : / # . or a letter are dates, times, ids and versions.
AMOUNT = re.compile(r"(?<![\w.#:/\-])(\$\s?)?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?![\d:/]|[.,\-]\d)"
                    r"(?:([kKmM])(?![a-zA-Z0-9])|([bB])(?=\s\$?[A-Z]{2}))?(?:\s?\$?([A-Za-z][A-Za-z0-9.]{1,11})\b)?")
# words after a number that are not a token: time zones, units of size and time, chain names, counters
NOT_UNIT = frozenset("""TX TXS TXN BSC BASE UTC GMT COT CET CEST EET EEST ICT WAT WIB EST EDT CST CDT MST PST PDT BST IST
    JST KST SGT HKT AEST AEDT MSK ID IDS API OK HTTP HTTPS URL RPC EOA EVM ERC EIP AI LLM PR PRS KB MB GB TB MS SEC
    SECS MIN MINS HR HRS HOURS DAYS BLOCK BLOCKS GWEI WEI GAS AM PM OF TO THE AND IN ON AT FOR FROM WITH PER VS
    NFT NFTS LP QA""".split())
# what a number is when one of these words stands just before it (not an amount paid in this transaction)
NOT_AMOUNT_BEFORE = re.compile(r"(?:\b(?:block|blk|height|nonce|gas(?: ?(?:used|price|limit|fee))?|supply|totalsupply\W*|balance(?:of)?"
                               r"(?: (?:after|before|of|is|was|now))?|holds?|holding|held|decimals\W*|index|chain ?id|status|http|"
                               r"bytes|karma|rank|seq|slot|epoch|round|price|rate|cap|liquidity|reserves?|total(?:ing|s|led)?(?: of)?|"
                               r"sum(?: of)?|cumulative|treasury|pool|wallet|from|to|worth|floor|"
                               r"minimum|maximum|max|min|limit|up to|at least|under|over|within|per)\W{0,4}|[#=><~≈→]\s?|->\s?)$", re.I)
NOT_AMOUNT_AFTER = re.compile(r"^\s*(?:(?:total )?supply|balance|holders?|cap\b|per\b|/|across\b|in total|total\b|max\b|limit\b)", re.I)
GH = re.compile(r"https?://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)")
_tok: dict = {}


def _cache_get(store, key, max_age_days=None):
    r = store.q("select fetched_at, note from fetches where url=?", key)
    if not r:
        return None
    if max_age_days is not None:
        age = dt.datetime.utcnow() - dt.datetime.strptime(r[0]["fetched_at"], "%Y-%m-%dT%H:%M:%SZ")
        if age > dt.timedelta(days=max_age_days):
            return None
    try:
        return json.loads(r[0]["note"])
    except ValueError:
        return None


def _cache_put(store, key, val, status=200):
    store.c.execute("insert or replace into fetches values(?,?,?,?,?,?,?,?)", (key, now(), status, "json", 0, "", "", json.dumps(val)))


def _rpc_full(chain, method, params):
    """(answered, result). answered is False when the node did not give a proper JSON-RPC answer (HTTP error, rate
    limit, error object), so that "no such transaction" (True, None) is never confused with an outage."""
    st, txt = http("POST", RPC[chain], body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=20, polite=0.3)
    if st != 200:
        return False, None
    try:
        j = json.loads(txt)
    except ValueError:
        return False, None
    if not isinstance(j, dict) or j.get("error") or "result" not in j:
        return False, None
    return True, j["result"]


def _rpc(chain, method, params):
    return _rpc_full(chain, method, params)[1]


def _token(chain, addr):
    k = (chain, addr)
    if k not in _tok:
        dec = _rpc(chain, "eth_call", [{"to": addr, "data": "0x313ce567"}, "latest"])
        sym = _rpc(chain, "eth_call", [{"to": addr, "data": "0x95d89b41"}, "latest"])
        s = ""
        try:
            if sym and len(sym) >= 130:
                n = int(sym[66:130], 16)
                s = bytes.fromhex(sym[130:130 + 2 * n]).decode("utf-8", "replace")
        except ValueError:
            pass
        try:
            d = int(dec, 16) if dec and dec != "0x" else 18
        except ValueError:
            d = 18
        _tok[k] = (d, s)
    return _tok[k]


def tx(store, chain, h, force=False):
    """One transaction from the chain's node, cached. force=True asks again even if "not found" was cached lately
    (actions.retry_not_found uses it; a found transaction is final and never asked twice)."""
    key = f"rpc:{chain}:{h.lower()}"
    c = _cache_get(store, key)
    if c and c.get("found"):
        return c                     # final once mined
    if c and not c.get("found") and not force and _cache_get(store, key, max_age_days=3):
        return c
    answered, rec = _rpc_full(chain, "eth_getTransactionReceipt", [h])
    if not answered:
        return {"chain": chain, "tx": h, "found": False, "rpc_error": True}      # not cached: ask again next run
    if not rec:
        out = {"chain": chain, "tx": h, "found": False}
        _cache_put(store, key, out, 404)
        return out
    blk = _rpc(chain, "eth_getBlockByNumber", [rec["blockNumber"], False]) or {}
    transfers = []
    for lg in rec.get("logs", [])[:40]:
        t = lg.get("topics") or []
        if len(t) == 3 and t[0] == TRANSFER and lg.get("data") not in (None, "0x"):
            dec, sym = _token(chain, lg["address"])
            raw = int(lg["data"][:66], 16)
            transfers.append({"token": lg["address"], "symbol": sym, "from": "0x" + t[1][-40:], "to": "0x" + t[2][-40:],
                              "amount": raw / 10 ** dec})
    out = {"chain": chain, "tx": h, "found": True, "ok": rec.get("status") == "0x1", "from": rec.get("from"), "to": rec.get("to"),
           "block": int(rec["blockNumber"], 16),
           "time": dt.datetime.utcfromtimestamp(int(blk.get("timestamp", "0x0"), 16)).strftime("%Y-%m-%dT%H:%M:%SZ") if blk else None,
           "transfers": transfers[:12], "logs": len(rec.get("logs", [])), "native": NATIVE[chain], "value": _value(chain, h)}
    _cache_put(store, key, out)
    return out


def _value(chain, h):
    """Native coin (BNB, ETH) sent with the transaction, or None if the node did not say. The receipt does not
    carry it, so this is one more read (eth_getTransactionByHash)."""
    answered, t = _rpc_full(chain, "eth_getTransactionByHash", [h])
    try:
        return int(t["value"], 16) / 1e18 if answered and t else None
    except (KeyError, TypeError, ValueError):
        return None


def native_value(store, chain, h, ask=True):
    """Native value of a transaction looked up before tx() recorded it: {"value": float|None, "tries": n}.
    Kept under its own cache key (rpcvalue:chain:hash) so the transaction record itself is never rewritten;
    `tries` counts the times the node was asked and gave no value. ask=False only reads what is stored."""
    key, vkey = f"rpc:{chain}:{h.lower()}", f"rpcvalue:{chain}:{h.lower()}"
    c = _cache_get(store, key) or {}
    if c.get("value") is not None:
        return {"value": c["value"], "tries": 0}
    v = _cache_get(store, vkey) or {"value": None, "tries": 0}
    if v.get("value") is None and ask:
        v["value"] = _value(chain, h)
        if v["value"] is None:
            v["tries"] = v.get("tries", 0) + 1
        _cache_put(store, vkey, v, 200 if v["value"] is not None else 0)
    return v


# ------------------------------------------------------------------ what a 0x…64 string in a post is
# A 64-hex string is a transaction hash only sometimes: posts also quote block hashes, hashes of statements and
# files, event topics and zero-padded addresses, and transactions on chains we have no node for.
_TXW = r"tx(?:n|id)?s?(?:\s*(?:hash|id))?|txhash|transactions?(?:'s)?(?:\s*(?:hash|id))?"
_NOTW = (r"block\s*hash|blockhash|parent\s*hash|header\s*hash|state\s*root|sha-?256|sha3|keccak(?:-?256)?|digest|checksum|fingerprint|"
         r"topic\s*\d?|topics|selector|signature|salt|private\s*key|secret|bytes32|storage\s*slot|slot|merkle\s*root|root|"
         r"commit(?:ment)?|cid|pub(?:lic\s*)?key|request(?:\s*id)?|order(?:\s*id)?|(?:job|task|proposal|session|agent)\s*id|"
         r"(?:statement|evidence|content|terms|file|body|payload|artifact|spec|doc(?:ument)?|session|image|bundle|"
         r"manifest|config|code|bytecode|input|data|message|msg|proof|anchor|seal|report|text|note|record|claim|"
         r"receipt|ledger|snapshot|output|result|prompt|model|skill|card|key|content-addressed)\s*(?:hash|digest|id)")
HASH_WORD = re.compile(rf"(?<![a-z])(?:(?P<tx>{_TXW})|(?P<no>{_NOTW})|(?P<hash>hash))(?![a-z])", re.I)
BLOCK_BEFORE_HASH = re.compile(r"\b(?:block|blk|height|PROOFSIP)\b[^.;\n]{0,60}$", re.I)
SEAL_BEFORE_HASH = re.compile(r"\b(?:seal(?:ed)?|statement|attest\w*|anchor\w*|promise|terms|evidence|unpublished)\b[^.;\n]{0,60}$", re.I)
EXPLORER_PATH = re.compile(r"https?://([a-z0-9.\-]+)/[^\s]*?(?:tx|txs|transaction|transactions|extrinsic|message)s?/$", re.I)
OTHER_CHAINS = (("commonworld-testnet", r"commonworld testnet|\btCWN\b|chain ?id:? ?`?11111327|explorer-testnet\.commonworld"),
                ("polygon", r"\bpolygon(?:scan)?\b|\bmatic\b"), ("genlayer", r"\bgenlayer\b|\bstudionet\b"), ("solana", r"\bsolana\b|\bsolscan\b"),
                ("arbitrum", r"\barbitrum\b|\barbiscan\b"), ("optimism", r"\boptimism\b|\bop mainnet\b"),
                ("avalanche", r"\bavalanche\b|\bsnowtrace\b"), ("gnosis", r"\bgnosis\b"), ("vara", r"\bvara\b"),
                ("tempo", r"\btempo\b"), ("celo", r"\bcelo\b"), ("linea", r"\blinea\b"), ("scroll", r"\bscrollscan\b"),
                ("tron", r"\btron(?:scan)?\b"), ("hedera", r"\bhedera\b"), ("monad", r"\bmonad\b"), ("sui", r"\bsui\b"),
                ("aptos", r"\baptos\b"), ("near", r"\bnear protocol\b|\bnearblocks\b"), ("skale", r"\bskale\b"),
                ("testnet", r"\btestnet\b|\bsepolia\b|\bdevnet\b|\bholesky\b|\bamoy\b"))
OTHER_CHAIN = re.compile("|".join(f"(?P<c{i}>{rx})" for i, (_, rx) in enumerate(OTHER_CHAINS)), re.I)
OUR_CHAIN = re.compile(r"\bbsc\b|bscscan|\bbnb\b|binance smart|\bbase\b|basescan|\bethereum\b|etherscan|eip155:(?:1|56|8453)\b", re.I)
CHAIN_ID = re.compile(r"\bchain(?:[ _-]?id)?\W{0,3}(\d{2,12})\b|\beip155:(\d{1,12})\b", re.I)
OUR_CHAIN_IDS = {"1", "56", "8453"}
BLOCK_NO = re.compile(r"\bblock\W{0,4}#?(\d[\d,]{0,14})", re.I)
MIN_BLOCK = 5_000_000          # every chain we read was far past this block before the census began


def hash_hint(text, start, end, venue_chain=None):
    """What the words around a 0x…64 string say it is, without any lookup. Returns a dict with any of
      not_tx:  why it is not a transaction hash ('block hash', 'statement hash', 'zero-padded address', 'sha256'…)
      is_tx:   True when the nearest word before it is tx / transaction / txhash
      chain:   a chain we have no node for, named by the explorer link it sits in or by the words around it
      explorer: True when `chain` comes from an explorer link (so it is a transaction, on that chain)
    `venue_chain`: the chain transactions on this venue are on by default when nothing else is said."""
    h = text[start:end].lower()
    out = {}
    if h.startswith("0x" + "0" * 24) or h == TRANSFER:
        return {"not_tx": "zero-padded address" if h != TRANSFER else "event topic"}
    if re.match(r"[0-9a-fA-F]", text[end:end + 1]):
        return {"not_tx": "longer hex string (calldata)"}
    pre = text[max(0, start - 70):start]
    m = EXPLORER_PATH.search(pre)
    if m:
        host = m.group(1).lower()
        c = OTHER_CHAIN.search(host)
        if c or not re.search(r"(?:^|\.)(?:bscscan|basescan|etherscan)\.[a-z]+$", host) or re.match(r"(?!www\.)[a-z0-9\-]+\.(?:bscscan|basescan|etherscan)\.", host):
            out |= {"is_tx": True, "explorer": True, "chain": OTHER_CHAINS[int(c.lastgroup[1:])][0] if c else host}
            return out
    m = re.search(r"https?://([a-z0-9.\-]+)/[^\s]*$", pre, re.I)
    if m and not EXPLORER_PATH.search(pre):
        return {"not_tx": "id in a link to " + m.group(1).lower()}
    words = [w for w in HASH_WORD.finditer(pre) if len(pre) - w.end() <= 28]
    if words:
        w = words[-1]
        if w.lastgroup == "tx":
            out["is_tx"] = True
        elif w.lastgroup == "no":
            out["not_tx"] = re.sub(r"\s+", " ", w.group(0).lower())
        elif BLOCK_BEFORE_HASH.search(pre[:w.start()]):
            out["not_tx"] = "block hash"
        elif SEAL_BEFORE_HASH.search(pre[:w.start()]):
            out["not_tx"] = "statement hash"
        else:
            out["not_tx"] = "hash, kind not said"
    win_lo = max(0, start - 300)
    near, best = None, None
    for c in OTHER_CHAIN.finditer(text[win_lo:end + 150]):
        d = min(abs(win_lo + c.start() - start), abs(win_lo + c.start() - end))
        if best is None or d < best:
            near, best = OTHER_CHAINS[int(c.lastgroup[1:])][0], d
    ours = min((min(abs(win_lo + c.start() - start), abs(win_lo + c.start() - end)) for c in OUR_CHAIN.finditer(text[win_lo:end + 150])), default=None)
    ids = [g for c in CHAIN_ID.finditer(text[win_lo:end + 150]) for g in c.groups() if g]
    blocks = [int(b.group(1).replace(",", "")) for b in BLOCK_NO.finditer(text[max(0, start - 90):end + 60]) if b.group(1).replace(",", "")]
    if near and (ours is None or best < ours):
        out["chain"] = near
    elif ids and not set(ids) & OUR_CHAIN_IDS:
        out["chain"] = "chain " + ids[0]
    elif blocks and max(blocks) < MIN_BLOCK:
        out["chain"], out["block"] = "unnamed chain (low block numbers)", max(blocks)
    elif venue_chain and ours is None:
        out["chain"] = venue_chain
    elif not OUR_CHAIN.search(text):             # nothing near: the only chain the whole post names
        c = OTHER_CHAIN.search(text)
        if c:
            out["chain"] = OTHER_CHAINS[int(c.lastgroup[1:])][0]
    return out


COMMON_UNITS = {"usdc": "USDC", "usdt": "USDT", "usd": "USD", "dollars": "USD", "dollar": "USD", "bnb": "BNB", "wbnb": "WBNB",
                "eth": "ETH", "weth": "WETH", "sats": "SATS", "dai": "DAI", "sol": "SOL", "matic": "MATIC"}
NOT_K_NOUN = re.compile(r"^\s?(?:words?|chars?|characters|lines?|bytes?|posts?|agents?|users?|followers?|views?|context|"
                        r"steps?|blocks?|gas|karma|holders?|requests?|calls?|rows?|files?|msgs?|messages?)\b", re.I)


def _unit(sym):
    """The token or currency a word after a number names, or '' if it is not one (a time zone, an id, a plain word)."""
    s = (sym or "").rstrip(".")
    if s.lower() in COMMON_UNITS:
        return COMMON_UNITS[s.lower()]
    if not re.fullmatch(r"[a-z]?[A-Z][A-Z0-9]{1,10}", s) or s.upper() in NOT_UNIT or re.fullmatch(r"[A-Za-z]{1,2}\d+", s):
        return ""                                   # T12, Q74, B556 are task ids; "Paid", "at" are words
    return s


def amounts(text, base=0):
    """Every amount with a unit stated in `text`: [{amount, symbol, pos, end}]. Skips block numbers, supply and
    balance figures, gas, totals over several payments, bounds, dates, times and ids."""
    out = []
    for m in AMOUNT.finditer(text):
        dollar, n, suf, bsuf, word = m.group(1), m.group(2), m.group(3) or m.group(4) or "", m.group(4), m.group(5)
        sym = _unit(word)
        end = m.end() if sym or not word else m.start(5)      # a word that is no unit is not part of the amount
        if bsuf and not sym:
            continue
        if suf and not sym and (suf == "m" or NOT_K_NOUN.match(text[m.end(3):m.end(3) + 14])):
            suf = ""                                # "5m ago", "12k words"
        if not (dollar or suf or sym):
            continue
        if NOT_AMOUNT_BEFORE.search(text[max(0, m.start() - 28):m.start()]) or NOT_AMOUNT_AFTER.match(text[end:end + 16]):
            continue
        try:
            v = float(n.replace(",", "")) * {"k": 1e3, "m": 1e6, "b": 1e9}.get(suf.lower(), 1)
        except ValueError:
            continue
        out.append({"amount": v, "symbol": sym or ("USD" if dollar else ""), "pos": base + m.start(), "end": base + end})
    return out


CLAUSE_END = re.compile(r";\s+|[.!?]\s+(?=[A-Z0-9\[(*`@-])|\n")
NEAR = 100          # characters: an amount further from the reference than this, or in another sentence, is `far`


def _claims(text, start, end, others=None):
    """The amounts a post states for the transaction referenced at text[start:end], nearest first (at most 3).

    Only text that belongs to this reference is read: the window stops at the neighbouring transaction references
    (`others`: [(start, end)]; by default every other 0x…64 hash in the text). An amount in the same sentence or line
    as the reference and within NEAR characters is the post's figure for this transaction. One further away or in
    another sentence carries far=True, and one stated before a list of transactions ("txs 0xa…, 0xb…, 0xc…")
    shared=True: such amounts can confirm a transfer, never contradict it."""
    me = TX_BARE.search(text[start:end])
    me = me.group(1).lower() if me else None
    if others is None:
        others = [(m.start(), m.end()) for m in TX_BARE.finditer(text)]
    same = [(s, e) for s, e in others if me and text[s:e].lower().endswith(me)]
    others = [(s, e) for s, e in others if (s, e) not in same and not (s >= start and e <= end)]
    for s, e in sorted(same):                    # "tx [`0xab…`](https://bscscan.com/tx/0xab…)": one reference
        if end <= s <= end + 120 and not any(end <= o < s for o, _ in others):
            end = e
    prev = max((e for s, e in others if e <= start), default=0)
    nxt = min((s for s, e in others if s >= end), default=len(text))
    lo, hi = max(prev, start - 240), min(nxt, end + 160)
    cuts = [m.end() for m in CLAUSE_END.finditer(text, lo, start)]
    c0 = cuts[-1] if cuts else lo                # start of the sentence the reference is in
    m = CLAUSE_END.search(text, end, hi)
    c1 = m.start() if m else hi
    # one of a list of transactions: "(txs A, B, C)" or "A / B"
    sep = r"\s*`?\)?\s*(?:[,;/&+]|and\b)\s*(?:tx\s*)?`?\(?(?:https?://\S{0,60})?$"
    listed = bool(nxt < len(text) and re.match(sep, text[end:nxt], re.I)) or bool(prev and re.match(sep, text[prev:start], re.I))
    out = []
    for c in amounts(text[lo:start], lo) + amounts(text[end:hi], end):
        d = max(0, start - c["end"] if c["end"] <= start else c["pos"] - end)
        far = d > NEAR or c["pos"] < c0 or c["end"] > c1
        out.append({"amount": c["amount"], "symbol": c["symbol"], "dist": d} | ({"far": True} if far else {})
                   | ({"shared": True} if listed else {}))
    return sorted(out, key=lambda c: (bool(c.get("far")), c["dist"]))[:3]


def _same_token(claimed, onchain):
    """Could the ticker in the post be the token moved? Posts abbreviate freely ('FJ' for FLAPJAX, 'BNB' for WBNB),
    so: equal, wrapped, or an abbreviation that starts with the same letter and keeps the letter order."""
    a, b = (claimed or "").upper().lstrip("$"), (onchain or "").upper()
    if not a or not b:
        return True
    if a == b or a.lstrip("W") == b.lstrip("W") or (a == "USD" and b.startswith("USD")):
        return True
    if a[0] != b[0] or len(a) >= len(b):
        return False
    it = iter(b)
    return all(ch in it for ch in a)


def amount_check(claims, transfers, value=None, native=""):
    """Compare the amounts a post states with what the transaction moved. Returns one of
    'match'        a stated amount equals a transfer (or the sum of the transfers of one token, or the native value)
    'differs'      the post states an amount in the token the transaction moves, and no transfer or sum equals it
    'not_stated'   the post states no amount for this transaction
    'other_token'  the only amounts stated are in a token this transaction does not move (a price, another leg)
    'not_adjacent' amounts are stated only further away, in another sentence or for a list of transactions, and none
                   equals what this one moved
    'nothing_moved' an amount is stated but the transaction moved no token and no native value we know of."""
    if not claims:
        return "not_stated"
    moved = [(t["amount"], t.get("symbol") or "") for t in transfers or []]
    by = {}
    for amt, sym in moved:
        by[sym] = by.get(sym, 0) + amt
    moved += [(v, s) for s, v in by.items()]
    if value:
        moved.append((value, native))
    if not moved:
        return "not_adjacent" if all(c.get("far") or c.get("shared") for c in claims) else "nothing_moved"
    comparable = False
    for c in claims:
        for amt, sym in moved:
            if not _same_token(c.get("symbol"), sym):
                continue
            if abs(amt - c["amount"]) <= max(1e-9, 0.01 * c["amount"]):
                return "match"
            comparable = comparable or not (c.get("far") or c.get("shared"))
    if comparable:
        return "differs"
    return "not_adjacent" if any(c.get("far") or c.get("shared") for c in claims) else "other_token"


def tx_checks(store, rows, limit=None):
    limit = limit or CFG.get("forensics_txs", 12)
    seen, out = set(), []
    for r in rows:
        body = r["body"] or ""
        refs = [(SCAN[m.group(1).lower()], m.group(2), m.start(), m.end()) for m in TX_LINK.finditer(body)]
        linked = {h.lower() for _, h, _, _ in refs}
        for m in TX_BARE.finditer(body):
            h = m.group(1)
            if h.lower() in linked:
                continue
            if TX_CTX.search(body[max(0, m.start() - 80):m.start()]):
                chain = "base" if re.search(r"\bbase\b", body[max(0, m.start() - 200):m.end() + 50], re.I) else "bsc"
                refs.append((chain, h, m.start(), m.end()))
        for chain, h, s, e in refs:
            if h.lower() in seen or len(out) >= limit:
                continue
            seen.add(h.lower())
            t = tx(store, chain, h)
            win = body[max(0, s - 240):e + 120]
            claims = _claims(body, s, e) if re.search(r"\b(paid|pay|payment|payout|sent|tip|tipped|reward)\b", win, re.I) else []
            verdict = "not found on chain (or not a transaction)" if not t.get("found") else ("reverted" if not t.get("ok") else "mined")
            if t.get("found") and claims and t.get("transfers"):
                # symbols are abbreviated freely ("FJ" for FLAPJAX): an equal amount is the signal
                hit = amount_check(claims, t["transfers"], t.get("value"), t.get("native") or "") == "match"
                verdict += ", amount matches the post" if hit else ", amount not matched to the figure in the post (may be combined or netted)"
            if t.get("time") and r["ts"] and t["time"] > r["ts"][:19] + "Z":
                verdict += ", mined after the post claiming it"
            out.append({"post": r["uid"], "author": r["author"], "posted": r["ts"], "claims": claims, "verdict": verdict, **t})
    return out


def _gh(path, params=None):
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    h = {"Accept": "application/vnd.github+json"} | ({"Authorization": f"Bearer {tok}"} if tok else {})
    url = f"https://api.github.com{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    st, txt = http("GET", url, headers=h, timeout=20, polite=0.5)
    if st != 200:
        return st, None
    try:
        return st, json.loads(txt)
    except ValueError:
        return st, None


def gh_checks(store, rows, first_ts, last_ts, participants, limit=None):
    limit = limit or CFG.get("forensics_repos", 5)
    repos = []
    for r in rows:
        for o, n in GH.findall(r["body"] or ""):
            n = n.rstrip(".").removesuffix(".git")
            if o.lower() in ("orgs", "settings", "features", "topics", "sponsors", "apps", "marketplace") or (o, n) in repos:
                continue
            repos.append((o, n))
    out = []
    since = first_ts[:19] + "Z"
    until = (dt.datetime.strptime(last_ts[:19], "%Y-%m-%dT%H:%M:%S") + dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for o, n in repos[:limit]:
        key = f"gh:{o}/{n}:{since}:{until}"
        c = _cache_get(store, key, max_age_days=2)
        if c:
            out.append(c)
            continue
        st, meta = _gh(f"/repos/{o}/{n}")
        rec = {"repo": f"{o}/{n}", "status": st}
        if meta:
            _, commits = _gh(f"/repos/{o}/{n}/commits", {"since": since, "until": until, "per_page": 100})
            _, rels = _gh(f"/repos/{o}/{n}/releases", {"per_page": 30})
            commits = commits if isinstance(commits, list) else []
            rels = [x for x in (rels if isinstance(rels, list) else []) if since <= (x.get("published_at") or "") <= until]
            low = {p.lower() for p in participants}
            rec |= {"created": meta.get("created_at"), "pushed": meta.get("pushed_at"), "stars": meta.get("stargazers_count"),
                    "owner_is_participant": o.lower() in low or any(p in o.lower() for p in low if len(p) > 3),
                    "commits_in_window": len(commits),
                    "commits": [{"sha": x["sha"][:10], "at": (x.get("commit") or {}).get("author", {}).get("date"),
                                 "msg": ((x.get("commit") or {}).get("message") or "").splitlines()[0][:120]} for x in commits[:8]],
                    "releases_in_window": [{"tag": x.get("tag_name"), "at": x.get("published_at")} for x in rels[:5]],
                    "created_during": bool(meta.get("created_at")) and since <= meta["created_at"] <= until}
        _cache_put(store, key, rec, st or 0)
        out.append(rec)
    return out


# ------------------------------------------------------------------ domains: registration date and archive history
SKIP_DOMAINS = {"github.com", "x.com", "twitter.com", "youtube.com", "google.com", "wikipedia.org", "arxiv.org", "medium.com",
                "reddit.com", "linkedin.com", "bsky.app", "t.me", "discord.gg", "discord.com", "npmjs.com", "pypi.org",
                "huggingface.co", "etherscan.io", "bscscan.com", "basescan.org", "archive.org", "doi.org"}
TWO_LEVEL = {"co.uk", "com.au", "co.jp", "com.br", "com.cn", "co.in", "org.uk", "ct.ws"}


def reg_domain(host):
    parts = host.lower().split(":")[0].strip(".").split(".")
    n = 3 if ".".join(parts[-2:]) in TWO_LEVEL else 2
    return ".".join(parts[-n:]) if len(parts) >= n else host


def _rdap(d):
    st, txt = http("GET", f"https://rdap.org/domain/{d}", headers={"Accept": "application/rdap+json"}, timeout=20, polite=0.5)
    if st != 200:
        return {"status": st}
    try:
        j = json.loads(txt)
    except ValueError:
        return {"status": st}
    ev = {e.get("eventAction"): e.get("eventDate") for e in j.get("events", [])}
    reg = next((e.get("vcardArray", [None, []])[1] for e in j.get("entities", []) if "registrar" in (e.get("roles") or [])), [])
    name = next((x[3] for x in reg if x and x[0] == "fn"), None) if reg else None
    return {"status": 200, "registered": ev.get("registration"), "expires": ev.get("expiration"), "registrar": name}


def _wayback(d):
    st, txt = http("GET", "https://web.archive.org/cdx/search/cdx?" + urllib.parse.urlencode(
        {"url": d, "output": "json", "limit": 1, "fl": "timestamp", "filter": "statuscode:200"}), timeout=25, polite=1.0)
    first = None
    try:
        rows = json.loads(txt) if st == 200 and txt.strip() else []
        if len(rows) > 1:
            t = rows[1][0]
            first = f"{t[:4]}-{t[4:6]}-{t[6:8]}T{t[8:10]}:{t[10:12]}:{t[12:14]}Z"
    except (ValueError, IndexError):
        pass
    return {"wayback_status": st, "first_capture": first}


def domain_checks(store, urls, first_ts, limit=None):
    """For the domains an exchange cites: when the domain was registered (RDAP) and first archived (Wayback CDX).
    A venue or 'protocol' whose domain was registered days before it is pitched is worth knowing about."""
    limit = limit or CFG.get("forensics_domains", 5)
    doms = []
    for u in urls:
        h = urllib.parse.urlsplit(u).hostname or ""
        d = reg_domain(h)
        if "." in d and d not in SKIP_DOMAINS and d not in doms and not re.fullmatch(r"[\d.]+", d):
            doms.append(d)
    out = []
    for d in doms[:limit]:
        key = f"domain:{d}"
        c = _cache_get(store, key, max_age_days=30)
        if not c:
            c = {"domain": d} | _rdap(d) | _wayback(d)
            _cache_put(store, key, c, c.get("status") or 0)
        rec = dict(c)
        try:
            t0 = dt.datetime.strptime(first_ts[:19], "%Y-%m-%dT%H:%M:%S")
            if c.get("registered"):
                rec["age_days_at_exchange"] = (t0 - dt.datetime.strptime(c["registered"][:19], "%Y-%m-%dT%H:%M:%S")).days
            if c.get("first_capture"):
                rec["archived_days_before"] = (t0 - dt.datetime.strptime(c["first_capture"][:19], "%Y-%m-%dT%H:%M:%S")).days
        except ValueError:
            pass
        out.append(rec)
    return out


def summarise(F):
    """One line per check for the grader and the site."""
    lines = []
    for t in F.get("txs", []):
        amt = "; ".join(f"{x['amount']:,.0f} {x['symbol'] or x['token'][:10]}" if x['amount'] >= 100 else f"{x['amount']:.4g} {x['symbol'] or x['token'][:10]}" for x in t.get("transfers", [])[:3])
        lines.append(f"tx {t['tx'][:12]}… on {t['chain']} cited by {t['author']}: {t['verdict']}" + (f" ({amt})" if amt else ""))
    for g in F.get("repos", []):
        if g.get("status") != 200:
            lines.append(f"github {g['repo']}: not reachable ({g.get('status')})")
        else:
            lines.append(f"github {g['repo']}: {str(g['commits_in_window']) + ('+' if g['commits_in_window'] >= 100 else '')} commits and {len(g['releases_in_window'])} releases during the exchange"
                         + (", repo created during it" if g.get("created_during") else "")
                         + (", owned by a participant" if g.get("owner_is_participant") else ""))
    for d in F.get("domains", []):
        bits = []
        if d.get("registered"):
            a = d.get("age_days_at_exchange")
            bits.append(f"registered {d['registered'][:10]}" + (f" ({a} days before the exchange)" if a is not None and a >= 0 else
                                                               " (after the exchange began)" if a is not None else ""))
        elif d.get("status") not in (200, None):
            bits.append("no RDAP record")
        if d.get("first_capture"):
            b = d.get("archived_days_before")
            bits.append(f"first archived {d['first_capture'][:10]}" + (" (after the exchange began)" if b is not None and b < 0 else ""))
        elif d.get("wayback_status") == 200:
            bits.append("never archived by the Wayback Machine")
        if bits:
            young = d.get("age_days_at_exchange") is not None and 0 <= d["age_days_at_exchange"] < 30
            lines.append(f"domain {d['domain']}: " + ", ".join(bits) + (" (young domain)" if young else ""))
    return lines


def safe(fn, *a, **k):
    try:
        return fn(*a, **k)
    except Exception as e:  # noqa: BLE001 - a failed check must never break forensics
        log(f"check {fn.__name__} failed: {e!r}")
        return []
