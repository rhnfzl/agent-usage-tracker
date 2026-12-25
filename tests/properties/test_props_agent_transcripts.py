"""Property tests that pin past bug fixes in the Claude Code, Codex and Pi transcript collectors
and the parsing they share (``collectors/_util.py``, ``event.valid_ts``, the scan tally).

Each test states an invariant over generated transcripts, not one hand-picked example. A test
that writes files makes a fresh ``TemporaryDirectory`` per example: ``tmp_path`` is shared by every
example of a ``@given`` test.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import tempfile
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from hypothesis import assume, example, given, settings, strategies as st

from agent_usage_tracker import event, repo_keys
from agent_usage_tracker import scan as scan_module
from agent_usage_tracker.collectors import _util, claude_code, codex, commits, pi
from agent_usage_tracker.config import Config
from agent_usage_tracker.event import UsageEvent

SALT = "s" * 64
MODULES = {"claude_code": claude_code, "codex": codex, "pi": pi}
BIG = "@@1e400@@"  # json.dumps cannot write 1e400; _dump swaps this marker for the literal


@pytest.fixture(autouse=True, scope="module")
def _private_state(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Scans read the watermark file and the config. Both point into a private directory that
    holds no file, so no example reads or writes the user's own state."""
    root = tmp_path_factory.mktemp("private")
    env = {"AUT_STATE": str(root / "state.json"), "AUT_CONFIG": str(root / "config.toml")}
    with mock.patch.dict(os.environ, env):
        yield


# --------------------------------------------------------------------------- shared helpers


def _cfg(home: Path) -> Config:
    return Config(
        machine="test",
        agents=("claude_code", "codex", "pi"),
        webhook_url=None,
        webhook_secret=None,
        pg_dsn=None,
        home=home,
        repo_key_salt=SALT,
    )


def _dump(record: object) -> str:
    return json.dumps(record).replace(f'"{BIG}"', "1e400")


def _append(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.writelines(line + "\n" for line in lines)


def _scan(module: Any, home: Path, wm: dict[str, Any]) -> list[Any]:
    rows: list[Any] = []
    for events, advance in module.collect(_cfg(home), wm):
        rows.extend(events)
        advance()
    return rows


def _scan_in_pieces(
    module: Any, home: Path, path: Path, lines: list[str], cuts: list[int]
) -> list[Any]:
    """Append `lines` to `path` in pieces cut at `cuts`, scanning after each, with one watermark."""
    bounds = [0, *sorted({c for c in cuts if 0 < c < len(lines)}), len(lines)]
    wm: dict[str, Any] = {}
    rows: list[Any] = []
    for lo, hi in zip(bounds, bounds[1:]):
        _append(path, lines[lo:hi])
        rows.extend(_scan(module, home, wm))
    return rows


def _ts(i: int, hour: int = 10) -> str:
    return f"2026-07-18T{hour + i // 3600:02d}:{i % 3600 // 60:02d}:{i % 60:02d}Z"


def _humans(rows: list[Any]) -> list[UsageEvent]:
    return [e for e in rows if isinstance(e, UsageEvent) and e.kind == "human"]


def _usage(rows: list[Any]) -> list[UsageEvent]:
    return [e for e in rows if isinstance(e, UsageEvent) and e.kind == "agent"]


def _acts(rows: list[Any], kind: str) -> list[event.ActivityEvent]:
    return [e for e in rows if isinstance(e, event.ActivityEvent) and e.kind == kind]


def _only_entry(wm: dict[str, Any]) -> dict[str, Any]:
    (entry,) = wm["files"].values()
    return entry


CUTS = st.lists(st.integers(min_value=1, max_value=12), max_size=3)
WORDS = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789 .,?", min_size=1, max_size=30
).filter(lambda t: t.strip())


# --------------------------------------------------------------------------- Claude Code fixtures


def _assistant(
    mid: str,
    i: int,
    tokens: tuple[int, int, int, int] = (3, 4, 0, 0),
    *,
    request: str | None = None,
    model: str = "good-model",
    blocks: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    inp, out, cache_read, cache_write = tokens
    return {
        "type": "assistant",
        "uuid": f"a{i}",
        "timestamp": _ts(i),
        "cwd": "/x/proj",
        "entrypoint": "cli",
        "sessionId": "S1",
        "requestId": request or f"r-{mid}",
        "message": {
            "id": mid,
            "model": model,
            "content": blocks or [],
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_write,
            },
        },
        **extra,
    }


def _user(i: int, content: object, **fields: Any) -> dict[str, Any]:
    return {
        "type": "user",
        "uuid": f"u{i}",
        "timestamp": _ts(i),
        "entrypoint": "cli",
        "sessionId": "S1",
        "message": {"role": "user", "content": content},
        **fields,
    }


TEXT_BLOCK = WORDS.map(lambda t: {"type": "text", "text": t})
IMAGE_BLOCK = st.just(
    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
)
TOOL_RESULT = st.just({"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"})
# what a person typed: a string, a slash command, or blocks of text and pasted images
TYPED_CONTENT = st.one_of(
    WORDS,
    WORDS.map(lambda t: f"<command-name>/{t.split()[0]}</command-name>"),
    st.lists(st.one_of(TEXT_BLOCK, IMAGE_BLOCK), min_size=1, max_size=3),
)
NOT_PROGRAM_ENTRYPOINT = st.sampled_from(["cli", "vscode", "unknown-x", None])
NOT_NON_HUMAN_SOURCE = st.text(max_size=8).filter(lambda s: s not in {"system", "sdk"})


def _typed_fields(
    content: object, entrypoint: str | None, origin_human: bool, source: str | None
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "message": {"role": "user", "content": content},
        "entrypoint": entrypoint,
    }  # None: the record carries none
    if origin_human:
        fields["turnOrigin"] = "human"
    if source is not None:
        fields["promptSource"] = source
    return fields


TYPED_SPEC = st.builds(
    _typed_fields,
    TYPED_CONTENT,
    NOT_PROGRAM_ENTRYPOINT,
    st.booleans(),
    st.none() | NOT_NON_HUMAN_SOURCE,
).map(lambda f: (True, f))


def _claude_human_ts(specs: list[tuple[bool, dict[str, Any]]]) -> tuple[set[str], set[str]]:
    """(timestamps of the human rows collected, timestamps of the records meant as typed)."""
    # A model call makes this a working session, even when the only typed command is /usage.
    records, typed = [_dump(_assistant("initial", 0))], set()
    for i, (is_typed, fields) in enumerate(specs, start=1):
        record = _user(i, "")
        record.update(fields)
        if record.get("entrypoint") is None:
            del record["entrypoint"]
        records.append(_dump(record))
        if is_typed:
            typed.add(record["timestamp"])
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / ".claude/projects/p/s.jsonl", records)
        return {e.ts for e in _humans(_scan(claude_code, home, {}))}, typed


# --------------------------------------------------------------------------- human-turn rules

NON_HUMAN_ORIGIN = st.one_of(
    st.tuples(
        st.text(min_size=1, max_size=12).filter(lambda s: s != "human"),
        st.none() | st.text(max_size=8),
    ).map(lambda t: {"turnOrigin": t[0], **({} if t[1] is None else {"promptSource": t[1]})}),
    st.tuples(st.sampled_from(["system", "sdk"]), st.booleans()).map(
        lambda t: {"promptSource": t[0], **({"turnOrigin": "human"} if t[1] else {})}
    ),
)


@settings(max_examples=60)
@given(
    st.lists(
        st.one_of(
            TYPED_SPEC,
            st.builds(
                lambda content, origin: (
                    False,
                    {"message": {"role": "user", "content": content}, **origin},
                ),
                TYPED_CONTENT,
                NON_HUMAN_ORIGIN,
            ),
        ),
        max_size=8,
    )
)
def test_claude_turns_stamped_non_human_are_never_typed_prompts(specs) -> None:
    """b9efd9f: peer, scheduled, system and SDK turns were counted as typed prompts. Any
    turnOrigin but "human", or promptSource system/sdk, is positively not a person, whatever
    the text looks like."""
    got, typed = _claude_human_ts(specs)
    assert got == typed


PEER_TEXT_PREFIXES = (
    "Another Claude session sent a message",
    "[Cross-session idle notice]",
    "This session is being continued from a previous",
    "<bash-stdout>",
    "<bash-stderr>",
)
UNSTAMPED_NOISE = st.builds(
    lambda prefix, ws, rest: ws + prefix + rest,
    st.sampled_from(PEER_TEXT_PREFIXES),
    st.sampled_from(["", " ", "\n"]),
    st.text(alphabet="abc xyz:<>/\n", max_size=20),
)
BASH_INPUT = WORDS.map(lambda t: f"<bash-input>{t}</bash-input>")


@settings(max_examples=40)
@given(
    st.lists(
        st.one_of(
            BASH_INPUT.map(lambda t: (True, {"message": {"role": "user", "content": t}})),
            UNSTAMPED_NOISE.map(lambda t: (False, {"message": {"role": "user", "content": t}})),
            UNSTAMPED_NOISE.map(
                lambda t: (
                    False,
                    {"message": {"role": "user", "content": [{"type": "text", "text": t}]}},
                )
            ),
        ),
        max_size=8,
    )
)
def test_claude_peer_idle_compaction_and_bash_output_text_is_not_typed(specs) -> None:
    """b9efd9f: records with no turnOrigin (written before the field existed) are told apart by text. Peer messages,
    idle notices, compaction summaries and echoed `!` output are dropped; the typed
    `<bash-input>` command stays a human turn."""
    got, typed = _claude_human_ts(specs)
    assert got == typed


INJECTED_OPENERS = ("<task-notification>", "<local-command-stdout>", "[Request interrupted")
FLAGS = ("isMeta", "isCompactSummary", "isSidechain")
HARNESS_TURN = st.one_of(
    st.tuples(
        st.sampled_from(INJECTED_OPENERS),
        st.sampled_from(["", " ", "\n"]),
        st.text(alphabet="abc xyz</>\n", max_size=20),
        st.booleans(),
    ).map(
        lambda t: {
            "message": {
                "role": "user",
                "content": t[1] + t[0] + t[2]
                if t[3]
                else [{"type": "text", "text": t[1] + t[0] + t[2]}],
            }
        }
    ),
    st.tuples(st.lists(TEXT_BLOCK, max_size=2), TOOL_RESULT, st.lists(TEXT_BLOCK, max_size=2)).map(
        lambda t: {"message": {"role": "user", "content": [*t[0], t[1], *t[2]]}}
    ),
    st.tuples(TYPED_CONTENT, st.sampled_from(FLAGS)).map(
        lambda t: {"message": {"role": "user", "content": t[0]}, t[1]: True}
    ),
    st.tuples(TYPED_CONTENT, st.sampled_from(["sdk-py", "sdk-cli"])).map(
        lambda t: {"message": {"role": "user", "content": t[0]}, "entrypoint": t[1]}
    ),
)


@settings(max_examples=50)
@given(st.lists(st.one_of(TYPED_SPEC, HARNESS_TURN.map(lambda f: (False, f))), max_size=8))
@example([(True, {"message": {"role": "user", "content": "<command-name>/usage</command-name>"}})])
def test_claude_tool_results_harness_text_and_sdk_programs_are_not_typed(specs) -> None:
    """be67f22: role=user records nobody typed (tool_result lists, task notifications,
    command stdout, interrupt notices, meta/compact/sidechain lines, SDK-driven sessions) were
    counted as human turns, inflating the denominator of agent turns per human turn."""
    got, typed = _claude_human_ts(specs)
    assert got == typed


@settings(max_examples=40)
@given(
    st.lists(
        st.one_of(
            TYPED_CONTENT.map(lambda c: (True, {"message": {"role": "user", "content": c}})),
            st.just((False, {"message": {"role": "user", "content": []}})),
            st.just((False, {"message": {"role": "user", "content": [42, "x"]}})),
        ),
        max_size=8,
    )
)
def test_claude_prompts_with_pasted_images_are_typed_prompts(specs) -> None:
    """6e80c9c: a prompt mixing text with pasted images was dropped because every block had to
    be text. Any non-empty block list without a tool_result is a typed prompt."""
    got, typed = _claude_human_ts(specs)
    assert got == typed


LOOP_TEXT = st.builds(
    lambda form, rest: form + rest,
    st.sampled_from(
        [
            "<command-message>loop</command-message>\n<command-name>/loop</command-name>",
            "<command-message>ns:loop</command-message>",
            "<command-name>/loop</command-name>",
        ]
    ),
    st.text(alphabet="abc 123", max_size=10),
)


def _loop_file(items: list[tuple[bool, str]], stamped: bool) -> tuple[list[str], list[str]]:
    lines, loops = [], []
    for i, (is_loop, text) in enumerate(items):
        extra = {"turnOrigin": "human"} if stamped else {}
        lines.append(_dump(_user(i, text, **extra)))
        if is_loop:
            loops.append(_ts(i))
    return lines, loops


@settings(max_examples=50)
@given(
    st.lists(
        st.one_of(LOOP_TEXT.map(lambda t: (True, t)), WORDS.map(lambda t: (False, t))), max_size=10
    ),
    CUTS,
)
def test_claude_old_file_keeps_only_the_first_loop_however_it_is_scanned(items, cuts) -> None:
    """72aace2: before turnOrigin, every scheduled /loop firing was written like the /loop you
    typed. In a file without turnOrigin only the first /loop is a human turn (every other prompt
    stays), and that holds when the file is scanned in pieces."""
    lines, loops = _loop_file(items, stamped=False)
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        rows = _scan_in_pieces(claude_code, home, home / ".claude/projects/p/s.jsonl", lines, cuts)
    expected = {_ts(i) for i, (is_loop, _t) in enumerate(items) if not is_loop}
    expected |= set(loops[:1])
    assert {e.ts for e in _humans(rows)} == expected


@settings(max_examples=40)
@given(st.lists(LOOP_TEXT, min_size=1, max_size=6))
def test_claude_loops_stamped_by_turn_origin_are_not_collapsed(texts) -> None:
    """72aace2: the repeat rule is only for files without turnOrigin; there turnOrigin decides,
    so every /loop stamped human counts."""
    lines, loops = _loop_file([(True, t) for t in texts], stamped=True)
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / ".claude/projects/p/s.jsonl", lines)
        rows = _scan(claude_code, home, {})
    assert {e.ts for e in _humans(rows)} == set(loops)


# --------------------------------------------------------------------------- Codex human turns

AUTOMATION = st.builds(
    lambda ws, a, b, c: f"{ws}Automation: {a}\nAutomation ID: {b}\n{c}",
    st.sampled_from(["", " ", "\n"]),
    WORDS,
    WORDS,
    WORDS,
)
PERSON_META = st.fixed_dictionaries(
    {},
    optional={
        "originator": st.sampled_from(["codex-tui", "Codex Desktop", "codex_cli_rs"]),
        "source": st.sampled_from(["cli", "vscode"]),
    },
).map(lambda m: (True, m))
PROGRAM_META = st.one_of(
    st.just({"source": {"subagent": {"thread_spawn": {"depth": 1}}}}),
    st.just({"originator": "codex_exec", "source": "exec"}),
    st.just({"originator": "codex_cli_rs", "source": "mcp"}),
    st.sampled_from(["Claude Code", " claude code ", "CLAUDE CODE"]).map(
        lambda o: {"originator": o, "source": "vscode"}
    ),
).map(lambda m: (False, m))


@settings(max_examples=40)
@given(
    st.one_of(PERSON_META, PROGRAM_META),
    st.lists(
        st.one_of(WORDS.map(lambda t: (True, t)), AUTOMATION.map(lambda t: (False, t))), max_size=6
    ),
)
def test_codex_only_a_person_typing_makes_human_turns(meta, messages) -> None:
    """be67f22: every codex user_message counted as a prompt you sent, including subagent
    threads, `codex exec`, MCP calls, another agent's integration and Desktop automations. Only
    a thread a person drives counts, and never an automation preamble."""
    is_person, fields = meta
    lines = [
        _dump(
            {
                "type": "session_meta",
                "timestamp": _ts(0),
                "payload": {
                    "id": "S1",
                    "session_id": "S1",
                    "cwd": "/x/repo",
                    "model_provider": "openai",
                    **fields,
                },
            }
        )
    ]
    lines += [
        _dump(
            {
                "type": "event_msg",
                "timestamp": _ts(i + 1),
                "payload": {"type": "user_message", "message": text},
            }
        )
        for i, (_plain, text) in enumerate(messages)
    ]
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / ".codex/sessions/2026/07/18/rollout-a.jsonl", lines)
        rows = _scan(codex, home, {})
    expected = {_ts(i + 1) for i, (plain, _t) in enumerate(messages) if plain and is_person}
    assert {e.ts for e in _humans(rows)} == expected


@settings(max_examples=20)
@given(st.lists(WORDS, min_size=1, max_size=5))
def test_codex_state_saved_before_prompt_ordinals_existed_still_scans(messages) -> None:
    """6e80c9c: a watermark entry from before um_ord existed must not crash the scan, and the
    prompts it re-reads get the same ids as a fresh read (ids are content-deterministic)."""
    lines = [
        _dump(
            {
                "type": "session_meta",
                "timestamp": _ts(0),
                "payload": {
                    "id": "S1",
                    "session_id": "S1",
                    "cwd": "/x/repo",
                    "model_provider": "openai",
                    "source": "cli",
                },
            }
        )
    ]
    lines += [
        _dump(
            {
                "type": "event_msg",
                "timestamp": _ts(i + 1),
                "payload": {"type": "user_message", "message": t},
            }
        )
        for i, t in enumerate(messages)
    ]
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        path = home / ".codex/sessions/2026/07/18/rollout-a.jsonl"
        _append(path, lines)
        wm: dict[str, Any] = {}
        fresh = {e.event_id for e in _humans(_scan(codex, home, wm))}
        entry = _only_entry(wm)
        entry.pop("um_ord", None)
        entry["off"] = 0
        wm.pop("state_v", None)  # a watermark saved before the state_v field existed
        assert {e.event_id for e in _humans(_scan(codex, home, wm))} == fresh
    assert len(fresh) == len(messages)


# --------------------------------------------------------------------------- Claude Code usage

USAGE = st.tuples(*[st.integers(min_value=0, max_value=1000)] * 4)
MESSAGE_KEY = st.tuples(st.sampled_from(["m1", "m2", "m3"]), st.sampled_from(["r1", "r2"]))


@settings(max_examples=30)
@given(
    st.dictionaries(MESSAGE_KEY, st.lists(USAGE, min_size=1, max_size=4), max_size=4),
    st.randoms(use_true_random=False),
    CUTS,
)
def test_claude_one_usage_row_per_message_and_request_whatever_the_block_lines(
    messages, rnd, cuts
) -> None:
    """a358c2c: Claude Code writes one line per content block, each repeating the message's
    cumulative usage, and uuid differs per line, so keying by uuid counted a message once per
    block. One row per (message.id, requestId), carrying the largest total of its lines, with
    an event_id that does not depend on how the lines are split across scans."""
    lines_for = [(mid, req, u) for (mid, req), usages in messages.items() for u in usages]
    rnd.shuffle(lines_for)
    lines = [_dump(_assistant(mid, i, u, request=req)) for i, (mid, req, u) in enumerate(lines_for)]
    best = {key: max(sum(u) for u in usages) for key, usages in messages.items()}
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        whole = _usage(
            _scan_in_pieces(claude_code, home, home / ".claude/projects/p/s.jsonl", lines, [])
        )
    assert sorted(e.total_tokens for e in whole) == sorted(t for t in best.values() if t)
    assert len({e.event_id for e in whole}) == len(whole)
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        split = _usage(
            _scan_in_pieces(claude_code, home, home / ".claude/projects/p/s.jsonl", lines, cuts)
        )
    # a message split across scans may emit twice with growing totals, under ONE event_id
    assert {e.event_id for e in split} == {e.event_id for e in whole}


# --------------------------------------------------------------------------- file identity


def _good_file(agent: str) -> tuple[str, list[str]]:
    if agent == "claude_code":
        return ".claude/projects/p/s.jsonl", [_dump(_assistant("good", 500))]
    if agent == "codex":
        return ".codex/sessions/2026/07/18/rollout-a.jsonl", [
            _dump(
                {
                    "type": "session_meta",
                    "timestamp": _ts(0),
                    "payload": {
                        "id": "S1",
                        "session_id": "S1",
                        "cwd": "/x/repo",
                        "model_provider": "openai",
                    },
                }
            ),
            _dump(
                {
                    "type": "turn_context",
                    "timestamp": _ts(1),
                    "payload": {"model": "good-model", "cwd": "/x/repo"},
                }
            ),
            _dump(_codex_token(500, {})),
        ]
    return (
        ".pi/agent/sessions/--x--/2026-07-18T10-00-00-000Z_"
        "11111111-1111-1111-1111-111111111111.jsonl",
        [
            _dump(
                {
                    "type": "session",
                    "id": "11111111-1111-1111-1111-111111111111",
                    "timestamp": _ts(0),
                    "cwd": "/x/repo",
                }
            ),
            _dump(_pi_message(500, {})),
        ],
    )


def _codex_token(i: int, replace: dict[str, Any]) -> dict[str, Any]:
    last = {
        "input_tokens": 7,
        "cached_input_tokens": 0,
        "output_tokens": 5,
        "reasoning_output_tokens": 0,
        "total_tokens": 12,
        **replace,
    }
    return {
        "type": "event_msg",
        "timestamp": _ts(i),
        "payload": {"type": "token_count", "info": {"last_token_usage": last}},
    }


def _pi_message(i: int, replace: dict[str, Any], **extra: Any) -> dict[str, Any]:
    usage = {"input": 3, "output": 4, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 7, **replace}
    return {
        "type": "message",
        "id": f"m{i}",
        "timestamp": _ts(i),
        "message": {"role": "assistant", "model": "good-model", "provider": "p", "usage": usage},
        **extra,
    }


@settings(max_examples=35)
@given(st.sampled_from(sorted(MODULES)), st.integers(), st.integers())
def test_a_changed_device_number_does_not_make_a_tracked_file_look_replaced(
    agent, dev_a, dev_b
) -> None:
    """5ff56e4: st_dev is assigned at mount (macOS renumbers it every reboot), so keying file
    identity on (st_dev, st_ino) re-read and re-pushed all history after each restart. Whatever
    device number a watermark entry holds, an unchanged inode with nothing new reads nothing."""
    rel, lines = _good_file(agent)
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / rel, lines)
        wm: dict[str, Any] = {}
        assert _usage(_scan(MODULES[agent], home, wm))
        entry = _only_entry(wm)
        entry["dev"] = dev_a if entry.get("dev") != dev_a else dev_b
        assert _usage(_scan(MODULES[agent], home, wm)) == []


@given(
    ino=st.integers(min_value=0, max_value=2**63 - 1),
    size=st.integers(0, 10**9),
    off=st.integers(0, 10**9),
    dev_old=st.integers(),
    dev_new=st.integers(),
    other_ino=st.integers(min_value=0, max_value=2**63 - 1),
)
def test_same_file_depends_on_inode_and_size_only(
    ino, size, off, dev_old, dev_new, other_ino
) -> None:
    """5ff56e4: resume from a watermark iff the inode matches and the file did not shrink below
    the offset; the device number never matters."""
    stat = os.stat_result((0o100644, ino, dev_new, 1, 0, 0, size, 0, 0, 0))
    assert _util.same_file({"ino": ino, "off": off, "dev": dev_old}, stat) == (size >= off)
    assume(other_ino != ino)
    assert not _util.same_file({"ino": other_ino, "off": off, "dev": dev_new}, stat)


# --------------------------------------------------------------------------- duplicate paths

DIR_ENCODINGS = ["-Users-me-proj", "pre---Users-me-proj", "pre2---Users-me-proj"]


def _tally_and_export(home: Path) -> tuple[dict[str, Any], int, list[Any]]:
    report = scan_module.run_scan(_cfg(home), ["claude_code"], dry_run=True)["claude_code"]
    out = io.StringIO()
    scan_module.run_export(_cfg(home), ["claude_code"], out)
    table = list(csv.reader(io.StringIO(out.getvalue())))
    ids = [row[table[0].index("event_id")] for row in table[1:]]
    return report, len(ids), ids


@settings(max_examples=20)
@given(
    st.lists(st.tuples(WORDS, USAGE.filter(lambda u: sum(u) > 0)), min_size=1, max_size=4),
    st.integers(min_value=2, max_value=3),
)
def test_a_session_stored_under_several_paths_is_counted_once(turns, copies) -> None:
    """7088ddc: Claude Code encodes the project directory into the file name, so one session can
    sit at several paths and be globbed repeatedly. The printed scan tally and the CSV export
    must equal those of a single copy; repeats are only surfaced as `duplicates`."""
    records = []
    for i, (prompt, usage) in enumerate(turns):
        records.append(_dump(_user(2 * i, prompt)))
        records.append(_dump(_assistant(f"m{i}", 2 * i + 1, usage)))
    with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as many:
        _append(Path(one) / ".claude/projects" / DIR_ENCODINGS[0] / "sess-abc.jsonl", records)
        for name in DIR_ENCODINGS[:copies]:
            _append(Path(many) / ".claude/projects" / name / "sess-abc.jsonl", records)
        rows = _scan(claude_code, Path(one), {})
        single, single_exported, _ = _tally_and_export(Path(one))
        repeated, exported, ids = _tally_and_export(Path(many))
    assert {k: repeated[k] for k in ("events", "human", "total")} == {
        k: single[k] for k in ("events", "human", "total")
    }
    assert exported == single_exported
    assert len(ids) == len(set(ids))
    assert repeated["duplicates"] == (copies - 1) * len(rows)


# --------------------------------------------------------------------------- timestamps

VALID_TS = st.builds(
    lambda dt, z: dt.isoformat().replace("+00:00", "Z") if z else dt.isoformat(),
    st.datetimes(
        min_value=datetime(2000, 1, 1),
        max_value=datetime(2100, 1, 1),
        timezones=st.none() | st.just(timezone.utc),
    ),
    st.booleans(),
)
JUNK_TS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(alphabet="ghijklmnopqrstuvwxyz ", max_size=12),
    st.lists(st.integers(), max_size=2),
    st.just({}),
    st.just(""),
    st.just("   "),
)


@settings(max_examples=50)
@given(
    st.lists(
        st.one_of(VALID_TS.map(lambda t: (True, t)), JUNK_TS.map(lambda t: (False, t))), max_size=8
    )
)
def test_scan_tallies_only_rows_with_a_usable_timestamp(stamps) -> None:
    """40d9fa6: only a null ts was skipped, so a non-string, empty or malformed ts reached the
    sink, failed the timestamptz cast and wedged the file's watermark. The scan tally counts a
    usage row only when its ts is usable, and reports the rest as skipped."""
    records = []
    for i, (_ok, stamp) in enumerate(stamps):
        record = _assistant(f"m{i}", i, (1, 2, 0, 0))
        record["timestamp"] = stamp
        records.append(_dump(record))
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / ".claude/projects/p/s.jsonl", records)
        report = scan_module.run_scan(_cfg(home), ["claude_code"], dry_run=True)["claude_code"]
    good = sum(ok for ok, _s in stamps)
    assert (report["events"], report["total"]) == (good, 3 * good)
    assert report["skipped_no_ts"] >= len(stamps) - good


@given(st.one_of(JUNK_TS, st.text(max_size=20), VALID_TS))
def test_valid_ts_accepts_exactly_non_blank_iso_strings(value) -> None:
    """40d9fa6: valid_ts never raises; non-strings and blank strings are rejected; ISO strings
    (naive, offset, or a trailing Z) are accepted, and an accepted value parses."""
    result = event.valid_ts(value)
    if not isinstance(value, str) or not value.strip():
        assert result is False
    if result:
        assert isinstance(value, str)
        datetime.fromisoformat(value.replace("Z", "+00:00"))


@given(VALID_TS)
def test_every_isoformat_timestamp_is_valid(value) -> None:
    """40d9fa6: a timestamp the collectors copy from a log line in ISO-8601 form is accepted."""
    assert event.valid_ts(value) is True


# --------------------------------------------------------------------------- worktree projects


SEGMENT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_", min_size=1, max_size=8)
SEPARATOR = st.sampled_from(["/", "\\"])
CONTAINER = st.one_of(
    st.just([".worktrees"]),
    st.just([".claude-worktrees"]),
    st.tuples(
        st.text(alphabet="abcdefghijklmnopqrstuvxyz0123456789-", max_size=6),
        st.sampled_from(["worktrees", "Worktrees", "WORKTREES"]),
    ).map(lambda t: ["." + t[0], t[1]]),
    st.text(alphabet="abcdefghijklmnopqrstuvxyz0123456789-", max_size=6).map(
        lambda t: ["." + t + "worktrees"]
    ),
)


def _project_of_cwd(cwd: str) -> str | None:
    """The `project` a Claude Code turn run in `cwd` is stored under."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / ".claude/projects/p/s.jsonl", [_dump(_assistant("m", 1, cwd=cwd))])
        (row,) = _usage(_scan(claude_code, home, {}))
    return row.project


@settings(max_examples=30)
@given(
    st.lists(SEGMENT, min_size=1, max_size=3),
    CONTAINER,
    SEGMENT,
    st.lists(SEGMENT, max_size=2),
    SEPARATOR,
    st.booleans(),
)
def test_a_worktree_belongs_to_its_main_checkout(
    repo, container, branch, sub, sep, trailing
) -> None:
    """788ee06: `project` was the working directory's basename, so every git worktree became a
    project of its own. `<repo>/<container>/<branch>/<sub>` is the same project as
    `<repo>/<sub>`, with either path separator. Checked on the stored row, the path that counts."""
    worktree = sep.join(["", *repo, *container, branch, *sub]) + (sep if trailing else "")
    main = sep.join(["", *repo, *sub])
    assert _project_of_cwd(worktree) == _project_of_cwd(main) == (sub or repo)[-1]


@given(
    st.lists(SEGMENT.filter(lambda p: p != "worktrees"), min_size=1, max_size=5),
    SEPARATOR,
    st.lists(st.sampled_from([".git", ".config", ".cache"]), max_size=2),
)
def test_paths_without_a_worktree_container_keep_their_last_segment(parts, sep, dots) -> None:
    """788ee06: ordinary folders and dot-directories that are not worktree containers are
    never rewritten, and neither is a plain (dot-less) `worktrees` folder."""
    assert _util.project_name(sep.join(["", *dots, *parts])) == parts[-1]
    assert _util.project_name(sep.join(["", "worktrees", *parts])) == parts[-1]
    assert _util.project_name(sep.join(["", *dots, *parts, "worktrees"])) == "worktrees"


@given(st.text(max_size=40))
def test_project_name_is_never_a_path(path) -> None:
    """788ee06: only a last path segment is stored, never a full path, whatever the input."""
    name = _util.project_name(path)
    assert name is None or ("/" not in name and "\\" not in name and name)
    if name is not None:
        assert name in path.replace("\\", "/").split("/")


@given(
    st.one_of(
        st.none(),
        st.integers(),
        st.lists(st.text(max_size=3), max_size=2),
        st.dictionaries(st.text(max_size=3), st.integers(), max_size=2),
    )
)
def test_project_name_of_a_non_string_is_none(value) -> None:
    """788ee06: a stray list or dict is not str()-leaked as a project name."""
    assert _util.project_name(value) is None


# --------------------------------------------------------------------------- Claude turns


@settings(max_examples=30)
@given(st.sampled_from(["subagents", "p", "agent-x", "work"]), SEGMENT, SEGMENT, st.booleans())
def test_claude_subagents_are_recognised_below_the_project_directory_only(
    project, parent, agent_id, nested
) -> None:
    """b3e9e42: a project directory literally named `subagents` made every main session look
    like a subagent. A subagent is `<project>/<parent>/subagents/agent-<id>.jsonl`; a file at
    `<project>/<id>.jsonl` is a main session, whatever its project directory is called."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        root = home / ".claude/projects" / project
        _append(root / f"{parent}.jsonl", [_dump(_assistant("main", 1))])
        _append(
            root / parent / "subagents" / f"agent-{agent_id}.jsonl", [_dump(_assistant("sub", 2))]
        )
        if nested:
            _append(
                root / parent / "subagents" / "workflows" / "wf1" / "agent-w.jsonl",
                [_dump(_assistant("deep", 3))],
            )
        by_ts = {e.ts: e.session for e in _usage(_scan(claude_code, home, {}))}
    assert (by_ts[_ts(1)].run_origin, by_ts[_ts(1)].parent_session_id) == ("interactive", None)
    assert by_ts[_ts(2)].run_origin == "subagent"
    if nested:
        assert by_ts[_ts(3)].run_origin == "subagent"


@settings(max_examples=50)
@given(
    st.lists(
        st.one_of(
            st.sampled_from(["P1", "P2", "P3", None]).map(lambda p: ("u", p)), st.just(("a", None))
        ),
        max_size=12,
    ),
    CUTS,
)
def test_claude_turn_id_is_the_latest_prompt_across_scan_boundaries(items, cuts) -> None:
    """b3e9e42: the turn began in an earlier scan and its events arrive in a later one. Every
    assistant row carries the promptId of the latest user record before it, wherever the scans
    split the file."""
    lines, expected, turn = [], {}, None
    for i, (kind, prompt) in enumerate(items):
        if kind == "u":
            lines.append(_dump(_user(i, "go", **({} if prompt is None else {"promptId": prompt}))))
            turn = prompt or turn
        else:
            lines.append(_dump(_assistant(f"m{i}", i)))
            expected[_ts(i)] = turn
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        rows = _scan_in_pieces(claude_code, home, home / ".claude/projects/p/S1.jsonl", lines, cuts)
    assert {e.ts: e.session.turn_id for e in _usage(rows)} == expected


# --------------------------------------------------------------------------- Codex forks, MCP


def _codex_line(kind: str, ts: str, turn: str) -> dict[str, Any]:
    payload: dict[str, Any]
    if kind == "task_started":
        return {
            "type": "event_msg",
            "timestamp": ts,
            "payload": {"type": "task_started", "turn_id": turn},
        }
    if kind == "user_message":
        return {
            "type": "event_msg",
            "timestamp": ts,
            "payload": {"type": "user_message", "message": "parent prompt"},
        }
    if kind == "call":
        return {
            "type": "response_item",
            "timestamp": ts,
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "arguments": '{"cmd": "ls"}',
                "call_id": "c-" + ts,
            },
        }
    if kind == "interrupt":
        payload = {"type": "turn_aborted", "turn_id": turn, "reason": "interrupted"}
    elif kind == "complete":
        payload = {"type": "task_complete", "turn_id": turn}
    elif kind == "commit":
        payload = {
            "type": "item_completed",
            "turn_id": turn,
            "item": {
                "type": "CommandExecution",
                "id": "ce-" + ts,
                "cwd": "/x",
                "exit_code": 0,
                "command": ["sh", "-c", "git commit -m x"],
                "aggregated_output": "[main 9f9f9f9] x",
            },
        }
    else:
        return _codex_token(0, {}) | {"timestamp": ts}
    return {"type": "event_msg", "timestamp": ts, "payload": payload}


COPIED_KINDS = ["task_started", "user_message", "call", "interrupt", "complete", "commit", "token"]


@settings(max_examples=20)  # each example scans the file twice, whole and in pieces
@given(st.lists(st.sampled_from(COPIED_KINDS), max_size=8), CUTS)
def test_codex_forked_thread_does_not_own_its_copied_history(copied_kinds, cuts) -> None:
    """46c8b9d: a forked thread's file opens with a copy of its parent's history (the lines before
    subagent_history_start_ordinal). Its prompts, interrupts, commits and turns are the parent's,
    not the fork's; only the fork's own lines produce them, wherever the scans split the file."""
    ordinal = len(copied_kinds) + 1
    lines = [
        _dump(
            {
                "type": "session_meta",
                "timestamp": _ts(0, 9),
                "payload": {
                    "id": "F1",
                    "session_id": "F1",
                    "forked_from_id": "P9",
                    "parent_thread_id": "P9",
                    "subagent_history_start_ordinal": ordinal,
                    "cwd": "/x/repo",
                    "model_provider": "openai",
                    "source": "cli",
                },
            }
        )
    ]
    lines += [_dump(_codex_line(kind, _ts(i + 1, 9), "PT")) for i, kind in enumerate(copied_kinds)]
    own = ["task_started", "user_message", "call", "token", "complete"]
    lines += [_dump(_codex_line(kind, _ts(i), "FT1")) for i, kind in enumerate(own)]
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        path = home / ".codex/sessions/2026/07/18/rollout-f.jsonl"
        rows = _scan_in_pieces(codex, home, path, lines, cuts)
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        whole = _scan_in_pieces(
            codex, home, home / ".codex/sessions/2026/07/18/rollout-f.jsonl", lines, []
        )
    own_rows = [
        e
        for e in rows
        if isinstance(e, event.ActivityEvent) or (isinstance(e, UsageEvent) and e.kind == "human")
    ]
    assert all(e.ts >= _ts(0) for e in own_rows), [(e.ts, type(e).__name__) for e in own_rows]
    assert [e.ts for e in _humans(rows)] == [_ts(1)]
    assert {e.turn_id for e in _acts(rows, "turn")} <= {"FT1"}
    assert not _acts(rows, "interrupt") and not _acts(rows, "commit")
    assert {e.event_id for e in rows} == {e.event_id for e in whole}


@settings(max_examples=50)
@given(
    st.integers(0, 3),
    st.lists(st.tuples(st.sampled_from(["namespace", "dunder"]), st.booleans()), max_size=4),
    st.integers(0, 3),
)
def test_codex_each_mcp_call_counts_once_whether_logged_as_a_call_an_item_or_both(
    plain, function_calls, item_only
) -> None:
    """46c8b9d: Desktop logs most MCP calls only as an McpToolCall item, and logs some twice
    (a function_call plus an item with the same id). Each distinct call id is one tool call."""
    records = [
        {
            "type": "event_msg",
            "timestamp": _ts(0),
            "payload": {"type": "task_started", "turn_id": "T1"},
        }
    ]
    for i in range(plain):
        records.append(
            {
                "type": "response_item",
                "timestamp": _ts(1 + i),
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "arguments": "{}",
                    "call_id": f"p{i}",
                },
            }
        )
    for i, (flavour, _paired) in enumerate(function_calls):
        extra = (
            {"namespace": "mcp__srv", "name": "lookup"}
            if flavour == "namespace"
            else {"name": "srv__lookup"}
        )
        records.append(
            {
                "type": "response_item",
                "timestamp": _ts(10 + i),
                "payload": {
                    "type": "function_call",
                    "arguments": "{}",
                    "call_id": f"f{i}",
                    **extra,
                },
            }
        )
    ids = [f"f{i}" for i, (_f, paired) in enumerate(function_calls) if paired]
    ids += [f"item{i}" for i in range(item_only)]
    for i, call_id in enumerate(ids):
        records.append(
            {
                "type": "event_msg",
                "timestamp": _ts(20 + i),
                "payload": {
                    "type": "item_completed",
                    "turn_id": "T1",
                    "item": {
                        "type": "McpToolCall",
                        "id": call_id,
                        "arguments": {},
                        "status": "completed",
                    },
                },
            }
        )
    records.append(
        {
            "type": "event_msg",
            "timestamp": _ts(40),
            "payload": {"type": "task_complete", "turn_id": "T1", "duration_ms": 1000},
        }
    )
    lines = [
        _dump(
            {
                "type": "session_meta",
                "timestamp": _ts(0),
                "payload": {
                    "id": "S1",
                    "session_id": "S1",
                    "cwd": "/x/repo",
                    "model_provider": "openai",
                    "source": "cli",
                },
            }
        ),
        *map(_dump, records),
    ]
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / ".codex/sessions/2026/07/18/rollout-a.jsonl", lines)
        (turn,) = _acts(_scan(codex, home, {}), "turn")
    mcp = len(function_calls) + item_only
    assert turn.attrs["tool_calls"] == plain + mcp
    assert turn.attrs["by_tool"].get("mcp", 0) == mcp


# --------------------------------------------------------------------------- Claude tool ids


def _tool_turns(turns: list[list[list[int]]]) -> list[str]:
    """Lines of turns; each turn a list of assistant records, each a list of tool block ids."""
    lines, n = [], 0
    for t, records in enumerate(turns):
        lines.append(_dump(_user(n, "go", promptId=f"P{t}")))
        n += 1
        for ids in records:
            blocks = [{"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {}} for i in ids]
            lines.append(_dump(_assistant(f"m{n}", n, blocks=blocks)))
            n += 1
        lines.append(
            _dump(
                {
                    "type": "system",
                    "subtype": "turn_duration",
                    "uuid": f"td{t}",
                    "timestamp": _ts(n),
                    "entrypoint": "cli",
                    "sessionId": "S1",
                    "durationMs": 9,
                    "messageCount": 3,
                }
            )
        )
        n += 1
    return lines


TOOL_TURNS = st.lists(
    st.lists(st.lists(st.integers(0, 7), max_size=4), min_size=1, max_size=3),
    min_size=1,
    max_size=4,
)


@settings(max_examples=60)
@given(TOOL_TURNS)
def test_claude_a_relogged_tool_block_counts_once_even_after_its_turn_ended(turns) -> None:
    """2b4237d: Claude Code re-logs earlier blocks after a turn ends. Within one read the
    counted ids span turns, so each turn counts only the tool blocks first seen in it."""
    seen: set[int] = set()
    expected = []
    for records in turns:
        fresh = {i for ids in records for i in ids} - seen
        expected.append(len(fresh))
        seen |= fresh
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / ".claude/projects/p/S1.jsonl", _tool_turns(turns))
        rows = _scan(claude_code, home, {})
    assert [t.attrs["tool_calls"] for t in _acts(rows, "turn")] == expected


@settings(max_examples=50)
@given(st.lists(st.integers(0, 40), min_size=1, max_size=12), CUTS)
def test_claude_open_turn_blocks_count_once_across_scans(ids, cuts) -> None:
    """2b4237d: a block of the open turn re-logged after a scan boundary counts once, and the turn
    row is still the complete one. Ids stay within the carried window (the newest 20), so this
    guards the carry rather than the cap, which the carried-ids test pins."""
    records = [[i] for i in ids]
    lines = _tool_turns([records])
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        rows = _scan_in_pieces(claude_code, home, home / ".claude/projects/p/S1.jsonl", lines, cuts)
    (turn,) = _acts(rows, "turn")
    assert turn.attrs["tool_calls"] == len(set(ids))


@settings(max_examples=60)
@given(TOOL_TURNS, st.booleans())
def test_claude_carried_tool_ids_are_bounded_by_the_open_turn(turns, leave_open) -> None:
    """2b4237d: the watermark must stay small. A closed turn leaves no carried ids; with a turn
    still open, only the ids first seen in that turn are carried, not the history before it."""
    lines = _tool_turns(turns)
    fresh_in_last: set[int] = set()
    if leave_open:
        lines.pop()  # the last turn never closes
        seen = {i for records in turns[:-1] for ids in records for i in ids}
        fresh_in_last = {i for ids in turns[-1] for i in ids} - seen
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / ".claude/projects/p/S1.jsonl", lines)
        wm: dict[str, Any] = {}
        _scan(claude_code, home, wm)
    carried = _only_entry(wm).get("act", {}).get("seen", [])
    assert len(carried) == len(fresh_in_last)


@settings(max_examples=50)
@given(TOOL_TURNS)
def test_claude_subagent_files_carry_no_tool_ids(turns) -> None:
    """2b4237d: a subagent file never closes a turn, so ids carried for it would never be
    dropped and the state file would grow without bound. It carries none."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _append(home / ".claude/projects/p/S1/subagents/agent-a.jsonl", _tool_turns(turns)[:-1])
        wm: dict[str, Any] = {}
        _scan(claude_code, home, wm)
    assert _only_entry(wm).get("act", {}).get("seen", []) == []


# --------------------------------------------------------------------------- hostile input

KEYS = [
    "type",
    "message",
    "usage",
    "payload",
    "info",
    "last_token_usage",
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "input",
    "output",
    "cacheRead",
    "cacheWrite",
    "totalTokens",
    "cost",
    "total",
    "timestamp",
    "cwd",
    "id",
    "uuid",
    "role",
    "content",
    "model",
    "session_id",
    "source",
    "originator",
    "reasoning",
    "reasoning_output_tokens",
    "cached_input_tokens",
    "total_tokens",
    "turn_id",
    "modelId",
    "parentSession",
    "promptId",
    "sessionId",
    "entrypoint",
]
TYPES = [
    "assistant",
    "user",
    "session_meta",
    "event_msg",
    "turn_context",
    "response_item",
    "message",
    "session",
    "model_change",
    "compaction",
    "token_count",
    "user_message",
]


def _typed_noise(pair: tuple[dict[str, Any], str | None]) -> dict[str, Any]:
    body, kind = pair
    return body if kind is None else {**body, "type": kind}


JSON_VALUE: st.SearchStrategy[Any] = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-(10**12), 10**12)
    | st.floats()
    | st.just(BIG)
    | st.text(max_size=8),
    lambda inner: (
        st.lists(inner, max_size=3)
        | st.tuples(
            st.dictionaries(st.sampled_from(KEYS), inner, max_size=4),
            st.none() | st.sampled_from(TYPES),
        ).map(_typed_noise)
    ),
    max_leaves=10,
)
NOISE_LINE = st.one_of(
    JSON_VALUE,
    st.tuples(
        st.dictionaries(st.sampled_from(KEYS), JSON_VALUE, min_size=1, max_size=6),
        st.none() | st.sampled_from(TYPES),
    ).map(_typed_noise),
)


def _assert_scan_survives(agent: str, rel: str, lines: list[str]) -> None:
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        path = home / rel
        _append(path, lines)
        wm: dict[str, Any] = {}
        rows = _scan(MODULES[agent], home, wm)
        assert _only_entry(wm)["off"] == path.stat().st_size, "the scan stopped short of EOF"
    assert any(e.ts == _ts(500) for e in _usage(rows)), "the last good record was lost"


@settings(max_examples=30)
@given(st.sampled_from(sorted(MODULES)), st.lists(NOISE_LINE, max_size=6))
def test_collectors_skip_any_json_line_and_keep_going(agent, noise) -> None:
    """c379958: a valid-but-wrong-shaped line (a scalar, an array, a dict whose nested fields
    are the wrong type or NaN/inf) is skipped, not raised. One bad line never aborts the scan
    or hides the records after it, and the offset still reaches the end of the file."""
    rel, good = _good_file(agent)
    _assert_scan_survives(agent, rel, [*map(_dump, noise), *good])


OVERFLOWING = st.sampled_from([BIG, float("inf"), float("-inf"), float("nan")])
COUNT_FIELDS = {
    "claude_code": [
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ],
    "codex": [
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "total_tokens",
    ],
    "pi": ["input", "output", "cacheRead", "cacheWrite", "totalTokens", "reasoning", "cost"],
}


@given(st.sampled_from(sorted(COUNT_FIELDS)), OVERFLOWING, st.data())
def test_a_token_count_that_overflows_int_never_wedges_the_scan(agent, bad, data) -> None:
    """1cd97d0, e36d73c: 1e400 parses to inf and int(inf) raises OverflowError, which wedged the
    scan at that line forever. Whichever count field holds it, the record is skipped, the
    records after it are collected and the offset moves past it."""
    field = data.draw(st.sampled_from(COUNT_FIELDS[agent]))
    rel, good = _good_file(agent)
    if agent == "claude_code":
        record = _assistant("bad", 0)
        record["message"]["usage"][field] = bad
    elif agent == "codex":
        record = _codex_token(0, {field: bad})
    else:
        record = _pi_message(0, {field: bad})
    _assert_scan_survives(agent, rel, [*good[:-1], _dump(record), good[-1]])


CORRUPT_OFFSET = st.one_of(
    st.integers(max_value=-1),
    st.integers(min_value=10**7),
    st.sampled_from([float("inf"), float("-inf"), float("nan"), -0.5, 1e300]),
    st.none(),
    st.text(alphabet="abcxyz-.", max_size=6),
    st.lists(st.integers(), max_size=2),
    st.dictionaries(st.text(max_size=2), st.integers(), max_size=2),
)


@settings(max_examples=50)
@given(st.sampled_from(sorted(MODULES)), CORRUPT_OFFSET)
def test_a_corrupt_watermark_offset_never_wedges_the_scan(agent, offset) -> None:
    """e36d73c, 9ef18de: a state offset that is inf, NaN, negative, a string or any other junk
    raised (a negative one reached fh.seek and aborted), wedging every later scan. It reads as
    0, the file is read again, and the saved offset is the file's size."""
    rel, lines = _good_file(agent)
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        path = home / rel
        _append(path, lines)
        wm: dict[str, Any] = {}
        _scan(MODULES[agent], home, wm)
        _only_entry(wm)["off"] = offset
        again = _scan(MODULES[agent], home, wm)
        assert _only_entry(wm)["off"] == path.stat().st_size
    assert _usage(again), "a corrupt offset must mean a re-read, not silence"


@given(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(),
        st.floats(),
        st.text(max_size=6),
        st.lists(st.integers(), max_size=2),
        st.dictionaries(st.text(max_size=2), st.integers(), max_size=2),
    ),
    st.integers(min_value=0, max_value=5),
)
def test_safe_int_is_a_non_negative_int_and_never_raises(value, default) -> None:
    """e36d73c, 9ef18de: byte offsets and counts from logs and state are never negative and
    never raise (inf, NaN, junk and negatives fall back to the default)."""
    result = _util.safe_int(value, default)
    assert type(result) is int and result >= 0
    if type(value) is int:
        assert result == (value if value >= 0 else default)


@given(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(),
        st.floats(),
        st.text(max_size=6),
        st.just(10**400),
        st.just(-(10**400)),
    ),
    st.booleans(),
)
def test_pi_cost_is_a_finite_float_or_none(value, wrapped) -> None:
    """e36d73c, 9ef18de: a cost that is NaN, infinite, too big for a float, or a bool (an int
    subclass: `true` would be stored as $1) is dropped; a real number comes through unchanged."""
    result = pi._cost_total({"total": value} if wrapped else value)
    if result is not None:
        assert isinstance(result, float) and math.isfinite(result)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        assert result is None
    else:
        try:
            expected = float(value)
        except OverflowError:
            expected = None
        if expected is not None and math.isfinite(expected):
            assert result == expected
        else:
            assert result is None


@given(
    st.one_of(
        st.none(),
        st.integers(),
        st.floats(),
        st.text(max_size=8),
        st.just(10**400),
        st.lists(st.integers(), max_size=2),
    )
)
def test_epoch_ms_to_iso_never_raises_and_yields_a_usable_timestamp(value) -> None:
    """e36d73c: an out-of-range or infinite epoch (a 1e400 literal) raised OverflowError out of
    the collector. The result is None or a timestamp the sink can cast."""
    result = _util.epoch_ms_to_iso(value)
    assert result is None or event.valid_ts(result)


# --------------------------------------------------------------------------- commit pattern, salt


@given(
    st.integers(min_value=23, max_value=24),
    st.text(alphabet="abcdefghijklmnop-", min_size=1, max_size=12),
)
def test_commit_pattern_rejects_a_long_option_list_in_linear_time(count, name) -> None:
    """2b4237d: the global-option branch could match one `--flag` two ways, so a git line with k
    long options and no commit took 2**k steps (over 1 s from k=20, doubling with each option).
    The pattern still finds the commit after the same options, and rejects `push` quickly."""
    pattern = commits.GIT_COMMIT
    options = " ".join(f"--{name}" for _ in range(count))
    start = time.perf_counter()
    assert pattern.match(f"git {options} push") is None
    assert pattern.match(f"git {options} commit -m x") is not None
    assert time.perf_counter() - start < 0.5


@given(st.binary(max_size=80))
def test_a_salt_file_keys_repos_only_when_it_holds_a_full_text_salt(raw) -> None:
    """2b4237d: a short or non-text repo_key.salt was used as the key salt, so repo keys were
    weak. Now such a file yields no salt (every repo_key stays NULL), and a salt of 32 or more
    characters is used exactly as written, stripped of surrounding whitespace."""
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        text = ""
    expected = text.encode("utf-8") if len(text) >= 32 else b""
    load_salt = repo_keys._load_salt
    previous = os.environ.get("AUT_STATE")
    with tempfile.TemporaryDirectory() as d:
        salt_file = Path(d) / "repo_key.salt"
        salt_file.write_bytes(raw)
        salt_file.chmod(0o600)
        os.environ["AUT_STATE"] = str(Path(d) / "state.json")
        try:
            got = load_salt(None)
        finally:
            if previous is None:
                os.environ.pop("AUT_STATE", None)
            else:
                os.environ["AUT_STATE"] = previous
    assert got == expected
