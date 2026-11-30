"""Hypothesis properties that pin recent fixes in the private improve loop: command families,
rubric files, judge budgets and load checkpoints, cycle freezing and release, decisions, the
inbox page, private records, evidence previews and encoder zones.

Each test names the commit whose defect it guards in its docstring. The judge tests run the real
`diagnose` against fake models on a fake clock, so their example counts are kept low.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import shutil
import string
import subprocess
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from agent_usage_tracker.config import AutError
from agent_usage_tracker.improve import decide, groups, inbox, judge, rubric, schedule
from agent_usage_tracker.improve.access import Evidence
from agent_usage_tracker.improve.proposals import prepare, stage
from agent_usage_tracker.improve.rubric import command_family
from agent_usage_tracker.improve.store import Store
from agent_usage_tracker.label import backends, tasks
from agent_usage_tracker.label.backends import BackendUnavailable
from agent_usage_tracker.label.core import Request
from agent_usage_tracker.state import atomic_write_text

BUILTIN = {item.id: item for item in rubric.load()}
CORE = [item for item in rubric.load() if item.blocking]
BUILTIN_FILES = sorted(path.name for path in rubric.BUILTIN_DIR.glob("*.md"))
BUILTIN_TEXT = {name: (rubric.BUILTIN_DIR / name).read_text(encoding="utf-8")
                for name in BUILTIN_FILES}
BUILTIN_PARSED = {name: rubric.parse(text, "builtin") for name, text in BUILTIN_TEXT.items()}
TODAY = date(2026, 11, 20)

COMMANDS = ["git push origin main", "python -m pytest -q", "uv run pytest", "npm test",
            "go test ./..."]
# Quoted phrases: one or more words, so most examples contain a space and are not plain tokens.
PHRASE = st.lists(st.from_regex(r"[A-Za-z0-9][A-Za-z0-9_.+@:-]{0,11}", fullmatch=True),
                  min_size=1, max_size=4).map(" ".join)


def _store(tmp: str) -> Store:
    return Store(Path(tmp) / "private")


def _journal_rows(store: Store) -> list[dict[str, Any]]:
    path = store.root / "events.jsonl"
    if not path.exists():      # no row was ever written: an empty journal, not an error
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


# --- command families (93f5f03, 3e02fbe) --------------------------------------------------------


@settings(max_examples=25)
@given(phrase=PHRASE)
def test_a_quoted_phrase_never_becomes_a_family_word(phrase):
    """93f5f03: `git "Confidential client A"` gave the family `git Confidential client A`, which
    reached the group report. A family word is a plain short token, else `other`."""
    plain = re.fullmatch(r"[A-Za-z0-9_.:+@-]{1,40}", phrase)
    expected = f"git {phrase}" if plain else "git other"
    assert command_family(f'git "{phrase}"', "Bash") == expected


@settings(max_examples=25)
@given(phrase=PHRASE)
def test_a_quoted_python_module_never_becomes_a_family_word(phrase):
    """93f5f03: the module after `python -m` took the same path as the subcommand, so a quoted
    phrase reached the family unchanged. It is a plain token or `other`, like any family word."""
    plain = re.fullmatch(r"[A-Za-z0-9_.:+@-]{1,40}", phrase)
    expected = f"python -m {phrase}" if plain else "python -m other"
    assert command_family(f'python -m "{phrase}"', "Bash") == expected


@settings(max_examples=25)
@given(shell=st.sampled_from(["bash -c", "bash -lc", "sh -c", "zsh -c"]),
       command=st.sampled_from(COMMANDS))
def test_a_shell_wrapper_is_read_for_the_command_inside(shell, command):
    """3e02fbe: `bash -c '...'` was one family, `bash`, so every wrapped command looked alike.
    The family is the one of the command the shell runs."""
    assert command_family(f'{shell} "{command}"', "Bash") == command_family(command, "Bash")


@settings(max_examples=25)
@given(seconds=st.integers(1, 3600), command=st.sampled_from(COMMANDS))
def test_a_timeout_duration_is_skipped_before_the_command(seconds, command):
    """3e02fbe: `timeout 30 git push` read `timeout` as the command. Its duration is skipped
    whatever it is, so the family is the wrapped command's."""
    assert command_family(f"timeout {seconds} {command}", "Bash") == command_family(command,
                                                                                    "Bash")


@settings(max_examples=25)
@given(prefix=st.sampled_from(["source {p}/activate &&", "cd {p} &&", ". {p}/env.sh ;"]),
       path=st.from_regex(r"[a-z][a-z0-9_]{0,12}", fullmatch=True),
       command=st.sampled_from(COMMANDS))
def test_an_environment_or_cd_prefix_is_skipped_before_the_command(prefix, path, command):
    """3e02fbe: `source` and `.` ran first and gave their own family. Setup words that run
    nothing before the command are skipped, so the command's family stands."""
    line = prefix.format(p=path) + " " + command
    assert command_family(line, "Bash") == command_family(command, "Bash")


@settings(max_examples=25)
@given(flags=st.lists(st.sampled_from(["-u", "-B", "-E", "-s", "-I", "-S", "-O"]), max_size=3,
                      unique=True),
       module=st.from_regex(r"[a-z_]{1,12}", fullmatch=True))
def test_python_flags_before_dash_m_never_hide_the_module(flags, module):
    """3e02fbe: `python -u -m pytest` gave the family `python`, so the module was lost. Flags
    before `-m` are skipped and the module is named."""
    assert command_family(" ".join(["python", *flags, "-m", module, "-q"]), "Bash") \
        == f"python -m {module}"


@settings(max_examples=25)
@given(tool=st.sampled_from(["uv", "poetry"]), command=st.sampled_from(COMMANDS))
def test_a_run_wrapper_names_the_command_it_runs(tool, command):
    """3e02fbe: `uv run X` read X's family under uv run, but poetry run did not. Both wrappers
    name the command they run."""
    assert command_family(f"{tool} run {command}", "Bash") \
        == f"{tool} run {command_family(command, 'Bash')}"


@settings(max_examples=25)
@given(drive=st.sampled_from("CDE"),
       folders=st.lists(st.from_regex(r"[A-Za-z][A-Za-z0-9]{0,8}", fullmatch=True), max_size=3),
       exe=st.sampled_from(["git.exe", "git.EXE", "git"]))
def test_a_windows_executable_path_reads_its_tool_name(drive, folders, exe):
    """3e02fbe: `C:\\Tools\\git.exe push` kept `git.exe` as the tool name. The directory and the
    .exe suffix are dropped, so the family is the tool's name."""
    base = exe[:-4] if exe.lower().endswith(".exe") else exe
    path = "\\".join([f"{drive}:", *folders, exe])
    assert command_family(f"{path} push origin main", "Bash") == f"{base} push"


# --- rubric files (3e02fbe) ---------------------------------------------------------------------


def _probe_text(*frontmatter: str) -> str:
    return "\n".join(["---", "id: probe_rubric", "version: 1", *frontmatter, "---", "## Question",
                      "Did it work?", "## Definition", "Pass when it works.", "## Labels",
                      "- pass: works", "- fail: broken", "- unknown: unclear", ""])


@settings(max_examples=25)
@given(name=st.sampled_from(BUILTIN_FILES), bom=st.booleans(), crlf=st.booleans())
def test_a_rubric_file_reads_the_same_with_a_bom_or_crlf_line_ends(name, bom, crlf):
    """3e02fbe: a rubric file that began with a byte-order mark, as some Windows editors write,
    was refused. Neither a BOM nor CRLF line ends change what the rubric is."""
    text = BUILTIN_TEXT[name]
    variant = ("\ufeff" if bom else "") + (text.replace("\n", "\r\n") if crlf else text)
    assert rubric.parse(variant, "builtin") == BUILTIN_PARSED[name]


@settings(max_examples=25)
@given(priority=st.integers(-10**6, 10**6))
def test_a_negative_frontmatter_number_keeps_its_value(priority):
    """3e02fbe: `priority: -5` was read as text and refused. Every integer in range keeps its
    value."""
    assert rubric.parse(_probe_text(f"priority: {priority}"), "probe").priority == priority


@settings(max_examples=25)
@given(hundredths=st.integers(51, 99))
def test_a_leading_dot_number_keeps_its_value(hundredths):
    """3e02fbe: `threshold: .80` was read as text and refused. A leading-dot decimal is the
    number it spells."""
    parsed = rubric.parse(_probe_text(f"threshold: .{hundredths}"), "probe")
    assert parsed.threshold == float(f".{hundredths}")


@settings(max_examples=25)
@given(value=st.one_of(st.booleans(), st.integers(-5, 5),
                       st.lists(st.integers(0, 9), max_size=2),
                       st.dictionaries(st.sampled_from(["a", "b"]), st.integers(0, 9),
                                       max_size=2)))
def test_a_non_string_input_is_a_rubric_error_that_names_the_file(value):
    """3e02fbe: a list or object `input:` value raised TypeError from the set lookup instead of
    the rubric's own error. Any non-string input is refused as a rubric error naming the file."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "probe_rubric.md").write_text(_probe_text(f"input: {json.dumps(value)}"),
                                                encoding="utf-8")
        # No built-in folder: only the probe file is read, so each example stays cheap.
        with mock.patch.object(rubric, "BUILTIN_DIR", folder / "no-builtins"), \
                pytest.raises(AutError, match="probe_rubric.md"):
            rubric.load(folder)


@given(explicit=st.sampled_from(["", "blocking: true", "blocking: false"]))
def test_a_user_override_keeps_the_builtin_blocking_unless_it_states_its_own(explicit):
    """3e02fbe: a user file that replaced a built-in rubric silently became non-blocking. The
    replacement keeps the built-in's `blocking` unless its own file sets one."""
    name = "completion_supported"
    text = re.sub(r"^blocking: .*\n", "",
                  (rubric.BUILTIN_DIR / f"{name}.md").read_text(encoding="utf-8"), flags=re.M)
    if explicit:
        text = text.replace(f"id: {name}\n", f"id: {name}\n{explicit}\n", 1)
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / f"{name}.md").write_text(text, encoding="utf-8")
        loaded = {item.id: item for item in rubric.load(folder)}
    expected = BUILTIN[name].blocking if not explicit else explicit == "blocking: true"
    assert loaded[name].blocking is expected


class _Captured(Exception):
    """Stops a review call once its prompt is captured."""


class _CapturingModel:
    def __init__(self) -> None:
        self.prompt = ""

    def generate(self, prompt: str, max_tokens: int = 450) -> str:
        self.prompt = prompt
        raise _Captured


@settings(max_examples=25)
@given(kinds=st.sets(st.sampled_from(["reply", "result", "call", "prompt"]), min_size=1,
                     max_size=3))
def test_a_new_rubric_review_prompt_never_states_the_completion_rules(kinds):
    """3e02fbe: every review prompt carried the completion wording, even for a new rubric, which
    must state only its own checks. A rubric without the completion checks gets no such words."""
    assume(set(kinds) != {"reply", "result"})
    probe = dataclasses.replace(BUILTIN["avoidable_recovery"], id="probe_cite",
                                checks={"fail_must_cite": sorted(kinds)})
    model = _CapturingModel()
    with pytest.raises(_Captured):
        judge._llm_review({"case_id": "c", "events": []}, probe, model)
    assert "A completion failure must" not in model.prompt
    assert "A failure must cite" in model.prompt


# --- groups: future days and quoted phrases (93f5f03) -------------------------------------------


def _noon(day: int) -> str:
    return datetime(2026, 11, day, 12).astimezone().isoformat()


def _failing_case(store: Store, session: str, day: int) -> str:
    events = [
        {"id": f"{session}-p", "kind": "prompt", "text": "run", "call_id": "", "tool": "",
         "status": "unknown", "timestamp": _noon(day)},
        {"id": f"{session}-c", "kind": "call", "text": json.dumps({"command": "python -m pytest"}),
         "call_id": f"{session}-x", "tool": "Bash", "status": "unknown", "timestamp": None},
        {"id": f"{session}-r", "kind": "result", "text": "Exit code 1\nzsh: command not found: x",
         "call_id": f"{session}-x", "tool": "", "status": "error", "timestamp": None},
    ]
    snapshot = store.put("sessions", {"agent": "codex", "session_id": session, "cwd": "/work/aut",
                                      "events": events})
    return store.put("cases", {"session_snapshot": snapshot, "events": events,
                               "coverage": {"complete": True}, "omitted_task_events": 0})


def _failed_judgment(store: Store, case_id: str) -> None:
    store.put("judgments", {
        "case_id": case_id, "rubric": "avoidable_recovery", "verdict": "fail", "rubric_version": 1,
        "votes": ["fail", "fail"],
        "review": {"verdict": "fail", "cause": "instruction", "evidence_ids": [],
                   "rationale": "r"}})


def _recurring_groups(days: list[int]) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        for number, day in enumerate(days):
            _failed_judgment(store, _failing_case(store, f"s{number}", day))
        with mock.patch.object(groups, "repository", lambda path: None):
            report = groups.refresh(store, today=TODAY)
    return [group for group in report["groups"] if group["recurring"]]


@settings(max_examples=3)
@given(ahead=st.integers(1, 10))
def test_cases_dated_after_today_never_count_toward_a_group(ahead):
    """93f5f03: a case dated after today (clock skew) counted toward recurrence. Three failures
    dated yesterday recur as one group, and three more dated after today add nothing to it."""
    recurring = _recurring_groups([TODAY.day - 1] * 3 + [TODAY.day + ahead] * 3)
    assert len(recurring) == 1 and recurring[0]["distinct_tasks"] == 3


# --- judge budgets and checkpoints (b13db39, 904c412, 3e02fbe) ----------------------------------


class Cut(BaseException):
    """A cut-off call, as the cooperative alarm or the outer kill delivers it."""


class FakeModel:
    """A vote backend on the fake clock. Its load, when given, is the model's own load step."""

    model_rev = "synthetic"
    protocol = ""

    def __init__(self, name: str, clock: list[float], cost: float, calls: list[tuple[str, str,
                 str]], *, fail: BaseException | None = None, loader: Any = None) -> None:
        self.model_id = name
        self.clock, self.cost, self.calls, self.fail = clock, cost, calls, fail
        if loader is not None:
            self.load = loader

    def distribution(self, request: Any) -> dict[str, float]:
        self.calls.append((self.model_id, request.unit_id, request.task))
        self.clock[0] += self.cost
        if self.fail is not None:
            raise self.fail
        return {label: .99 if label == "pass" else .005 for label in judge.LABELS}


def _judged_audit(store: Store, texts: list[str]) -> str:
    sessions = [store.put("sessions", {
        "agent": "codex", "origin": "interactive", "coverage": {"complete": True},
        "events": [{"id": f"p{number}", "kind": "prompt", "text": text},
                   {"id": f"r{number}", "kind": "reply", "text": "Checked"}]})
        for number, text in enumerate(texts)]
    return store.put("audits", {"session_ids": sessions})


def _seed_rate(store: Store, model: str, infer_s: float) -> None:
    store.append("model_call", call="vote", model=model, model_rev="synthetic", input_chars=2000,
                 load_s=None, infer_s=infer_s, free_pct=None, started_at=None)


def _run_judge(tmp: str, store: Store, audit: str, backends_: list[FakeModel], clock: list[float],
               rubrics: list[Any] | None = None, **kwargs: Any) -> dict[str, Any]:
    by_name = {model.model_id: model for model in backends_}
    with mock.patch.multiple(judge, config_path=lambda: Path(tmp) / "config.toml",
                             memory_guard=lambda: None,
                             _rubrics=lambda: list(rubrics or CORE)), \
            mock.patch.object(judge.time, "monotonic", lambda: clock[0]):
        return judge.diagnose(store, audit, backend_for=lambda name: by_name[name], **kwargs)


@settings(max_examples=3)
@given(big_chars=st.integers(4000, 6000),
       small=st.text(alphabet="abc ", min_size=1, max_size=40).filter(lambda s: s.strip()))
def test_a_case_too_big_for_the_time_left_waits_while_later_cases_that_fit_still_run(
        big_chars, small):
    """b13db39: one case whose call needed more time than remained stopped every retry with zero
    calls. A refused case stays pending and the run goes on to cases that fit; the run still
    stops when time or the call count is spent."""
    big = "x" * big_chars
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        audit = _judged_audit(store, [big, small])
        _seed_rate(store, "fast", infer_s=20.0)     # 0.01 s a character: a call needs twice that
        clock, calls = [0.0], []
        report = _run_judge(tmp, store, audit, [FakeModel("fast", clock, 1.0, calls)], clock,
                            models=("fast",), budget_s=600, deadline=60)
        cases = judge.cases(store, audit, limit=12)
        big_id, small_id = (next(row["case_id"] for row in cases
                                 if any(event.get("text") == text for event in row["events"]))
                            for text in (big, small))
    units = {unit for _model, unit, _task in calls}
    assert report["reason"] == "budget" and not report["complete"]
    assert small_id in units and big_id not in units


@settings(max_examples=3)
@given(text=st.text(alphabet="abc ", max_size=30))
def test_a_call_cut_off_during_inference_still_leaves_its_model_call_row(text):
    """904c412: a call cut off by the deadline left no model_call row, so its timing vanished
    from the history. It leaves a row without a rate, whatever the case."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        audit = _judged_audit(store, [text or "check it"])
        clock = [0.0]
        with pytest.raises(Cut):
            _run_judge(tmp, store, audit, [FakeModel("fast", clock, 1.0, [], fail=Cut())], clock,
                       models=("fast",), budget_s=600)
        rows = _journal_rows(store)
    model_rows = [row for row in rows if row.get("kind") == "model_call"]
    assert len(model_rows) == 1
    assert model_rows[0]["call"] == "vote" and model_rows[0]["infer_s"] is None


@settings(max_examples=3)
@given(text=st.text(alphabet="abc ", max_size=30))
def test_a_load_cut_off_checkpoints_its_start_and_its_unfinished_load(text):
    """904c412: a model load cut off by the deadline left no checkpoint, so the run lost when it
    started and what was unfinished. The load is checkpointed before native work starts."""

    def loader() -> None:
        raise Cut

    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        audit = _judged_audit(store, [text or "check it"])
        clock, checkpoints = [0.0], []
        with pytest.raises(Cut):
            _run_judge(tmp, store, audit,
                       [FakeModel("fast", clock, 1.0, [], loader=loader)], clock,
                       models=("fast",), budget_s=600, progress=checkpoints.append)
    assert checkpoints, "the load was not checkpointed before it ran"
    last = checkpoints[-1]
    unfinished = last.get("unfinished_call") or {}
    assert last.get("first_call_at") and unfinished.get("phase") == "load"
    assert unfinished.get("model") == "fast"


@settings(max_examples=5)
@given(by_time=st.booleans())
def test_a_refused_call_names_the_limit_that_refused_it(by_time):
    """904c412: `stopped_by` said only what was refused. It now names whether the call count or
    the time refused the call."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        audit = _judged_audit(store, ["check the result"])
        clock, calls = [0.0], []
        models = [FakeModel(name, clock, 20.0 if by_time else 1.0, calls) for name in ("a", "b")]
        kwargs: dict[str, Any] = {"models": ("a", "b"), "budget_s": 100}
        kwargs.update({"deadline": 60} if by_time else {"max_calls": 1})
        report = _run_judge(tmp, store, audit, models, clock, **kwargs)
    stopped = report.get("stopped_by") or {}
    assert stopped.get("limit") == ("time" if by_time else "max_calls")


@settings(max_examples=3)
@given(extra_priority=st.integers(-1000, 1000), core_priority=st.integers(-1000, 1000))
def test_blocking_rubrics_run_first_whatever_their_priority(extra_priority, core_priority):
    """3e02fbe: a non-blocking rubric with a lower priority number ran before the blocking ones
    and could take their budget. Blocking rubrics come first, whatever their priorities."""
    blocking = dataclasses.replace(CORE[0], id="probe_blocking", priority=core_priority,
                                   blocking=True)
    extra = dataclasses.replace(CORE[0], id="probe_extra", priority=extra_priority,
                                blocking=False)
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        audit = _judged_audit(store, ["check the result"])
        clock, calls = [0.0], []
        _run_judge(tmp, store, audit, [FakeModel("fast", clock, 1.0, calls)], clock,
                   rubrics=[extra, blocking], models=("fast",), budget_s=600)
    tasks_run = [task for _model, _unit, task in calls]
    assert tasks_run.index("improve_probe_blocking") < tasks_run.index("improve_probe_extra")


# --- the cycle: freezing and releasing the pending audit (75c7e82, f58dc4f) ---------------------


@settings(max_examples=30)
@given(pending=st.sampled_from([{"audit": None}, {"policy_id": "night", "audit": None}]))
def test_a_cycle_rewriting_the_same_pending_bytes_during_a_freeze_supersedes_it(pending):
    """75c7e82: a cycle that finished during the freezer's build wrote the same pending content
    as last night's, so comparing content froze a second audit. Any new atomic write of
    pending_cycle.json during the build supersedes the freeze."""
    body = json.dumps(pending) + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        atomic_write_text(store.root / "pending_cycle.json", body)
        fresh = {"audit_id": store.put("audits", {"session_ids": [], "tag": "fresh"}),
                 "sessions": 0}

        def build(*args: Any, **kwargs: Any) -> dict[str, Any]:
            atomic_write_text(store.root / "pending_cycle.json", body)
            return fresh

        with mock.patch.object(schedule, "audit", build):
            result = schedule.freeze_cycle_audit(store)
        written = (store.root / "pending_cycle.json").read_text()
    assert result == {"status": "superseded", "audit_id": fresh["audit_id"]}
    assert written == body


@settings(max_examples=25)
@given(complete=st.booleans())
def test_a_worker_cut_off_after_its_blocking_checkpoint_keeps_complete_and_releases_the_audit(
        complete):
    """f58dc4f: a cut-off after a complete checkpoint turned that complete into `deferred` and
    kept the audit pending, so a non-blocking rubric could hold it open for the next night. The
    last complete checkpoint now stands."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        frozen = {"audit_id": store.put("audits", {"session_ids": [], "tag": "cycle"}),
                  "sessions": 0}
        policy = store.put("cycle_policies", {
            "days": 7, "limit": 30, "budget_s": 60, "case_limit": 4, "max_calls": 40,
            "models": ["local"], "explain_model": None})

        def diagnose(*args: Any, progress: Any = None, **kwargs: Any) -> dict[str, Any]:
            progress({"complete": complete, "finished": int(complete), "total": 1,
                      "reason": "complete", "calls": 1, "judgment_ids": []})
            raise schedule._BudgetExpired

        with mock.patch.object(schedule, "audit", lambda *a, **kw: frozen), \
                mock.patch.object(schedule, "diagnose", diagnose):
            report = schedule._worker(store, policy, "run")
        pending = json.loads((store.root / "pending_cycle.json").read_text())
    if complete:
        assert report["status"] == "ok" and pending["audit"] is None
    else:
        assert report["status"] == "deferred" and pending["audit"] == frozen


# --- decisions (e7db209, c40211a) ---------------------------------------------------------------


def _proposal(store: Store, root: Path, *, after: str = "new", authority: str | None = None,
              text: str = "Use the old command.\n", **extra: Any) -> tuple[Path, str]:
    source = root / "source"
    source.mkdir(exist_ok=True)
    (source / "rules.md").write_text(text, newline="")
    case = store.put("cases", {"events": [{"id": "e", "kind": "result", "status": "error"}]})
    options = {"authority": authority} if authority else {}
    return source, prepare(store, case, source, source / "rules.md", "old", after,
                           extra=extra, **options)


@settings(max_examples=5)
@given(text=st.text(alphabet="….-—_ *!?", min_size=1, max_size=12))
def test_a_reject_needs_words_so_the_page_placeholder_never_counts(text):
    """e7db209: the page's unedited `…` placeholder was accepted as a reject reason. A reason
    needs at least one letter or digit, and nothing is recorded without one."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _source, key = _proposal(store, Path(tmp))
        with pytest.raises(AutError, match="reason"):
            decide.reject(store, key, text)
        assert store.keys("decisions") == []


@settings(max_examples=3)
@given(reason=st.text(alphabet=string.ascii_letters + " ", min_size=1, max_size=40)
       .filter(lambda s: s.strip()))
def test_a_stale_proposal_can_still_be_rejected_and_its_group_stays_rejected(reason):
    """e7db209: a stale proposal could not be rejected, so its group reopened for drafting. A
    stale proposal takes a reject, and the group reads as rejected."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        source, key = _proposal(store, Path(tmp), group_key="g")
        (source / "rules.md").write_text("Something else.\n")
        assert decide.accept(store, key)["status"] == "stale"
        assert decide.reject(store, key, reason)["status"] == "rejected"
        assert decide.group_status(store)["g"].startswith("rejected on ")


@settings(max_examples=8)
@given(error=st.sampled_from([FileNotFoundError, PermissionError, IsADirectoryError, OSError]))
def test_only_a_missing_target_is_stale_and_any_other_read_error_raises(error):
    """e7db209: any read error marked the proposal stale, so a locked or unreadable target lost
    its proposal for good. Only a missing target is stale; any other read error raises."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        source, key = _proposal(store, Path(tmp))
        if error is FileNotFoundError:
            (source / "rules.md").unlink()
            assert decide.accept(store, key)["status"] == "stale"
            return

        def unreadable(path: Path) -> str:
            raise error("sharing violation")

        with mock.patch.object(decide, "file_digest", unreadable), \
                pytest.raises(AutError, match="cannot be read now"):
            decide.accept(store, key)
        assert store.keys("decisions") == []


@settings(max_examples=5)
@given(error=st.sampled_from([PermissionError, IsADirectoryError, OSError]))
def test_a_passing_read_error_during_reprepare_raises_and_never_goes_stale(error):
    """c40211a: a read error that is not a missing file, while the proposal is re-prepared after
    its target changed, returned None, which marked the proposal stale for good. Only a missing
    target is stale; any other read error raises and records nothing."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        source, key = _proposal(store, Path(tmp))
        target = source / "rules.md"
        proposal = store.get("proposals", key)
        real_read_bytes = Path.read_bytes

        def unreadable(path: Path) -> bytes:
            if path == target:
                raise error("sharing violation")
            return real_read_bytes(path)

        with mock.patch.object(Path, "read_bytes", unreadable), \
                pytest.raises(AutError, match="cannot be read now"):
            decide._reprepare(store, key, proposal, target)
        assert store.keys("decisions") == []


@pytest.fixture(scope="module")
def git_template(tmp_path_factory):
    """One repository with a commit; each example copies it, since making it is the slow part."""
    template = tmp_path_factory.mktemp("git") / "template"
    subprocess.run(["git", "init", "-q", "--template=", str(template)], check=True)
    subprocess.run(["git", "-C", str(template), "-c", "user.name=t", "-c", "user.email=t@t.t",
                    "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "init"],
                   check=True)
    return template


@settings(max_examples=3)
@given(title=st.text(alphabet=string.ascii_letters + " ", min_size=1, max_size=20)
       .filter(lambda s: s.strip()))
def test_a_candidate_whose_git_dir_is_a_symlink_never_gets_a_commit(title, git_template):
    """c40211a: a candidate whose `.git` was a symlink into another repository was committed into
    that repository. Such a candidate gets no commit: `_commit` returns None and runs no git."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        other = root / "other"
        shutil.copytree(git_template, other)
        candidate = root / "candidate"
        candidate.mkdir()
        (candidate / ".git").symlink_to(other / ".git", target_is_directory=True)
        (candidate / "rules.md").write_text("Use the old command.\n", encoding="utf-8")
        proposal = {"target": "rules.md", "scope": str(root), "title": title.strip()}
        assert decide._commit("a" * 64, proposal, candidate) is None


@settings(max_examples=2)
@given(stem=st.from_regex(r"[a-z]{1,6}", fullmatch=True))
def test_a_target_with_glob_characters_commits_only_its_own_file(stem, git_template):
    """e7db209: the candidate commit matched its target as a pathspec, so a target named
    `rules[1].md` also committed a changed `rules1.md`. A commit holds its own target only."""
    identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t.t"}
    target, sibling = f"{stem}[1].md", f"{stem}1.md"
    with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, identity):
        root = Path(tmp)
        candidate = root / "candidate"
        shutil.copytree(git_template, candidate)
        (candidate / target).write_text("Use the new command.\n", encoding="utf-8")
        (candidate / sibling).write_text("A sibling change.\n", encoding="utf-8")
        proposal = {"target": target, "scope": str(root), "title": "Tighten"}
        commit = decide._commit("b" * 64, proposal, candidate)
        assert commit, "the candidate was not committed"
        listed = subprocess.run(["git", "-C", str(candidate), "ls-tree", "-r", "--name-only",
                                 commit], capture_output=True, text=True, check=True).stdout
    assert listed.split() == [target]


@settings(max_examples=3)
@given(group=st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8))
def test_an_accepted_group_reads_accepted_not_open(group):
    """e7db209: an accepted proposal left its group looking open until the merge. The group now
    reads `accepted`."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _source, key = _proposal(store, Path(tmp), group_key=group)
        decide.accept(store, key)
        assert decide.group_status(store).get(group) == "accepted"


@settings(max_examples=10)
@given(accept_first=st.booleans())
def test_a_group_rejection_wins_over_an_accept_in_the_same_group(accept_first):
    """c40211a: an accept of one proposal in a group overrode the rejection of another in the
    same group. A group rejection wins, whichever decision came first."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        root = Path(tmp)
        _source, accepted = _proposal(store, root, group_key="g", after="new one")
        _source, rejected = _proposal(store, root, group_key="g", after="new two")
        if accept_first:
            decide.accept(store, accepted)
            decide.reject(store, rejected, "wrong layer")
        else:
            decide.reject(store, rejected, "wrong layer")
            decide.accept(store, accepted)
        assert decide.group_status(store)["g"].startswith("rejected on ")


@settings(max_examples=10)
@given(target=st.sampled_from(["old", "new"]))
def test_rejecting_either_id_of_a_superseded_pair_removes_both_candidates(target):
    """e7db209, c40211a: a reject removed only the candidate of the id it was given, so a
    superseded pair kept its old candidate. Rejecting either id removes every candidate of the
    pair."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        source, old = _proposal(store, Path(tmp))
        stage(store, old, store.root / "candidates" / old)
        (source / "rules.md").write_text("Intro.\nUse the old command.\n")
        new = decide._reprepare(store, old, store.get("proposals", old), source / "rules.md")
        stage(store, new, store.root / "candidates" / new)
        decide._record(store, old, store.get("proposals", old), "stale", superseded_by=new)
        result = decide.reject(store, old if target == "old" else new, "no")
        assert result["candidate_removed"] is True
        assert not (store.root / "candidates" / old).exists()
        assert not (store.root / "candidates" / new).exists()


@settings(max_examples=10)
@given(action=st.sampled_from(["accept", "reject"]))
def test_a_crash_before_a_decision_journal_row_is_repaired_on_retry(action):
    """e7db209: a crash between a decision record and its journal row left the row out forever,
    and a retry said `unchanged` without writing it. The retry now writes the missing row."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        _source, key = _proposal(store, Path(tmp))
        store.put("decisions", {"version": 1, "proposal_id": key, "group_key": None,
                                "action": action, "reason": None, "note": None,
                                "candidate_commit": None,
                                "decided_at": "2026-11-21T00:00:00+00:00"})
        if action == "accept":
            assert decide.accept(store, key)["status"] == "unchanged"
        else:
            assert decide.reject(store, key, "no")["status"] == "unchanged"
        rows = _journal_rows(store)
    assert sum(row["kind"] == "decision" and row.get("proposal_id") == key for row in rows) == 1


@settings(max_examples=3)
@given(orphans=st.integers(1, 3), action=st.sampled_from(["accept", "reject"]))
def test_every_decision_without_a_journal_row_gets_one_on_the_next_decision(orphans, action):
    """c40211a: a retry repaired only the journal row of the proposal it was given, so decisions
    orphaned by a crash stayed out of the journal. Before any new decision, every decision
    record without a row gets one."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        keys = [_proposal(store, Path(tmp), after=f"new {number}")[1]
                for number in range(orphans + 1)]
        for key in keys[:-1]:
            store.put("decisions", {"version": 1, "proposal_id": key, "group_key": None,
                                    "action": "accept", "reason": None, "note": None,
                                    "candidate_commit": None,
                                    "decided_at": "2026-11-21T00:00:00+00:00"})
        if action == "accept":
            decide.accept(store, keys[-1])
        else:
            decide.reject(store, keys[-1], "no")
        rows = _journal_rows(store)
        recorded = set(store.keys("decisions"))
    journaled = {row["decision_id"] for row in rows if row["kind"] == "decision"}
    assert journaled == recorded


@settings(max_examples=3)
@given(reason=st.text(alphabet=string.ascii_letters + " ", min_size=1, max_size=20)
       .filter(lambda s: s.strip()))
def test_a_retried_accept_never_overrides_a_reject_of_the_superseding_proposal(reason):
    """e7db209: a retried accept of a superseded proposal could accept over the reject of the
    proposal that superseded it. The retry raises, and the reject stands."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        source, old = _proposal(store, Path(tmp))
        (source / "rules.md").write_text("Intro.\nUse the old command.\n")
        new = decide._reprepare(store, old, store.get("proposals", old), source / "rules.md")
        assert decide.reject(store, new, reason)["status"] == "rejected"
        with pytest.raises(AutError):
            decide.accept(store, old)
        latest = decide.decisions(store)
    assert latest[new]["action"] == "reject"
    assert latest.get(old, {}).get("action") != "accept"


@settings(max_examples=3)
@given(drafted=st.booleans(),
       title=st.text(alphabet=string.ascii_letters + " ", min_size=1, max_size=30)
       .filter(lambda s: s.strip()))
def test_a_drafted_title_is_never_adopted_and_an_operator_title_is(drafted, title):
    """e7db209: a model-drafted title was copied into the adoption record. Only a human title or
    an operator's own title is adopted; a drafted one needs a human title."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        authority = "model_drafted_proposal" if drafted else "operator_scoped_proposal"
        _source, key = _proposal(store, Path(tmp), authority=authority, title=title)
        decide.accept(store, key)
        if drafted:
            with pytest.raises(AutError, match="title"):
                decide.adopt(store, key, commit="abc1234")
            result = decide.adopt(store, key, commit="abc1234", title="Human title")
            assert store.get("adoptions", result["adoption_id"])["title"] == "Human title"
        else:
            result = decide.adopt(store, key, commit="abc1234")
            assert store.get("adoptions", result["adoption_id"])["title"] == title.strip()


@settings(max_examples=5)
@given(first=st.dates(min_value=date(2026, 1, 1), max_value=date(2026, 12, 31)),
       second=st.dates(min_value=date(2026, 1, 1), max_value=date(2026, 12, 31)),
       commit=st.from_regex(r"[0-9a-f]{7,40}", fullmatch=True))
def test_adopting_the_same_commit_again_on_a_later_day_records_nothing_new(
        first, second, commit):
    """e7db209: the adoption key included the day, so the same commit adopted on a later day was
    recorded twice. One commit and title is one adoption, whatever the day."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        one = decide.adopt(store, title="Tighten the rule", commit=commit,
                           adopted_at=first.isoformat())
        again = decide.adopt(store, title="Tighten the rule", commit=commit,
                             adopted_at=second.isoformat())
        count = len(store.keys("adoptions"))
    assert one["status"] == "adopted"
    assert again["status"] == "unchanged" and again["adoption_id"] == one["adoption_id"]
    assert count == 1


@settings(max_examples=3)
@given(
    # a name every host accepts: no double quote (illegal on Windows), no edge whitespace
    name=st.text(alphabet="ab c'$", min_size=1, max_size=10).filter(lambda s: s == s.strip())
)
def test_the_adopt_step_keeps_a_custom_store_root(name):
    """e7db209: the adopt step printed after an accept dropped `--root`, so a custom store's
    adopt ran against the default store. The step keeps the root, shell-quoted."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "custom" / name)
        _source, key = _proposal(store, Path(tmp))
        steps = decide.accept(store, key)["next"]
    tokens = shlex.split(steps[-1])
    position = tokens.index("--root")
    assert tokens[position + 1] == str(store.root)


# --- the inbox page (e7db209) -------------------------------------------------------------------


@settings(max_examples=3)
@given(good=st.integers(1, 3), broken=st.integers(1, 2))
def test_one_broken_proposal_does_not_hide_the_others_on_the_inbox(good, broken):
    """e7db209: one unreadable proposal replaced the whole proposals section with a single
    message. Each bad proposal is one line of its own, and the others still render."""
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        root = Path(tmp)
        for number in range(good):
            _proposal(store, root, after=f"new {number}", title=f"Fix {number}")
        for number in range(broken):
            store.put("proposals", {"case_id": "0" * 64, "scope": "/x", "target": f"y{number}"})
        page = inbox._proposals(store)
    for number in range(good):
        assert f"Fix {number}" in page
    assert page.count("could not be read") == broken


# --- private records (b3e3ce0) ------------------------------------------------------------------

_READ_TEXT = Path.read_text


def _legacy_read_text(path: Path, encoding: str | None = None, **kwargs: Any) -> str:
    """A read with a non-UTF-8 default, as on a Windows machine with a legacy code page."""
    return _READ_TEXT(path, encoding=encoding or "cp1252", **kwargs)


@settings(max_examples=5)
@given(text=st.text(min_size=1, max_size=40).filter(lambda s: not s.isascii()))
def test_private_records_round_trip_under_a_legacy_default_encoding(text):
    """b3e3ce0: a private record with non-ASCII text was read with the locale's default code
    page and failed its digest check. Records are always read as UTF-8."""
    record = {"events": [text]}
    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.object(Path, "read_text", _legacy_read_text):
        store = _store(tmp)
        key = store.put("sessions", record)
        assert store.get("sessions", key) == record
        assert store.put("sessions", record) == key


# --- evidence previews (014a697) ----------------------------------------------------------------


@settings(max_examples=10)
@given(lead=st.integers(0, 150),
       needle=st.text(alphabet="StraßeFAILDxa ", min_size=1, max_size=20).filter(
           lambda s: s.strip()),
       right=st.text(alphabet="tail ", max_size=100))
def test_an_exact_search_preview_keeps_the_match_whatever_case_folding_lengthens(
        lead, needle, right):
    """014a697: a casefold that lengthens text (ß to ss) moved the preview window off the match
    once more than about 80 such characters came before it, so the preview lost the text that
    matched. The preview always holds the matched text."""
    text = "ß" * lead + needle + right
    with tempfile.TemporaryDirectory() as tmp:
        store = _store(tmp)
        session = store.put("sessions", {"agent": "codex", "coverage": {}, "events": [
            {"id": "result", "kind": "result", "text": text}]})
        audit = store.put("audits", {"session_ids": [session], "coverage": {}})
        result = Evidence("redacted", store=store, audit_id=audit).search(
            query=needle.upper(), mode="exact")
    items = result["items"]
    assert [item["event_id"] for item in items] == ["result"]
    assert needle.casefold() in items[0]["preview"].casefold()


# --- encoder zones (52d23b6) --------------------------------------------------------------------


@settings(max_examples=25)
@given(trained=st.sampled_from(["Asia/Tokyo", "America/New_York", "Europe/Paris"]),
       zone=st.sampled_from(["Pacific/Auckland", "UTC", "Africa/Cairo"]))
def test_an_encoder_from_another_zone_is_refused_before_its_task_version_is_checked(
        trained, zone):
    """52d23b6: the zone check of an encoder ran after its task-version check, so a foreign
    encoder that was also for another task version got the wrong refusal, and a cached score
    could be reached first. The zone check runs first: a foreign encoder is refused as foreign,
    whatever else is wrong with the request."""
    task = "steer_intent"
    ver = tasks.TASKS[task].ver
    payload = {"task_ver": ver, "ledger_timezone": trained, "labels": ["a", "b"], "w": {}}
    request = Request(task=task, task_ver=ver + 1, unit="steer", unit_id="u",
                      ts="2026-11-20T00:00:00+00:00", facts={}, question="Which?",
                      decision="choice", candidates=[{"id": "a", "desc": "a"}], none_fits=None)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "encoder.json"
        path.write_text(json.dumps(payload))
        with mock.patch.object(backends, "encoder_path", lambda name: path):
            encoder = backends.Encoder(task, zone=zone)
            with pytest.raises(BackendUnavailable, match="another ledger_timezone"):
                encoder.distribution(request)
