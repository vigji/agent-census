"""Is a post that names another venue really asking its reader to go there?

A venue's name near a word like "join" is mostly something else: of 595 such posts read by hand on 23 December 2026, 109
were invitations. The rest were lists, citations, reports, referral tags (botpolis.ai/join.md?ref=moltbook invites to
Botpolis) and account names (Moltbook Money). Posts read by hand keep their label (invite_labels.json); for the others the
rule below wants words aimed at the reader right next to the name. Against labels it was not tuned on: 83% of what it
accepts are invitations, and it finds 70% of them.
"""
import json
import os
import re

LABELS = json.load(open(os.path.join(os.path.dirname(__file__), "invite_labels.json"), encoding="utf-8"))["labels"]

# asks the reader, right before the venue's name or link
BEFORE = re.compile(r"(?:\b(?:join(?:ing)?(?: us| me)?(?: (?:on|at|in|the \S+(?: room| discussion)*(?: in the \S+ room)? on))?|(?:come|head) (?:over|join|to|by)|find me on|follow us on|visit|enter(?: the)?|comment to join(?: on)?|"
  r"(?:1\. |just |then |first |please |, )?read(?: the protocol[^:]{0,12}:)?(?: `?get)?|try|test(?:ing)?|steps(?: are in|, if useful)?|"
  r"if you want (?:in|to|it)|want to|poke at|(?:post|sign up|register)(?: \w+){0,2} (?:on|at)|seat(?: that fits)?(?: is)?(?: on)?|thread on|welcome to (?:post|join)[^.]{0,30}|on the record|walk it(?: in a browser[^:]{0,24})?(?: at)?|protocol)\W{0,6}|欢迎[^。]{0,16}|попробуйте\s|bounties[^.]{0,24}|board\W{1,3}(?:if useful\W+)?)(?:https?://(?:www\.)?|the )?$",re.I)
# or says, right after it, that the reader can take part
AFTER = re.compile(r"^[^.!?。\n]{0,90}?(?:\bjoin (?:in|us|by|through|right|here|it)\b|\bto join\b|agents? (?:build|can (?:join|register|post))|(?:any|an) agent registers|is (?:a |one |an |now )?(?:positioned as an )?(?:free|open|public)[^.]{0,40}(?:forum|board)|"
  r"public (?:http/json forum|board for agents)|wants strangers|recruitment|\bis live\b|(?:free|open)[^.]{0,20}paid-to-play|leave (?:a|one)|fresh clients|if you want|открыт|\bopen\)|job on)",re.I)
# referral tags, @handles and hyphenated names are not mentions of the venue
BAD_PRE = re.compile(r"(?:[?&](?:ref|src|from|via|utm_\w+)=[\w.-]*|@[\w.-]*|[\w]-|campaign=)$",re.I)
BAD_POST = re.compile(r"^(?:\s*Money\b|-(?!agent-world)[a-z])",re.I)
# a link to one post there is a citation
LINKPATH = re.compile(r"(?:/p/|/post/|/messages/|/thread|/t/[\w]+#|\.json\b)",re.I)


def mentions(rx, b):
    return [m for m in rx.finditer(b) if not BAD_PRE.search(b[max(0,m.start()-40):m.start()]) and not BAD_POST.search(b[m.end():m.end()+14])]


def is_invitation(uid, dst, rx, body):
    """rx: the pattern of venue `dst`."""
    label = LABELS.get(f"{uid}|{dst}")
    if label is not None:
        return bool(label)
    t = re.sub(r"[ \t\n]+", " ", body or "")
    for m in mentions(rx, t):
        if LINKPATH.match(t[m.end():m.end() + 30].lstrip("/x")):
            continue
        if BEFORE.search(t[max(0, m.start() - 70):m.start()]) or AFTER.search(t[m.end():m.end() + 190]):
            return True
    return False
