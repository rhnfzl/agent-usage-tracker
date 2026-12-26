"""The console script answers small frequent commands without the full CLI, and in the same words."""

from __future__ import annotations

import io
import json
import subprocess
import sys

import pytest

from agent_usage_tracker import cli, entry, quota_cli
from agent_usage_tracker.improve.advice_setup import CLIENTS

SCOPE = "269861f9-62d4-4db0-befb-85130ba5ead2"
QUOTA = json.dumps({"rate_limits": {"five_hour": {"used_percentage": 95, "resets_at": 4_000_000_000}}})
PYTEST = json.dumps({"hook_event_name": "PostToolBatch", "session_id": "one", "cwd": "/work", "tool_calls": [
    {"tool_name": "Bash", "tool_use_id": "one", "tool_input": {"command": "pytest -q"},
     "tool_response": "1 passed in 1s"}]})
CAPTURE = ["quota", "capture", "--scope", SCOPE, "--observed-at", "2026-11-21T12:00:00+00:00"]


@pytest.fixture(autouse=True)
def private(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text('ledger_timezone = "Nowhere/Unknown"\n', encoding="utf-8")
    monkeypatch.setenv("AUT_CONFIG", str(config))
    monkeypatch.setenv("AUT_STATE", str(tmp_path / "state" / "state.json"))
    monkeypatch.setenv("AUT_ADVICE_ROOT", str(tmp_path / "advice"))


@pytest.mark.parametrize("argv, stdin", [
    (["statusline"], ""), (["statusline", "--json"], ""), (CAPTURE, QUOTA), (["quota", "check"], ""),
    (["quota", "inbox"], ""), (["delivery-notices", "check"], ""), (["advise", "hook"], PYTEST),
], ids=lambda value: "-".join(value[:2]) if isinstance(value, list) else "")
def test_frequent_commands_load_neither_the_cli_nor_config_nor_collectors(argv, stdin):
    code = ("import sys; from agent_usage_tracker.entry import main; status = main(); "
            "heavy = [n for n in ('cli', 'config', 'collectors', 'push', 'improve.store', 'label.core')"
            " if 'agent_usage_tracker.' + n in sys.modules]; sys.exit(status or ' '.join(heavy) or 0)")
    if argv == ["statusline"]:              # it writes nothing and needs no time zone
        code = code.replace("; sys.exit", "; heavy += {'tempfile', 'zoneinfo'} & sys.modules.keys(); sys.exit")
    done = subprocess.run([sys.executable, "-c", code, *argv], input=stdin, capture_output=True, text=True)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout


@pytest.mark.parametrize("argv, stdin", [
    (["statusline"], ""), (["statusline", "--js"], ""), (["statusline", "--help"], ""),
    (["statusline", "extra"], ""), (["statusline", "--agents", "codex"], ""),
    (["--agents", "codex", "statusline"], ""),
    (["quota"], ""), (["quota", "-h"], ""), (["quota", "check"], ""), (["quota", "capture", "--help"], ""),
    (["quota", "check", "--quiet-hours", "22:00-07:00"], ""), (["quota", "check", "--quiet-hours", "1"], ""),
    (["quota", "check", "--notify", "--quiet-hours", "22:00-07:00"], ""),       # an unknown zone
    (["quota", "mute", "--scope", SCOPE, "--window", "five_hour"], ""),
    (CAPTURE, "{no"), (CAPTURE, "x" * 300_000), (CAPTURE[:-1] + ["bad"], QUOTA),
    (["delivery-notices"], ""), (["delivery-notices", "check"], ""), (["delivery-notices", "inbox"], ""),
    (["advise", "hook", "--mode", "record", "--mode", "show"], PYTEST), (["advise", "hook"], "{pytest"),
    (["advise", "hook"], "pytest" + "x" * 600_000), (["advise", "hook", "--mode", "no"], PYTEST),
])
def test_console_script_and_full_cli_give_the_same_answer(monkeypatch, capsys, argv, stdin):
    monkeypatch.setattr("sys.argv", ["aut", *argv])
    answers = []
    for main in (entry.main, cli.main):
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(stdin.encode())))
        try:
            code = main()
        except SystemExit as stopped:
            code = stopped.code
        answers.append((code, *capsys.readouterr()))
    assert answers[0] == answers[1]
    assert answers[0][1] or answers[0][2]


def test_console_script_reports_an_outage_in_one_redacted_line_and_a_bug_with_its_traceback(
        monkeypatch, capsys):
    failure = OSError("no route to postgresql://aut:hunter2@db.example/aut")

    def fail(args):
        raise failure

    monkeypatch.setitem(quota_cli.COMMANDS, "statusline", fail)
    monkeypatch.setattr("sys.argv", ["aut", "statusline"])
    assert entry.main() == 1
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("aut: OSError: no route") and err.count("\n") == 1
    assert "hunter2" not in err
    failure = RuntimeError("a bug")
    with pytest.raises(RuntimeError, match="a bug"):
        entry.main()


def test_the_light_entry_names_every_advice_client():
    assert entry.CLIENTS == CLIENTS
