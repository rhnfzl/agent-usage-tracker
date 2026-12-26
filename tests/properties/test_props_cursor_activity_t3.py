"""Property tests that pin past bug fixes in the Cursor collectors, ActivityWatch, T3 and codex.

Each test states an invariant that must hold for every input of a given shape, and names the
commit that fixed the defect in its docstring. Every example that touches the disk builds its
own temp directory (``tmp_path`` is shared by all examples of a ``@given`` test).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import plistlib
import sqlite3
import string
import subprocess
import tempfile
import time
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from agent_usage_tracker import coverage, harness_inventory
from agent_usage_tracker.collectors import activitywatch as aw
from agent_usage_tracker.collectors import codex, cursor, cursor_api, cursor_cli, cursor_sdk, t3
from agent_usage_tracker.collectors._util import project_name
from agent_usage_tracker.config import Config
from agent_usage_tracker.event import ActivityEvent, CollectorUnavailable, UsageEvent
from agent_usage_tracker.improve import rubric
from agent_usage_tracker.improve import t3 as improve_t3


def _cfg(home: Path, **kw: object) -> Config:
    base: dict[str, object] = dict(
        machine="prop",
        agents=("cursor",),
        webhook_url=None,
        webhook_secret=None,
        pg_dsn=None,
        home=home,
    )
    return Config(**{**base, **kw})  # type: ignore[arg-type]


def _drain(collect, cfg: Config, wm: dict | None = None) -> list:
    """Every row a collector yields, with each batch committed."""
    out: list = []
    with redirect_stderr(io.StringIO()):
        for rows, advance in collect(cfg, {} if wm is None else wm):
            out.extend(rows)
            advance()
    return out


# A JSON value of any shape: what an untrusted payload may hold.
_JSON = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=8)),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3), st.dictionaries(st.text(max_size=3), inner, max_size=3)
    ),
    max_leaves=6,
)


# --- cursor: composerData rows that are not objects (f8bd161) ----------------------------------

_NOT_AN_OBJECT = st.one_of(
    _JSON.filter(lambda v: not isinstance(v, dict)).map(json.dumps),  # valid JSON, wrong shape
    st.text(max_size=12),
)  # often not even JSON


@settings(max_examples=25)  # each example writes a sqlite file
@given(st.lists(_NOT_AN_OBJECT, max_size=6), st.integers(min_value=0, max_value=4))
def test_cursor_scan_survives_composer_rows_that_are_not_objects(junk, n_bubbles):
    """f8bd161: a composerData value that parsed to a list or scalar aborted the whole scan with
    AttributeError. Whatever those rows hold, every real bubble is still emitted."""
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "state.vscdb"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE, value BLOB)")
        for i, value in enumerate(junk):
            con.execute("INSERT INTO cursorDiskKV VALUES (?, ?)", (f"composerData:junk{i}", value))
        for i in range(n_bubbles):
            con.execute(
                "INSERT INTO cursorDiskKV VALUES (?, ?)",
                (
                    f"bubbleId:real{i}:b{i}",
                    json.dumps({"tokenCount": {"inputTokens": 10 + i, "outputTokens": 5}}),
                ),
            )
        con.commit()
        con.close()
        events = _drain(cursor.collect, _cfg(Path(d), cursor_db_path=str(db)))
    assert len(events) == n_bubbles


# --- cursor_sdk: manifest model, project and ~ glob (02435e9, 4367bd6) -------------------------


def _manifest(project: object, models: list, ticket: str = "T-1") -> str:
    runs = [
        {
            "index": i,
            "model": m,
            "finished_at": "2026-07-18T10:00:00+00:00",
            "usage": {"input_tokens": 3 + i, "output_tokens": 1},
        }
        for i, m in enumerate(models)
    ]
    return json.dumps({"ticket": ticket, "project": project, "runs": runs})


_SDK_GLOB = "**/.state/runs/*/manifest.json"


@settings(max_examples=25)  # each example writes a manifest tree
@given(st.lists(_JSON, min_size=1, max_size=4))
def test_cursor_sdk_model_is_a_string_or_none_never_a_container(models):
    """02435e9: a list or dict `model` in a manifest became an unhashable by_model key downstream
    and aborted the scan. Every emitted model is the original string or None."""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / ".state/runs/T-1/manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(_manifest("proj", models))
        events = _drain(
            cursor_sdk.collect, _cfg(Path(d), cursor_sdk_manifests=str(Path(d) / _SDK_GLOB))
        )
    assert len(events) == len(models)
    by_run = sorted(events, key=lambda e: e.input_tokens)
    for event, model in zip(by_run, models):
        assert event.model == (model if isinstance(model, str) else None)
        hash(event.model)


@settings(max_examples=10)  # each example writes a manifest file
@given(
    st.one_of(
        st.text(max_size=30), st.just("/home/me/work/repo"), st.just(r"C:\Users\me\repo"), _JSON
    )
)
def test_cursor_sdk_project_is_never_a_path(project):
    """4367bd6: `project` was copied raw from the manifest, so a full path (or a container)
    reached the row. It is a single path segment, or None."""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / ".state/runs/T-1/manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(_manifest(project, ["m"]))
        [event] = _drain(
            cursor_sdk.collect, _cfg(Path(d), cursor_sdk_manifests=str(Path(d) / _SDK_GLOB))
        )
    assert event.project is None or (
        isinstance(event.project, str)
        and event.project
        and "/" not in event.project
        and "\\" not in event.project
    )


@settings(max_examples=25)  # each example writes a manifest tree
@given(st.from_regex(r"[a-z]{1,8}", fullmatch=True), st.integers(min_value=1, max_value=3))
def test_cursor_sdk_expands_a_home_relative_manifest_glob(sub, n_runs):
    """02435e9: glob.glob does not expand `~`, so the documented `~/proj/**` form matched
    nothing. The same files are found through `~` and through the absolute path."""
    # expanduser reads HOME on POSIX and USERPROFILE on Windows
    with tempfile.TemporaryDirectory() as home, mock.patch.dict(
        os.environ, {"HOME": home, "USERPROFILE": home}
    ):
        path = Path(home) / sub / ".state/runs/T-1/manifest.json"
        path.parent.mkdir(parents=True)
        path.write_text(_manifest("p", ["m"] * n_runs))
        via_tilde = _drain(
            cursor_sdk.collect, _cfg(Path(home), cursor_sdk_manifests=f"~/{sub}/{_SDK_GLOB}")
        )
        absolute = _drain(
            cursor_sdk.collect, _cfg(Path(home), cursor_sdk_manifests=f"{home}/{sub}/{_SDK_GLOB}")
        )
    assert len(via_tilde) == len(absolute) == n_runs


@given(st.one_of(st.text(), st.none(), st.integers(), _JSON))
def test_project_name_is_one_path_segment_or_none(path):
    """0010bb6: the basename helper returned str() of a list or dict as a 'project', and kept a
    Windows path whole on POSIX. It reduces any path, '/' or '\\', to its last segment and
    refuses a non-string."""
    got = project_name(path)
    if not isinstance(path, str):
        assert got is None
        return
    segments = path.replace("\\", "/").split("/")
    if got is not None:
        assert got and "/" not in got and "\\" not in got
        assert got in segments
    if path.strip("/\\"):
        assert got is not None


# --- cursor_api: privacy, auth and paging (0010bb6, 4367bd6, 3fcc4bb) --------------------------

_IDS = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.text(max_size=8),
    st.lists(st.integers(), max_size=2),
    st.dictionaries(st.text(max_size=2), st.integers(), max_size=2),
)


def _usable_id(value: object) -> bool:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return False
    text = str(value).strip()
    return bool(text) and text.lower() != "none"


@given(_IDS, _IDS)
def test_same_user_matches_only_equal_real_scalar_ids(owner, uid):
    """4367bd6, 0010bb6: two missing, empty or 'None' ids matched, and two equal containers
    matched through str(). A match needs both ids to be real, non-bool scalars that agree."""
    if cursor_api._same_user(owner, uid):
        assert _usable_id(owner) and _usable_id(uid)
        assert str(owner).strip() == str(uid).strip()


@given(_IDS)
def test_an_owner_that_is_not_a_real_id_never_yields_an_event(value):
    """4367bd6, 0010bb6: an event whose owningUser is missing, empty, 'None', a bool or a
    container was emitted when the signed-in uid coerced to the same string (None vs 'None',
    [x] vs [x]). With such an owner no usage event is ever produced, even for the same uid."""
    assume(not _usable_id(value))
    event = {"owningUser": value, "timestamp": "1", "tokenUsage": {"inputTokens": 5}}
    assert cursor_api._map_event(event, value) is None
    assert cursor_api._map_event(event, str(value)) is None


@given(st.one_of(st.text(min_size=1, max_size=12), st.integers()))
def test_a_real_id_matches_itself_in_any_string_form(uid):
    """4367bd6: a real id must still match the same user, whatever its string form."""
    assume(_usable_id(uid))
    assert cursor_api._same_user(uid, uid)
    assert cursor_api._same_user(str(uid), uid)
    assert cursor_api._same_user(f" {uid} ", uid)


def _auth_with(token: object, team: object = None) -> object:
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "state.vscdb"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE ItemTable (key TEXT, value TEXT)")
        con.execute("INSERT INTO ItemTable VALUES ('cursorAuth/accessToken', ?)", (token,))
        if team is not None:
            con.execute("INSERT INTO ItemTable VALUES ('cursorAuth/cachedTeam', ?)", (team,))
        con.commit()
        con.close()
        return cursor_api._auth(_cfg(Path(d), cursor_db_path=str(db)))


def _jwt(payload: bytes) -> str:
    return "h." + base64.urlsafe_b64encode(payload).decode().rstrip("=") + ".s"


@settings(max_examples=10)  # each example writes a sqlite file
@given(st.text(max_size=40))
def test_auth_never_raises_on_a_junk_stored_token(token):
    """3fcc4bb: a stored token that is malformed or partial raised IndexError or a base64 error,
    and crashed an enabled collector. A token that cannot be read is no auth, never an
    exception."""
    got = _auth_with(token)
    assert got is None or (
        isinstance(got, tuple) and got[0].startswith("WorkosCursorSessionToken=")
    )


@settings(max_examples=25)  # each example writes a sqlite file
@given(_JSON.filter(lambda v: not isinstance(v, dict)))
def test_auth_rejects_a_jwt_payload_that_is_not_an_object(claims):
    """4367bd6: a JWT payload that decoded to a list or scalar raised AttributeError on .get."""
    assert _auth_with(_jwt(json.dumps(claims).encode())) is None


@settings(max_examples=25)  # each example writes a sqlite file, twice
@given(_JSON, st.text(max_size=20))
def test_auth_survives_any_cached_team_value(team, raw):
    """4367bd6: a cachedTeam that is valid JSON but not an object crashed on .get; one whose
    teamId is not a number must fall back to team 0, not raise."""
    token = _jwt(json.dumps({"sub": "user_1"}).encode())
    for team_raw in (json.dumps(team), raw):
        got = _auth_with(token, team_raw)
        assert isinstance(got, tuple) and isinstance(got[1], int)


@settings(max_examples=25)  # each example writes a sqlite file
@given(st.one_of(_JSON, st.floats(), st.sampled_from([float("inf"), float("-inf")])))
def test_auth_survives_any_team_id_number(team_id):
    """4367bd6: a teamId that is not a usable number falls back to team 0 and never raises.
    A JSON number such as 1e400 decodes to infinity, and int() of that raises OverflowError."""
    token = _jwt(json.dumps({"sub": "user_1"}).encode())
    got = _auth_with(token, json.dumps({"teamId": team_id}))
    assert isinstance(got, tuple) and isinstance(got[1], int)


UID = "user_prop"


def _user_row(ts: int, tag: str, tokens: int = 3) -> dict:
    return {
        "owningUser": UID,
        "timestamp": str(ts),
        "model": "m",
        "conversationId": tag,
        "tokenUsage": {"inputTokens": tokens, "outputTokens": 1},
    }


_API_NOW_MS = 1_784_538_000_000  # a fixed clock for cursor_api, so no example reads the real one


def _collect_api(pages: dict[int, list], since: int) -> list:
    """What cursor_api.collect emits, with the network replaced by `pages` (page -> rows)."""

    def post(cookie: str, name: str, body: dict) -> object:
        if name == "get-me":
            return {"userId": UID}
        return {"usageEventsDisplay": pages.get(body.get("page", 1), [])}

    cfg = _cfg(Path(tempfile.gettempdir()), agents=("cursor_api",), cursor_api=True)
    with (
        mock.patch.object(cursor_api, "_auth", return_value=("ck", 1)),
        mock.patch.object(cursor_api, "_post", post),
        mock.patch.object(cursor_api, "_now_ms", lambda: _API_NOW_MS),
    ):
        return _drain(cursor_api.collect, cfg, {"since_ms": since})


def _watermark() -> int:
    return _API_NOW_MS - 3_600_000


@given(
    st.lists(st.integers(min_value=-5_000, max_value=5_000), min_size=1, max_size=12, unique=True)
)
def test_rows_at_or_after_the_watermark_are_all_emitted(offsets):
    """3fcc4bb: paging stopped at `ts <= watermark`, so a second event in the watermark's own
    millisecond was skipped forever (the sink dedups, so re-reading it is free). 4367bd6: a row
    older than the watermark also stopped paging, hiding newer rows listed after it. Exactly the
    user's rows with ts >= watermark come out, in whatever order the page lists them."""
    since = _watermark()
    rows = [_user_row(since + off, f"c{i}") for i, off in enumerate(offsets)]
    rows.append(_user_row(since, "at-watermark"))
    events = _collect_api({1: rows}, since)
    assert len(events) == sum(1 for off in offsets if off >= 0) + 1


@given(st.lists(st.booleans(), min_size=100, max_size=100), st.integers(min_value=1, max_value=5))
def test_a_full_page_of_rows_that_are_dropped_does_not_hide_the_next_page(zero_rows, n_mine):
    """0010bb6: paging stopped when a page EMITTED nothing, so a full page of teammate or
    zero-token rows (all at or after the watermark) hid the user's newer rows behind it."""
    since = _watermark()
    page1 = []
    for i, zero in enumerate(zero_rows):
        row = _user_row(since + 10 + i, f"x{i}")
        if zero:
            row["tokenUsage"] = {"inputTokens": 0, "outputTokens": 0}
        else:
            row["owningUser"] = "someone-else"
        page1.append(row)
    page2 = [_user_row(since + 500 + i, f"mine{i}") for i in range(n_mine)]
    events = _collect_api({1: page1, 2: page2}, since)
    assert len(events) == n_mine


# --- cursor_cli: a tool call and a follow-up prompt count once (5530001) -----------------------

CHAT = "aaaaaaaa-0000-4000-8000-000000000001"
_CREATED_MS = 1784538000000


def _cli_msg(role: str, content: object, **cursor_opts: object) -> dict:
    msg: dict = {"role": role, "content": content}
    if cursor_opts:
        msg["providerOptions"] = {"cursor": cursor_opts}
    return msg


def _cli_prompt(rid: str, text: str) -> dict:
    body = f"<user_query>\n{text}\n</user_query>"
    return _cli_msg("user", [{"type": "text", "text": body}], requestId=rid)


def _cli_calls(reasoning: str, call_ids: list[str]) -> dict:
    return _cli_msg(
        "assistant",
        [{"type": "reasoning", "text": reasoning}]
        + [
            {"type": "tool-call", "toolCallId": cid, "toolName": "Read", "args": {"path": cid}}
            for cid in call_ids
        ],
    )


def _cli_store(home: Path, roots: list[list[dict]]) -> None:
    """An idle Cursor CLI chat store: each root lists its messages as 32-byte blob ids."""
    path = home / ".cursor/chats/0123abcd" / CHAT / "store.db"
    path.parent.mkdir(parents=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")

    def put(data: bytes) -> str:
        key = hashlib.sha256(data).hexdigest()
        con.execute("INSERT OR IGNORE INTO blobs VALUES (?, ?)", (key, data))
        return key

    root = None
    for messages in roots:
        ids = [put(json.dumps(m).encode()) for m in messages]
        root = put(b"".join(b"\x0a\x20" + bytes.fromhex(i) for i in ids) + b"\x2a\x03xyz")
    meta = {
        "agentId": CHAT,
        "latestRootBlobId": root,
        "name": "chat",
        "createdAt": _CREATED_MS,
        "mode": "default",
    }
    con.execute("INSERT INTO meta VALUES ('0', ?)", (json.dumps(meta).encode().hex(),))
    con.commit()
    con.close()
    old = time.time() - 7200
    os.utime(path, (old, old))


def _cli_rows(roots: list[list[dict]], registered: frozenset[str] = frozenset()) -> list:
    """Rows of the chat store. The scripted-run registry is pinned, so no real state is read."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        _cli_store(home, roots)
        cfg = _cfg(home, agents=("cursor_cli",), repo_key_salt="prop-salt")
        with mock.patch.object(cursor_cli, "automated_sessions", return_value=set(registered)):
            return _drain(cursor_cli.collect, cfg)


@st.composite
def _calls_listed_across_roots(draw):
    """Distinct call ids, and for each root the ids its assistant blob lists. A call may be
    listed by several roots (a rewritten blob) and every call is listed at least once."""
    n_calls = draw(st.integers(min_value=1, max_value=6))
    n_roots = draw(st.integers(min_value=1, max_value=4))
    ids = [f"call{i}" for i in range(n_calls)]
    membership = [
        draw(st.sets(st.integers(min_value=0, max_value=n_roots - 1), min_size=1)) for _ in ids
    ]
    per_root = [[cid for cid, roots in zip(ids, membership) if r in roots] for r in range(n_roots)]
    return ids, per_root


@settings(max_examples=15)  # each example writes a chat store
@given(_calls_listed_across_roots())
def test_a_tool_call_listed_by_several_roots_is_counted_once(case):
    """5530001: a rewritten assistant blob that a later root lists again counted its tool
    calls twice (2145 phantom calls in 17 real chats). A turn counts each toolCallId once."""
    ids, per_root = case
    prompt = _cli_prompt("q1", "first")
    system = _cli_msg("system", "agent", systemPromptFingerprint={"agentType": "cli"})
    roots = [
        [system, prompt] + ([_cli_calls(f"think {r}", listed)] if listed else [])
        for r, listed in enumerate(per_root)
    ]
    [turn] = [e for e in _cli_rows(roots) if isinstance(e, ActivityEvent) and e.kind == "turn"]
    assert turn.attrs["tool_calls"] == len(ids)
    assert turn.attrs["by_tool"] == {"Read": len(ids)}


@settings(max_examples=10)  # each example writes a chat store
@given(st.integers(min_value=0, max_value=4), st.booleans())
def test_every_follow_up_prompt_in_a_running_turn_is_a_human_row(n_follow_ups, with_rewrite):
    """5530001: a prompt sent while a turn ran reuses its requestId and was dropped, so a
    human steer vanished. Each distinct follow-up gets its own human and steer row; a blob
    repeating the first prompt's text adds nothing."""
    first = _cli_prompt("q1", "first prompt")
    follow_ups = [_cli_prompt("q1", f"follow up number {i}") for i in range(n_follow_ups)]
    rewrite = dict(first, providerOptions={"cursor": {"requestId": "q1", "mode": "agent"}})
    system = _cli_msg("system", "agent", systemPromptFingerprint={"agentType": "cli"})
    messages = [system, first, *follow_ups] + ([rewrite] if with_rewrite else [])
    rows = _cli_rows([messages])
    humans = [e for e in rows if isinstance(e, UsageEvent) and e.kind == "human"]
    steers = [e for e in rows if isinstance(e, ActivityEvent) and e.kind == "steer"]
    assert len(humans) == len(steers) == 1 + n_follow_ups
    assert len({e.event_id for e in humans}) == len(humans)
    assert len({e.event_id for e in steers}) == len(steers)


# --- cursor_cli: a scripted run is not human activity (831f18d) --------------------------------

_CLI_SYSTEM = _cli_msg("system", "agent", systemPromptFingerprint={"agentType": "cli"})


@settings(max_examples=25)  # each example writes a chat store
@given(
    st.booleans(),
    st.text(alphabet=string.ascii_letters + " ", min_size=1, max_size=20).filter(
        lambda s: s.strip()
    ),
)
def test_a_prompt_in_a_scripted_cursor_run_is_never_human_activity(scripted, text):
    """831f18d: a chat that `aut cursor-run` started was counted as a person's prompt. A chat in
    the automated registry gives no human or steer row and its turn says so; any other chat
    keeps its human row and says it is interactive."""
    registered = frozenset({CHAT}) if scripted else frozenset()
    rows = _cli_rows([[_CLI_SYSTEM, _cli_prompt("q1", text)]], registered)
    humans = [e for e in rows if isinstance(e, UsageEvent) and e.kind == "human"]
    steers = [e for e in rows if isinstance(e, ActivityEvent) and e.kind == "steer"]
    [turn] = [e for e in rows if isinstance(e, ActivityEvent) and e.kind == "turn"]
    if scripted:
        assert humans == [] and steers == []
        assert turn.attrs["run_origin"] == "automated"
    else:
        assert len(humans) == 1
        assert turn.attrs["run_origin"] == "interactive"


# --- codex: copied history is not new coding activity (2d6f7f9) -------------------------------

_CODEX_EPOCH = int(datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc).timestamp())


def _codex_stamp(seconds: int) -> str:
    moment = datetime.fromtimestamp(_CODEX_EPOCH + seconds, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _codex_prompt(seconds: int, text: str) -> dict:
    return {
        "type": "event_msg",
        "timestamp": _codex_stamp(seconds),
        "payload": {"type": "user_message", "message": text},
    }


@settings(max_examples=25)  # each example writes two rollout files
@given(st.integers(min_value=1, max_value=4), st.integers(min_value=1, max_value=4))
def test_prompts_stamped_before_an_import_never_become_activity(n_copied, n_native):
    """2d6f7f9: a Codex thread imported from another app carries its copied history with
    import-time stamps, and those prompts became steer rows as if typed now. A record stamped
    before the import bound produces no row, and the native prompts after it still do."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        path = home / ".codex/sessions/rollout-imported.jsonl"
        path.parent.mkdir(parents=True)
        meta = {
            "type": "session_meta",
            "timestamp": _codex_stamp(0),
            "payload": {
                "id": "imported",
                "session_id": "imported",
                "cwd": "/x/repo",
                "model_provider": "openai",
                "source": "vscode",
                "originator": "Codex Desktop",
            },
        }
        copied = [_codex_prompt(1 + i, f"copied question {i}") for i in range(n_copied)]
        path.write_text("\n".join(json.dumps(r) for r in [meta, *copied]) + "\n")
        index = home / ".codex/external_agent_session_imports.json"
        # the bound is imported_at + 1 (seconds): every record before second 100 is copied
        index.write_text(
            json.dumps(
                {"records": [{"imported_thread_id": "imported", "imported_at": _CODEX_EPOCH + 99}]}
            )
        )
        cfg = _cfg(home, agents=("codex",))
        wm: dict = {}
        assert _drain(codex.collect, cfg, wm) == []
        native = [_codex_prompt(200 + i, f"native question {i}") for i in range(n_native)]
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(r) for r in native) + "\n")
        rows = _drain(codex.collect, cfg, wm)
    steers = [r for r in rows if isinstance(r, ActivityEvent) and r.kind == "steer"]
    assert len(steers) == n_native


# --- ActivityWatch (310e118, 468ef2c, 8e01d46) -------------------------------------------------

_HOST = "prop-host"
_WIN = f"aw-watcher-window_{_HOST}"
_AFK = f"aw-watcher-afk_{_HOST}"
_BORN = datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc)
_AW_NOW = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)
_CONTROLS = [chr(i) for i in range(32)] + [chr(127)]


def _aw_cfg(**kw: object) -> Config:
    return _cfg(
        Path(tempfile.gettempdir()), agents=("activitywatch",), activitywatch_title_days=180, **kw
    )


def _aw_http(events: list[dict]):
    def http(cfg, method, path, body=None):
        if path == "/api/0/info":
            return {"hostname": _HOST}
        if path == "/api/0/buckets/":
            return {
                _WIN: {"type": "currentwindow", "hostname": _HOST, "created": _BORN.isoformat()},
                _AFK: {"type": "afkstatus", "hostname": _HOST, "created": _BORN.isoformat()},
            }
        if path == "/api/0/query/":
            return [events]
        raise AssertionError(f"unexpected call {method} {path}")

    return http


def _aw_event(app: str, title: str = "", **data: object) -> dict:
    return {
        "id": 1,
        "timestamp": (_BORN + timedelta(hours=1)).isoformat(),
        "duration": 600,
        "data": {"app": app, "title": title, **data},
    }


def _aw_rows(cfg: Config, events: list[dict]) -> list:
    with (
        mock.patch.object(aw, "_http", _aw_http(events)),
        mock.patch.object(aw, "_now", lambda: _AW_NOW),
    ):
        return _drain(aw.collect, cfg, {"end": _BORN.isoformat()})


@given(st.text(min_size=1, max_size=20), st.text(min_size=1, max_size=20))
def test_time_row_id_does_not_depend_on_the_window_title(title_a, title_b):
    """310e118: the id hashed the title, so anyone could confirm a guessed title against it.
    The same interval of the same app has the same id whatever the title says."""
    cfg = _aw_cfg()
    assume(not any(aw.denied(cfg, "code", title, {}) for title in (title_a, title_b)))  # gives no row
    [a] = _aw_rows(cfg, [_aw_event("code", title_a)])
    [b] = _aw_rows(cfg, [_aw_event("code", title_b)])
    assert a.event_id == b.event_id


_CONTROL_RUNS = st.text(alphabet=_CONTROLS, max_size=3)


@given(
    _CONTROL_RUNS, _CONTROL_RUNS, st.text(alphabet=st.characters(max_codepoint=127), max_size=30)
)
def test_rows_never_carry_control_characters_in_app_or_title(ctrl_a, ctrl_b, title):
    """468ef2c: a NUL in an app or title made Postgres reject the whole chunk. Control
    characters are removed before a row is built, and the app still classifies by its name."""
    rows = _aw_rows(_aw_cfg(), [_aw_event(f"co{ctrl_a}de{ctrl_b}", title)])
    # a window the collector deliberately drops (a private-browsing title) has no row
    assume(rows)
    [row] = rows
    assert row.app == "code" and row.category == "editor"
    assert not any(c in _CONTROLS for c in (row.title or ""))


_SECRET_WORDS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "api-key",
    "access_key",
    "access-key",
)


@given(
    st.from_regex(r"[A-Za-z0-9_]{0,10}", fullmatch=True),
    st.sampled_from(_SECRET_WORDS),
    st.sampled_from(["=", ":", " = ", ": "]),
    st.from_regex(r"[A-Za-z0-9]{8,24}", fullmatch=True),
    st.booleans(),
)
def test_prefixed_secret_assignments_are_redacted_from_titles(prefix, word, sep, value, upper):
    """468ef2c: the assignment rule needed a word boundary, so PGPASSWORD=, DB_PASSWORD=,
    GITHUB_TOKEN= and *_ACCESS_KEY= leaked their value. A prefix does not hide a secret."""
    secret = "zq9" + value
    name = f"{prefix}{word.upper() if upper else word}"
    [row] = _aw_rows(_aw_cfg(), [_aw_event("code", f"run {name}{sep}{secret} now")])
    assert secret not in (row.title or "")


@given(st.from_regex(r"[A-Za-z0-9._~+/-]{8,40}", fullmatch=True))
def test_bearer_credentials_are_redacted_from_titles(value):
    """468ef2c: `Authorization: Bearer <value>` was sent as is."""
    secret = "zq9" + value
    [row] = _aw_rows(_aw_cfg(), [_aw_event("code", f"curl -H Authorization: Bearer {secret}")])
    assert secret not in (row.title or "")


@given(st.from_regex(r"[a-z]{1,8}", fullmatch=True), st.from_regex(r"[a-z]{1,8}", fullmatch=True))
def test_a_deny_pattern_matches_the_browser_url_as_well_as_the_title(before, after):
    """468ef2c: deny patterns (and the built-in private-browsing markers) looked at the title
    only, so a private window whose URL carried the marker was still sent."""
    private = _aw_event("safari", "a page", url=f"https://{before}.test/incognito/{after}")
    assert _aw_rows(_aw_cfg(), [private]) == []
    cfg = _aw_cfg(activitywatch_deny_titles=("mybankname",))
    bank = _aw_event("safari", "a page", url=f"https://{before}.test/mybankname/{after}")
    assert _aw_rows(cfg, [bank]) == []
    assert len(_aw_rows(cfg, [_aw_event("safari", "a page", url=f"https://{before}.test/")])) == 1


@given(st.integers(min_value=0, max_value=1000), st.integers(min_value=1, max_value=30))
def test_a_title_that_started_before_the_limit_is_never_sent(minutes, days):
    """468ef2c: a title older than activitywatch_title_days was sent. A window that started
    before the limit keeps its app and times but no title; one that started at or after it
    keeps its title."""
    cfg = _aw_cfg()
    cfg.activitywatch_title_days = days
    started = _BORN + timedelta(minutes=minutes)
    [row] = _aw_rows(
        cfg,
        [
            {
                "id": 1,
                "timestamp": started.isoformat(),
                "duration": 600,
                "data": {"app": "code", "title": "notes"},
            }
        ],
    )
    if started >= _AW_NOW - timedelta(days=days):
        assert row.title == "notes"
    else:
        assert row.title is None
    assert row.app == "code"


class _FakePurgeServer:
    """aw-server-rust for purge: GET events newest first, with the event spanning `end` clipped
    to it; DELETE removes one event by id."""

    def __init__(self, events: list[dict]):
        self.events = list(events)

    def __call__(self, cfg, method, path, body=None):
        if path == "/api/0/info":
            return {"hostname": _HOST}
        if path == "/api/0/buckets/":
            return {
                _WIN: {"type": "currentwindow", "hostname": _HOST, "created": _BORN.isoformat()},
                _AFK: {"type": "afkstatus", "hostname": _HOST, "created": _BORN.isoformat()},
            }
        if method == "GET" and path.startswith(f"/api/0/buckets/{_WIN}/events?"):
            query = dict(p.split("=", 1) for p in path.split("?", 1)[1].split("&"))
            end = datetime.fromisoformat(query["end"].replace("%3A", ":").replace("%2B", "+"))
            hits = []
            for ev in sorted(
                self.events, key=lambda e: datetime.fromisoformat(e["timestamp"]), reverse=True
            ):
                start = datetime.fromisoformat(ev["timestamp"])
                if start < end:
                    clipped = min(ev["duration"], (end - start).total_seconds())
                    hits.append({**ev, "duration": clipped})
            return hits[: int(query["limit"])]
        if method == "DELETE" and path.startswith(f"/api/0/buckets/{_WIN}/events/"):
            gone = int(path.rsplit("/", 1)[1])
            self.events = [e for e in self.events if e["id"] != gone]
            return None
        raise AssertionError(f"unexpected call {method} {path}")


@given(
    st.lists(st.tuples(st.integers(0, 3600), st.integers(0, 3600)), max_size=12),
    st.integers(min_value=0, max_value=60_000),
    st.integers(min_value=2, max_value=5),
)
def test_purge_removes_every_event_that_ended_before_the_cutoff_and_keeps_the_rest(
    pieces, lead_in, batch
):
    """468ef2c: purge handled one batch per scan, so a backlog grew instead of draining, and it
    deleted the boundary event that the server clips to the cutoff (that event is still partly
    inside the retention window). Consecutive events: all that ended before the cutoff go,
    however many batches that takes; the one reaching it stays."""
    days = 3
    cutoff = _AW_NOW - timedelta(days=days)
    start = cutoff - timedelta(seconds=lead_in)
    events, expected_gone = [], set()
    for i, (duration, gap) in enumerate(pieces, start=1):
        events.append(
            {"id": i, "timestamp": start.isoformat(), "duration": duration, "data": {"app": "code"}}
        )
        if start + timedelta(seconds=duration) < cutoff:
            expected_gone.add(i)
        start += timedelta(seconds=duration + gap)
    server = _FakePurgeServer(events)
    cfg = _aw_cfg()
    cfg.activitywatch_title_days = days
    with (
        mock.patch.object(aw, "_http", server),
        mock.patch.object(aw, "_now", lambda: _AW_NOW),
        mock.patch.object(aw, "_PURGE_BATCH", batch),
        redirect_stderr(io.StringIO()),
    ):
        removed = aw.purge(cfg)
    assert removed == len(expected_gone)
    assert {e["id"] for e in server.events} == {e["id"] for e in events} - expected_gone


_UNLISTED_BROWSERS = (
    "dia",
    "vivaldi",
    "opera",
    "zen",
    "orion",
    "comet",
    "duckduckgo",
    "tor browser",
    "librewolf",
    "sigmaos",
    "ladybird",
)


@given(
    st.sampled_from(_UNLISTED_BROWSERS),
    st.sampled_from(["lower", "title", "padded"]),
    st.text(max_size=30),
)
def test_listed_browsers_never_fall_through_to_the_app_bundle_category(name, style, title):
    """8e01d46: a browser missing from the defaults took its bundle's declared category
    (productivity, so docs, counted as work with no title check). Every browser is web or
    web-work, and relevant only when its title or URL names work."""
    app = {"lower": name, "title": name.title(), "padded": f"  {name}  "}[style]
    category, relevant, _rule = aw.classify(_aw_cfg(), app, title)
    assert category in {"web", "web-work"}
    assert relevant == (category == "web-work")


def _lookup_with_bundle(app: str, listed_dir: str, info: dict, home: str) -> str | None:
    """The bundle category of `app`, with mdfind stubbed to answer one bundle path."""
    # macOS paths use forward slashes, which is what the scan compares, on any host
    home = Path(home).as_posix()
    bundle = Path(Path(listed_dir).as_posix()) / f"{app}.app"
    (bundle / "Contents").mkdir(parents=True)
    with open(bundle / "Contents/Info.plist", "wb") as fh:
        plistlib.dump(info, fh)
    answer = subprocess.CompletedProcess([], 0, stdout=f"{bundle.as_posix()}\n")
    # the local app folders, with this example's home standing in for ~/Applications
    dirs = (*aw._MAC_APP_DIRS, f"{home}/Applications/")
    with (
        mock.patch.object(aw, "_DARWIN", True),
        mock.patch.object(aw, "_MAC_APP_DIRS", dirs),
        mock.patch.object(aw.subprocess, "run", return_value=answer),
        mock.patch.dict(os.environ, {"HOME": home}),
    ):
        return aw._MacCategories()(app)


_SCHEMES = st.lists(
    st.sampled_from(["http", "https", "HTTP", "Https", "mailto", "ftp", "x-app"]), max_size=4
)


@settings(max_examples=25)
@given(
    _SCHEMES,
    st.sampled_from(["public.app-category.productivity", "public.app-category.developer-tools"]),
)
def test_a_bundle_that_opens_web_links_is_a_browser(schemes, declared):
    """8e01d46: browsers declare productivity. A bundle whose URL types list http or https
    reports 'browser'; any other bundle reports what it declares."""
    info = {
        "LSApplicationCategoryType": declared,
        "CFBundleURLTypes": [{"CFBundleURLSchemes": schemes}],
    }
    with tempfile.TemporaryDirectory() as home:
        got = _lookup_with_bundle("Probe", f"{home}/Applications", info, home)
    web = any(s.lower() in {"http", "https"} for s in schemes)
    assert got == ("browser" if web else declared)


@given(st.sampled_from(["Volumes", "mnt", "net"]))
def test_a_bundle_outside_the_local_app_folders_is_never_read(top):
    """8e01d46: the Info.plist of a bundle on a network or external volume could block the
    scan. Only /Applications, /System and ~/Applications are read."""
    info = {"LSApplicationCategoryType": "public.app-category.developer-tools"}
    with tempfile.TemporaryDirectory() as home:
        assert _lookup_with_bundle("Probe", f"{home}/{top}", info, home) is None


@given(
    st.lists(st.from_regex(r"[A-Za-z]{1,8}", fullmatch=True), min_size=2, max_size=8, unique=True)
)
def test_the_first_spotlight_timeout_ends_every_later_lookup(apps):
    """8e01d46: each unmapped app waited its own 2 s on a stalled Spotlight. After the first
    timeout no further lookup starts, so a scan costs one wait."""
    lookup = aw._MacCategories()
    calls = []

    def stalled(*args, **kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired("mdfind", 2)

    with (
        mock.patch.object(aw, "_DARWIN", True),
        mock.patch.object(aw.subprocess, "run", stalled),
    ):
        results = [lookup(app) for app in apps]
    assert results == [None] * len(apps)
    assert len(calls) == 1


# --- T3 (058927f, 0d8983d, b966ae9) ------------------------------------------------------------

_P = "orchestration_v2_projection_"
_NATIVE = "11111111-2222-4333-8444-555555555555"
_T3_DAY = "2026-11-14T12:00:"
_CLOCK = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def _t3_config(home: Path) -> Config:
    return Config(
        "prop",
        ("t3", "codex", "claude_code"),
        None,
        None,
        None,
        home,
        t3_activity_since="2026-11-14T00:00:00Z",
    )


def _t3_db(home: Path) -> sqlite3.Connection:
    path = home / ".t3/userdata/statev2.sqlite"
    path.parent.mkdir(parents=True)
    con = sqlite3.connect(path)
    con.executescript(f"""
    CREATE TABLE projection_projects(project_id TEXT, workspace_root TEXT);
    CREATE TABLE {_P}threads(thread_id TEXT, project_id TEXT, payload_json TEXT, updated_at TEXT);
    CREATE TABLE {_P}runs(run_id TEXT,thread_id TEXT,provider TEXT,provider_thread_id TEXT,
      status TEXT,requested_at TEXT,completed_at TEXT,payload_json TEXT);
    CREATE TABLE {_P}messages(message_id TEXT,thread_id TEXT,run_id TEXT,node_id TEXT,
      role TEXT,created_at TEXT,payload_json TEXT);
    CREATE TABLE {_P}turn_items(run_id TEXT,type TEXT,status TEXT,payload_json TEXT);
    CREATE TABLE {_P}provider_threads(provider_thread_id TEXT,thread_id TEXT,provider TEXT,
      payload_json TEXT);
    """)
    con.execute("INSERT INTO projection_projects VALUES ('p', '/private/project')")
    con.execute(
        f"INSERT INTO {_P}threads VALUES ('app', 'p', ?, ?)",
        (json.dumps({"worktreePath": "/private/worktree"}), _T3_DAY + "20Z"),
    )
    return con


def _t3_message(
    con: sqlite3.Connection,
    mid: str,
    ts: str,
    *,
    source: str = "web",
    author: str = "user",
    run: str = "r",
    text: str = "words",
) -> None:
    con.execute(
        f"INSERT INTO {_P}messages VALUES (?,?,?,?,?,?,?)",
        (
            mid,
            "app",
            run,
            None,
            "user",
            ts,
            json.dumps({"text": text, "createdBy": author, "creationSource": source}),
        ),
    )


def _t3_run(
    con: sqlite3.Connection,
    provider: str,
    user_message: str,
    *,
    status: str = "completed",
    start: str = _T3_DAY + "01Z",
    end: str | None = _T3_DAY + "10Z",
) -> None:
    con.execute(
        f"INSERT INTO {_P}runs VALUES (?,?,?,?,?,?,?,?)",
        (
            "r",
            "app",
            provider,
            "pt",
            status,
            start,
            end,
            json.dumps({"userMessageId": user_message}),
        ),
    )


def _t3_binding(con: sqlite3.Connection, driver: str, native: str = _NATIVE) -> None:
    con.execute(
        f"INSERT INTO {_P}provider_threads VALUES ('pt', 'app', ?, ?)",
        (
            driver,
            json.dumps(
                {"nativeThreadRef": {"driver": driver, "nativeId": native, "strength": "strong"}}
            ),
        ),
    )


def _t3_collect(cfg: Config, wm: dict) -> list:
    rows: list = []
    for batch, advance in t3.collect(cfg, wm):
        rows.extend(batch)
        advance()
    return rows


@settings(max_examples=25)  # each example writes a T3 database
@given(st.integers(min_value=1, max_value=5), st.sampled_from(["claudeAgent", "codex"]))
def test_every_human_steer_into_an_agent_started_run_is_counted(n_steers, driver):
    """058927f: a steer typed into a run an orchestrator started was looked up only among
    interactive runs, so it never became eligible and every scan ended degraded. The run's own
    thread binding proves it: each steer is one human row and one steer row, none a turn."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        con = _t3_db(home)
        _t3_message(con, "m", _T3_DAY + "00Z", source="provider", author="agent")
        for i in range(n_steers):
            _t3_message(con, f"steer{i}", f"{_T3_DAY}{5 + i:02d}Z")
        _t3_run(con, driver, "m")
        _t3_binding(con, driver)
        con.commit()
        con.close()
        wm: dict = {}
        rows = _t3_collect(_t3_config(home), wm)
        assert _t3_collect(_t3_config(home), wm) == []
    humans = [r for r in rows if isinstance(r, UsageEvent) and r.kind == "human"]
    steers = [r for r in rows if isinstance(r, ActivityEvent) and r.kind == "steer"]
    assert len(humans) == len(steers) == n_steers
    assert {h.session.session_id for h in humans} == {"t3:app"}
    assert not any(isinstance(r, ActivityEvent) and r.kind == "turn" for r in rows)


@settings(max_examples=25)  # each example writes a T3 database
@given(st.integers(min_value=1, max_value=3), st.sampled_from(["claudeAgent", "codex"]))
def test_a_steer_into_an_unbound_agent_run_is_never_counted(n_steers, driver):
    """058927f: a steer is proved only by its run's thread binding. With no binding the steer
    stays unproved: the scan either reports that or leaves the steer out, and in both cases no
    human or steer row is sent and nothing is acknowledged."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        con = _t3_db(home)
        _t3_message(con, "m", _T3_DAY + "00Z", source="provider", author="agent")
        for i in range(n_steers):
            _t3_message(con, f"steer{i}", f"{_T3_DAY}{5 + i:02d}Z")
        _t3_run(con, driver, "m")
        con.commit()
        con.close()
        wm: dict = {}
        rows: list = []
        try:
            with redirect_stderr(io.StringIO()):
                rows = _t3_collect(_t3_config(home), wm)
        except CollectorUnavailable:
            pass
    assert not [r for r in rows if getattr(r, "kind", None) in {"human", "steer"}]
    assert not wm.get("message_ids")


_BYTE_LIMIT = 64  # stands in for t3._MAX_RECORD_BYTES; patched, so the example stays small
_WIDTH = {"a": 1, "é": 2, "𐍈": 4}


@settings(max_examples=40)
@given(
    st.sampled_from(sorted(_WIDTH)),
    st.sampled_from([1, 17, 4096, -2, -1, 0, 1, 2, 4096]),
    st.booleans(),
    st.booleans(),
)
def test_read_rejects_a_record_over_the_byte_limit_and_returns_smaller_ones_intact(
    char, delta, near_limit, as_blob
):
    """0d8983d: _read loaded whole cells, so one huge payload was allocated in Python before
    anything could object. A row of more than _MAX_RECORD_BYTES raises ValueError; every
    smaller row comes back unchanged."""
    chars = (_BYTE_LIMIT + delta) // _WIDTH[char] if near_limit else max(delta, 1)
    value = char * chars
    stored: object = value.encode() if as_blob else value
    size = len(value.encode())
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (v)")
    con.execute("INSERT INTO t VALUES (?)", (stored,))
    try:
        with mock.patch.object(t3, "_MAX_RECORD_BYTES", _BYTE_LIMIT):
            if size > _BYTE_LIMIT:
                with pytest.raises(ValueError, match="bounded"):
                    t3._read(con, "SELECT v FROM t")
            else:
                assert t3._read(con, "SELECT v FROM t") == [(stored,)]
    finally:
        con.close()


@given(st.sampled_from(["", b""]))
def test_read_returns_an_empty_cell_unchanged(value):
    """0d8983d: an empty payload cell is a valid small row and must come back as it is, not as
    None."""
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE t (v)")
    con.execute("INSERT INTO t VALUES (?)", (value,))
    try:
        assert t3._read(con, "SELECT v FROM t") == [(value,)]
    finally:
        con.close()


@settings(max_examples=25)  # each example writes a T3 database
@given(st.integers(min_value=0, max_value=4), st.integers(min_value=0, max_value=4))
def test_rows_from_before_the_cutover_are_never_read(n_old, n_new):
    """0d8983d: history older than the approved cutover was loaded (payloads and all) and
    filtered in Python, so it counted against the read budget for good. The query itself
    leaves out the messages, runs and threads of older work: none of their bytes is returned."""
    with tempfile.TemporaryDirectory() as d:
        con = _t3_db(Path(d))
        con.execute(
            f"INSERT INTO {_P}threads VALUES ('oldthread', 'p', ?, ?)",
            (json.dumps({"worktreePath": "/OLDTHREADMARK"}), "2026-11-01T00:00:00Z"),
        )
        for i in range(n_old):
            _t3_message(
                con,
                f"old{i}",
                f"2026-11-0{1 + i}T09:00:00Z",
                run=f"oldrun{i}",
                text=f"OLDTEXTMARK{i}",
            )
            con.execute(
                f"INSERT INTO {_P}runs VALUES (?,?,?,?,?,?,?,?)",
                (
                    f"oldrun{i}",
                    "oldthread",
                    "codex",
                    "oldpt",
                    "completed",
                    f"2026-11-0{1 + i}T09:00:00Z",
                    f"2026-11-0{1 + i}T09:05:00Z",
                    json.dumps({"userMessageId": f"old{i}", "note": "OLDRUNMARK"}),
                ),
            )
        for i in range(n_new):
            _t3_message(con, f"new{i}", f"{_T3_DAY}{i:02d}Z", run=f"newrun{i}")
            con.execute(
                f"INSERT INTO {_P}runs VALUES (?,?,?,?,?,?,?,?)",
                (
                    f"newrun{i}",
                    "app",
                    "codex",
                    "pt",
                    "completed",
                    f"{_T3_DAY}{i:02d}Z",
                    f"{_T3_DAY}{i + 1:02d}Z",
                    json.dumps({"userMessageId": f"new{i}"}),
                ),
            )
        con.commit()
        cells: list[str] = []
        con.row_factory = lambda cursor, row: (cells.append(repr(row)), row)[1]
        since = datetime(2026, 11, 14, tzinfo=timezone.utc)
        data = t3.snapshot(con, since)
        con.close()
    read = "".join(cells)
    assert not any(mark in read for mark in ("OLDTEXTMARK", "OLDRUNMARK", "OLDTHREADMARK"))
    assert {m[1] for m in data.messages} == {f"new{i}" for i in range(n_new)}


def _stamp_of(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@settings(max_examples=15)  # each example writes a T3 database
@given(st.integers(min_value=0, max_value=6000))
def test_an_unproved_message_degrades_the_source_only_within_the_grace_period(age_minutes):
    """b966ae9: a message no scan could prove held the source degraded for good, so every
    local label run failed. Unproved for at most 24 h it still degrades (a proof may come);
    older, it is left out with a note and stays unacknowledged for a later proof."""
    sent = _CLOCK - timedelta(minutes=age_minutes)
    with (
        tempfile.TemporaryDirectory() as d,
        mock.patch.object(t3, "_now", lambda: _CLOCK),
    ):
        home = Path(d)
        con = _t3_db(home)
        _t3_message(con, "m", _stamp_of(sent))
        _t3_run(
            con,
            "codex",
            "m",
            start=_stamp_of(sent + timedelta(seconds=1)),
            end=_stamp_of(sent + timedelta(seconds=9)),
        )
        con.commit()
        con.close()
        wm: dict = {}
        with redirect_stderr(io.StringIO()) as err:
            if age_minutes <= 24 * 60:
                with pytest.raises(CollectorUnavailable, match="omitted"):
                    _t3_collect(_t3_config(home), wm)
            else:
                rows = _t3_collect(_t3_config(home), wm)
                assert not any(isinstance(r, UsageEvent) for r in rows)
                assert "left out" in err.getvalue()
        assert wm.get("message_ids", []) == []


@settings(max_examples=15)  # each example writes a T3 database
@given(
    st.from_regex(r"[A-Za-z]{3,12}", fullmatch=True).filter(
        lambda name: name not in {"codex", "claudeAgent", "cursor"}
    ),
    st.integers(min_value=0, max_value=600),
)
def test_a_message_whose_driver_can_never_be_proved_is_left_out_at_once(driver, age_minutes):
    """b966ae9: a strong binding to a driver with no native source can never be proved, so
    waiting out the grace only kept the source degraded. It is left out immediately, however
    fresh, without degrading and without acknowledging the message."""
    sent = _CLOCK - timedelta(minutes=age_minutes)
    with (
        tempfile.TemporaryDirectory() as d,
        mock.patch.object(t3, "_now", lambda: _CLOCK),
    ):
        home = Path(d)
        con = _t3_db(home)
        _t3_message(con, "m", _stamp_of(sent))
        _t3_run(
            con,
            driver,
            "m",
            start=_stamp_of(sent + timedelta(seconds=1)),
            end=_stamp_of(sent + timedelta(seconds=9)),
        )
        _t3_binding(con, driver)
        con.commit()
        con.close()
        wm: dict = {}
        with redirect_stderr(io.StringIO()):
            rows = _t3_collect(_t3_config(home), wm)
    assert not any(isinstance(r, UsageEvent) for r in rows)
    assert wm.get("message_ids", []) == []


@settings(max_examples=15)  # each example writes a T3 database
@given(st.from_regex(r"agent-[0-9a-f]{8}", fullmatch=True))
def test_a_cursor_provider_run_is_proved_through_its_native_session(native):
    """b966ae9: the T3 `cursor` driver was unmapped, so every T3 scan since the Cursor provider
    appeared ended degraded. It maps to cursor_cli, and the human message counts."""
    with (
        tempfile.TemporaryDirectory() as d,
        mock.patch.object(t3, "_now", lambda: _CLOCK),
    ):
        home = Path(d)
        con = _t3_db(home)
        _t3_message(con, "m", _T3_DAY + "00Z")
        _t3_run(con, "cursor", "m")
        _t3_binding(con, "cursor", native)
        con.commit()
        con.close()
        cfg = _t3_config(home)
        rows = _t3_collect(cfg, {})
        assert ("cursor_cli", native) in t3.native_bindings(cfg)
    assert [r.session.session_id for r in rows if isinstance(r, UsageEvent)] == ["t3:app"]


@settings(max_examples=25)  # each example writes a T3 database
@given(
    st.sampled_from(["completed", "cancelled", "interrupted", "failed", "error", "weird"]),
    st.booleans(),
)
def test_t3_owns_one_turn_per_ended_app_run_with_its_outcome(status, ended):
    """b966ae9: only completed runs produced a turn, and the native turns inside T3 runs are
    mirrors, so cancelled and failed runs had no turn at all. An ended run is one turn, with
    status cancelled or error when it did not complete; a running one has none."""
    with (
        tempfile.TemporaryDirectory() as d,
        mock.patch.object(t3, "_now", lambda: _CLOCK),
    ):
        home = Path(d)
        con = _t3_db(home)
        _t3_message(con, "m", _T3_DAY + "00Z")
        _t3_run(
            con,
            "codex",
            "m",
            status=status if ended else "running",
            end=_T3_DAY + "10Z" if ended else None,
        )
        _t3_binding(con, "codex")
        con.commit()
        con.close()
        rows = _t3_collect(_t3_config(home), {})
    turns = [r for r in rows if isinstance(r, ActivityEvent) and r.kind == "turn"]
    if not ended:
        assert turns == []
        return
    [turn] = turns
    expected = {"completed": None, "cancelled": "cancelled", "interrupted": "cancelled"}
    assert turn.attrs.get("status") == expected.get(status, "error")


# --- coverage: each source root gets its own share of the walk (bcb5549) -----------------------

_WALK_BUDGET = 24  # the patched coverage.MAX_ENTRIES: the big root alone overruns it


@settings(max_examples=10)  # each example writes up to 40 metadata files
@given(st.integers(min_value=_WALK_BUDGET + 1, max_value=32), st.integers(min_value=1, max_value=5))
def test_a_huge_first_root_cannot_hide_the_other_native_homes(n_big, n_small):
    """bcb5549: roots were walked in order from one shared entry budget, so a large Claude
    projects tree used it all and the Codex home after it read as unknown. Every root gets its
    share: the small home is fully inspected whatever the first root holds."""
    with (
        tempfile.TemporaryDirectory() as d,
        mock.patch.dict(os.environ, {"AUT_STATE": f"{d}/state/state.json"}),
        mock.patch.object(coverage, "MAX_ENTRIES", _WALK_BUDGET),
    ):
        home = Path(d) / "home"
        big = home / ".claude/projects/project"
        big.mkdir(parents=True)
        for i in range(n_big):
            (big / f"{i}.jsonl").write_text("not read\n")
        small = home / ".codex/sessions"
        small.mkdir(parents=True)
        for i in range(n_small):
            (small / f"rollout-{i}.jsonl").write_text("not read\n")
        cfg = Config("prop", ("claude_code", "codex"), None, None, None, home)
        report = coverage.build_report(cfg, now=datetime(2026, 11, 14, 12, tzinfo=timezone.utc))
    by_engine = {c["collector"]: c for c in report["collectors"]}
    [codex_root] = by_engine["codex"]["roots"]
    assert codex_root["status"] == "available" and not codex_root["limited"]
    assert codex_root["files"] == n_small
    assert by_engine["claude_code"]["roots"][0]["limited"]
    assert report["read_limits"]["metadata_entries_visited"] <= _WALK_BUDGET


# --- command families, harness dates and the T3 exit code ---------------------------------------


_FAMILY_FLAGS = {
    "git": ["-C", "-c", "--git-dir", "--work-tree", "--namespace"],
    "gh": ["-R", "--repo"],
    "npm": ["-C", "--prefix", "-w", "--workspace", "--registry"],
    "pnpm": ["-C", "--dir", "-F", "--filter"],
    "uv": ["--directory", "--project", "--with", "-p", "--python", "--package"],
    "poetry": ["-C", "--directory", "-P", "--project"],
    "cargo": ["-C", "--config"],
    "go": ["-C"],
}
_FAMILY_SUBS = {
    "git": ["status", "push", "log"],
    "gh": ["pr", "issue"],
    "npm": ["install", "test"],
    "pnpm": ["build", "test"],
    "uv": ["sync", "pip"],
    "poetry": ["install", "add"],
    "cargo": ["build", "test"],
    "go": ["build", "test"],
}
_FLAG_VALUE = st.from_regex(r"[a-z0-9_./][a-z0-9_./-]{0,9}", fullmatch=True)


@given(
    st.sampled_from(sorted(_FAMILY_FLAGS)), st.data(), st.lists(_FLAG_VALUE, min_size=1, max_size=3)
)
def test_command_family_ignores_the_values_of_value_taking_flags(tool, data, values):
    """698fbd1: a flag's value was read as the subcommand, so `pnpm -C test build` became
    `pnpm test`. A known value flag, with its value, never changes the family."""
    sub = data.draw(st.sampled_from(_FAMILY_SUBS[tool]))
    flags = [data.draw(st.sampled_from(_FAMILY_FLAGS[tool])) for _ in values]
    given_flags = " ".join(f"{flag} {value}" for flag, value in zip(flags, values))
    assert rubric.command_family(f"{tool} {given_flags} {sub} x", "Bash") == f"{tool} {sub}"


@given(
    st.sampled_from(["--with", "--with-editable", "--directory", "-p", "--python"]),
    _FLAG_VALUE,
    st.sampled_from(["python x.py", "pytest -q", "ruff check ."]),
)
def test_uv_run_names_the_program_after_its_value_flags(flag, value, program):
    """698fbd1: `uv run --with pytest python x.py` became `uv run pytest`."""
    bare = rubric.command_family(f"uv run {program}", "Bash")
    assert rubric.command_family(f"uv run {flag} {value} {program}", "Bash") == bare


# `timeout` takes its duration after its options; only the single-word `--signal=KILL` form is
# claimed, since `-s KILL` (a value flag) is not in the wrapper rule's list of value flags.
_WRAPPERS = [
    "rtk ",
    "rtk proxy ",
    "rtk err ",
    "rtk test ",
    "rtk summary ",
    "time ",
    "time -p ",
    "command ",
    "env ",
    "env -u HOME ",
    "FOO=1 ",
    "timeout 5 ",
    "timeout --signal=KILL 5 ",
]


@given(
    st.lists(st.sampled_from(_WRAPPERS), max_size=3),
    st.sampled_from(
        ["git status", "git push origin main", "pytest -q", "python -m pytest", "pnpm build"]
    ),
)
def test_command_family_sees_through_wrapper_words(wrappers, command):
    """698fbd1: an `rtk` hook prefix and time or command wrappers hid the real command, so
    every wrapped call was grouped under the wrapper."""
    assert rubric.command_family("".join(wrappers) + command, "Bash") == rubric.command_family(
        command, "Bash"
    )


_LEAF = st.integers(min_value=1_000_000_000, max_value=1_000_001_000)


@st.composite
def _file_trees(draw, depth: int = 0):
    """name -> file mtime (int) or sub-tree (dict); `skills` may be a file or a folder."""
    names = draw(st.lists(st.sampled_from(["a", "b", "c", "skills"]), max_size=3, unique=True))
    tree: dict = {}
    for name in names:
        if depth < 2 and draw(st.booleans()):
            tree[name] = draw(_file_trees(depth + 1))
        else:
            tree[name] = draw(_LEAF)
    return tree


def _write_tree(root: Path, tree: dict) -> list[Path]:
    folders = [root]
    root.mkdir(parents=True, exist_ok=True)
    for name, node in tree.items():
        path = root / name
        if isinstance(node, dict):
            folders += _write_tree(path, node)
        else:
            path.write_text("x")
            os.utime(path, (node, node))
    return folders


def _expected_newest(tree: dict) -> int | None:
    found = [
        _expected_newest(node) if isinstance(node, dict) else node
        for name, node in tree.items()
        if name != "skills"
    ]
    found = [f for f in found if f is not None]
    return max(found) if found else None


@settings(max_examples=25)  # each example writes a file tree
@given(_file_trees())
def test_harness_activity_is_dated_by_file_times_never_folder_times(tree):
    """d5dd817: a folder's mtime moves when a skill-sync tool creates `skills/` or an empty
    folder appears, and it dated the harness as active. Only files date activity: the newest
    time is the newest file outside `skills`, however recently folders changed."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "harness"
        for folder in reversed(_write_tree(root, tree)):
            os.utime(folder, (2_000_000_000, 2_000_000_000))
        exists, newest, complete = harness_inventory._newest([root])
    assert exists and complete
    assert newest == _expected_newest(tree)


class _FlakyEntry:
    """A directory entry whose metadata call fails the way a file that vanished mid-walk does."""

    def __init__(self, entry: os.DirEntry, broken: str | None):
        self._entry, self._broken = entry, broken
        self.name, self.path = entry.name, entry.path

    def _check(self, call: str) -> None:
        if self._broken == call:
            raise OSError(f"{call} failed")

    def is_symlink(self) -> bool:
        self._check("is_symlink")
        return self._entry.is_symlink()

    def is_dir(self, **kwargs: object) -> bool:
        self._check("is_dir")
        return self._entry.is_dir(**kwargs)

    def stat(self, **kwargs: object) -> os.stat_result:
        self._check("stat")
        return self._entry.stat(**kwargs)


@settings(max_examples=40)  # each example writes a directory of files
@given(
    st.lists(
        st.tuples(_LEAF, st.sampled_from([None, None, "is_symlink", "is_dir", "stat"])),
        min_size=1,
        max_size=8,
    )
)
def test_one_unreadable_entry_does_not_end_the_walk_of_its_directory(files):
    """d5dd817, 618c18f: a failed stat, is_dir or is_symlink on one entry ended the walk of
    the whole directory, so later healthy files never dated the harness. Every entry whose
    metadata reads is counted, and the walk is reported incomplete."""
    real_scandir = os.scandir
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        broken = {}
        for i, (mtime, kind) in enumerate(files):
            (root / f"f{i}").write_text("x")
            os.utime(root / f"f{i}", (mtime, mtime))
            broken[f"f{i}"] = kind

        class Scan:
            def __init__(self, path):
                self._cm = real_scandir(path)

            def __enter__(self):
                entries = sorted(self._cm.__enter__(), key=lambda e: e.name)
                return [_FlakyEntry(e, broken[e.name]) for e in entries]

            def __exit__(self, *exc):
                return self._cm.__exit__(*exc)

        with mock.patch.object(harness_inventory.os, "scandir", Scan):
            exists, newest, complete = harness_inventory._newest([root])
    healthy = [mtime for mtime, kind in files if kind is None]
    assert exists
    assert newest == (max(healthy) if healthy else None)
    assert complete == all(kind is None for _, kind in files)


_IMPROVE_T3_TABLES = {
    "projection_projects": "project_id TEXT, workspace_root TEXT",
    "orchestration_v2_projection_threads": "thread_id TEXT, project_id TEXT, updated_at TEXT, payload_json TEXT",
    "orchestration_v2_projection_runs": "run_id TEXT, thread_id TEXT, provider TEXT, provider_thread_id TEXT, status TEXT, "
    "requested_at TEXT, completed_at TEXT, ordinal INTEGER, payload_json TEXT",
    "orchestration_v2_projection_messages": "message_id TEXT, thread_id TEXT, run_id TEXT, role TEXT, created_at TEXT, "
    "payload_json TEXT",
    "orchestration_v2_projection_turn_items": "turn_item_id TEXT, thread_id TEXT, run_id TEXT, ordinal INTEGER, type TEXT, "
    "status TEXT, updated_at TEXT, payload_json TEXT",
    "orchestration_v2_projection_provider_threads": "provider_thread_id TEXT, thread_id TEXT, provider TEXT, payload_json TEXT",
}
_START, _END = "2026-01-01T10:00:00Z", "2026-01-01T10:00:10Z"


@settings(max_examples=20)  # each example writes a T3 database
@given(
    st.lists(
        st.tuples(
            st.sampled_from(["completed", "failed"]),
            st.one_of(st.none(), st.integers(min_value=-3, max_value=300)),
        ),
        min_size=1,
        max_size=6,
    )
)
def test_a_t3_command_that_failed_is_an_error_whatever_its_exit_code(items):
    """420fdf5: with an exit code and no output, the item's own `failed` status was dropped,
    so a failed command with exit code 0 read as a success. A result is an error when the item
    failed or the code is non-zero, and a success otherwise."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        path = home / ".t3/userdata/statev2.sqlite"
        path.parent.mkdir(parents=True)
        db = sqlite3.connect(path)
        for name, columns in _IMPROVE_T3_TABLES.items():
            db.execute(f"CREATE TABLE {name} ({columns})")
        db.execute("INSERT INTO projection_projects VALUES ('p', '/example/project')")
        db.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('app', 'p', ?, ?)",
            (_END, json.dumps({"worktreePath": None})),
        )
        message = {
            "id": "m1",
            "text": "Fix it",
            "createdBy": "user",
            "creationSource": "web",
            "attachments": [],
        }
        db.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)",
            ("m1", "app", "r1", "user", _START, json.dumps(message)),
        )
        db.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "r1",
                "app",
                "claudeAgent",
                "pt1",
                "completed",
                _START,
                _END,
                1,
                json.dumps({"userMessageId": "m1", "modelSelection": {"model": "m"}}),
            ),
        )
        for ordinal, (status, code) in enumerate(items, start=1):
            value = {
                "id": f"i{ordinal}",
                "runId": "r1",
                "threadId": "app",
                "type": "command_execution",
                "startedAt": _START,
                "completedAt": _END,
                "status": status,
                "input": "true",
            }
            if code is not None:
                value["exitCode"] = code
            db.execute(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?,?,?)",
                (
                    f"i{ordinal}",
                    "app",
                    "r1",
                    ordinal,
                    "command_execution",
                    status,
                    _END,
                    json.dumps(value),
                ),
            )
        db.commit()
        db.close()
        rows, _ = improve_t3.snapshots(home, since=0, limit=10, idle_s=0, max_bytes=10**7)
    results = sorted(e["status"] for e in rows[0]["events"] if e["kind"] == "result")
    assert results == sorted(
        "error" if status == "failed" or code else "success" for status, code in items
    )
