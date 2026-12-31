"""Guest-facing wording: no "free", "comp" or "complimentary" (Tom, Dec 31 2026 11:01/11:03 AM Arizona).

Same idea as the website copy: reword naturally, keep times and door instructions.
Applied to Playmaker and GuestlistGo emails alike, at render time, so venue terms
read from the night-rules files are reworded without editing those shared files.
"""
import re

BANNED_RE = re.compile(r"(?i)\bfree\b|\bcomps?\b|\bcomplimentary\b")

_URL_RE = re.compile(r"(?:https?://|mailto:)[^\s\"'<>]+|\b[\w.+-]+@[\w-]+\.[\w.]+", re.I)
_TOKEN = "\x00URL{}\x00"

# (pattern, replacement) applied in order, case-insensitive.
_G = r"(ladies|males|guys|gentlemen|men|women|girls|everyone|guys and girls)"
_RULES = [
    # referral lines
    (r"\bon the list for free, just like you", "on the list, just like you"),
    (r"it's free and it's our guest list", "it's our guest list"),
    (r"it\u2019s free and it\u2019s our guest list", "it\u2019s our guest list"),
    (r"\bfor free\b(?!\s+(?:entry|admission))", ""),
    # drinks
    (r"\b(?:free|complimentary)\s+(champagne|drinks?)\b", r"\1"),
    (r"\b(\d+)\s+free\s+(drinks?)", r"\1 \2"),
    # labels like "Ladies Free: until 12am"
    (r"\b" + _G + r"\s+free\s*:", r"\1: no cover"),
    # "Ladies free until 12 AM" -> "Ladies: no cover until 12 AM"
    (r"\b" + _G + r"\s+free\s+(until|before|till|til)\b", r"\1: no cover \2"),
    (r"\b" + _G + r"\s+free\s+entry\b", r"\1: no-cover entry"),
    # "free entry" / "free admission" / "free guest list"
    (r"\bfor free[\s-]+entry\b", "for entry with no cover"),
    (r"\bfree[\s-]+entry\b", "no-cover entry"),
    (r"\bfree[\s-]+admission\b", "no-cover admission"),
    (r"\bfree guest list admission\b", "no-cover guest list admission"),
    (r"\bfree guest list\b", "guest list"),
    (r"\bfree (pass|passes)\b", r"\1"),
    # "free until / before / with / ("
    (r"\b(ratio)\s+free\s+(until|before)\b", r"\1: no cover \2"),
    (r"\bfree\s+(until|before|till|til|with|after|from|to)\b", r"no cover \1"),
    (r"\b(ratio)\s+free\s*\(", r"\1: no cover ("),
    (r"\b(ratio)\s+free\b", r"\1: no cover"),
    (r"\bfree\s+(\d)", r"no cover \1"),
    # comp
    (r"\bcomplimentary\s+(admission|entry)\b", r"no-cover \1"),
    (r"\bcomplimentary\b", "no cover"),
    (r"\bcomps\b", "no cover"),
    (r"\bcomp\b(?=\s+open bar)", "no cover +"),
    (r"\bcomp\b", "no cover"),
    # leftovers
    (r"\ball free\b", "no cover for all"),
    (r"\bfree\b", "no cover"),
]
_COMPILED = [(re.compile(p, re.I), r) for p, r in _RULES]


def _fix_caps(src, rep):
    """Keep ALL-CAPS styling: 'FREE until 3 AM' -> 'NO COVER until 3 AM'."""
    def sub(m):
        word = m.group(0)
        out = m.expand(rep) if isinstance(rep, str) else rep(m)
        if word.isupper() and sum(c.isalpha() for c in word) > 1:
            out = out.upper()
        return out
    return sub


def reword(text):
    """Return text with free/comp/complimentary reworded. URLs are left alone."""
    if not text or not isinstance(text, str) or not BANNED_RE.search(text):
        return text
    urls = []

    def grab(m):
        urls.append(m.group(0))
        return _TOKEN.format(len(urls) - 1)

    s = _URL_RE.sub(grab, text)
    for rx, rep in _COMPILED:
        s = rx.sub(_fix_caps(rx, rep), s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    # A removed/lowercased leading word at the start of a line, sentence or block keeps its capital.
    s = re.sub(r"(^|[.!?]\s+|>\s*|;|&#\d+;\s*|&nbsp;\s*|\n\s*)(champagne|guest list|no cover|no-cover|drinks?)\b",
               lambda m: m.group(1) + m.group(2)[0].upper() + m.group(2)[1:], s)
    s = s.replace(" ,", ",")
    for i, u in enumerate(urls):
        s = s.replace(_TOKEN.format(i), u)
    return s


def reword_payload(payload):
    """Reword subject, text and html of an email payload dict (in place copy)."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    for k in ("subject", "text", "html"):
        if isinstance(out.get(k), str):
            out[k] = reword(out[k])
    if "dedupe_query" in out and isinstance(out.get("subject"), str) and isinstance(payload.get("subject"), str) \
            and out["subject"] != payload["subject"]:
        out["dedupe_query"] = out["dedupe_query"].replace(payload["subject"], out["subject"])
    return out
