"""Properties for private improvement studies over legacy and malformed evidence records.

Covers 08b1cde. 131b9e7 (private quota/telemetry observation import) and e73e977 (SDK usage through
acknowledged collector batches) are feature work that adds whole new modules, with no runtime
defect to pin, so they are not covered here.

Every example copies one template store, built once per module, instead of building its own.
"""

from __future__ import annotations

import copy
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from agent_usage_tracker.config import AutError
from agent_usage_tracker.improve.store import Store, canonical, digest
from agent_usage_tracker.improve.studies import assess, create
from agent_usage_tracker.improve.validation import evidence_key

REQUIRED = {"events", "coverage", "omitted_task_events"}
LEGACY_KEYS = ["events", "coverage", "omitted_task_events", "version", "session_snapshot", "note"]

json_values = st.recursive(
    st.none() | st.booleans() | st.integers(-5, 5) | st.text(max_size=5),
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=3), children, max_size=3)
    ),
    max_leaves=5,
)
# Cases written before evidence records had all of events/coverage/omitted_task_events.
legacy_cases = st.dictionaries(st.sampled_from(LEGACY_KEYS), json_values, max_size=5).filter(
    lambda case: not REQUIRED <= case.keys()
)


def build(root: Path) -> dict[str, Any]:
    """Under `root`: a store with two valid frozen cases, a proposal and a trial spec. Returns a
    no-reference study spec that names them."""
    store = Store(root / "store")
    ids = []
    for n in range(2):
        sid = store.put(
            "sessions",
            {"agent": "codex", "session_id": str(n), "events": [], "origin": "interactive"},
        )
        event = {"id": str(n), "kind": "result", "text": f"failed {n}", "status": "error"}
        ids.append(
            store.put(
                "cases",
                {
                    "session_snapshot": sid,
                    "events": [event],
                    "coverage": {"complete": True},
                    "omitted_task_events": 0,
                },
            )
        )
    proposal = store.put(
        "proposals",
        {"case_id": ids[0], "before_sha256": "a" * 64, "after_sha256": "b" * 64, "target": "setup"},
    )
    roots = [root / "baseline", root / "candidate"]
    for directory in roots:
        directory.mkdir()
    trial = store.put(
        "trial_specs",
        {
            "version": 1,
            "kind": "command_check",
            "directories": dict(zip(("baseline", "candidate"), map(str, roots))),
            "repeats": 1,
            "cases": [{"id": "fresh", "argv": [sys.executable, "-c", "pass"], "timeout_s": 1}],
        },
    )
    return {
        "version": 1,
        "discovery_cases": [ids[0]],
        "control_cases": [ids[1]],
        "task_families": {ids[0]: "editing", ids[1]: "review"},
        "proposal_id": proposal,
        "trial_spec_id": trial,
        "primary_metric": "accepted",
        "quality_constraints": ["acceptance must pass"],
        "budget_s": 30,
        "decision_policy": {
            "direction": "increase",
            "minimum_improvement": 0,
            "require_no_acceptance_regressions": True,
            "require_all_candidate_accepted": True,
        },
        "provenance": {"setup": None, "model": None, "tools": None, "instructions": None},
        "reference_result_ids": [],
        "cost_inputs": {"operator_minutes": None, "money": None},
    }


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Any]]:
    """The template store and its spec, built once and copied for every example."""
    root = tmp_path_factory.mktemp("observations")
    return root, build(root)


def fresh(template: tuple[Path, dict[str, Any]], tmp: Path) -> tuple[Store, dict[str, Any]]:
    """A private copy of the template store under `tmp`, with a copy of its study spec."""
    root, spec = template
    shutil.copytree(root / "store", tmp / "store")
    return Store(tmp / "store"), copy.deepcopy(spec)


def reference_row(evidence: str, expected: str = "pass") -> dict[str, str]:
    return {
        "rubric": "avoidable_recovery",
        "expected": expected,
        "observed": expected,
        "evidence_sha256": evidence,
    }


def snapshot_files(store: Store) -> dict[str, bytes]:
    return {
        str(path.relative_to(store.root)): path.read_bytes()
        for path in sorted(store.root.rglob("*.json"))
    }


@settings(max_examples=10)
@given(legacy=st.lists(legacy_cases, max_size=4))
def test_studies_without_references_never_scan_or_choke_on_legacy_cases(template, legacy):
    """08b1cde: a study with no reference results crashed on unrelated old case records.

    With no reference results nothing is relevant, so ``assess`` must succeed without even
    listing the case store, and must leave every historical record byte-identical.
    """
    with tempfile.TemporaryDirectory() as tmp:
        store, spec = fresh(template, Path(tmp))
        for case in legacy:
            store.put("cases", case)
        study_id = create(store, spec)["study_id"]
        before = snapshot_files(store)
        original = store.keys

        def keys(kind: str) -> list[str]:
            assert kind != "cases", "no reference results need no whole-case scan"
            return original(kind)

        store.keys = keys  # type: ignore[method-assign]
        report = assess(store, study_id)["stages"]["references"]
        assert report["rubrics"] == {}
        assert report["unindexable_cases"] == 0
        assert report["unattributable_reference_cases"] == 0
        assert report["holdout_independence_verified"] is False
        assert snapshot_files(store) == before


@settings(max_examples=10)
@given(
    legacy=st.lists(legacy_cases, min_size=1, max_size=4),
    expected=st.sampled_from(["pass", "fail"]),
    split=st.sampled_from(["development", "holdout"]),
)
def test_legacy_cases_are_counted_unindexable_and_never_break_a_reference_scan(
    template, legacy, expected, split
):
    """08b1cde: one old case missing evidence fields aborted the whole reference assessment.

    Every distinct stored case lacking events/coverage/omitted_task_events is counted as
    unindexable, valid references still tally, and a repeated assessment is identical and
    leaves the store untouched.
    """
    with tempfile.TemporaryDirectory() as tmp:
        store, spec = fresh(template, Path(tmp))
        legacy_ids = {store.put("cases", case) for case in legacy}
        evidence = evidence_key(store.get("cases", spec["discovery_cases"][0]))
        report_id = store.put(
            "reference_results", {"split": split, "cases": [reference_row(evidence, expected)]}
        )
        spec["reference_result_ids"] = [report_id]
        study_id = create(store, spec)["study_id"]
        before = snapshot_files(store)
        first = assess(store, study_id)["stages"]["references"]
        assert first["unindexable_cases"] == len(legacy_ids)
        assert first["unattributable_reference_cases"] == 0
        assert first["rubrics"]["avoidable_recovery"]["total"] == 1
        assert first["rubrics"]["avoidable_recovery"][f"reference_{expected}"] == 1
        assert first["holdout_independence_verified"] is False
        assert assess(store, study_id)["stages"]["references"] == first
        assert snapshot_files(store) == before


attribution_values = st.sampled_from(["x", "", "  ", None, 7, "ok"])
event_lists = st.one_of(
    st.lists(
        st.fixed_dictionaries({"kind": st.just("prompt"), "text": st.text(max_size=5)}), max_size=3
    ),
    st.lists(json_values, min_size=1, max_size=3),
    st.sampled_from(["text", 3, None, {"a": 1}]),
)


def attributable(agent: Any, session_id: Any, events: Any) -> bool:
    return (
        all(isinstance(value, str) and value.strip() for value in (agent, session_id))
        and isinstance(events, list)
        and all(isinstance(event, dict) for event in events)
    )


@settings(max_examples=10)
@given(
    agent=st.one_of(attribution_values, st.just("absent")),
    session_id=st.one_of(attribution_values, st.just("absent")),
    events=event_lists,
    has_snapshot=st.booleans(),
    split=st.sampled_from(["development", "holdout"]),
)
def test_unattributable_reference_cases_stay_unknown_and_block_independence(
    template, agent, session_id, events, has_snapshot, split
):
    """08b1cde: referenced cases without a usable agent/session identity must stay unknown.

    A relevant case with a missing snapshot, blank or non-string identity, or malformed events
    is counted as unattributable, its development/holdout group is unknown (never silently
    attributed), and independence is never verified. A well-formed case is attributed.
    """
    with tempfile.TemporaryDirectory() as tmp:
        store, spec = fresh(template, Path(tmp))
        session = {"events": [], "origin": "interactive"}
        for name, value in (("agent", agent), ("session_id", session_id)):
            if value != "absent":
                session[name] = value
        case: dict[str, Any] = {
            "events": events,
            "coverage": {"complete": True},
            "omitted_task_events": 0,
        }
        if has_snapshot:
            case["session_snapshot"] = store.put("sessions", session)
        store.put("cases", case)
        resolved = (
            (session.get("agent"), session.get("session_id")) if has_snapshot else (None, None)
        )
        should_attribute = attributable(*resolved, events)
        report_id = store.put(
            "reference_results", {"split": split, "cases": [reference_row(evidence_key(case))]}
        )
        spec["reference_result_ids"] = [report_id]
        report = assess(store, create(store, spec)["study_id"])["stages"]["references"]
        assert report["unattributable_reference_cases"] == (0 if should_attribute else 1)
        assert report["unindexable_cases"] == 0
        assert report["rubrics"]["avoidable_recovery"]["total"] == 1
        if split == "holdout":
            # An attributed case outside task_families still has an unknown family.
            assert report["unknown_holdout_groups"] == 1
            assert report["unknown_development_groups"] == 0
        else:
            assert report["unknown_development_groups"] == (0 if should_attribute else 1)
        assert report["holdout_independence_verified"] is False


@settings(max_examples=10)
@given(
    legacy=st.lists(legacy_cases, max_size=3),
    pick=st.integers(min_value=0, max_value=10),
    replacement=st.one_of(
        st.dictionaries(st.text(max_size=3), json_values, max_size=3),
        st.sampled_from(["", "not json", "[]", "null", '{"events": [']),
    ),
)
def test_reference_scan_never_swallows_corrupted_records(template, legacy, pick, replacement):
    """08b1cde: legacy tolerance must not hide record corruption.

    Whichever stored case is corrupted (valid or legacy, first or last in scan order), once
    references are relevant the assessment refuses with AutError instead of skipping, counting
    or silently tolerating the record.
    """
    with tempfile.TemporaryDirectory() as tmp:
        store, spec = fresh(template, Path(tmp))
        for case in legacy:
            store.put("cases", case)
        stored = store.keys("cases")
        target = stored[pick % len(stored)]
        text = replacement if isinstance(replacement, str) else canonical(replacement)
        if isinstance(replacement, dict):
            assume(digest(replacement) != target)
        evidence = evidence_key(store.get("cases", spec["discovery_cases"][0]))
        report_id = store.put(
            "reference_results", {"split": "holdout", "cases": [reference_row(evidence)]}
        )
        spec["reference_result_ids"] = [report_id]
        study_id = create(store, spec)["study_id"]
        store.path("cases", target).write_text(text, encoding="utf-8")
        with pytest.raises(AutError):
            assess(store, study_id)
