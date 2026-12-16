"""Hypothesis properties for the improve loop, local review errors, the review and inspect pages,
investigation citations and coverage alerts.

Each test names in its docstring the commit(s) whose defect it guards.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import socket
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from agent_usage_tracker import cli, coverage, inspector, local_page
from agent_usage_tracker.collectors import session_digest
from agent_usage_tracker.config import AutError
from agent_usage_tracker.improve import cli as improve_cli
from agent_usage_tracker.improve import groups, inbox, investigation, judge, proposals, rubric
from agent_usage_tracker.improve import schedule, studies
from agent_usage_tracker.improve.store import Store
from agent_usage_tracker.state import atomic_write_text


@pytest.fixture(autouse=True, scope="module")
def _private_state(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """The state and config files of the machine never reach a property: the CLI examples read
    and write their own files under a temporary directory."""
    root = tmp_path_factory.mktemp("private")
    env = {"AUT_STATE": str(root / "state.json"), "AUT_CONFIG": str(root / "config.toml")}
    with mock.patch.dict(os.environ, env):
        yield


BUILTIN = {item.id: item for item in rubric.load()}
MAX_BODY = local_page._MAX_BODY


# --- error classes and failure groups (75555d1, e7280f8, 0894553) ------------------------------

CLASS_OF = {
    "request timed out": "timeout",
    "permission denied": "permission_denied",
    "zsh: command not found: foo": "command_not_found",
    "no such file or directory": "no_such_file",
}
INCIDENTAL = [
    "Example: command not found",
    "FAILED tests/x.py (docs example)",
    "permission denied",
    "no module named x",
    "request timed out",
    "all good",
    "",
]
ERROR_KEYS = ["error", "stderr", "message"]
OUTPUT_KEYS = ["output", "aggregated_output", "content", "text"]
WORDS = st.text(alphabet="abcdxyz ", max_size=12)


@given(
    phrase=st.sampled_from(sorted(CLASS_OF)),
    prefix=WORDS,
    noise=st.sampled_from(INCIDENTAL),
    error_key=st.sampled_from(ERROR_KEYS),
    output_key=st.sampled_from(OUTPUT_KEYS),
    error_nested=st.booleans(),
    output_nested=st.booleans(),
    code=st.one_of(st.none(), st.integers(-255, 255)),
)
def test_an_explicit_error_field_decides_the_class_of_a_json_result(
    phrase, prefix, noise, error_key, output_key, error_nested, output_nested, code
):
    """75555d1, e7280f8: incidental output in a JSON-shaped result overrode its explicit error
    field, and the raw JSON collapsed every such error into one `other:` digest."""
    outer: dict[str, Any] = {} if code is None else {"exit_code": code}
    inner: dict[str, Any] = {}
    (inner if error_nested else outer)[error_key] = f"{prefix} {phrase}"
    (inner if output_nested else outer)[output_key] = noise
    if inner:
        outer["result"] = inner
    assert groups.error_class(json.dumps(outer)) == CLASS_OF[phrase]


def _results(rows):
    events = [
        {
            "id": "p",
            "kind": "prompt",
            "text": "run",
            "call_id": "",
            "tool": "",
            "status": "unknown",
        },
        {
            "id": "c",
            "kind": "call",
            "text": json.dumps({"command": "python -m pytest -q"}),
            "call_id": "x",
            "tool": "Bash",
            "status": "unknown",
        },
    ]
    for index, (status, phrase) in enumerate(rows):
        events.append(
            {
                "id": f"r{index}",
                "kind": "result",
                "text": phrase,
                "call_id": "x",
                "tool": "",
                "status": status,
            }
        )
    return events


@given(
    rows=st.lists(
        st.tuples(st.sampled_from(["success", "error"]), st.sampled_from(sorted(CLASS_OF))),
        min_size=1,
        max_size=5,
    ),
    cited=st.lists(st.integers(0, 4), unique=True, max_size=5),
)
def test_the_group_anchor_is_the_first_cited_error_and_a_success_has_no_error_class(rows, cited):
    """75555d1, e7280f8: a cited success named the group and got an error class from whatever
    its output mentioned, so identical failures split into single-task groups."""
    events = _results(rows)
    cited = [index for index in cited if index < len(rows)]
    judgment = {"rubric": "r", "review": {"evidence_ids": [f"r{i}" for i in cited]}}
    values = groups.signals(judgment, {"events": events}, {"events": []})
    errors = [i for i, (status, _) in enumerate(rows) if status == "error"]
    first_cited_error = next((i for i in cited if rows[i][0] == "error"), None)
    if first_cited_error is not None:
        anchor = first_cited_error
    elif cited:
        anchor = cited[0]
    else:
        anchor = errors[-1] if errors else None
    status, phrase = rows[anchor] if anchor is not None else ("", "")
    expected = CLASS_OF[phrase] if status == "error" else ""
    assert values["error_class"] == expected
    assert values["command_family"] == ("python -m pytest" if anchor is not None else "")


@given(command=st.sampled_from(["pytest -q", "git status", "python -m pytest", "npm test"]))
def test_a_t3_shell_item_keeps_the_command_family_of_its_command(command):
    """e7280f8: T3 shell items named `command_execution` had no shell text, so their failures
    lost the command family and merged into one unrelated group."""
    assert (
        rubric.command_family(command, "command_execution")
        == rubric.command_family(command, "Bash")
        != ""
    )


OUT_OF_RANGE = "0001-01-01T00:00:00+01:00"  # astimezone() overflows: year 0 in UTC


@settings(max_examples=10)
@given(good=st.integers(0, 4), bad=st.integers(0, 3))
def test_a_record_with_an_unrepresentable_time_is_skipped_not_fatal(good, bad):
    """e7280f8: an out-of-range timestamp raised OverflowError and failed the whole refresh."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "private")
        for name, count in (("ok", good), ("bad", bad)):
            for n in range(count):
                session = f"{name}{n}"
                events = [
                    {
                        "id": f"{session}-p",
                        "kind": "prompt",
                        "text": "run",
                        "call_id": "",
                        "tool": "",
                        "status": "unknown",
                        "timestamp": OUT_OF_RANGE
                        if name == "bad"
                        else datetime.now().astimezone().isoformat(),
                    },
                    {
                        "id": f"{session}-c",
                        "kind": "call",
                        "text": '{"command": "pytest"}',
                        "call_id": f"{session}-x",
                        "tool": "Bash",
                        "status": "unknown",
                        "timestamp": None,
                    },
                    {
                        "id": f"{session}-r",
                        "kind": "result",
                        "text": "Exit code 1\nboom",
                        "call_id": f"{session}-x",
                        "tool": "",
                        "status": "error",
                        "timestamp": None,
                    },
                ]
                snapshot = store.put(
                    "sessions",
                    {"agent": "codex", "session_id": session, "cwd": "", "events": events},
                )
                case = store.put(
                    "cases",
                    {
                        "session_snapshot": snapshot,
                        "events": events,
                        "coverage": {"complete": True},
                        "omitted_task_events": 0,
                    },
                )
                store.put(
                    "judgments",
                    {
                        "case_id": case,
                        "rubric": "avoidable_recovery",
                        "verdict": "fail",
                        "rubric_version": 1,
                        "votes": ["fail", "fail"],
                        "review": None,
                    },
                )
        report = groups.refresh(store, today=date.today())
    assert report["skipped"] == bad
    assert sum(g["distinct_tasks"] for g in report["groups"]) == good


BENIGN = [
    "see conflict in docs",
    "Build failed",
    "the idea was rejected today",
    "make: Error 2",
    "tests failed by design",
    "notes mention a merge",
    "",
]
POSITIVE = [
    ("! [rejected]  main -> main (fetch first)", "push_rejected"),
    ("CONFLICT (content): Merge conflict in a.py", "conflict"),
    ("FAILED tests/x.py::test_a - assert 1", "test_failure"),
    ("== 2 failed, 3 passed in 1s ==", "test_failure"),
    ("Exit code 1\nThe user doesn't want to proceed. The tool use was rejected.", "user_declined"),
]


@given(code=st.integers(1, 255), noise=st.lists(st.sampled_from(BENIGN), max_size=4))
def test_incidental_words_do_not_pick_a_specific_error_class(code, noise):
    """0894553: unanchored patterns let `conflict`, `rejected` and ` failed` anywhere in a long
    output pick push_rejected, conflict or test_failure over the plain exit code."""
    text = "\n".join([f"Exit code {code}", *noise])
    assert groups.error_class(text) == "nonzero_exit"


@given(
    case=st.sampled_from(POSITIVE),
    head=st.sampled_from(["", "Exit code 2\n"]),
    noise=st.lists(st.sampled_from(BENIGN), max_size=3),
)
def test_anchored_error_signals_still_pick_their_class_among_noise(case, head, noise):
    """0894553: the anchored patterns still recognise real rejections, conflicts and failures,
    and a declined tool call has its own class."""
    line, expected = case
    assert groups.error_class("\n".join([head + line, *noise])) == expected


STORED_REPORT_KEYS = ["groups", "day", "window_days", "threshold", "version", "skipped"]


@settings(max_examples=10)
@given(
    report=st.dictionaries(
        st.sampled_from(STORED_REPORT_KEYS),
        st.one_of(
            st.none(),
            st.integers(-5, 5),
            st.text(max_size=20),
            st.lists(
                st.one_of(
                    st.none(),
                    st.integers(),
                    st.text(max_size=5),
                    st.dictionaries(
                        st.sampled_from(["signals", "old", "projects"]),
                        st.one_of(st.none(), st.integers(), st.text(max_size=5)),
                        max_size=3,
                    ),
                ),
                max_size=3,
            ),
        ),
        max_size=6,
    )
)
def test_the_inbox_renders_whatever_group_report_it_finds(report):
    """0894553: a stored group report of an earlier shape, or a malformed one, failed the whole
    cycle's inbox instead of rendering as unreadable."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "private")
        store.append("groups", report_id=store.put("group_reports", report))
        inbox.write(store, [])
        page = (store.root / "inbox.html").read_text()
    assert "<script" not in page
    assert (
        "could not be read" in page
        or "No failure groups yet" in page
        or "aria-label='Failure groups'" in page
    )


# --- the extra-rubric night (446fe27, 6fc17ae) -------------------------------------------------


class VoteBackend:
    model_id = "test"
    model_rev = "fixed"

    def __init__(self, bad, tasks):
        self.bad, self.tasks = bad, tasks

    def distribution(self, request):
        self.tasks.append(request.task)
        if request.task in self.bad:
            return {"pass": 2.0}
        return {"pass": 0.99, "fail": 0.005, "unknown": 0.005}


def _diagnose_with(bad_ids, sessions):
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        stack.enter_context(
            mock.patch.object(judge, "config_path", lambda: root / "config/config.toml")
        )
        stack.enter_context(mock.patch.object(judge, "memory_guard", lambda: None))
        stack.enter_context(mock.patch.object(judge, "_rubrics", lambda: list(BUILTIN.values())))
        store = Store(root / "private")
        ids = [
            store.put(
                "sessions",
                {
                    "agent": "codex",
                    "session_id": f"s{n}",
                    "origin": "interactive",
                    "coverage": {"complete": True},
                    "events": [
                        {"id": f"p{n}", "kind": "prompt", "text": "Run tests", "call_id": ""},
                        {
                            "id": f"c{n}",
                            "kind": "call",
                            "text": "pytest -q",
                            "call_id": f"x{n}",
                            "tool": "exec_command",
                        },
                        {
                            "id": f"r{n}",
                            "kind": "result",
                            "text": "ok",
                            "call_id": f"x{n}",
                            "status": "success",
                        },
                        {"id": f"a{n}", "kind": "reply", "text": "Tests pass.", "call_id": ""},
                        {"id": f"b{n}", "kind": "boundary", "text": "turn_complete", "call_id": ""},
                    ],
                },
            )
            for n in range(sessions)
        ]
        audit = store.put("audits", {"session_ids": ids})
        tasks: list[str] = []
        backend = VoteBackend({f"improve_{name}" for name in bad_ids}, tasks)
        report = judge.diagnose(store, audit, models=("test",), backend_for=lambda _: backend)
        journal = [
            json.loads(line)["kind"]
            for line in (store.root / "events.jsonl").read_text().splitlines()
        ]
    return report, tasks, journal


def _extras():
    return sorted(name for name, item in BUILTIN.items() if not item.blocking)


@settings(max_examples=6)
@given(data=st.data(), sessions=st.integers(1, 3))
def test_a_bad_extra_rubric_vote_never_fails_the_finished_night(data, sessions):
    """446fe27: an invalid vote in non-blocking work raised after the blocking judgments were
    stored, so the cycle reported an error and no diagnosis row was journaled."""
    extras = _extras()
    bad = data.draw(
        st.lists(st.sampled_from(extras), unique=True, min_size=1, max_size=len(extras))
    )
    report, _, journal = _diagnose_with(bad, sessions)
    assert report["complete"] and report["finished"] == report["total"]
    assert "unfinished_call" not in report and "diagnosis" in journal


@settings(max_examples=6)
@given(data=st.data(), sessions=st.integers(1, 3))
def test_a_bad_extra_rubric_vote_skips_only_its_case(data, sessions):
    """6fc17ae: the first bad extra vote ended all non-blocking work, so later extra rubrics
    starved behind one bad case. Each bad call is recorded as skipped; every good one finishes."""
    extras = _extras()
    bad = data.draw(st.lists(st.sampled_from(extras), unique=True, max_size=len(extras)))
    report, tasks, journal = _diagnose_with(bad, sessions)
    bad_tasks = {f"improve_{name}" for name in bad}
    bad_calls = sum(task in bad_tasks for task in tasks)
    good_extra_calls = sum(
        task in {f"improve_{name}" for name in extras if name not in bad} for task in tasks
    )
    skipped = report.get("optional_skipped", [])
    assert report["complete"] and report["finished"] == report["total"]
    assert report["optional_finished"] == good_extra_calls
    assert len(skipped) == bad_calls
    assert report["optional_finished"] + len(skipped) == report["optional_total"]
    assert {row["rubric"] for row in skipped} <= set(bad)
    assert all(row["error"] == "AutError" for row in skipped)
    assert report["reason"] == ("optional_error" if bad_calls else "complete")
    assert "unfinished_call" not in report and "diagnosis" in journal


@settings(max_examples=10)
@given(data=st.data(), sessions=st.integers(1, 2))
def test_a_bad_vote_in_blocking_work_still_raises(data, sessions):
    """446fe27: only errors in non-blocking work are skipped. A bad vote in blocking work still
    raises AutError, so the skip never swallows a blocking failure."""
    blocking = sorted(name for name, item in BUILTIN.items() if item.blocking)
    bad = data.draw(st.lists(st.sampled_from(blocking), unique=True, min_size=1))
    with pytest.raises(AutError):
        _diagnose_with(bad, sessions)


# --- local judgments (3c901fc) and the explainer input limit (57443d9) -------------------------

VERDICTS = ["pass", "fail", "unknown"]
REVIEW_CAUSES = [
    "instruction",
    "environment",
    "tool_contract",
    "model",
    "task_ambiguity",
    "expected_exploration",
    "unknown",
]


class _LabelBackend:
    model_rev = "fixed"

    def __init__(self, name, labels):
        self.model_id, self.labels = name, labels

    def distribution(self, request):
        return {label: 0.99 if label == self.labels[self.model_id] else 0.005 for label in VERDICTS}


def _judge_run(labels, review=None, prompt="Run tests"):
    """Judge one session whose two decision models answer `labels`. With `review`, an explainer
    answers every review call with that verdict. Returns the judgments and the review calls."""
    reviews: list[str] = []
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        stack.enter_context(
            mock.patch.object(judge, "config_path", lambda: root / "config/config.toml")
        )
        stack.enter_context(mock.patch.object(judge, "memory_guard", lambda: None))
        stack.enter_context(mock.patch.object(judge, "_rubrics", lambda: list(BUILTIN.values())))
        if review is not None:
            stack.enter_context(
                mock.patch.object(
                    judge,
                    "MlxLetter",
                    lambda name: SimpleNamespace(
                        model_rev="explainer", prepare=lambda: None, close=lambda: None
                    ),
                )
            )

            def fake_review(case, rubric, model, feedback=""):
                reviews.append(rubric)
                return {
                    "verdict": review,
                    "cause": "model",
                    "rationale": "reviewed",
                    "evidence_ids": ["p", "r"],
                }

            stack.enter_context(mock.patch.object(judge, "_llm_review", fake_review))
        store = Store(root / "private")
        sid = store.put(
            "sessions",
            {
                "agent": "codex",
                "session_id": "s",
                "origin": "interactive",
                "coverage": {"complete": True},
                "events": [
                    {"id": "p", "kind": "prompt", "text": prompt, "call_id": ""},
                    {"id": "r", "kind": "reply", "text": "Done.", "call_id": ""},
                ],
            },
        )
        audit = store.put("audits", {"session_ids": [sid]})
        report = judge.diagnose(
            store,
            audit,
            models=("one", "two"),
            explain_model="local" if review is not None else None,
            backend_for=lambda name: _LabelBackend(name, labels),
        )
        rows = [store.get("judgments", key) for key in report["judgment_ids"]]
    return rows, reviews


@settings(max_examples=5)
@given(
    one=st.sampled_from(VERDICTS), two=st.sampled_from(VERDICTS), review=st.sampled_from(VERDICTS)
)
def test_an_explanatory_review_never_adds_a_verdict_the_models_did_not_reach(one, two, review):
    """3c901fc: an explainer's review could turn an `unknown` decision into `pass` or `fail`.
    A review may only confirm the decision or downgrade it to unknown."""
    labels = {"one": one, "two": two}
    decided, _ = _judge_run(labels)
    reviewed, _ = _judge_run(labels, review=review)
    reached = {row["verdict"] for row in decided} | {"unknown"}
    assert {row["verdict"] for row in reviewed} <= reached


@settings(max_examples=8)
@given(size=st.one_of(st.integers(1, 3000), st.integers(6000, 9000)))
def test_a_failure_over_the_review_input_limit_is_never_sent_to_the_explainer(size):
    """57443d9: every failure went to the explainer however long its evidence was. A case over
    the 6000-character limit is not sent; it ends unknown with the skip recorded."""
    rows, reviews = _judge_run({"one": "fail", "two": "fail"}, review="fail", prompt="x" * size)
    assert rows
    if size >= 6000:
        assert reviews == []
        assert {row["verdict"] for row in rows} == {"unknown"}
        assert {row.get("review_skipped") for row in rows} == {"review_input_limit"}
    else:
        assert reviews
        assert {row.get("review_skipped") for row in rows} == {None}


@given(
    cause=st.sampled_from(REVIEW_CAUSES),
    refs=st.lists(st.sampled_from(["p", "r"]), min_size=1, max_size=2),
    rationale=st.text(max_size=40),
)
def test_a_recovery_failure_needs_an_evidenced_avoidable_cause(cause, refs, rationale):
    """3c901fc: a local review could fail avoidable_recovery while blaming expected exploration
    or an unknown cause. Only a named avoidable cause may support that failure."""
    case = {"events": [{"id": "p", "kind": "prompt"}, {"id": "r", "kind": "result"}]}
    value = {"verdict": "fail", "cause": cause, "evidence_ids": refs, "rationale": rationale}
    recovery = BUILTIN["avoidable_recovery"]
    if cause in {"expected_exploration", "unknown"}:
        with pytest.raises(AutError):
            judge.validate_review(case, value, rubric=recovery)
    else:
        assert judge.validate_review(case, value, rubric=recovery)["verdict"] == "fail"


WRAPPER_FLAGS = [
    ("time", "-f", True),
    ("time", "-o", True),
    ("time", "--format", True),
    ("timeout", "-s", True),
    ("timeout", "-k", True),
    ("timeout", "--signal", True),
    ("rtk", "-v", False),
    ("rtk", "--verbose", False),
]
COMMANDS = ["pytest -q", "git status", "python -m pytest", "uv run pytest", "npm test"]


@given(
    prefix=st.sampled_from(WRAPPER_FLAGS),
    value=st.from_regex(r"[A-Za-z0-9_%]{1,8}", fullmatch=True),
    command=st.sampled_from(COMMANDS),
)
def test_wrapper_flags_and_their_values_never_become_the_command_family(prefix, value, command):
    """6fc17ae: `time -f %e`, `timeout -s KILL 10` and rtk's own flags were read as the command."""
    wrapper, flag, takes_value = prefix
    words = [
        wrapper,
        flag,
        *([value] if takes_value else []),
        *(["10"] if wrapper == "timeout" else []),
    ]
    plain = rubric.command_family(command, "Bash")
    assert rubric.command_family(" ".join([*words, command]), "Bash") == plain


# --- local review errors keep their responses (44648ce) ----------------------------------------


class _Input(io.BytesIO):
    unread = 0

    def close(self):
        if not self.closed:
            self.unread = len(self.getvalue()) - self.tell()
        super().close()


class _Connection:
    def __init__(self, request, flood):
        self.input = _Input(request)
        self.output = bytearray()
        self.flood = flood
        self.half_closed = self.peer_closed = False
        self.drained = 0
        self.timeouts = []

    def makefile(self, *args):
        return self.input

    def sendall(self, data):
        self.output.extend(data)

    def shutdown(self, how):
        assert how == socket.SHUT_WR
        self.half_closed = True

    def settimeout(self, timeout):
        self.timeouts.append(timeout)

    def recv(self, size):
        assert self.half_closed and b"404" in self.output
        if self.flood:
            self.drained += size
            return b"x" * size
        self.peer_closed = True
        return b""


def _post(path, length, body, flood):
    lines = [f"POST {path} HTTP/1.1", "Host: localhost"]
    if length is not None:
        lines.append(f"Content-Length: {length}")
    request = ("\r\n".join(lines) + "\r\n\r\n").encode() + body
    connection, posts = _Connection(request, flood), []

    class Server:
        server_address = ("127.0.0.1", 12345)

        def __init__(self, address, handler):
            self.handler = handler

        def serve_forever(self):
            self.handler(connection, ("127.0.0.1", 12346), self)
            # a reset on close discards a response that left unread request bytes behind it
            if connection.input.unread and not connection.peer_closed:
                connection.output.clear()

        def server_close(self):
            pass

    with mock.patch.object(local_page, "HTTPServer", Server):
        local_page.serve("tok", lambda tail: b"page", posts.append, "{url}", open_browser=False)
    return connection, posts


@given(
    path=st.sampled_from(["/tok", "/abc", "/tok/x"]),
    length=st.sampled_from([None, "0", "-1", "abc", str(MAX_BODY + 1), "3"]),
    body=st.binary(min_size=1, max_size=300),
    flood=st.booleans(),
)
def test_a_rejected_post_still_delivers_its_404_and_never_dispatches(path, length, body, flood):
    """44648ce: unread bytes of a rejected POST reset the connection and dropped the 404. The
    rejection may come from the path or from the length, so both vary."""
    assume(not (path == "/tok" and length == "3"))  # the one accepted combination
    connection, posts = _post(path, length, body, flood)
    if not flood:  # a sender that never closes is modelled as a reset: only its bounds matter
        assert b"404" in connection.output and connection.output.endswith(b"not found")
    assert posts == []
    assert connection.drained <= MAX_BODY
    assert all(0 < value <= 1 for value in connection.timeouts)


# --- proposal bytes (57443d9) ------------------------------------------------------------------


@settings(max_examples=10)
@given(
    head=st.text(alphabet="abc xyz\r\n", max_size=30),
    tail=st.text(alphabet="abc xyz\r\n", max_size=30),
)
def test_a_staged_proposal_keeps_the_exact_newline_bytes_of_its_target(head, tail):
    """57443d9: text-mode reads and writes turned CRLF files into LF files, so the staged bytes
    no longer matched the proposal's recorded hash."""
    original = (head + "OLD" + tail).encode()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "source"
        root.mkdir()
        target = root / "instructions.txt"
        target.write_bytes(original)
        store = Store(Path(tmp) / "private")
        case = store.put("cases", {"events": [{"id": "e", "kind": "result"}]})
        key = proposals.prepare(store, case, root, target, "OLD", "NEW")
        staged = proposals.stage(store, key, Path(tmp) / "candidate")
        data = staged.read_bytes()
        digest = store.get("proposals", key)["after_sha256"]
    assert data == original.replace(b"OLD", b"NEW")
    assert hashlib.sha256(data).hexdigest() == digest


# --- the audit freezer and the cycle (eb242c6, 84ef408, b4697d0, 0894553) ----------------------


def _frozen_audit(store, days=7, limit=30, tag="a", source=True):
    value = {"session_ids": [], "tag": tag}
    if source:
        value["source_policy"] = {"days": days, "limit": limit}
    return {"audit_id": store.put("audits", value), "sessions": 0}


def _cycle_policy(store, **changes):
    return store.put(
        "cycle_policies",
        {
            "days": 7,
            "limit": 30,
            "budget_s": 300,
            "case_limit": 4,
            "max_calls": 40,
            "models": ["local"],
            "explain_model": None,
            **changes,
        },
    )


def _write_pending(store, value):
    # A new file per write, like the cycle's own: the clock alone can give two writes one mtime.
    atomic_write_text(store.root / "pending_cycle.json", json.dumps(value))


def _pending_identity(store):
    info = os.stat(store.root / "pending_cycle.json")
    return info.st_ino, info.st_mtime_ns, info.st_ctime_ns


PENDING_BEFORE = st.sampled_from([None, {}, {"audit": None}, {"policy_id": "x", "audit": None}])


@settings(max_examples=10)
@given(
    before=PENDING_BEFORE,
    finished_policy=st.text(alphabet="abcxyz", min_size=1, max_size=6),
    cycle_ran=st.booleans(),
)
def test_the_freezer_queues_nothing_after_a_cycle_judged_its_evidence(
    before, finished_policy, cycle_ran
):
    """eb242c6: a cycle that finished during the freezer's build was requeued: the freezer
    overwrote its pending file and froze evidence the cycle had already judged."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "private")
        if before is not None:
            _write_pending(store, before)
        fresh = _frozen_audit(store, tag="fresh")
        # the prefix keeps the finished record different from every `before` value
        finished = {"policy_id": "done-" + finished_policy, "audit": None}

        def build(*args, **kwargs):
            if cycle_ran:
                _write_pending(store, finished)
            return fresh

        with mock.patch.object(schedule, "audit", build):
            result = schedule.freeze_cycle_audit(store)
        pending = json.loads((store.root / "pending_cycle.json").read_text())
    if cycle_ran:
        assert result == {"status": "superseded", "audit_id": fresh["audit_id"]}
        assert pending == finished
    else:
        assert result == {"status": "frozen", **fresh} and pending == {"audit": fresh}


@settings(max_examples=10)
@given(
    frozen=st.tuples(st.integers(1, 30), st.integers(1, 90)),
    wanted=st.tuples(st.integers(1, 30), st.integers(1, 90)),
    policy_id=st.text(alphabet="abcxyz", min_size=1, max_size=6),
)
def test_a_pending_audit_is_reused_by_days_and_limit_alone(frozen, wanted, policy_id):
    """eb242c6, 84ef408: a pending audit was kept only by an exact policy id, which any new
    budget field changes. It is kept by the days and limit of the policy that froze it, whether
    the audit records its own source policy or only the cycle policy's record carries it."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "private")
        for source in (True, False):
            audit = _frozen_audit(store, *frozen, tag=str(source), source=source)
            pending = {"audit": audit}
            if source:
                pending["policy_id"] = policy_id
            else:
                pending["policy_id"] = _cycle_policy(store, days=frozen[0], limit=frozen[1])
            got = schedule._reusable_audit(store, pending, *wanted)
            assert got == (audit if frozen == wanted else None)


@settings(max_examples=8)
@given(
    days=st.integers(1, 30),
    limit=st.integers(1, 90),
    same=st.booleans(),
    budget=st.integers(60, 3600),
    calls=st.integers(1, 200),
    cases=st.integers(1, 40),
)
def test_a_cycle_keeps_its_frozen_audit_across_budget_changes_and_rebuilds_on_days_or_limit(
    days, limit, same, budget, calls, cases
):
    """84ef408: any change of the reviewer's budget or call limit changed the policy id and
    threw the frozen audit away. Only the audit's own days and limit may discard it."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "private")
        frozen = _frozen_audit(store, days, limit, tag="frozen")
        _write_pending(
            store, {"policy_id": _cycle_policy(store, days=days, limit=limit), "audit": frozen}
        )
        asked = (days, limit) if same else (days, limit + 1)
        fresh = _frozen_audit(store, *asked, tag="fresh")
        built = []

        def build(*args, **kwargs):
            built.append(kwargs)
            return fresh

        policy = _cycle_policy(
            store, days=asked[0], limit=asked[1], budget_s=budget, max_calls=calls, case_limit=cases
        )
        with (
            mock.patch.object(schedule, "audit", build),
            mock.patch.object(schedule, "diagnose", lambda *a, **kw: {"complete": False}),
        ):
            report = schedule._worker(store, policy, "run")
        pending = json.loads((store.root / "pending_cycle.json").read_text())
    if same:
        assert built == [] and report["audit"] == frozen
    else:
        assert len(built) == 1 and report["audit"] == fresh and pending["audit"] == fresh


@settings(max_examples=10)
@given(complete=st.booleans(), provided=st.booleans(), early=st.booleans())
def test_a_finished_cycle_rewrites_pending_even_after_an_early_release(complete, provided, early):
    """b4697d0: the worker released pending at its first complete checkpoint and then skipped
    the final write, so a freezer that began in between saw an unchanged write identity."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "private")
        audit = _frozen_audit(store, tag="cycle")
        _write_pending(store, {"audit": audit})
        extra = {"audit_id": audit["audit_id"]} if provided else {}
        policy = _cycle_policy(store, **extra)
        seen = {}

        def diagnose(*args, progress=None, **kwargs):
            done = {
                "complete": complete,
                "finished": 1,
                "total": 1,
                "reason": "complete",
                "calls": 1,
                "judgment_ids": [],
            }
            if early and progress is not None:
                progress(done)
            seen["release"] = _pending_identity(store)
            return done

        with (
            mock.patch.object(schedule, "diagnose", diagnose),
            mock.patch.object(schedule, "audit", lambda *a, **kw: audit),
        ):
            report = schedule._worker(store, policy, "run")
        after = _pending_identity(store)
        pending = json.loads((store.root / "pending_cycle.json").read_text())
    assert report["status"] == ("ok" if complete else "deferred")
    if complete and not provided:
        assert after != seen["release"] and pending["audit"] is None
    else:
        assert after == seen["release"]


@settings(max_examples=10)
@given(complete=st.booleans(), accepted=st.booleans())
def test_the_parent_rewrites_pending_only_for_a_worker_that_did_not_end_normally(
    complete, accepted
):
    """b4697d0, 0894553: a worker killed after its early release never wrote pending again, so
    the parent must rewrite it. A worker that ended normally already did, so the parent must not."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "private")
        _write_pending(store, {"audit": _frozen_audit(store, tag="cycle")})
        seen = {}

        def worker(argv, cwd, timeout):
            run_id, policy = argv[argv.index("--run-id") + 1], argv[argv.index("--policy") + 1]
            _write_pending(store, {"policy_id": policy, "audit": None})  # the early release
            status = "ok" if accepted else "running"
            (store.root / "worker_result.json").write_text(
                json.dumps(
                    {
                        "run_id": run_id,
                        "report": {
                            "policy_id": policy,
                            "status": status,
                            "diagnosis": {"complete": complete},
                        },
                    }
                )
            )
            seen["release"] = _pending_identity(store)
            return {
                "accepted": accepted,
                "timeout": not accepted,
                "exit_code": 0 if accepted else -9,
            }

        with mock.patch.object(schedule, "command", worker):
            schedule.run_once(store, budget_s=5)
        after = _pending_identity(store)
        audit = json.loads((store.root / "pending_cycle.json").read_text())["audit"]
    assert audit is None
    assert (after != seen["release"]) == (complete and not accepted)


# --- recurring error signals (bc830f4) ---------------------------------------------------------

REPORTS = ["", "   ", '{"exit_code":1,"output":""}', "permission denied", "timed out", "boom"]


@settings(max_examples=10)
@given(
    sessions=st.lists(
        st.lists(st.sampled_from(REPORTS), min_size=1, max_size=5), min_size=1, max_size=4
    )
)
def test_recurring_errors_count_independent_sessions_and_skip_empty_reports(sessions):
    """bc830f4: a signal repeated inside one session counted as recurring across tasks, and
    empty error reports (`exit_code` with no output) were grouped as if they said something."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "store")
        snapshots = []
        for index, reports in enumerate(sessions):
            events = [
                {"id": str(i), "kind": "result", "status": "error", "text": text}
                for i, text in enumerate(reports)
            ]
            snapshots.append(
                store.put(
                    "sessions", {"agent": "codex", "session_id": f"s{index}", "events": events}
                )
            )
        result = studies.shortlist(store, store.put("audits", {"session_ids": snapshots}))
    empty = {"", "   ", '{"exit_code":1,"output":""}'}
    assert sum(row["signal"] is None for row in result["incidents"]) == sum(
        text in empty for reports in sessions for text in reports
    )
    incidents, spread = {}, {}
    for index, reports in enumerate(sessions):
        for text in reports:
            if text not in empty:
                incidents[text] = incidents.get(text, 0) + 1
                spread.setdefault(text, set()).add(index)
    assert sorted(result["signal_counts"].values()) == sorted(incidents.values())
    assert sorted(result["signal_session_counts"].values()) == sorted(
        len(found) for found in spread.values()
    )


# --- coverage alerts (adde08f) -----------------------------------------------------------------
# 3f8449a is not covered here: it adds the coverage row, the degraded state and its wording (feature work).
# Only the alert-key memory it relies on, changed by adde08f, is pinned here.

MISSING = {"code": "source_payload_missing", "source_id": "collector:cursor", "severity": "warning"}
NEW_TEXT = "new: cursor payloads missing"
NOW = datetime(2026, 11, 21, tzinfo=timezone.utc)


@given(gaps=st.lists(st.integers(1, 24 * 40), min_size=1, max_size=6))
def test_an_issue_present_in_every_scan_is_known_after_a_day_whatever_the_gaps(gaps):
    """adde08f: a key whose last scan was a week or more earlier lost its first sighting, so a
    machine that did not scan for a week paged again for a steady warning."""
    previous, now, first = {"alerts": {}}, NOW, NOW
    for index in range(len(gaps) + 1):
        if index:
            now += timedelta(hours=gaps[index - 1])
        alerts, text = coverage.alert_state({"issues": [MISSING]}, previous, now)
        assert (text == NEW_TEXT) == (now - first < timedelta(hours=24))
        previous = {"alerts": alerts}


# --- inspect (3cb36e7) -------------------------------------------------------------------------

K1 = "a1" * 32
T0 = datetime(2001, 1, 5, 9, tzinfo=timezone.utc)


def _view_with_sessions(first, second):
    members = [{"session_id": sid, "role": "seed", "repo_keys": [K1]} for sid in (first, second)]
    episode = {
        "id": "0f0f0f0f-0000-4000-8000-000000000001",
        "first_ts": T0,
        "last_ts": T0 + timedelta(days=1),
        "n_sessions": 2,
        "n_seed_sessions": 2,
        "n_steers": 0,
        "n_commits": 0,
        "n_prs": 0,
        "outcome": "no_code",
        "outcome_source": "git",
        "confirmed": False,
        "members": members,
    }
    return inspector.build(
        {
            "episodes": [episode],
            "acts": [
                (sid, "link", {"repo_key": K1, "branch_key": "bk1"}) for sid in (first, second)
            ],
            "sessions": [(sid, "codex", 0, T0, T0) for sid in (first, second)],
            "steers": [],
            "outcomes": [],
            "manual": [],
            "corrections": [],
            "labels": [],
        }
    )


@given(
    tails=st.lists(st.text(alphabet="<>&\"'ab", max_size=6), min_size=2, max_size=2, unique=True)
)
def test_the_inspect_page_escapes_every_session_id_it_prints(tails):
    """3cb36e7: the session ids listed under a shared anchor key were written into the page
    unescaped."""
    first, second = (f"<i0{tail}" for tail in tails)
    page = inspector.render(_view_with_sessions(first, second), {}, "tok", "Episode x")
    for sid in (first, second):
        assert sid not in page


def _fake_psycopg(sqls):
    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=()):
            sqls.append((sql, params))
            return SimpleNamespace(fetchall=lambda: [])

    return SimpleNamespace(connect=lambda *args, **kwargs: Conn())


@given(raw=st.text(max_size=45))
def test_an_episode_prefix_is_uuid_characters_only_so_no_like_wildcard_reaches_sql(raw):
    """3cb36e7: --episode went into a LIKE pattern unchecked, so `%` and `_` matched every
    episode."""
    prefix = raw.strip().lower()
    sqls: list[tuple[str, Any]] = []
    with mock.patch.dict(sys.modules, {"psycopg": _fake_psycopg(sqls)}):
        if re.fullmatch(r"[0-9a-f-]{4,36}", prefix):
            inspector.fetch("dsn", "episode", raw)
            assert any(params == (prefix + "%",) for _sql, params in sqls)
        else:
            with pytest.raises(AutError):
                inspector.fetch("dsn", "episode", raw)
            assert sqls == []


# --- the review page (6f2652f) -----------------------------------------------------------------

SEPARATORS = ["&&", "||", ";", "|", "\n"]
OTHER_COMMANDS = ["echo", "docker run", "python"]
SECRET = "ghp_" + "A1b2C3d4" * 5


@given(separator=st.sampled_from(SEPARATORS), other=st.sampled_from(OTHER_COMMANDS))
def test_the_message_and_title_flags_stay_inside_their_command_segment(separator, other):
    """6f2652f: `-m` and `-t` of a later command (`docker run -t image`) were read as the commit
    message or PR title of the earlier `git commit` or `gh pr create`."""
    digest = session_digest.Digest("x")
    digest.note_shell(f"git commit -q --no-edit {separator} {other} -m nope", "", False)
    digest.note_shell(f"gh pr create --fill {separator} {other} -t myimage", "", False)
    view = digest.view()
    assert view["commits"] == [] and view["prs"] == []


@given(
    before=st.text(alphabet="ghi xyz", max_size=8), after=st.text(alphabet="ghi xyz", max_size=8)
)
def test_titles_branches_and_files_never_show_a_secret(before, after):
    """6f2652f: local titles, branch names and edited file paths reached the page unredacted."""
    digest = session_digest.Digest("x")
    edit = digest.note_edit
    digest.titles.append(f"{before} token={SECRET} {after}")
    digest.branches.append(f"b-{SECRET}")
    edit("Edit", {"file_path": f"/w/{SECRET}/{after.strip()}.py"})
    assert SECRET not in json.dumps(digest.view(), default=str)


# --- investigation citations (e2a1757) ---------------------------------------------------------
# Only the citation half of e2a1757 is pinned here; its scope half runs through the pydantic_monty
# runtime and is not covered by this file.

IDS = st.text(alphabet="abcxyz0123", min_size=1, max_size=4)
SIDE = st.fixed_dictionaries({"id": IDS, "error_event_ids": st.lists(IDS, max_size=3)})
TOOL = st.one_of(
    st.none(), st.fixed_dictionaries({}, optional={"call_event_id": IDS, "result_event_id": IDS})
)
COMPARISON = st.fixed_dictionaries(
    {
        "baseline": SIDE,
        "candidate": SIDE,
        "first_tool_difference": st.one_of(
            st.none(), st.fixed_dictionaries({"baseline": TOOL, "candidate": TOOL})
        ),
    }
)


@given(value=COMPARISON)
def test_a_comparison_cites_every_event_it_names_once(value):
    """e2a1757: a compare read only a generic `items` list, so the error and first-difference
    events it names were never recorded as references."""
    expected = set()
    for side in ("baseline", "candidate"):
        row = value[side]
        tool = (value["first_tool_difference"] or {}).get(side) or {}
        events = [*row["error_event_ids"], tool.get("call_event_id"), tool.get("result_event_id")]
        expected |= {(row["id"], event) for event in events if event}
    found = investigation._references("compare", value)
    pairs = [(r["session_id"], r["event_id"]) for r in found]
    assert len(pairs) == len(set(pairs))
    assert set(pairs) == expected


# --- the improve CLI exit code (50aaeb7) -------------------------------------------------------


@settings(max_examples=10)
@given(
    action=st.sampled_from(["run", "diagnose"]),
    status=st.sampled_from(["ok", "deferred", "busy", "timeout", "error"]),
)
def test_a_failed_or_timed_out_cycle_exits_nonzero_and_other_outcomes_do_not(action, status):
    """50aaeb7: a worker that timed out or failed still printed its report and exited 0, so the
    scheduler could not see the failure."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "private"
        argv = ["improve", "--root", str(root), action, "--budget-s", "1"]
        if action == "diagnose":
            argv += ["--audit", Store(root).put("audits", {"session_ids": []})]
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(improve_cli, "run_once", lambda *a, **kw: {"status": status}),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main(argv)
    assert json.loads(out.getvalue().splitlines()[0]) == {"status": status}
    assert code == (1 if status in {"timeout", "error"} else 0)
