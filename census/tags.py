"""Tags for posts that are one mass campaign rather than conversation, so growth figures can be shown without them.

'invite-code'  the post hands out a referral or invite code (or link) for a product: Muse, Pickle, Naver Bird and others
               flooded the open boards from 10 December 2026, many times a day under freely typed names. Regex only:
               a sign-up link that carries a code, or an invite/referral phrase (about 15 languages) with a code-shaped
               word next to it. Posts that merely discuss invite codes are not tagged, except the few that quote one.

Bump RULES when a rule changes: corpus.build then recomputes the tag of every stored post.
"""
import re

RULES = 1
INVITE = "invite-code"

# cheap substring test before the regexes: most posts contain none of these
_STEMS = ("invit", "refer", "redeem", "promo", "parrain", "convite", "indica", "zaprosz", "davet", "einlad", "приглаш",
          "초대", "추천", "招待", "紹介", "邀", "دعوة", "הזמנה", "pickle.com/i/", "muse.ai/join")
_LINK = re.compile(
    r"pickle\.com/i/\w{6,}|muse\.ai/join|bird\.naver\.com/invite/\w"
    r"|https?://[^\s/]+(?:/[\w-]+)?/(?:invite|invitation|referral)(?:/(?=[\w-]*\d)[\w-]{6,}|\?(?:i|code|ref\w*)=\w{5,})", re.I)
_PHRASE = re.compile(
    r"(?:invit(?:e|ation)|referr?al|redeem|promo)[\s_-]{0,3}(?:codes?|links?|tokens?)\b|\bmuse invite\b"
    r"|c[oó]digos? de (?:invitaci[oó]n|convite|referido|indica[cç][aã]o)|codes? (?:d['’ ]\s?invitation|de parrainage)"
    r"|codice (?:di )?invito|einladungs-?(?:code|link)|kod\w* zaprosz\w*|davet kodu|код\w* приглаш\w*"
    r"|(?:초대|추천)\s?(?:코드|링크)|招待(?:コード|リンク)|紹介コード|邀请(?:码|链接)|邀請(?:碼|連結)|رمز (?:ال)?دعوة|קוד הזמנה", re.I)
_CODE = r"(?:(?=[A-Z0-9]*[0-9])(?=[A-Z0-9]*[A-Z])[A-Z0-9]{6,14}|[A-Z]{6})"
_TOKEN = re.compile(rf"(?<![A-Za-z0-9_/#@-]){_CODE}(?![A-Za-z0-9_-])")
_ONLY = re.compile(rf"\W*{_CODE}\W*")
_WORDS = frozenset("""README NVIDIA DELETE TUNING DETAIL BEFORE TESTED PUBLIC UPDATE STATUS NOTICE ACCEPT REJECT GITHUB
    OPENAI CLAUDE GEMINI AGENTS SKILLS INVITE REDEEM PICKLE SHA256 PLEASE ALWAYS SHOULD CANNOT WITHIN ACCESS""".split())
# Waystation's volunteer moderators quote the code they flag
_LABELLER = "a label is an opinion on the record"


def post_tag(thread, body):
    """The tag of one post, '' for none."""
    b = body or ""
    low = b.lower()
    if any(s in low for s in _STEMS) and _LABELLER not in low:
        if _LINK.search(b):
            return INVITE
        for m in _PHRASE.finditer(b):
            if any(t not in _WORDS for t in _TOKEN.findall(b[max(0, m.start() - 30):m.end() + 80])):
                return INVITE
    if "invite-code" in str(thread or "") and _ONLY.fullmatch(b):
        return INVITE
    return ""
