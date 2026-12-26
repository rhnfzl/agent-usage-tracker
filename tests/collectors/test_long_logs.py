"""A log chunk too large to hold is parsed while it is read, with the rows of a held one."""

from __future__ import annotations

import copy
import json
import subprocess
import tracemalloc
from collections import Counter

import pytest

from agent_usage_tracker.collectors import _util, claude_code, codex, pi
from agent_usage_tracker.collectors.usage_cache import cache_path, usage_reads
from agent_usage_tracker.event import CollectorUnavailable
from codex_pi_helpers import (T, _acts, _codex_fixture, _collect, _ev, _item, _meta, _pi_fixture,
                              _tok, _um_item, _usage)
from test_activity import _git_repo
from test_codex_archive import ZSTD, needs_zstd
from test_read_horizon import consume, source

ROLLOUT = ".codex/sessions/2026/03/01/rollout-one.jsonl"


@pytest.fixture(autouse=True)
def private_config(tmp_path, monkeypatch):
    monkeypatch.setenv("AUT_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("AUT_USAGE_CACHE", raising=False)


def _native(record: dict) -> bytes:
    """A record in the key order and spacing Codex writes."""
    head = {k: record[k] for k in ("timestamp", "ordinal", "type", "payload") if k in record}
    return json.dumps(head, separators=(",", ":")).encode() + b"\n"


def _rec(kind: str, second: int, **payload) -> dict:
    return {"type": kind, "timestamp": T(second), "payload": payload}


def _write(path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _compress(path):
    subprocess.run([ZSTD, "-q", "-f", "--rm", str(path)], check=True)
    return path.with_name(path.name + ".zst")


def _drained(mod, home):
    """Every row and the final watermark, one chunk per pass."""
    wm, rows = {}, []
    while True:
        before = copy.deepcopy(wm)
        rows += _collect(mod, home, wm)
        if wm == before:
            return rows, wm


def _claude_log() -> bytes:
    def rec(kind, i, message, **kw):
        return json.dumps({"type": kind, "uuid": f"u{i}", "sessionId": "s", "timestamp": T(i),
                           "entrypoint": "cli", "cwd": "/x/repo", "promptId": "p", **kw,
                           "message": message}).encode() + b"\n"

    lines = [rec("user", 1, {"content": "please tidy"}), b'{"cut": \n']
    for i in range(2, 9):
        lines.append(rec("assistant", i, {"id": f"m{i // 2}", "usage": {"input_tokens": i}},
                         requestId="r"))
    return b"".join([*lines, rec("user", 9, {"content": "no, the other way"}), b'{"type": "user"'])


@pytest.mark.parametrize("max_lines", [50000, 3])
@pytest.mark.parametrize("usage", [False, True])
def test_a_streamed_chunk_gives_the_rows_and_watermark_of_a_held_one(tmp_path, monkeypatch, usage,
                                                                     max_lines):
    repo = _git_repo(tmp_path, "https://example.com/owner/repo.git")
    _codex_fixture(tmp_path, repo)
    _pi_fixture(tmp_path, repo)
    _write(tmp_path / ".claude/projects/p/s.jsonl", _claude_log())
    monkeypatch.setattr(_util, "_MAX_LINES", max_lines)
    monkeypatch.setenv("AUT_USAGE_CACHE", "off")

    def read(mod):
        if not usage:
            return _drained(mod, tmp_path)
        with usage_reads():
            return _drained(mod, tmp_path)

    for mod in (claude_code, codex, pi):
        monkeypatch.setattr(_util, "_HOLD_BYTES", 1 << 30)
        held = read(mod)
        monkeypatch.setattr(_util, "_HOLD_BYTES", 0)
        assert held[0] and read(mod) == held


def _peak(read) -> int:
    tracemalloc.start()
    try:
        read()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


FILL = "x" * 100_000


@pytest.mark.parametrize("compressed", [False, pytest.param(True, marks=needs_zstd)])
@pytest.mark.parametrize("prompt", [False, True])
def test_a_long_codex_log_is_not_held(tmp_path, monkeypatch, compressed, prompt):
    """Without a user_message the look-ahead has to hold the kept lines, but never parsed records."""
    monkeypatch.setattr(_util, "_HOLD_BYTES", 1_000_000)
    records = [_meta("one", source="cli")]
    if prompt:
        records.append(_ev(T(1), type="user_message", message="tidy"))
    kind = "response_item" if prompt else "compacted"
    records += [_rec(kind, 2, type="message", output=[FILL]) for _ in range(300)]
    path = _write(tmp_path / ROLLOUT, b"".join(map(_native, [*records, _tok(T(3))])))
    if compressed:
        _compress(path)
    rows = []
    assert _peak(lambda: rows.extend(_collect(codex, tmp_path))) < 6_000_000       # of 30 MB
    assert len(_usage(rows)) == 1


def test_a_long_claude_log_is_not_held(tmp_path, monkeypatch):
    monkeypatch.setattr(_util, "_HOLD_BYTES", 1_000_000)
    lines = [{"type": "user", "uuid": str(i), "sessionId": "s", "timestamp": T(1), "message": {
        "content": [{"type": "tool_result", "tool_use_id": "t", "content": FILL}]}} for i in range(300)]
    path = _write(tmp_path / ".claude/projects/p/s.jsonl",
                  b"".join(json.dumps(line).encode() + b"\n" for line in lines))
    wm: dict = {}
    assert _peak(lambda: _collect(claude_code, tmp_path, wm)) < 6_000_000          # of 30 MB
    assert wm["files"][str(path)]["off"] == path.stat().st_size


@pytest.mark.parametrize("replace", [False, True])
def test_a_log_cut_while_its_chunk_is_parsed_waits_for_the_next_run(tmp_path, monkeypatch, replace):
    monkeypatch.setattr(_util, "_HOLD_BYTES", 0)
    path = tmp_path / "a.jsonl"
    lines = [f"{i:09d}\n".encode() for i in range(5000)]
    path.write_bytes(b"".join(lines))
    base = source(lambda: [str(path)])
    real, cut = _util.LongChunk.lines, []

    def cutting(self, cur, off):
        for i, raw in enumerate(real(self, cur, off)):
            if i == 1 and not cut:
                cut.append(True)
                path.write_bytes(b"new\n")
            yield raw

    monkeypatch.setattr(_util.LongChunk, "lines", cutting)
    wm: dict = {}
    assert consume(base, tmp_path, wm)[0] == [] and cut
    assert wm["files"] == {}
    if replace:                 # regrown past the bytes already read
        path.write_bytes(b"other\n" * 20000)
    rows, _ = consume(base, tmp_path, wm)
    assert [r["event_id"] for r in rows] == (["other"] * 20000 if replace else ["new"])


def test_a_read_that_fails_inside_a_long_chunk_leaves_the_log_for_the_next_scan(tmp_path, monkeypatch,
                                                                               capsys):
    monkeypatch.setattr(_util, "_HOLD_BYTES", 0)
    path = _write(tmp_path / ".claude/projects/p/s.jsonl", _claude_log())
    other = _write(tmp_path / ".claude/projects/p/z.jsonl", _claude_log().replace(b'"m', b'"n'))
    real = _util._complete_lines

    def failing(name, *args):
        for i, raw in enumerate(real(name, *args)):
            if name == str(path) and i == 4:
                raise OSError("disk error")
            yield raw

    monkeypatch.setattr(_util, "_complete_lines", failing)
    wm: dict = {}
    with usage_reads(), pytest.raises(CollectorUnavailable, match="1 file"):
        _collect(claude_code, tmp_path, wm)
    assert list(wm["files"]) == [str(other)]
    assert "1 malformed" in capsys.readouterr().err         # the other log's, not this one's too
    monkeypatch.setattr(_util, "_complete_lines", real)
    assert len(_usage(_collect(claude_code, tmp_path, wm))) == 4


@needs_zstd
def test_an_archive_that_breaks_off_is_unreadable_and_nothing_of_it_is_kept(tmp_path, capsys):
    import random
    noise = random.Random(1)
    # The user_message ends the look-ahead, so the cut line is counted before the archive breaks off.
    records = [_native(_ev(T(0), type="user_message", message="tidy")), b"cut\n",
               *(_native(_rec("event_msg", 1, type="x", text=noise.randbytes(3000).hex()))
                 for _ in range(400)), _native(_tok(T(2)))]
    archive = _compress(_write(tmp_path / ROLLOUT, b"".join(records)))
    whole = archive.read_bytes()
    archive.write_bytes(whole[:len(whole) * 3 // 4])
    seen = []
    real = codex._decompressed

    def counted(path):
        for raw in real(path):
            seen.append(raw)
            yield raw

    wm: dict = {}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(codex, "_decompressed", counted)
        with usage_reads(), pytest.raises(CollectorUnavailable):
            _collect(codex, tmp_path, wm)
    assert len(seen) > 100 and wm["files"] == {} and not cache_path().exists()
    assert "malformed" not in capsys.readouterr().err
    archive.write_bytes(whole)
    assert len(_usage(_collect(codex, tmp_path, wm))) == 1


@needs_zstd
def test_an_archive_chunk_is_decompressed_once_and_may_lack_its_last_newline(tmp_path, monkeypatch):
    data = b"".join(map(_native, [_meta("one", source="cli"), _tok(T(1)), _tok(T(2))])).rstrip(b"\n")
    _compress(_write(tmp_path / ROLLOUT, data))
    real, opened = codex._decompressed, []
    monkeypatch.setattr(codex, "_decompressed", lambda path: opened.append(path) or real(path))
    wm: dict = {}
    assert len(_usage(_collect(codex, tmp_path, wm))) == 2 and len(opened) == 1
    [entry] = wm["files"].values()
    assert (entry["off"], entry["complete"]) == (len(data), True)


# --------------------------------------------------------------------------------------------
# Codex: records that need no parse


COMPACTED = _rec("compacted", 1, message="user_message", replacement_history=[{"type": "message"}])
ITEM = _rec("response_item", 1, type="function_call", name="shell", arguments="{}", call_id="c")


def test_only_a_whole_record_with_the_native_head_is_dropped():
    compacted, item = _native(COMPACTED), _native(ITEM)
    numbered = _native({**ITEM, "ordinal": 7})
    assert codex._rowless(compacted, False) and codex._rowless(compacted, True)
    assert codex._rowless(item, True) and codex._rowless(numbered, True)
    assert not codex._rowless(item, False)                  # a scan counts tool calls
    for line in (_native(_tok(T(1))),
                 json.dumps(COMPACTED).encode() + b"\n",    # another key order and spacing
                 compacted[:-9] + b"\n",                    # cut
                 compacted[:40] + item, compacted.rstrip(b"\n") + item):    # a lost newline
        assert not codex._rowless(line, True)


@pytest.mark.parametrize("usage", [False, True])
@pytest.mark.parametrize("max_lines", [50000, 2])
def test_dropped_records_change_no_row_offset_or_malformed_count(tmp_path, monkeypatch, usage,
                                                                 max_lines, capsys):
    root = tmp_path / ".codex/sessions/2026/03/01"
    tail = [_ev(T(4), type="task_started", turn_id="t"), COMPACTED, ITEM, _tok(T(5)), _tok(T(6), 7),
            _ev(T(7), type="task_complete", turn_id="t"), COMPACTED]
    fork = _meta("fork", source="cli", forked_from_id="p", subagent_history_start_ordinal=5)
    copied = [COMPACTED, ITEM, _ev(T(1), type="user_message", message="copied"), ITEM]
    _write(root / "rollout-fork.jsonl", b"".join(map(_native, [fork, *copied, *tail])))
    modern = _ev(T(3), type="user_message", message="tidy")
    _write(root / "rollout-old.jsonl", b"".join(map(_native, [
        _meta("old", source="cli"), COMPACTED, _um_item(T(3), "t", "tidy"), modern, *tail])))
    _write(root / "rollout-cut.jsonl", b"".join([
        _native(_meta("cut", source="cli")), _native(COMPACTED)[:40] + _native(ITEM), b"\n",
        *map(_native, tail)]))
    monkeypatch.setattr(_util, "_MAX_LINES", max_lines)
    monkeypatch.setenv("AUT_USAGE_CACHE", "off")

    def read():
        if not usage:
            found = _drained(codex, tmp_path)
        else:
            with usage_reads():
                found = _drained(codex, tmp_path)
        return found, capsys.readouterr().err

    dropped = read()
    monkeypatch.setattr(codex, "_rowless", lambda raw, usage: False)
    assert read() == dropped
    assert "malformed" in dropped[1] and len(_usage(dropped[0][0])) == 6


@pytest.mark.parametrize("spelled", [b"user_message", b"user\\u005fmessage"])
def test_a_later_user_message_is_known_before_the_first_row(tmp_path, spelled):
    """An older file repeats one prompt as an item and as a user_message; the item is not a prompt."""
    records = [_meta("one", source="cli"), _um_item(T(1), "t", "tidy"),
               _item(T(1), "t", type="AgentMessage", text="user_message \u2713"),
               _ev(T(1), type="user_message", message="tidy")]
    data = b"".join(map(_native, records)).replace(b'"type":"user_message"',
                                                   b'"type":"' + spelled + b'"')
    path = _write(tmp_path / ROLLOUT, data)
    wm: dict = {}
    assert len(_acts(_collect(codex, tmp_path, wm), "steer")) == 1
    assert wm["files"][str(path)]["has_um"] is True


def test_records_are_parsed_one_at_a_time():
    parsed = codex.parsed_records(iter([_native(_tok(T(1))), b"cut\n"]), 0, {}, skipped := Counter())
    assert next(parsed).type == "event_msg" and not skipped
    assert list(parsed) == [] and skipped == {"malformed": 1}
