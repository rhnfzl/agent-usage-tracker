"""Properties for collector, watermark, export and delivery fixes that landed upstream.

Each test states an invariant that must hold for every input of a given shape. The docstring names
the commit(s) whose bug the property pins. Every example builds its own temporary directory: a
function-scoped ``tmp_path`` would be shared by all examples of one ``@given`` test.

Skipped: ed45f71 changes only a test assertion (no runtime defect); the report-card half of
1cf7616 lives in literal enum tuples inside a report builder that needs a populated store, so only
its drafting alias is pinned here. Of 8faaaa3, only the varint, attachment, Pi stop-reason and JSON
credential parts are pinned; the Cursor chat reader's summary and message-cap handling needs a full
SQLite chat store, so it is not.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import string
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from agent_usage_tracker import coverage, harness_inventory, push, scan
from agent_usage_tracker.collectors import _util, codex, cursor_cli, drain
from agent_usage_tracker.collectors import activitywatch as aw
from agent_usage_tracker.config import Config
from agent_usage_tracker.event import UsageEvent
from agent_usage_tracker.improve import draft_adapters, evidence
from agent_usage_tracker.improve import t3 as improve_t3
from agent_usage_tracker.improve import turn_revisions
from agent_usage_tracker.redact import redact

INT64_MAX = 2**63 - 1


def _config(home: Path, **kw: Any) -> Config:
    fields: dict[str, Any] = {"machine": "test", "agents": (), "webhook_url": None,
                              "webhook_secret": None, "pg_dsn": None, "home": home}
    return Config(**{**fields, **kw})


# --------------------------------------------------------------------------------------------
# 9059af5: a watermark fingerprints the bytes before its offset


def _line_source(path: Path):
    """A collector over one file whose event ids are the stripped lines."""

    def collect(cfg, wm):
        def rows(_path, _cur, _off, lines, _skipped):
            return [UsageEvent(raw.decode().strip(), "2020-01-01T00:00:00Z", "test", None, None)
                    for raw in lines]

        yield from _util.file_batches("test", [str(path)], wm.setdefault("files", {}),
                                      lambda st: {"off": 0, "ino": st.st_ino}, rows)

    return collect


def _scan_ids(collect, home: Path, wm: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for batches in drain(collect, _config(home), wm, "test"):
        for rows, advance in batches:
            ids.extend(row.event_id for row in rows)
            advance()
    return ids


_OLD_BODY = st.text(alphabet=string.digits, min_size=1, max_size=4)


@settings(max_examples=10)
@given(old=st.lists(_OLD_BODY, min_size=1, max_size=4),
       new=st.lists(_OLD_BODY, min_size=1, max_size=8))
def test_an_in_place_rewrite_is_read_from_its_start_when_the_consumed_bytes_changed(old, new):
    """9059af5: a file rewritten in place (same inode) that had regrown past the saved offset was
    read from the offset, so the start of the new content was skipped. Old lines start with 'o'
    and new ones with 'n', so the bytes before the offset differ; the rewrite must be read whole."""
    old_lines = [f"o{body}" for body in old]
    new_lines = [f"n{body}" for body in new]
    old_bytes = "".join(line + "\n" for line in old_lines).encode()
    new_bytes = "".join(line + "\n" for line in new_lines).encode()
    assume(len(new_bytes) > len(old_bytes))
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        path = home / "a.jsonl"
        path.write_bytes(old_bytes)
        collect = _line_source(path)
        wm: dict[str, Any] = {}
        _scan_ids(collect, home, wm)
        with path.open("wb") as stream:          # O_TRUNC keeps the inode
            stream.write(new_bytes)
        assert path.stat().st_size > wm["files"][str(path)]["off"]
        got = _scan_ids(collect, home, wm)
    assert got == new_lines


# --------------------------------------------------------------------------------------------
# 9059af5: a token count above int64 is never sent and never wedges its batch


_COUNT_FIELDS = ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
                 "reasoning_tokens", "total_tokens"]


@given(st.integers(min_value=INT64_MAX + 1, max_value=2**100), st.sampled_from(_COUNT_FIELDS))
def test_a_count_above_int64_is_dropped_and_its_neighbours_still_go_out(big, field):
    """9059af5: one token count above int64 made every INSERT of its batch fail, so the collector
    wedged for good. Such a row is counted as malformed and never sent; the rows beside it are."""
    bad = UsageEvent(event_id="bad", ts="2026-11-30T10:00:00+00:00", agent="claude_code",
                     model="m", provider="anthropic", machine="m", total_tokens=1)
    setattr(bad, field, big)
    good = UsageEvent(event_id="good", ts="2026-11-30T10:00:00+00:00", agent="claude_code",
                      model="m", provider="anthropic", machine="m", input_tokens=5,
                      total_tokens=5)
    sent: list[Any] = []
    advanced: list[bool] = []
    run = scan._CollectorPass(scan._blank_agent_tally(), lambda batch: sent.extend(batch))
    run.take(([bad, good], lambda: advanced.append(True)))
    run.flush()
    assert [row.event_id for row in sent] == ["good"]
    assert advanced == [True]
    assert run.diagnostics.snapshot()["skipped"] == {"malformed_records": 1}


@given(st.integers(min_value=-2, max_value=2**70))
def test_count_field_accepts_exactly_the_int64_range(value):
    """9059af5: count_field passed any integer through, so an out-of-range count reached the sink.
    It accepts exactly 0 .. INT64_MAX and raises (a malformed record) for everything else."""
    in_range = 0 <= value <= INT64_MAX
    try:
        got = _util.count_field({"n": value}, "n")
    except ValueError:
        assert not in_range
    else:
        assert in_range and got == value


# --------------------------------------------------------------------------------------------
# 9059af5: a turn snapshot is replaced only by one that covers every aggregate it holds

_TOOLS = st.sampled_from(["bash", "read", "edit"])
_COUNT = st.integers(min_value=0, max_value=6)


@st.composite
def _snapshots(draw: st.DrawFn) -> dict[str, Any]:
    # Revision sources are a non-empty list of names; the new one must cover the old one's.
    snap: dict[str, Any] = {
        "revision_sources": sorted(set(draw(st.lists(st.sampled_from("abc"), min_size=1,
                                                     max_size=3))))}
    for key in ("tool_calls", "tool_errors", "max_identical_run", "message_count", "hook_blocks"):
        if draw(st.booleans()):
            snap[key] = draw(_COUNT)
    if draw(st.booleans()):
        snap["by_tool"] = draw(st.dictionaries(_TOOLS, _COUNT, max_size=3))
    for flag in ("retry_flag", "runaway_flag"):
        if draw(st.booleans()):
            snap[flag] = draw(st.booleans())
    return snap


@settings(max_examples=50)
@given(_snapshots(), _snapshots())
def test_a_snapshot_covers_a_stored_one_only_if_no_aggregate_of_it_is_larger(old, new):
    """9059af5: _snapshot_covers compared only tool_calls and tool_errors, so a snapshot with a
    smaller message_count, by_tool, hook_blocks or longest run, or with a turned-off flag, could
    replace a fuller one. If the new one is accepted, nothing the old one counted has shrunk."""
    if not push._snapshot_covers(old, new):
        return
    assert set(old.get("revision_sources", [])) <= set(new["revision_sources"])
    for key in ("tool_calls", "tool_errors", "max_identical_run", "message_count", "hook_blocks"):
        assert new.get(key, 0) >= old.get(key, 0), key
    for flag in ("retry_flag", "runaway_flag"):
        assert not (old.get(flag) is True and new.get(flag) is not True), flag
    for tool, count in old.get("by_tool", {}).items():
        assert new.get("by_tool", {}).get(tool, 0) >= count, tool


@settings(max_examples=50)
@given(_snapshots(), st.sampled_from(["message_count", "hook_blocks", "max_identical_run",
                                     "tool_calls", "by_tool"]),
       st.sampled_from(["x", -1, 1.5, None, True, ["a"]]))
def test_a_malformed_aggregate_in_the_stored_snapshot_is_never_replaced(old, key, junk):
    """9059af5: anything malformed fails closed. A stored snapshot holding a junk aggregate is never
    replaced, whatever the new scan says."""
    stored = {**old, key: junk}
    new = {**old, "message_count": 99, "tool_calls": 99, "hook_blocks": 99,
           "max_identical_run": 99, "by_tool": {"bash": 99, "read": 99, "edit": 99}}
    assert not push._snapshot_covers(stored, new)


# --------------------------------------------------------------------------------------------
# 9059af5: a quoted secret with spaces is redacted whole


_SECRET_WORD = st.text(alphabet=string.ascii_uppercase, min_size=6, max_size=12)


@settings(max_examples=50)
@given(
    words=st.lists(_SECRET_WORD, min_size=2, max_size=4),
    key=st.sampled_from(["password", "secret", "token", "api_key", "pwd"]),
    sep=st.sampled_from(["=", ": ", " = ", ":"]),
    quote=st.sampled_from(['"', "'"]),
    closed=st.booleans(),
)
def test_every_word_of_a_quoted_secret_is_redacted_whatever_its_spaces(
        words, key, sep, quote, closed):
    """9059af5: `password = "a b c"` leaked all but its first word, because a bare value ends at
    the first space. A quoted value is taken whole up to its closing quote, or to the end of the
    line when it never closes; the text after a closed quote survives."""
    tail = f"{quote} tail" if closed else ""
    text = f"x {key}{sep}{quote}{' '.join(words)}{tail}"
    out = redact(text)
    for word in words:
        assert word not in out, (text, out)
    if closed:
        assert out.endswith(" tail"), out


# --------------------------------------------------------------------------------------------
# 4096a73: ActivityWatch keeps this Mac's buckets when the server reports another hostname

_HOST = st.text(alphabet="abcdefgh-", min_size=1, max_size=8)


@settings(max_examples=30)
@given(server=_HOST, local=_HOST)
def test_buckets_of_this_mac_are_found_by_its_local_name_when_the_server_reports_another(
        server, local):
    """4096a73: after the Mac hostname changed, the server's /api/0/info name matched no bucket and
    the collector stopped. Each bucket is picked by its exact hostname, so when the server's name
    has none, this Mac's LocalHostName (scutil) selects its own window and AFK buckets."""
    assume(server != local)
    host = f"{local}.local"
    buckets = {
        f"aw-watcher-window_{host}": {"type": "currentwindow", "hostname": host,
                                      "metadata": {"start": "2026-01-01T00:00:00Z"}},
        f"aw-watcher-afk_{host}": {"type": "afkstatus", "hostname": host, "metadata": {}},
    }

    def http(cfg, method, path, body=None):
        if path == "/api/0/info":
            return {"hostname": f"{server}.example"}
        return buckets

    def scutil(args, **kwargs):
        assert args == ["/usr/sbin/scutil", "--get", "LocalHostName"]
        return subprocess.CompletedProcess(args, 0, f"{local}\n")

    cfg = _config(Path(tempfile.gettempdir()), agents=("activitywatch",))
    with mock.patch.object(aw, "_http", http), \
            mock.patch.object(aw, "_DARWIN", True), \
            mock.patch.object(aw.subprocess, "run", side_effect=scutil):
        found = aw._buckets(cfg)
    assert found is not None
    assert found[:2] == (f"aw-watcher-window_{host}", f"aw-watcher-afk_{host}")


# --------------------------------------------------------------------------------------------
# 4435b40: a Codex home that holds only archived rollouts is read, with the same event ids

_TURN = "2026-07-18T10:00:{:02d}Z"


def _codex_rollout(tokens: list[tuple[int, int]]) -> list[dict[str, Any]]:
    meta = {"id": "s1", "session_id": "s1", "cwd": "/x/repo", "source": "cli",
            "model_provider": "openai"}
    rows: list[dict[str, Any]] = [{"type": "session_meta", "timestamp": _TURN.format(0),
                                   "payload": meta}]
    rows.append({"type": "event_msg", "timestamp": _TURN.format(1), "payload": {
        "type": "user_message", "message": "question"}})
    for i, (inp, out) in enumerate(tokens, start=2):
        rows.append({"type": "event_msg", "timestamp": _TURN.format(i), "payload": {
            "type": "token_count", "info": {"last_token_usage": {
                "input_tokens": inp, "cached_input_tokens": 0, "output_tokens": out,
                "reasoning_output_tokens": 0, "total_tokens": inp + out}}}})
    return rows


def _codex_ids(home: Path) -> set[str]:
    cfg = Config(machine="test", agents=("codex",), webhook_url=None, webhook_secret=None,
                 pg_dsn=None, home=home, repo_key_salt="test-salt")
    ids: set[str] = set()
    for events, commit in codex.collect(cfg, {}):
        ids.update(event.event_id for event in events)
        commit()
    return ids


@settings(max_examples=6)
@given(st.lists(st.tuples(st.integers(1, 5000), st.integers(1, 5000)), min_size=1, max_size=4))
def test_a_rollout_moved_to_archived_sessions_keeps_its_event_ids_with_no_active_directory(tokens):
    """4435b40: collect() returned nothing when sessions/ was absent, so a Codex home that held only
    archived_sessions/ was never read. The same rollout gives the same event ids in either place."""
    rows = _codex_rollout(tokens)
    with tempfile.TemporaryDirectory() as d:
        live = Path(d) / "live"
        archived = Path(d) / "archived"
        live_file = live / ".codex/sessions/2026/07/18/rollout-s1.jsonl"
        live_file.parent.mkdir(parents=True)
        live_file.write_text("".join(json.dumps(r) + "\n" for r in rows))
        before = _codex_ids(live)
        moved = archived / ".codex/archived_sessions/rollout-s1.jsonl"
        moved.parent.mkdir(parents=True)
        moved.write_text(live_file.read_text())
        live_file.unlink()
        after = _codex_ids(archived)
    assert before
    assert after == before


# --------------------------------------------------------------------------------------------
# 9730ef1: T3 is a harness reader only once its cutover is configured


@settings(max_examples=10)
@given(
    others=st.frozensets(st.sampled_from(["claude_code", "codex", "pi", "cursor"]), max_size=4),
    with_t3=st.booleans(),
    cutover=st.booleans(),
)
def test_t3_is_a_qualified_reader_only_when_its_cutover_is_configured(others, with_t3, cutover):
    """9730ef1: the t3 collector reads nothing without t3_activity_since, so coverage must not count
    the T3 Code harness as read until the cutover is set; otherwise recent T3 use goes
    unreported."""
    agents = others | {"t3"} if with_t3 else others
    real_discover = harness_inventory.discover
    seen: list[frozenset[str]] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["readers"])
        return real_discover(*args, **kwargs)

    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        cfg = _config(home, agents=tuple(sorted(agents)),
                      t3_activity_since="2026-11-01T00:00:00+00:00" if cutover else None)
        env = {"AUT_STATE": str(home / "state.json"), "AUT_CONFIG": str(home / "config.toml")}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(harness_inventory, "discover", side_effect=spy):
            coverage.build_report(cfg)
    expected = frozenset(agents) if cutover else frozenset(agents) - {"t3"}
    assert seen and all(readers == expected for readers in seen)


# --------------------------------------------------------------------------------------------
# e04e606: a Codex turn is described by the turn_context recorded for that turn, or not at all


_CONTEXT = st.tuples(
    st.sampled_from([None, "", "model-a", "model-b"]),
    st.sampled_from([None, "relative/dir", "/work/one", "/work/two"]),
)


def _valid_context(model: object, cwd: object) -> bool:
    return (isinstance(model, str) and bool(model) and isinstance(cwd, str)
            and Path(cwd).is_absolute())


@settings(max_examples=15)
@given(st.lists(_CONTEXT, max_size=4))
def test_a_completed_turn_is_observed_only_when_its_recorded_contexts_agree(contexts):
    """e04e606: a turn's model and cwd were taken from session metadata, so a resumed or mixed
    session could describe a turn with the wrong context. The boundary of a turn carries its own
    recorded context: missing with no record, ambiguous when a record is invalid or records
    disagree, observed (with that model and cwd) only when every record agrees and is valid."""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "rollout.jsonl"

        def record(kind: str, **payload: Any) -> dict[str, Any]:
            return {"type": kind, "timestamp": "2026-11-02T09:00:00Z", "payload": payload}

        rows = [record("session_meta", id="session", cwd="/work/one"),
                record("event_msg", type="task_started", turn_id="t")]
        for model, cwd in contexts:
            rows.append(record("turn_context", turn_id="t", model=model, cwd=cwd))
        rows += [record("event_msg", type="user_message", message="check"),
                 record("event_msg", type="task_complete", turn_id="t")]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        session = evidence.read_session(path, "codex")
    [boundary] = [event for event in session["events"] if event["kind"] == "boundary"]
    got = boundary.get("turn_context")
    if not contexts:
        assert got == {"status": "missing"}
    elif all(_valid_context(m, c) for m, c in contexts) and len(set(contexts)) == 1:
        model, cwd = contexts[0]
        assert got is not None and got["status"] == "observed"
        assert (got["model"], got["cwd"]) == (model, cwd)
    else:
        assert got == {"status": "ambiguous"}


# --------------------------------------------------------------------------------------------
# 9c14517: an unchanged setup file has its digest, whatever ctime its open handle reports


@settings(max_examples=15)
@given(st.binary(max_size=200), st.integers(min_value=1, max_value=10**9))
def test_an_unchanged_setup_file_keeps_its_digest_when_the_handle_ctime_differs(contents, skew):
    """9c14517: on Windows the path and the open handle report different ctimes, so a stable file
    was refused as changed while reading. Only size, mtime and identity decide a change."""
    real_fstat = os.fstat

    def handle_ctime_differs(fd: int) -> Any:
        st_real = real_fstat(fd)
        return SimpleNamespace(st_mode=st_real.st_mode, st_ino=st_real.st_ino,
                               st_dev=st_real.st_dev, st_size=st_real.st_size,
                               st_mtime_ns=st_real.st_mtime_ns,
                               st_ctime_ns=st_real.st_ctime_ns + skew)

    with tempfile.TemporaryDirectory() as d:
        root = Path(d).resolve()
        (root / "setup.json").write_bytes(contents)
        with mock.patch.object(turn_revisions.os, "fstat", side_effect=handle_ctime_differs):
            digest = turn_revisions._file_digest(root, ("setup.json",))
    assert digest == hashlib.sha256(contents).hexdigest()


# --------------------------------------------------------------------------------------------
# 8faaaa3: a protobuf varint longer than ten bytes is refused, not read to its end


@given(st.integers(min_value=10, max_value=40), st.integers(min_value=0, max_value=127))
def test_a_protobuf_varint_longer_than_ten_bytes_is_refused(run, terminal):
    """8faaaa3: a run of continuation bytes longer than a 64-bit varint can need is a malformed
    blob. It must raise ValueError rather than scan on to whatever byte ends it."""
    blob = bytes([0x80]) * run + bytes([terminal])
    with pytest.raises(ValueError):
        cursor_cli._varint(blob, 0)


# --------------------------------------------------------------------------------------------
# 1cf7616: a drafting preference for the Cursor CLI's own name selects the Cursor adapter


_CLI_NAMES = {"cursor_cli": "cursor", "cursor_agent": "cursor", "cursor-agent": "cursor",
              "claude_code": "claude"}


@given(st.sampled_from(sorted(_CLI_NAMES)))
def test_a_preferred_collector_name_for_a_drafting_cli_ranks_that_cli_first(name):
    """1cf7616: cursor_cli was not an alias of the Cursor drafting adapter, so a preference naming
    the Cursor CLI by its collector name was ignored and another CLI was drafted instead."""
    rows = [{"cli": cli, "available": True, "quota": 0.5}
            for cli in draft_adapters.NAMES if cli not in draft_adapters.LOCAL]
    usable, _ = draft_adapters.select(rows, {name}, [])
    assert usable[0]["cli"] == _CLI_NAMES[name]
    assert usable[0]["reason"]["preferred_harness"] is True


# --------------------------------------------------------------------------------------------
# 8faaaa3: an attachment's content never becomes evidence text


_ATTACHMENT = st.sampled_from(["image", "file", "document", "audio", "video", "resource"])
_WORDS = st.text(alphabet=string.ascii_letters, min_size=8, max_size=20)


@settings(max_examples=40)
@given(_ATTACHMENT, _WORDS, _WORDS)
def test_an_attachment_block_is_left_out_of_the_text_and_marks_the_event_truncated(
        kind, secret, kept):
    """8faaaa3: an attached file's text joined the evidence text, so incomplete native evidence was
    judged as if it were the whole message. The attachment is omitted, marked, and the event is
    flagged as truncated; the text blocks around it are kept."""
    assume(secret not in kept and kept not in secret)
    assume(secret not in "Attachment omitted")     # the marker line must not hold the secret
    blocks = [{"type": "text", "text": kept}, {"type": kind, "text": secret}]
    event = evidence.trace_event("codex", "session", "reply", "id", blocks, "2026-11-02T09:00:00Z")
    assert secret not in event["text"]
    assert kept in event["text"]
    assert event["truncated"] is True


@settings(max_examples=15)
@given(st.sampled_from(["stop", "aborted", "length", "error", "toolUse", "other"]), _WORDS)
def test_only_a_stop_reason_that_ends_a_turn_closes_a_pi_turn(reason, text):
    """8faaaa3: a Pi assistant message stopped by an error closed its turn as an aborted boundary,
    so an incomplete turn looked finished. Only stop, aborted and length end a turn; any other stop
    reason leaves it open, with no boundary event."""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "session.jsonl"
        stamp = "2026-11-02T09:00:{:02d}Z"
        rows = [
            {"type": "session", "id": "s1", "cwd": "/work/repo", "timestamp": stamp.format(0)},
            {"type": "message", "id": "e1", "parentId": None, "timestamp": stamp.format(1),
             "message": {"role": "user", "content": "question"}},
            {"type": "message", "id": "e2", "parentId": "e1", "timestamp": stamp.format(2),
             "message": {"role": "assistant", "content": [{"type": "text", "text": text}],
                         "stopReason": reason}},
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        session = evidence.read_session(path, "pi")
    boundaries = [event for event in session["events"] if event["kind"] == "boundary"]
    assert bool(boundaries) == (reason in {"stop", "aborted", "length"}), reason
    for boundary in boundaries:
        assert boundary["text"] == ("turn_complete" if reason == "stop" else "turn_aborted")


_JSON_CREDENTIAL = st.sampled_from(["password", "secret", "token", "api_key", "cookie"])


@settings(max_examples=50)
@given(_JSON_CREDENTIAL, st.lists(_SECRET_WORD, min_size=2, max_size=4),
       st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8))
def test_every_word_of_a_json_quoted_credential_is_redacted_and_its_neighbours_kept(
        key, words, neighbour):
    """8faaaa3: a credential written as a JSON string ("password": "a b c") was not redacted at all,
    because the assignment pattern needs = or : right after the key name and JSON puts a quote
    there. Every word of the value must go, and the other fields of the object must survive."""
    text = json.dumps({key: " ".join(words), "user": neighbour})
    out = redact(text)
    for word in words:
        assert word not in out, (text, out)
    assert f'"user": "{neighbour}"' in out, out


# --------------------------------------------------------------------------------------------
# T3 (cbeff22, 59841be, 12d0a9c): a seeded T3 projection database, one thread per call

_T3_TABLES = {
    "projection_projects": "project_id TEXT, workspace_root TEXT",
    "orchestration_v2_projection_threads": "thread_id TEXT, project_id TEXT, updated_at TEXT, "
    "payload_json TEXT",
    "orchestration_v2_projection_runs": "run_id TEXT, thread_id TEXT, provider TEXT, "
    "provider_thread_id TEXT, status TEXT, requested_at TEXT, completed_at TEXT, ordinal INTEGER, "
    "payload_json TEXT",
    "orchestration_v2_projection_messages": "message_id TEXT, thread_id TEXT, run_id TEXT, "
    "role TEXT, created_at TEXT, payload_json TEXT",
    "orchestration_v2_projection_turn_items": "turn_item_id TEXT, thread_id TEXT, run_id TEXT, "
    "ordinal INTEGER, type TEXT, status TEXT, updated_at TEXT, payload_json TEXT",
    "orchestration_v2_projection_provider_threads": "provider_thread_id TEXT, thread_id TEXT, "
    "provider TEXT, payload_json TEXT",
}
_T3_FINISHED = ("completed", "failed", "error", "interrupted", "cancelled")


def _t3_database(home: Path) -> Any:
    path = home / ".t3/userdata/statev2.sqlite"
    path.parent.mkdir(parents=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA synchronous=OFF")      # a fixture, not durable state: skip the fsyncs
    for name, columns in _T3_TABLES.items():
        db.execute(f"CREATE TABLE {name} ({columns})")
    return db


def _t3_thread(db: Any, thread: str, workspace: str, updated: str,
               runs: list[dict[str, Any]]) -> None:
    """A thread in `workspace` with one human-started, completed run per entry in `runs`. Each run
    holds `items`: (item key, item type, item fields, updated_at)."""
    db.execute("INSERT INTO projection_projects VALUES (?,?)", (thread, workspace))
    db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?)",
               (thread, thread, updated, json.dumps({"worktreePath": None})))
    for ordinal, run in enumerate(runs, start=1):
        rid, start, end = run["id"], run["start"], run["end"]
        message = {"id": "m" + rid, "text": "Fix it", "createdBy": "user",
                   "creationSource": "web", "attachments": []}
        db.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)",
                   ("m" + rid, thread, rid, "user", start, json.dumps(message)))
        db.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?,?,?)",
                   (rid, thread, "claudeAgent", "pt" + rid, "completed", start, end, ordinal,
                    json.dumps({"userMessageId": "m" + rid, "modelSelection": {"model": "m"}})))
        db.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
                   ("pt" + rid, thread, "claudeAgent", json.dumps({"nativeThreadRef": {
                       "driver": "claudeAgent", "nativeId": "n" + rid, "strength": "strong"}})))
        for key, kind, fields, updated_at in run["items"]:
            value = {"id": key, "runId": rid, "threadId": thread, "type": kind,
                     "startedAt": start, "completedAt": end, **fields}
            db.execute("INSERT INTO orchestration_v2_projection_turn_items "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       (key, thread, rid, 1, kind, value.get("status", "completed"), updated_at,
                        json.dumps(value)))


_RUN_START, _RUN_END = "2026-01-01T10:00:00Z", "2026-01-01T10:00:10Z"


def _command(key: str, updated: str, state: str, **fields: Any) -> tuple[str, str, dict, str]:
    return (key, "command_execution", {"input": "true", "status": state, **fields}, updated)


@settings(max_examples=4)
@given(kept=st.integers(min_value=1, max_value=3), other=st.integers(min_value=1, max_value=4),
       limit=st.integers(min_value=1, max_value=3))
def test_threads_of_other_projects_never_use_up_the_budget_of_the_project(kept, other, limit):
    """cbeff22: the T3 thread limit was applied before the project filter, so newer threads of other
    projects filled the budget and this project's threads were never read. Only threads of the
    project count against the limit, so min(limit, this project's threads) are returned."""
    run = {"id": "r", "start": _RUN_START, "end": _RUN_END, "items": []}
    with tempfile.TemporaryDirectory() as d:
        home = Path(d) / "home"
        db = _t3_database(home)
        for i in range(other):
            _t3_thread(db, f"o{i}", f"/other/{i}", f"2026-01-03T10:00:{i:02d}Z",
                       [{**run, "id": f"ro{i}", "items": [
                           _command(f"co{i}", _RUN_END, "completed", output="ok")]}])
        for i in range(kept):
            _t3_thread(db, f"k{i}", f"/keep/{i}", f"2026-01-02T10:00:{i:02d}Z",
                       [{**run, "id": f"rk{i}", "items": [
                           _command(f"ck{i}", _RUN_END, "completed", output="ok")]}])
        db.commit()
        db.close()
        rows, _ = improve_t3.snapshots(home, since=0, limit=limit, idle_s=0, max_bytes=10**7,
                                       workspace_allowed=lambda cwd: cwd.startswith("/keep/"))
    assert len(rows) == min(limit, kept)
    assert all(row["cwd"].startswith("/keep/") for row in rows)


_NO_OUTPUT_STATES = _T3_FINISHED


@settings(max_examples=6)
@given(st.lists(st.sampled_from(_NO_OUTPUT_STATES), min_size=1, max_size=4))
def test_every_finished_command_has_a_result_even_when_it_printed_nothing(states):
    """59841be: T3 omitted the output key of a finished command that printed nothing, so its call
    had no result and was counted as unmatched. Every finished command, whatever its state, gets
    exactly one result; a failed one is an error and a completed one is never an error."""
    items = [_command(f"c{i}", _RUN_END, state) for i, state in enumerate(states)]
    run = {"id": "r", "start": _RUN_START, "end": _RUN_END, "items": items}
    with tempfile.TemporaryDirectory() as d:
        home = Path(d) / "home"
        db = _t3_database(home)
        _t3_thread(db, "app", "/example/project", _RUN_END, [run])
        db.commit()
        db.close()
        rows, _ = improve_t3.snapshots(home, since=0, limit=10, idle_s=0, max_bytes=10**7)
    events = rows[0]["events"]
    calls = {e["call_id"] for e in events if e["kind"] == "call"}
    results = [e for e in events if e["kind"] == "result"]
    assert calls == {item[0] for item in items}
    assert sorted(e["call_id"] for e in results) == sorted(calls)
    by_call = {e["call_id"]: e for e in results}
    for i, state in enumerate(states):
        status = by_call[f"c{i}"]["status"]
        if state in {"failed", "error"}:
            assert status == "error", (state, status)
        if state == "completed":
            assert status != "error", (state, status)
        else:
            assert status != "success", (state, status)


@settings(max_examples=6)
@given(st.integers(min_value=1, max_value=3), st.integers(min_value=20_000, max_value=40_000))
def test_a_run_whose_items_all_fit_stays_complete_when_an_older_run_hits_the_byte_cap(
        newer, big):
    """12d0a9c: one byte cap over the items made every run of the thread incomplete, so fully
    captured runs were excluded with the one whose items were cut. Only a run that lost items is
    incomplete; the runs that fit keep their coverage."""
    old_run = {"id": "old", "start": "2026-01-01T09:00:00Z", "end": "2026-01-01T09:00:05Z",
               "items": [_command("cold", "2026-01-01T09:00:05Z", "completed", output="x" * big)]}
    runs = [old_run]
    for i in range(newer):
        start = f"2026-01-01T10:0{i}:00Z"
        end = f"2026-01-01T10:0{i}:10Z"
        runs.append({"id": f"new{i}", "start": start, "end": end,
                     "items": [_command(f"cnew{i}", end, "completed", output="ok")]})
    with tempfile.TemporaryDirectory() as d:
        home = Path(d) / "home"
        db = _t3_database(home)
        _t3_thread(db, "app", "/example/project", "2026-01-01T10:09:00Z", runs)
        db.commit()
        db.close()
        rows, _ = improve_t3.snapshots(home, since=0, limit=10, idle_s=0, max_bytes=6000)
    coverage = rows[0]["coverage"]
    assert coverage["byte_cap_reached"]
    assert coverage["run_coverage"]["old"]["source_incomplete"] is True
    for i in range(newer):
        assert coverage["run_coverage"][f"new{i}"]["source_incomplete"] is False, i
