"""Hermetic tests for the redaction of secrets in local text and window titles."""

from __future__ import annotations

import time

from agent_usage_tracker.redact import PATTERNS
from agent_usage_tracker.redact import clean_text, redact, redacted_may_contain


def test_redaction_each_pattern() -> None:
    a24 = "Ab3" * 8
    samples = {
        "url_credentials": ("open https://" + "user:" + "hunter2@example.test/x", "hunter2"),
        "assignment": ("run with password=" + "S3cretValue", "S3cretValue"),
        "json_credential": ('{"accessToken": "synthetic-credential"}', "synthetic-credential"),
        "jwt": ("token eyJ" + "hbGciOi.eyJ" + "zdWIiOi.c2lnbmF0dXJl here", "c2lnbmF0dXJl"),
        "sk_key": ("key sk-" + "proj-" + a24, a24),
        "github_pat": ("github" + "_pat_" + a24 + "xyz", a24),
        "github_token": ("gh" + "p_" + a24, a24),
        "slack_token": ("xo" + "xb-" + "1234567890-abcdef", "1234567890-abcdef"),
        "aws_key": ("AK" + "IA" + "ABCDEFGHIJ234567 used", "ABCDEFGHIJ234567"),
        "email": ("mail from someone.x+tag@example.test", "someone.x+tag@example.test"),
        "long_hex": ("commit " + "0123456789abcdef" * 2 + " done", "0123456789abcdef" * 2),
        "long_base64": ("blob " + "QUJDREVGR0hJSktMTU5PUFFSU1RVVldY" + "==", "QUJDREVGR0hJSktMTU5PUFFSU1RV"),
    }
    # environment-variable and header forms of the same secrets (values synthetic)
    for text, secret in (("PGPASS" + "WORD=hunter2 psql -h db", "hunter2"),
                         ("export DB_PASS" + "WORD=hunter2", "hunter2"),
                         ("MYSQL_P" + "WD=hunter2 mysql", "hunter2"),
                         ("export GITHUB_TO" + "KEN=abc123", "abc123"),
                         ("access_to" + "ken=abcdEFGH1234", "abcdEFGH1234"),
                         ("export AWS_SECRET_ACCESS_K" + "EY=abcd/efgh", "abcd/efgh"),
                         ("Authorization: Bea" + "rer abc123def", "abc123def")):
        out = clean_text(text)
        assert secret not in out and "[redacted]" in out, (text, out)
    samples["bearer"] = ("curl -H 'Authorization: Bearer " + "zyx987'", "zyx987")
    names = {name for name, _, _ in PATTERNS}
    for name, (text, secret) in samples.items():
        out = clean_text("Fix login - " + text)
        assert secret not in out, (name, out)
        assert out.startswith("Fix login - ") and "[redacted]" in out, (name, out)
    assert names == set(samples) - {"long_hex", "long_base64"} | {"long_run"}, names
    for name, pattern, replacement in PATTERNS:
        # Exact search relies on this: a redaction only removes text and inserts the marker.
        text = "Fix login - " + samples.get(name, samples["long_hex"])[0] + " (tail)"
        out, count = pattern.subn(replacement, text)
        assert count and all(part in text for part in out.split("[redacted]")), (name, out)
    assert clean_text("A plain editor title") == "A plain editor title"
    assert len(clean_text("word " * 200)) == 300


def test_redaction_stays_fast_on_long_runs() -> None:
    # was cubic on a word run (a pasted base64 blob hung the scan) and quadratic on dotted text
    start = time.monotonic()
    for run in ("a" * 200_000, "a." * 100_000, "a-" * 100_000):
        clean_text(run)
    assert time.monotonic() - start < 10


def test_redaction_keeps_its_catches() -> None:
    assert clean_text("PGPASSWORD=hunter2 go") == "PGPASSWORD=[redacted] go"
    assert clean_text("git+ssh://me:pw@host/x") == "git+ssh://[redacted]@host/x"
    assert clean_text("mail a.b+c@d-e.co.uk.") == "mail [redacted]."
    assert clean_text("a@b.com+x@d.org") == "[redacted][redacted]"


def test_json_credential_redaction_leaves_other_values_intact() -> None:
    import json

    message = {"headers": {"Authorization": 'Basic "opaque"', "Cookie": "test-cookie"},
               "body": {"apiKey": "short opaque value", "title": "keep"}}
    assert json.loads(clean_text(json.dumps(message))) == {
        "headers": {"Authorization": "[redacted]", "Cookie": "[redacted]"},
        "body": {"apiKey": "[redacted]", "title": "keep"}}


def test_literal_free_text_skips_regexes_that_cannot_match(monkeypatch) -> None:
    from agent_usage_tracker import redact as policy

    visited = []

    class Traced:
        def __init__(self, name, pattern):
            self.name, self.pattern = name, pattern

        def sub(self, replacement, text):
            visited.append(self.name)
            return self.pattern.sub(replacement, text)

    monkeypatch.setattr(policy, "PATTERNS", tuple(
        (name, Traced(name, pattern), replacement)
        for name, pattern, replacement in PATTERNS
    ))
    assert policy.redact("ordinary cache output") == "ordinary cache output"
    assert not {"email", "url_credentials", "assignment", "jwt", "github_pat"} & set(visited)
    assert policy.redact("a.b@example.test token:secret") == "[redacted] token:[redacted]"


def test_a_quoted_secret_is_redacted_whole_even_when_it_has_spaces() -> None:
    for text, secret in (
            ('password = "correct horse battery staple" next', "horse"),
            ("password: 'correct horse battery staple' next", "horse"),
            ('export DB_PASSWORD="two words" && run', "words"),
            ('token="a \\"quoted\\" part" x', "part"),
            ("secret = 'it''s fine'", "fine")):
        out = clean_text(text)
        assert secret not in out and "[redacted]" in out, (text, out)
    assert clean_text('password: "a b" tail') == "password: [redacted] tail"
    assert clean_text("password='a b' tail") == "password=[redacted] tail"


def test_an_unterminated_quote_redacts_to_the_end_of_the_line() -> None:
    assert clean_text('password="never closed\nnext line') == "password=[redacted]\nnext line"


def test_bare_values_still_end_at_whitespace() -> None:
    assert clean_text("password=hunter2 then more words") == "password=[redacted] then more words"
    assert clean_text('password: hunter2 and "quoted" text') == (
        'password: [redacted] and "quoted" text')


def test_quoted_values_stay_fast() -> None:
    start = time.monotonic()
    for run in ('password="' * 50_000, "token='" + "a " * 100_000, 'secret="\\' * 50_000,
                'password=" ' * 50_000):
        clean_text(run)
    assert time.monotonic() - start < 10


def test_a_needle_ruled_out_before_redaction_is_never_in_the_redacted_text() -> None:
    for text in ('say password="two words" now', "at https://me:pw@host/x", '{"token": "a b", "k": 1}',
                 "\u0130stanbul stra\u00dfe a.b@example.test \ufb01n", "token=[redacted] end", ""):
        out = redact(text).casefold()
        for start in range(len(out)):
            for end in range(start + 1, len(out) + 1):
                assert redacted_may_contain(text, out[start:end]), (text, out[start:end])
    assert not redacted_may_contain("ordinary cache output", "timeout")
