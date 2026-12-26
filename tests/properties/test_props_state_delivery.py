"""Properties for persisted state, watermarks, JSON caches, config errors, heartbeats and delivery.

Each test states an invariant that must hold for every input of a given shape. The docstring names
the commit(s) whose bug the property pins. Every example builds its own temporary directory: a
function-scoped ``tmp_path`` would be shared by all examples of one ``@given`` test.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import sqlite3
import string
import sys
import tempfile
import tomllib
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from agent_usage_tracker import cli, config, coverage, push, repo_keys, scan, sink, state
from agent_usage_tracker.collectors import REGISTRY, Collector, claude_code, cursor_api
from agent_usage_tracker.event import ActivityEvent, CollectorUnavailable, UsageEvent
from agent_usage_tracker.label import core, evalset, local

# --------------------------------------------------------------------------------------------
# helpers


@contextlib.contextmanager
def _workspace() -> Iterator[Path]:
    """A fresh directory with the state and config paths pointed into it."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        env = {"AUT_STATE": str(root / "state.json"), "AUT_CONFIG": str(root / "config.toml")}
        with mock.patch.dict(os.environ, env):
            yield root


@contextlib.contextmanager
def _stderr() -> Iterator[io.StringIO]:
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        yield buf


def _cfg(home: Path, **kw: Any) -> config.Config:
    fields: dict[str, Any] = {
        "machine": "test",
        "agents": (),
        "webhook_url": None,
        "webhook_secret": None,
        "pg_dsn": None,
        "home": home,
    }
    return config.Config(**{**fields, **kw})


def _utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


_SCALARS = st.none() | st.booleans() | st.integers() | st.text(max_size=8)
_JSON = st.recursive(
    _SCALARS,
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=5), inner, max_size=3)
    ),
    max_leaves=6,
)
_NAMES = st.sampled_from(["claude_code", "codex", "pi", "label", "cursor"])
_WM = st.dictionaries(st.text(max_size=4), st.integers() | st.text(max_size=4), max_size=3)
_UNREADABLE = st.sampled_from([errno.EACCES, errno.EPERM, errno.EIO, errno.EISDIR, errno.ENOTDIR])


# --------------------------------------------------------------------------------------------
# watermark file: unusable content warns and is kept, a read error is not "start clean"


def _is_usable_state(raw: bytes) -> bool:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except ValueError:
        return False
    return isinstance(obj, dict) and isinstance(obj.get("collectors"), dict)


_STATE_BYTES = st.one_of(
    st.binary(max_size=64),
    _JSON.map(lambda v: json.dumps(v).encode()),
    st.dictionaries(st.text(max_size=5), _JSON, max_size=3).map(
        lambda c: json.dumps({"collectors": c}).encode()
    ),
)


@settings(max_examples=60)
@given(raw=_STATE_BYTES)
def test_load_state_never_resets_silently_and_keeps_a_copy_of_what_it_dropped(raw: bytes) -> None:
    """9c38656: a corrupt or wrong-shaped watermark used to reset to {} with no output at all.

    Whatever the file holds: a usable one comes back as it is and silently; an unusable one gives
    the clean state, a warning that names the path, and a byte-for-byte copy beside it."""
    with _workspace() as root, _stderr() as err:
        path = root / "state.json"
        path.write_bytes(raw)
        loaded = state.load_state()
        kept = path.with_suffix(".corrupt")
        if _is_usable_state(raw):
            assert loaded == json.loads(raw.decode("utf-8"))
            assert err.getvalue() == "" and not kept.exists()
        else:
            assert loaded == {"collectors": {}}
            assert "unusable" in err.getvalue() and str(path) in err.getvalue()
            assert kept.read_bytes() == raw


def test_a_missing_state_file_is_a_silent_first_run() -> None:
    """9c38656: only a file that is not there is a first run; it must not warn or leave a copy."""
    with _workspace() as root, _stderr() as err:
        assert state.load_state() == {"collectors": {}}
        assert err.getvalue() == "" and not (root / "state.corrupt").exists()


@settings(max_examples=60)
@given(code=_UNREADABLE, collectors=st.dictionaries(_NAMES, _WM, min_size=1))
def test_a_state_read_error_raises_and_leaves_a_good_file_alone(
    code: int, collectors: dict[str, Any]
) -> None:
    """553ace3: a read error (root-owned file, EIO) was treated as a corrupt file: load_state
    reset to clean and save_state then overwrote the good watermarks of every collector."""
    good = json.dumps({"collectors": collectors}).encode()
    with _workspace() as root, _stderr():
        path = root / "state.json"
        path.write_bytes(good)
        real = Path.read_text

        def refuse(self: Path, *a: Any, **k: Any) -> str:
            if self == path:
                raise OSError(code, os.strerror(code), str(path))
            return real(self, *a, **k)

        with mock.patch.object(Path, "read_text", refuse):
            with pytest.raises((config.AutError, OSError)):
                state.load_state()
            with pytest.raises((config.AutError, OSError)):
                state.save_state({"collectors": {"pi": {}}}, ["pi"])
        assert path.read_bytes() == good
        assert not path.with_suffix(".corrupt").exists()


_DISK_KINDS = st.sampled_from(["valid", "garbage", "list", "missing", "bad_collectors"])


@settings(max_examples=60)
@given(
    disk=st.dictionaries(_NAMES, _WM),
    mem=st.dictionaries(_NAMES, _WM),
    names=st.sets(_NAMES),
    extra=_JSON,
    kind=_DISK_KINDS,
)
def test_save_state_writes_only_the_names_it_owns(
    disk: dict[str, Any], mem: dict[str, Any], names: set[str], extra: Any, kind: str
) -> None:
    """c56df80: save_state wrote its whole in-memory copy back, so a scan rolled back the
    watermark that a long `aut label run` had saved meanwhile. Now it merges the owned names over
    what is on disk, drops an owned name that is gone from memory, and recovers from a bad file."""
    with _workspace() as root:
        path = root / "state.json"
        base: dict[str, Any] = {}
        if kind == "valid":
            base = disk
            path.write_text(json.dumps({"collectors": disk, "extra": extra}))
        elif kind == "garbage":
            path.write_text("{not json")
        elif kind == "list":
            path.write_text("[1, 2]")
        elif kind == "bad_collectors":
            path.write_text(json.dumps({"collectors": 5}))
        state.save_state({"collectors": mem}, sorted(names))
        written = json.loads(path.read_text())
        want = dict(base)
        for name in names:
            if name in mem:
                want[name] = mem[name]
            else:
                want.pop(name, None)
        assert written["collectors"] == want
        if kind == "valid":
            assert written["extra"] == extra


def _whole_file_save(path: Path, mem: dict[str, Any], names: list[str]) -> bool:
    """What a save must leave on disk, by the plain way: parse everything, merge, write everything."""
    try:
        disk = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        disk = {}
    before = json.dumps(disk)
    if not isinstance(disk, dict):
        disk = {}
    if not isinstance(disk.get("collectors"), dict):
        disk["collectors"] = {}
    for name in names:
        if name in mem:
            disk["collectors"][name] = mem[name]
        else:
            disk["collectors"].pop(name, None)
    path.write_text(json.dumps(disk, separators=(",", ":")), encoding="utf-8")
    return json.dumps(disk) != before


_NAME_LISTS = st.lists(_NAMES, unique=True, max_size=3)
_WMS = st.dictionaries(_NAMES, _JSON, max_size=4)
_COMPACT, _SPACED = (",", ":"), (", ", ": ")
_FOREIGN = st.one_of(       # what another process, an editor or a crash can leave
    st.none(),
    st.sampled_from(["", "{cut", "[1]", '{"collectors":{', '{"collectors":{}}', '{"collectors":5}',
                     '{"collectors":{"pi":1}', '{"collectors":{"pi":1}}x', '{"collectors":{"pi":1,}}',
                     '{"collectors":{5:1}}', '{"collectors":{"pi":1,"pi":2}}']),
    st.builds(lambda wms, extra, sep, ascii_: json.dumps(
        {"collectors": wms, **extra}, separators=sep, ensure_ascii=ascii_),
        _WMS, st.dictionaries(st.just("extra"), _JSON), st.sampled_from([_COMPACT, _SPACED]),
        st.booleans()),
)
_STEPS = st.lists(st.one_of(
    st.tuples(st.just("save"), _WMS, _NAME_LISTS),
    st.tuples(st.just("load"), st.none(), st.none()),
    st.tuples(st.just("foreign"), _FOREIGN, st.none()),
), max_size=8)


@settings(max_examples=200)
@given(steps=_STEPS)
def test_any_sequence_of_saves_leaves_what_a_whole_file_merge_would(steps: list[Any]) -> None:
    """save_state reuses the texts it knows. Whatever other writers do in between, the file must
    hold the same as when each save parses and merges all of it, and a change must reach the disk."""
    with _workspace() as root, _stderr():
        path, plain = root / "state.json", root / "plain.json"
        for kind, value, names in steps:
            if kind == "load":
                state.load_state()
            elif kind == "foreign":
                for target in (path, plain):
                    if value is None:
                        target.unlink(missing_ok=True)
                    else:
                        target.write_bytes(value.encode("utf-8", "surrogatepass"))
            else:
                old = path.read_bytes() if path.exists() else None
                state.save_state({"collectors": value}, names)
                changed = _whole_file_save(plain, value, names)
                assert json.dumps(json.loads(path.read_text(encoding="utf-8"))) == json.dumps(
                    json.loads(plain.read_text(encoding="utf-8")))
                assert changed or old == path.read_bytes()


# --------------------------------------------------------------------------------------------
# atomic write and JSON cache helpers, label files


@settings(max_examples=60)
@given(old=st.text(max_size=40), new=st.text(max_size=40), had_old=st.booleans())
def test_atomic_write_text_replaces_whole_or_leaves_the_old_file(
    old: str, new: str, had_old: bool
) -> None:
    """d2eeb38: one shared atomic write. A success holds exactly the new text; a failed replace
    leaves the old file byte for byte, or no file where there was none, and no temp file beside it."""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "sub" / "x.json"
        if had_old:
            state.atomic_write_text(path, old)
        state.atomic_write_text(path, new)
        assert path.read_bytes() == new.replace("\n", os.linesep).encode("utf-8")
        before = path.read_bytes()
        with mock.patch("os.replace", side_effect=OSError("no")):
            with pytest.raises(OSError):
                state.atomic_write_text(path, old + "!")
        assert path.read_bytes() == before
        assert [p.name for p in path.parent.iterdir()] == ["x.json"]
        # a first write that fails leaves nothing behind, neither the file nor a temp file
        fresh = Path(d) / "fresh" / "y.json"
        with mock.patch("os.replace", side_effect=OSError("no")):
            with pytest.raises(OSError):
                state.atomic_write_text(fresh, new)
        assert not fresh.exists() and list(fresh.parent.iterdir()) == []


@given(raw=st.binary(max_size=40) | _JSON.map(lambda v: json.dumps(v).encode()))
def test_load_json_dict_gives_a_dict_or_empty(raw: bytes) -> None:
    """d2eeb38: a rebuildable cache that is missing, corrupt or of another shape reads as {}."""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "cache.json"
        assert state.load_json_dict(path) == {}
        path.write_bytes(raw)
        got = state.load_json_dict(path)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except ValueError:
            obj = None
        assert got == (obj if isinstance(obj, dict) else {})


_BAD_CHOICES = st.one_of(
    st.sampled_from([b"{not json", b"[1]", b"5", b'{"tasks": 5}', b'{"tasks": [1]}', b""]),
    st.binary(max_size=30).filter(lambda b: not _utf8(b)),
)


@given(raw=_BAD_CHOICES, task=st.sampled_from(["steer_intent", "work_category", "soft_outcome"]))
def test_an_unusable_choice_file_warns_and_runs_uncalibrated(raw: bytes, task: str) -> None:
    """d2eeb38: a corrupt label.json read as "no choice yet" without a word, so every label of
    the task silently failed tau. Missing stays silent; an unusable file names itself."""
    with tempfile.TemporaryDirectory() as d, _stderr() as err:
        path = Path(d) / "label.json"
        with mock.patch.object(core, "choice_path", lambda: path):
            assert core.load_choice(task) == core.Choice()
            assert err.getvalue() == ""  # missing file: a first run
            path.write_bytes(raw)
            assert core.load_choice(task) == core.Choice()
            assert str(path) in err.getvalue()


@given(raw=st.binary(min_size=1, max_size=30).filter(lambda b: not _utf8(b)))
def test_an_unreadable_jsonl_is_an_error_never_an_empty_list(raw: bytes) -> None:
    """d2eeb38: read_jsonl returned [] for a label file it could not read, as if there were no
    labels; a missing file is [], a file or directory that cannot be read is an operator error."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        assert evalset.read_jsonl(root / "gone.jsonl") == []
        (root / "bad.jsonl").write_bytes(raw)
        with pytest.raises(config.AutError):
            evalset.read_jsonl(root / "bad.jsonl")
        with pytest.raises(config.AutError):
            evalset.read_jsonl(root)  # a directory: OSError, not "missing"


# --------------------------------------------------------------------------------------------
# config errors


@given(raw=st.binary(min_size=1, max_size=40) | st.text(max_size=30).map(str.encode))
def test_bad_toml_is_an_operator_error_naming_the_file(raw: bytes) -> None:
    """36fb4bd: a config that is not TOML escaped as a raw TOMLDecodeError traceback."""
    try:
        tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        pass
    else:
        assume(False)
    with _workspace() as root:
        (root / "config.toml").write_bytes(raw)
        with pytest.raises(config.AutError) as exc:
            config.load_config()
        assert str(root / "config.toml") in str(exc.value)


@given(dsn=st.text(max_size=20))
def test_a_missing_postgres_driver_is_an_operator_error_naming_the_extra(dsn: str) -> None:
    """36fb4bd: a missing psycopg surfaced as an ImportError traceback."""
    with mock.patch.dict(sys.modules, {"psycopg": None}):
        with pytest.raises(config.AutError, match=r"agent-usage-tracker\[postgres\]"):
            sink.connect(dsn)


_SECRET_TEXT = st.text(alphabet=string.ascii_letters + string.digits, min_size=12, max_size=16)


@given(secret=_SECRET_TEXT, shape=st.sampled_from(["list", "int", "bool"]))
def test_a_non_string_setting_is_an_operator_error_naming_the_key_not_the_value(
    secret: str, shape: str
) -> None:
    """c56df80: a non-string machine name was taken as it was and failed later with a traceback.
    It is refused at load, as an operator error that names the key; the value, which can be a
    credential written in the wrong place, is never echoed."""
    text = {"list": f'["{secret}"]', "int": "7", "bool": "true"}[shape]
    with _workspace() as root:
        (root / "config.toml").write_text(f"machine = {text}\n")
        with pytest.raises(config.AutError) as exc:
            config.load_config()
    assert "machine" in str(exc.value) and secret not in str(exc.value)


_FIELD = st.sampled_from(["absent", "env", "literal"])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes; the warning is off there")
@given(
    mode=st.integers(0, 0o777).map(lambda m: m | 0o600),
    fields=st.lists(_FIELD, min_size=4, max_size=4),
)
def test_config_mode_warning_only_for_secrets_written_in_the_file(
    mode: int, fields: list[str]
) -> None:
    """36fb4bd: the group/other warning fired for a secret that came from an env: reference,
    which keeps it out of the file. It fires only for a value written in the file."""
    names = ["repo_key_salt", "webhook_secret", "pg_dsn", "cf_access_client_secret"]
    values = {"env": '"env:AUT_PROP_SECRET"', "literal": '"written-in-the-file"'}
    top = [f"{n} = {values[f]}" for n, f in zip(names[:1], fields[:1]) if f != "absent"]
    table = [f"{n} = {values[f]}" for n, f in zip(names[1:], fields[1:]) if f != "absent"]
    with _workspace() as root, _stderr() as err:
        path = root / "config.toml"
        path.write_text("\n".join([*top, "[transport]", *table]) + "\n")
        path.chmod(mode)
        with mock.patch.dict(os.environ, {"AUT_PROP_SECRET": "from-the-environment"}):
            config.load_config()
        warned = "group/other-accessible" in err.getvalue()
        assert warned == (bool(mode & 0o077) and "literal" in fields)


# --------------------------------------------------------------------------------------------
# heartbeats


@st.composite
def _stamps(draw: st.DrawFn) -> tuple[str, datetime]:
    """An ISO timestamp (zone-less, offset or Z) and the aware UTC-based datetime it means."""
    dt = draw(st.datetimes(min_value=datetime(2001, 1, 1), max_value=datetime(2090, 1, 1)))
    style = draw(st.sampled_from(["naive", "offset", "z"]))
    if style == "naive":
        return dt.isoformat(), dt.replace(tzinfo=timezone.utc)
    if style == "z":
        return dt.isoformat() + "Z", dt.replace(tzinfo=timezone.utc)
    zone = timezone(timedelta(minutes=draw(st.integers(-12 * 60, 14 * 60))))
    return dt.replace(tzinfo=zone).isoformat(), dt.replace(tzinfo=zone)


_JUNK_TS = st.sampled_from([None, "", "  ", "not a time", "2026-13-45"])


@given(
    items=st.lists(
        st.one_of(_stamps().map(lambda s: (s[0], s[1])), _JUNK_TS.map(lambda t: (t, None))),
        max_size=12,
    )
)
def test_heartbeat_newest_ts_is_the_max_instant_and_never_breaks_the_scan(
    items: list[tuple[Any, datetime | None]],
) -> None:
    """ec00567: a timestamp without a zone is valid, and comparing it with an aware one raised
    TypeError inside the drain loop, so no usage was delivered. A zone-less stamp reads as UTC,
    the newest is a max over instants (not strings), and a bad ts is counted, never fatal."""
    events = [
        UsageEvent(event_id=f"e{i}", ts=ts, agent="pi", model=None, provider=None)
        for i, (ts, _) in enumerate(items)
    ]
    agg = scan._blank_agent_tally()
    run = scan._CollectorPass(agg, None)
    run.take((events, lambda: None))
    instants = [when for _, when in items if when is not None]
    assert run.newest_ts == (max(instants) if instants else None)
    assert agg["skipped_no_ts"] == len(items) - len(instants)
    assert agg["events"] == len(instants)


_MESSAGES = st.text(max_size=60)
_TYPE_NAMES = st.from_regex(r"[A-Z][A-Za-z0-9]{0,30}Error", fullmatch=True)


@given(name=_TYPE_NAMES, message=_MESSAGES)
def test_the_stored_scan_error_is_the_exception_type_only(name: str, message: str) -> None:
    """ec00567: the error stored in the sink's scan row carried the message, which can hold a
    project path or part of a credential. Only the exception type name is stored."""
    secret = "/work/client-repo/\x00" + message
    exc = type(name, (Exception,), {})(secret)
    assert push.error_type_name(exc) == name
    assert "client-repo" not in push.error_type_name(exc)


@settings(max_examples=40)
@given(name=_TYPE_NAMES, message=_MESSAGES, password=_SECRET_TEXT, interrupt=st.booleans())
def test_a_scan_failure_sends_one_type_only_heartbeat_and_ctrl_c_sends_none(
    name: str, message: str, password: str, interrupt: bool
) -> None:
    """ec00567: an interrupted scan still tried to deliver its heartbeat on the way out, and the
    stored error carried the message. Ctrl-C sends nothing; any other failure sends exactly one
    heartbeat whose error is the exception's type name, with the message and its path left out."""
    secret = "/work/client-repo/" + message
    exc: BaseException = KeyboardInterrupt() if interrupt else type(name, (Exception,), {})(secret)

    def broken(cfg: config.Config, wm: dict[str, Any]) -> Iterator[Any]:
        raise exc
        yield  # pragma: no cover

    with (
        _workspace() as root,
        _stderr(),
        mock.patch.dict(REGISTRY, {"probe": Collector(broken)}),
        mock.patch.object(scan, "deliver_scan_rows") as deliver,
    ):
        # a webhook makes a sender (no request is sent: deliver_scan_rows is replaced above)
        cfg = _cfg(
            root,
            repo_key_salt=password * 3,
            webhook_url="https://sink.invalid/ingest",
            webhook_secret=password,
        )
        with pytest.raises(BaseException):
            scan.run_scan(cfg, ["probe"], dry_run=False)
    if interrupt:
        deliver.assert_not_called()
        return
    deliver.assert_called_once()
    rows = deliver.call_args.args[1]
    # other rows (for example a coverage warning) may ride along; the heartbeat is the probe's
    [row] = [candidate for candidate in rows if candidate.get("collector") == "probe"]
    assert (row["status"], row["error"]) == ("error", name)
    assert "client-repo" not in repr(rows)


@settings(max_examples=25)
@given(message=_MESSAGES, password=_SECRET_TEXT)
def test_an_outage_is_one_redacted_line_and_exit_1(message: str, password: str) -> None:
    """c56df80: an outage escaped main as a traceback, and a multi-line DSN error could carry the
    password onto several lines. main now prints one redacted line and returns 1."""
    outage = OSError(f"{message}\n\tpostgresql://agent:{password}@sink/db")
    with (
        _workspace(),
        _stderr() as err,
        mock.patch.object(cli, "load_config", return_value=_cfg(Path("/nonexistent"))),
        mock.patch.object(scan, "run_scan", side_effect=outage),
    ):
        code = cli.main(["scan"])
    lines = err.getvalue().splitlines()
    assert code == 1 and len(lines) == 1 and lines[0].startswith("aut: OSError: ")
    assert f":{password}@" not in err.getvalue()


class CheckViolation(Exception):
    """Stands in for psycopg.errors.CheckViolation: the code matches the class by name."""


_STATUSES = st.lists(st.sampled_from(["ok", "degraded", "error"]), min_size=1, max_size=5)


@given(statuses=_STATUSES, mode=st.sampled_from(["accept", "check", "other"]))
def test_a_sink_that_refuses_degraded_still_gets_every_scan_row(
    statuses: list[str], mode: str
) -> None:
    """30fb90f: a status CHECK that allowed only ok and error refused a degraded row and with it
    the whole delivery, so every collector of the scan looked dead. On exactly that refusal the
    rows are re-sent once with degraded stored as error; nothing else is changed or retried."""
    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = [
        push.scan_row(
            _cfg(Path("/nonexistent")),
            f"c{i}",
            started,
            status=s,
            error="OSError" if s != "ok" else None,
        )
        for i, s in enumerate(statuses)
    ]
    col = push.SCAN_COLUMNS.index("status")
    calls: list[list[tuple[Any, ...]]] = []

    def write_many(dsn: str, sql: str, batch: list[Any], timeout: int = 15) -> None:
        calls.append([tuple(r) for r in batch])
        if mode == "other":
            raise OSError("down")
        if mode == "check" and any(r[col] == "degraded" for r in batch):
            raise CheckViolation("collector_scan_status_check")

    with mock.patch.object(push, "write_many", write_many):
        refused = mode == "check" and "degraded" in statuses
        if mode == "other":
            with pytest.raises(OSError):
                push.send_scan_rows("postgresql://x", rows)
            assert len(calls) == 1
        elif mode == "check" and not refused:
            push.send_scan_rows("postgresql://x", rows)  # nothing for the CHECK to refuse
            assert len(calls) == 1
        else:
            push.send_scan_rows("postgresql://x", rows)
            assert len(calls) == (2 if refused else 1)
        if refused:
            first, second = calls
            assert [r[col] for r in first] == statuses
            assert [r[col] for r in second] == ["error" if s == "degraded" else s for s in statuses]
            for a, b in zip(first, second):  # only the status column differs
                assert [x for i, x in enumerate(a) if i != col] == [
                    x for i, x in enumerate(b) if i != col
                ]


@given(
    rows=st.frozensets(st.sampled_from(["usage", "session", "activity", "time"])),
    keeps=st.frozensets(st.sampled_from(["usage", "session", "activity"])),
)
def test_a_one_shot_command_is_partial_only_for_collectors_with_kept_rows(
    rows: frozenset[str], keeps: frozenset[str]
) -> None:
    """2759491: an unreadable source made every one-shot command partial, even when the
    collector emits no row kind that command keeps (a usage export and a time-only collector)."""

    def broken(cfg: config.Config, wm: dict[str, Any]) -> Iterator[Any]:
        raise CollectorUnavailable("source gone")
        yield  # pragma: no cover

    failed: set[str] = set()
    with mock.patch.dict(REGISTRY, {"probe": Collector(broken, rows=rows)}), _stderr():
        list(scan._one_shot_batches("probe", _cfg(Path("/nonexistent")), {}, failed, set(keeps)))
    assert failed == ({"probe"} if rows & keeps else set())


@given(message=st.text(max_size=30))
def test_a_plain_runtime_error_is_a_bug_and_an_os_error_is_an_outage(message: str) -> None:
    """2759491: every RuntimeError was an outage, so a bug in a collector printed one line and hid
    its traceback. A delivery failure, a driver error or an OSError (the OS's own report on a file
    or socket) is an outage; any other RuntimeError is a bug and keeps its traceback."""
    assert not push.is_operational_failure(RuntimeError(message))
    assert push.is_operational_failure(OSError(message))


# --------------------------------------------------------------------------------------------
# replay ignore file lock


@settings(max_examples=40)
@given(offsets=st.lists(st.integers(-5_000, 5_000), min_size=1, max_size=5))
def test_the_label_generation_is_reserved_and_its_files_written_under_the_lock(
    offsets: list[int],
) -> None:
    """fd8ae94: reserve_label_time wrote the shared .gitignore before taking the generation lock,
    so two replay jobs raced on it. Every write of a reservation happens while the lock is held,
    and each reservation is strictly newer than the last."""
    base = datetime(2026, 11, 1, tzinfo=timezone.utc)
    unlocked: list[str] = []
    real = local.atomic_write_text

    def checked(path: Path, text: str, **kw: Any) -> None:
        try:
            with state._locked(path.parent / "generation.json", blocking=False):
                unlocked.append(path.name)  # we got it: nobody held the lock here
        except state.LockBusy:
            pass  # held by the caller: what we want
        real(path, text, **kw)

    with tempfile.TemporaryDirectory() as d:
        root = Path(d) / "labels"
        stamps = []
        with mock.patch.object(local, "atomic_write_text", checked):
            for ms in offsets:
                stamps.append(local.reserve_label_time(root, base + timedelta(milliseconds=ms)))
        assert unlocked == []
        parsed = [datetime.fromisoformat(s) for s in stamps]
        assert all(a < b for a, b in zip(parsed, parsed[1:]))


# --------------------------------------------------------------------------------------------
# coverage's read of the watermark


@given(
    payload=st.dictionaries(st.text(max_size=6), st.text(max_size=20), max_size=6),
    limit=st.integers(2, 200),
)
def test_an_oversized_json_file_is_limited_not_invalid(payload: dict[str, str], limit: int) -> None:
    """6bf8217: a valid watermark over the read budget was reported as "invalid" (corrupt), which
    sent the operator hunting a bad file. It is "limited"; one inside the budget is read."""
    raw = json.dumps(payload).encode()
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "state.json"
        path.write_bytes(raw)
        got_status, got = coverage._read_json(path, limit)
        if len(raw) > limit:
            assert (got_status, got) == ("limited", {})
        else:
            assert (got_status, got) == ("available", payload)
        path.write_bytes(b"[1]")
        assert coverage._read_json(path, limit)[0] == ("invalid" if limit >= 3 else "limited")


# --------------------------------------------------------------------------------------------
# a long gap and the salt


@given(days=st.integers(2, 6), offsets=st.sets(st.integers(1, 6 * 86_400_000 - 1), max_size=40))
def test_a_gap_is_caught_up_without_losing_events_to_the_page_cap(
    days: int, offsets: set[int]
) -> None:
    """4acf17f, 4f2370c: cursor_api asked for the whole gap in one window, so more events than the
    page cap allows were lost for good once the bookmark moved to the newest page. A gap is walked
    in windows, a window that still saturates is split in halves (4f2370c), the bookmark only moves
    forward, and a rerun finds nothing new."""
    now = 1_790_000_000_000
    since = now - days * 86_400_000
    stamps = sorted(since + o for o in offsets if o < days * 86_400_000)
    events = [
        {
            "owningUser": "u1",
            "timestamp": str(ts),
            "model": "m",
            "conversationId": f"c{ts}",
            "tokenUsage": {"inputTokens": 1, "outputTokens": 1},
        }
        for ts in stamps
    ]
    calls: list[dict[str, Any]] = []

    def post(cookie: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
        if name == "get-me":
            return {"userId": "u1"}
        calls.append(body)
        hits = sorted(
            (e for e in events if body["startDate"] <= int(e["timestamp"]) <= body["endDate"]),
            key=lambda e: -int(e["timestamp"]),
        )
        page, size = body["page"], body["pageSize"]
        return {"usageEventsDisplay": hits[(page - 1) * size : page * size]}

    cfg = _cfg(Path("/nonexistent"), cursor_api=True)
    with (
        mock.patch.object(cursor_api, "_auth", lambda c: ("cookie", 1)),
        mock.patch.object(cursor_api, "_post", post),
        mock.patch.object(cursor_api, "_now_ms", lambda: now),
        mock.patch.object(cursor_api, "_PAGE", 4),
        mock.patch.object(cursor_api, "_MAX_PAGES", 3),
        _stderr(),
    ):
        wm: dict[str, Any] = {"since_ms": since}
        seen: set[str] = set()
        marks: list[int] = []
        for batch, commit in cursor_api.collect(cfg, wm):
            seen.update(e.event_id for e in batch)
            commit()
            marks.append(wm["since_ms"])
        assert len(seen) == len(stamps)  # none lost to the page cap
        assert marks == sorted(marks) and all(m <= now for m in marks)
        # each request spans one window (plus a millisecond of padding on both ends)
        assert all(c["endDate"] - c["startDate"] <= cursor_api._WINDOW_MS + 2 for c in calls)
        again = {e.event_id for b, _ in cursor_api.collect(cfg, wm) for e in b}
        assert again <= seen


class _KeysSink:
    """sink.connect stand-in: answers "does this machine already have repo keys"."""

    def __init__(self, has_keys: bool) -> None:
        self.has_keys, self.params = has_keys, []  # type: bool, list[Any]

    def __call__(self, dsn: str, timeout: int = 15) -> _KeysSink:
        return self

    def __enter__(self) -> _KeysSink:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def execute(self, sql: str, params: Any) -> _KeysSink:
        self.params.append(params)
        return self

    def fetchone(self) -> tuple[int] | None:
        return (1,) if self.has_keys else None


@given(
    configured=st.sampled_from([None, "c" * 40]),
    has_file=st.booleans(),
    dsn=st.sampled_from([None, "pg://x"]),
    has_keys=st.booleans(),
    machine=st.text(min_size=1, max_size=8),
)
def test_a_new_salt_is_refused_only_when_the_sink_already_holds_this_machines_keys(
    configured: str | None, has_file: bool, dsn: str | None, has_keys: bool, machine: str
) -> None:
    """4acf17f: a new laptop without the old repo_key.salt minted a fresh one, so every repo's old
    and new rows split for good. With no salt anywhere and keys in the sink the run is refused
    before it sends; the sink is asked only then; with no sink to ask it warns instead."""
    probe = _KeysSink(has_keys)
    with _workspace() as root, _stderr() as err, mock.patch.object(repo_keys, "connect", probe):
        if has_file:
            (root / "repo_key.salt").write_text("a" * 64)
        minting = configured is None and not has_file
        if minting and dsn and has_keys:
            with pytest.raises(config.AutError, match="new-laptop"):
                repo_keys.require_readable_salt(configured, dsn, machine)
        else:
            repo_keys.require_readable_salt(configured, dsn, machine)
        assert probe.params == ([(machine,)] if minting and dsn else [])
        assert ("new repo_key.salt" in err.getvalue()) == (minting and not dsn)
        assert not (root / "repo_key.salt").exists() or has_file  # nothing minted here


@given(code=_UNREADABLE)
def test_an_unreadable_salt_file_stops_the_run(code: int) -> None:
    """553ace3: a salt file that could not be read made every repo_key of the run NULL for good
    once the watermark moved on; the run stops with an operator error instead."""
    with _workspace() as root:
        salt = root / "repo_key.salt"
        salt.write_text("a" * 64)
        real = Path.read_bytes

        def refuse(self: Path) -> bytes:
            if self == salt:
                raise OSError(code, os.strerror(code), str(salt))
            return real(self)

        with mock.patch.object(Path, "read_bytes", refuse):
            with pytest.raises(config.AutError):
                repo_keys.require_readable_salt(None)


# --------------------------------------------------------------------------------------------
# activity rows are safe to retry


# Commit calls and their results are weighted up: a bug needs a call in an earlier chunk and its
# result in a failing one, and uniform steps almost never line that up.
_OPS = st.lists(
    st.tuples(
        st.sampled_from(
            [
                "call_read",
                "call_commit",
                "call_commit",
                "call_ls",
                "result",
                "result",
                "result",
                "turn_end",
                "pr",
                "human",
            ]
        ),
        st.integers(0, 50),
        st.booleans(),
    ),
    min_size=1,
    max_size=12,
)
_TS = "2026-07-18T10:00:00Z"


def _base(**kw: Any) -> dict[str, Any]:
    return {"timestamp": _TS, "sessionId": "S1", "entrypoint": "cli", **kw}


def _assistant(mid: str, tid: str, name: str, **inp: Any) -> dict[str, Any]:
    return _base(
        type="assistant",
        uuid="a-" + mid,
        requestId="r-" + mid,
        message={
            "id": mid,
            "model": "claude-x",
            "usage": {
                "input_tokens": 1,
                "output_tokens": 1,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
            "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}],
        },
    )


def _user(uid: str, content: Any, **kw: Any) -> dict[str, Any]:
    return _base(
        type="user",
        uuid=uid,
        promptId="P-" + uid,
        message={"role": "user", "content": content},
        **kw,
    )


def _records(ops: list[tuple[str, int, bool]]) -> list[dict[str, Any]]:
    """A session log from the generated steps: calls, their results, turn ends and PR links."""
    out: list[dict[str, Any]] = []
    pending: list[tuple[str, bool]] = []
    for i, (op, n, flag) in enumerate(ops):
        if op.startswith("call_"):
            tid = f"t{i}"
            commit = op == "call_commit"
            name, inp = (
                ("Bash", {"command": "git commit -m x" if commit else "ls"})
                if op != "call_read"
                else ("Read", {"file_path": "/a"})
            )
            out.append(_assistant(f"m{i}", tid, name, **inp))
            pending.append((tid, commit))
        elif op == "result" and pending:
            tid, commit = pending.pop(n % len(pending))
            text = f"[main {i:07x}] x" if commit and not flag else "boom"
            block = {"type": "tool_result", "tool_use_id": tid, "content": text}
            if flag:
                block["is_error"] = True
            out.append(_user(f"r{i}", [block]))
        elif op == "turn_end":
            out.append(
                _base(
                    type="system",
                    subtype="turn_duration",
                    uuid=f"td{i}",
                    durationMs=9,
                    messageCount=3,
                )
            )
        elif op == "pr":
            out.append(
                _base(
                    type="pr-link",
                    prNumber=n % 4 + 1,
                    prUrl="https://github.com/a/b/pull/1",
                    prRepository="a/b",
                )
            )
        elif op == "human":
            out.append(_user(f"h{i}", "go", promptSource="typed"))
    return out


def _view(events: list[Any]) -> list[tuple[Any, ...]]:
    """The rows by identity and content. repo_key is salted per state directory: left out."""

    def attrs(e: ActivityEvent) -> str:
        return json.dumps({k: v for k, v in e.attrs.items() if k != "repo_key"}, sort_keys=True)

    return sorted(
        (e.kind, e.event_id, e.ts, attrs(e))
        for e in events
        if isinstance(e, ActivityEvent) and e.kind in ("turn", "commit", "pr")
    )


def _scan_chunks(chunks: list[list[dict[str, Any]]], fail: list[bool]) -> list[Any]:
    """Append each chunk to one session file and scan after each; a `fail` chunk is first read
    with its delivery failing (the batch is not committed), then read again and delivered."""
    delivered: list[Any] = []
    with _workspace() as root:
        path = root / ".claude/projects/-p/S1.jsonl"
        path.parent.mkdir(parents=True)
        cfg, wm = _cfg(root), {}  # type: config.Config, dict[str, Any]
        for chunk, failing in zip(chunks, fail):
            with path.open("a") as fh:
                fh.writelines(json.dumps(r) + "\n" for r in chunk)
            for attempt in [False, True] if failing else [True]:
                for events, commit in claude_code.collect(cfg, wm):
                    if attempt:
                        delivered.extend(events)
                        commit()
    return delivered


@settings(max_examples=20)
@given(
    ops=_OPS,
    cuts=st.tuples(st.integers(0, 12), st.integers(0, 12)),
    fail=st.lists(st.booleans(), min_size=3, max_size=3),
)
def test_a_failed_delivery_then_a_rescan_equals_a_clean_pass(
    ops: list[tuple[str, int, bool]], cuts: tuple[int, int], fail: list[bool]
) -> None:
    """e74fffe: the activity state carried between chunks (turn counters, unanswered commit
    calls, seen tool ids) was mutated in place, so a chunk whose delivery failed saved its
    advanced state beside the old offset and the rescan counted its calls twice or lost the
    commit. Whatever chunks fail first, the delivered turn, commit and pr rows equal a clean run."""
    records = _records(ops)
    lo, hi = sorted(cuts)
    chunks = [records[:lo], records[lo:hi], records[hi:]]
    clean = _scan_chunks(chunks, [False, False, False])
    assert _view(_scan_chunks(chunks, fail)) == _view(clean)
    assert _view(_scan_chunks([records, [], []], [False, False, False])) == _view(clean)


_MALFORMED_URLS = st.sampled_from(["http://[::1", "https://[x"])  # urlparse raises on these
_NON_STR_TEXT = st.none() | st.integers() | st.booleans() | st.lists(st.integers(), max_size=2)


@st.composite
def _junk_records(draw: st.DrawFn) -> dict[str, Any]:
    """A record that carries no prompt and no usage but has a field of the wrong shape that the
    activity extraction reads: a PR link with a malformed URL, or a tool result whose text block
    holds a non-str value."""
    if draw(st.booleans()):
        return _base(
            type="pr-link",
            prNumber=draw(st.integers(1, 99)),
            prUrl=draw(_MALFORMED_URLS),
            prRepository=draw(st.none() | st.integers()),
        )
    result = {
        "type": "tool_result",
        "tool_use_id": "nope",
        "content": [{"type": "text", "text": draw(_NON_STR_TEXT)}],
    }
    return _user(f"junk-{draw(st.integers(0, 10**6))}", [result])


def _usage_rows(events: list[Any]) -> list[tuple[Any, ...]]:
    return sorted(
        (e.event_id, e.ts, e.kind, e.total_tokens) for e in events if isinstance(e, UsageEvent)
    )


@settings(max_examples=40)
@given(
    ops=_OPS,
    junk=st.lists(_junk_records(), max_size=4),
    at=st.lists(st.integers(0, 12), min_size=4, max_size=4),
)
def test_a_malformed_activity_record_never_costs_usage_rows(
    ops: list[tuple[str, int, bool]], junk: list[dict[str, Any]], at: list[int]
) -> None:
    """e74fffe: activity extraction was not best effort. A PR link with a malformed URL, or a text
    block with a non-str value, raised out of the file's read, so the usage rows of that file were
    lost with it. A malformed record is skipped and the usage rows are the same as without it."""
    records = _records(ops)
    mixed = list(records)
    for item, pos in zip(junk, at):
        mixed.insert(min(pos, len(mixed)), item)
    assert _usage_rows(_scan_chunks([mixed], [False])) == _usage_rows(
        _scan_chunks([records], [False])
    )


# --------------------------------------------------------------------------------------------
# recoverable delivery: the private outbox


_KEYS = st.tuples(st.sampled_from(["e1", "e2", "e3"]), st.sampled_from(["t1", "t2"]))


def _stored() -> dict[tuple[str, str, str], dict[str, Any]]:
    with sqlite3.connect(push.outbox_path()) as con:
        rows = con.execute("SELECT kind, event_id, ts, payload FROM pending").fetchall()
    con.close()
    return {(k, e, t): json.loads(p) for k, e, t, p in rows}


@settings(max_examples=40)
@given(batch=st.lists(st.tuples(_KEYS, st.integers(0, 9)), min_size=1, max_size=10))
def test_queued_activity_is_kept_once_per_key_and_survives_a_requeue(
    batch: list[tuple[tuple[str, str], int]],
) -> None:
    """4f2370c: rows a webhook-only machine could not deliver went nowhere. They are queued
    privately, one pending row per (kind, event_id, ts) holding the first copy (events are
    immutable), and queueing the same batch again changes nothing."""
    events = [
        ActivityEvent(
            event_id=e,
            ts=t,
            agent="claude_code",
            kind="commit",
            session_id=None,
            turn_id=None,
            attrs={"n": n},
        )
        for (e, t), n in batch
    ]
    first: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ev in events:
        first.setdefault(("activity", ev.event_id, ev.ts or ""), asdict(ev))
    with _workspace():
        push._queue_rest(events)
        once = _stored()
        assert once == first
        assert push.outbox_status() == {"activity": len(first)}
        push._queue_rest(events)
        assert _stored() == once


@settings(max_examples=40)
@given(
    steps=st.lists(
        st.tuples(
            st.sets(st.sampled_from(["a", "b", "c"]), min_size=1),
            st.integers(0, 6),
            st.integers(0, 6),
        ),
        min_size=1,
        max_size=8,
    )
)
def test_a_queued_turn_snapshot_is_never_replaced_by_a_smaller_one(
    steps: list[tuple[set[str], int, int]],
) -> None:
    """4f2370c: a shorter or divergent scan of a turn must not overwrite the more complete
    snapshot waiting in the outbox: the stored tool_calls and tool_errors never go down."""
    with _workspace():
        calls = errors = 0
        for sources, tool_calls, tool_errors in steps:
            attrs = {
                "revision_sources": sorted(sources),
                "tool_calls": tool_calls,
                "tool_errors": tool_errors,
            }
            push._queue_rest(
                [
                    ActivityEvent(
                        event_id="turn1",
                        ts="t",
                        agent="claude_code",
                        kind="turn",
                        session_id=None,
                        turn_id=None,
                        attrs=attrs,
                    )
                ]
            )
            [stored] = _stored().values()
            assert stored["attrs"]["tool_calls"] >= calls
            assert stored["attrs"]["tool_errors"] >= errors
            calls, errors = stored["attrs"]["tool_calls"], stored["attrs"]["tool_errors"]
