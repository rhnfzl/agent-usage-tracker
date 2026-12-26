"""The privacy rule for local text that may leave the machine or reach a page: titles, steer text,
review snippets. Owned here because every reader needs it, whichever collectors are enabled.
"""

from __future__ import annotations

import re

_TEXT_MAX = 300

_REDACTED = "[redacted]"
# Plain words, one per spelling: redact() looks for them with str.find, the patterns are built from them.
_SECRET_WORDS = ("password", "passwd", "pwd", "secret", "token", "apikey", "api_key", "api-key",
                 "accesskey", "access_key", "access-key")
_HEADER_WORDS = (*_SECRET_WORDS, "authorization", "cookie")
_LOCAL_MAX = 64     # the longest local part an address can have
_EMAIL_DOMAIN = re.compile(r"@[\w-]+\.[\w.-]*[\w-]")
# (name, pattern, replacement). Order matters: URL credentials before emails, specific before
# the generic long run.
PATTERNS = (
    # These read every word of a pasted log, so no pattern may rescan a long run from each of its
    # characters. Anchored on "://": matching the scheme too was quadratic on dotted text.
    ("url_credentials", re.compile(r"://[^\s/@:]+:[^\s/@]+@"), "://" + _REDACTED + "@"),
    # no leading \b: env names (PGPASSWORD=, DB_PASSWORD=, GITHUB_TOKEN=) carry a prefix, and it
    # stays in the text untouched, so matching it too (cubic on a word run) would add nothing
    # A quoted value is taken whole, spaces included (an unterminated one runs to the end of the
    # line); a bare value ends at whitespace. Each alternative starts on its own character, so a
    # run of quotes or backslashes is never rescanned.
    ("assignment", re.compile("(" + "|".join(_SECRET_WORDS) + ")"
                              r"""(\s*[=:]\s*)(?:"(?:[^"\\\n]|\\.)*"?"""
                              r"""|'(?:[^'\\\n]|\\.|'')*'?|\S+)""", re.I),
     r"\1\2" + _REDACTED),
    ("json_credential", re.compile(
        "((?:" + "|".join(_HEADER_WORDS) + ")"
        r'"\s*:\s*)"(?:[^"\\]|\\.)*"', re.I), r'\1"' + _REDACTED + '"'),
    ("bearer", re.compile(r"\b(bearer\s+)\S+", re.I), r"\1" + _REDACTED),
    # One try for each run, from its first "eyJ": they all need the same dot at the end of the run,
    # so trying each of them was quadratic. Group 1 is what stands before the token in the run.
    ("jwt", re.compile(r"(?<![\w-])((?>[\w-]*?\b(?=eyJ)))eyJ[\w-]+\.[\w-]+\.[\w-]+"),
     r"\1" + _REDACTED),
    ("sk_key", re.compile(r"\bsk-[\w-]{16,}"), _REDACTED),
    ("github_pat", re.compile(r"\bgithub_pat_\w{20,}"), _REDACTED),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), _REDACTED),
    ("slack_token", re.compile(r"\bxox[abprs]-[\w-]{10,}"), _REDACTED),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), _REDACTED),
    # bounded, so a run with no @ is never rescanned in full
    ("email", re.compile(r"[\w.+-]{1,%d}" % _LOCAL_MAX + _EMAIL_DOMAIN.pattern), _REDACTED),
    # long hex and base64 runs; also takes long slugs and paths, which is the safe side
    ("long_run", re.compile(r"[A-Za-z0-9+/_=-]{32,}"), _REDACTED),
)


# Each listed regex needs at least one of these literals to match.
_REQUIRED_LITERALS = {
    "url_credentials": ("://",),
    "assignment": ("=", ":"),
    "json_credential": ('"',),
    "jwt": ("eyJ",),
    "sk_key": ("sk-",),
    "github_pat": ("github_pat_",),
    "github_token": ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"),
    "slack_token": ("xox",),
    "aws_key": ("AKIA", "ASIA"),
    "email": ("@",),
}


# Each listed regex can only match where one of these words starts, in any case.
_START_WORDS = {
    "assignment": _SECRET_WORDS,
    "json_credential": _HEADER_WORDS,
    "bearer": ("bearer",),
}


def _sub_words(words: tuple[str, ...], pattern: re.Pattern[str], repl: str, text: str) -> str:
    """pattern.sub(repl, text), tried only where one of the words starts."""
    # re.IGNORECASE takes these three for i, i and s, but str.lower() does not. Each character
    # stays one character, so an offset in lower is the same offset in text.
    lower = text.replace("\u0130", "i").replace("\u0131", "i").replace("\u017f", "s").lower()
    starts = []
    for word in words:
        at = lower.find(word)
        while at >= 0:
            starts.append(at)
            at = lower.find(word, at + 1)
    out, done = [], 0
    for start in sorted(starts):
        if start >= done and (match := pattern.match(text, start)):
            # not match.expand(): Python 3.11 parses the template again on each call
            out += [text[done:start], pattern.sub(repl, match[0], count=1)]
            done = match.end()
    return "".join(out) + text[done:]


def _sub_emails(pattern: re.Pattern[str], repl: str, text: str) -> str:
    """pattern.sub(repl, text), tried only just before an "@" with a domain after it."""
    out, done = [], 0
    for domain in _EMAIL_DOMAIN.finditer(text):
        if match := pattern.search(text, max(done, domain.start() - _LOCAL_MAX), domain.end()):
            out += [text[done:match.start()], repl]
            done = match.end()
    return "".join(out) + text[done:]


def redact(text: str) -> str:
    """The redaction alone."""
    for name, pattern, repl in PATTERNS:
        if (literals := _REQUIRED_LITERALS.get(name)) and all(part not in text for part in literals):
            continue
        if words := _START_WORDS.get(name):
            text = _sub_words(words, pattern, repl, text)
        elif name == "email":
            text = _sub_emails(pattern, repl, text)
        else:
            text = pattern.sub(repl, text)
    return text


def redacted_may_contain(text: str, needle: str) -> bool:
    """False only when the case-folded redact(text) cannot contain the case-folded needle.

    Redaction removes text and inserts nothing but _REDACTED, so a needle that is not in the
    original must lie inside that marker or cross one of its brackets.
    """
    return (needle in text.casefold() or needle in _REDACTED
            or _REDACTED[0] in needle or _REDACTED[-1] in needle)


def clean_text(text: str) -> str:
    """Redacted, then cut to 300 characters."""
    return redact(text)[:_TEXT_MAX]
