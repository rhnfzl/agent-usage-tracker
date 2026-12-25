"""The console script: answers the common advice hook call without loading the CLI."""

from __future__ import annotations

import io
import sys

HOOK_LIMIT = 512 * 1024
_CHOICES = {"--client": ("claude", "codex", "cursor", "pi"), "--mode": ("record", "show")}


def _valid_hook_call(argv: list[str]) -> bool:
    """Only plain `--name value` pairs; the full parser judges every other spelling."""
    options = argv[2:]
    return (argv[:2] in (["advise", "hook"], ["advise", "claude-hook"]) and len(options) % 2 == 0
            and all(value in _CHOICES[name] if name in _CHOICES
                    else name in ("--project", "--root") and value[:1] not in ("", "-")
                    for name, value in zip(options[::2], options[1::2])))


def _may_name_pytest(raw: bytes) -> bool:
    # JSON can also spell the word with \u006x and \u007x escapes, or in UTF-16 or UTF-32 (NUL bytes).
    return any(mark in raw for mark in (b"pytest", b"\\u006", b"\\u007", b"\0"))


def main() -> int:
    if _valid_hook_call(sys.argv[1:]):
        raw = sys.stdin.buffer.read(HOOK_LIMIT + 1)
        if not _may_name_pytest(raw):       # advice needs a pytest command
            print("{}")
            return 0
        sys.stdin = io.TextIOWrapper(io.BytesIO(raw))
    from .cli import main as cli_main
    return cli_main()
