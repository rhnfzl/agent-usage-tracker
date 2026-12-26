"""The console script: answers the advice hook and the quota commands without the full CLI."""

from __future__ import annotations

import io
import sys

HOOK_LIMIT = 512 * 1024
CLIENTS = ("claude", "codex", "cursor", "pi")
_CHOICES = {"--client": CLIENTS, "--mode": ("record", "show")}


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


def _may_run_pytest(raw: bytes) -> bool:
    if not _may_name_pytest(raw):
        return False
    import json

    from .improve.advice import pytest_command
    try:
        payload = json.loads(raw)
        rows = [payload, *(payload.get("tool_calls") or [])]
        inputs = [row.get("tool_input") for row in rows if isinstance(row, dict)]
    except (AttributeError, RecursionError, TypeError, ValueError):
        return True                         # the hook itself judges every odd payload
    return any(isinstance(value, dict) and isinstance(value.get("command"), str)
               and pytest_command(value["command"]) for value in inputs)


def _run_light(argv: list[str]) -> int | None:
    """Run a command with only its own module loaded. None for help or a usage error: the full
    parser writes that text."""
    import argparse
    from contextlib import redirect_stderr, redirect_stdout

    from .errors import report_errors
    parser = argparse.ArgumentParser(prog="aut")
    sub = parser.add_subparsers(dest="cmd", required=True)
    if argv[0] == "advise":
        from .improve import advice_cli
        advice_cli.register(sub)
        run = advice_cli.run
    else:
        from . import quota_cli
        quota_cli.register(sub)
        run = quota_cli.COMMANDS[argv[0]]
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            args = parser.parse_args(argv)
    except SystemExit:
        return None
    return report_errors(lambda: run(args))


def main() -> int:
    argv = sys.argv[1:]
    light = argv[:1] in (["quota"], ["statusline"], ["delivery-notices"])
    if _valid_hook_call(argv):
        raw = sys.stdin.buffer.read(HOOK_LIMIT + 1)
        if not _may_run_pytest(raw):        # advice needs a plain pytest command
            print("{}")
            return 0
        sys.stdin = io.TextIOWrapper(io.BytesIO(raw))
        light = True
    if light and (code := _run_light(argv)) is not None:
        return code
    from .cli import main as cli_main
    return cli_main()
