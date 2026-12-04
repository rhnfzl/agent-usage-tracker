"""Which typed slash and shell commands are steers (a prompt the agent works from).

Locks the rule (claude_code_activity.counts_as_steer), applied to the logs and to the history
estimate alike:
  - a shell command (`!`) is not a steer: the agent sees only its output;
  - a control slash command (/clear, /model, /usage ...) is not a steer;
  - /compact is a steer only with a focus, since its text is then an instruction;
  - any other slash command, with text or a skill, is a steer (/bro, /loop, /review ...).
The human row is unaffected: a command you typed is still a human turn.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from agent_usage_tracker.collectors import claude_code
from agent_usage_tracker.collectors.claude_code_activity import counts_as_steer
from agent_usage_tracker.history_steers import is_steer
from test_collectors import _cfg, _drain, _write_jsonl


@pytest.mark.parametrize("text, steer", [
    ("plain typed prompt", True),
    ("/bro fix the parser", True),
    ("/codex:review --base develop", True),
    ("/clear", False),
    ("/model opus", False),
    ("/usage", False),
    ("/compact", False),
    ("/compact keep the migration notes", True),
    ("!git status", False),
    ("<bash-input>git status</bash-input>", False),
    ("<command-name>/clear</command-name>", False),
    ("<command-name>/compact</command-name>\n<command-args></command-args>", False),
    ("<command-message>loop</command-message>\n<command-name>/loop</command-name>\n"
     "<command-args>heartbeat</command-args>", True),
    ("<command-message>pr-babysit</command-message>", True),
    # the stored form without its name tag is still the command the message names
    ("<command-message>clear</command-message>", False),
    ("<command-message>/usage</command-message>", False),
    # args in the other order, and a tag only counts at the front
    ("<command-args>keep tests</command-args>\n<command-name>/compact</command-name>", True),
    ("<command-name>/compact</command-name>\n<command-args></command-args>\n"
     "<command-args>keep tests</command-args>", False),
    ("<command-name>/clear</command-name>\n<command-args>x</command-args>", False),
])
def test_counts_as_steer(text, steer):
    assert counts_as_steer(text) is steer


@pytest.mark.parametrize("text, steer", [
    ("hello there", True),
    ("/clear", False),
    ("/bro look at this", True),
    ("!ls -la", False),
    ("/compact", False),
    ("/compact keep tests", True),
])
def test_history_estimate_uses_the_same_rule(text, steer):
    assert is_steer(text) is steer


def test_collector_keeps_human_rows_and_steers_only_prompts():
    def user(uid, ts, content):
        return {"type": "user", "uuid": uid, "timestamp": ts, "entrypoint": "cli",
                "message": {"role": "user", "content": content}}

    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _write_jsonl(home / ".claude/projects/p/s.jsonl", [
            user("typed", "2026-07-18T10:00:00Z", "please tidy the parser"),
            user("clear", "2026-07-18T10:00:01Z", "<command-name>/clear</command-name>"),
            user("bro", "2026-07-18T10:00:02Z",
                 "<command-message>bro</command-message>\n<command-name>/bro</command-name>\n"
                 "<command-args>look at the parser</command-args>"),
            user("shell", "2026-07-18T10:00:03Z", "<bash-input>git status</bash-input>"),
        ])
        events = _drain(claude_code.collect, _cfg(home))
    humans = [e for e in events if e.kind == "human"]
    steers = [e for e in events if e.kind == "steer"]
    assert len(humans) == 4                       # every command you typed is still a human turn
    assert [s.attrs["via"] for s in steers] == ["typed", "slash_command"]
