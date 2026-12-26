import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_usage_tracker.config import AutError
from agent_usage_tracker.improve import store as improve_store
from agent_usage_tracker.improve.store import Store, audit

from .transcript_fixtures import write_completed_transcript


def test_snapshot_is_private_immutable_and_tampering_is_rejected(tmp_path):
    store = Store(tmp_path / "private")
    key = store.put("sessions", {"events": ["private evidence"]})
    assert store.put("sessions", {"events": ["private evidence"]}) == key
    path = store.root / "sessions" / f"{key}.json"
    assert store.get("sessions", key) == {"events": ["private evidence"]}
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0
        assert store.root.stat().st_mode & 0o077 == 0
    path.write_text('{"events":[]}')
    with pytest.raises(AutError, match="changed"):
        store.get("sessions", key)
    with pytest.raises(AutError, match="changed"):
        store.put("sessions", {"events": ["private evidence"]})


def test_private_records_use_utf8_on_a_non_utf8_system(tmp_path, monkeypatch):
    read_text = Path.read_text

    def read_text_with_legacy_default(path, encoding=None, **kwargs):
        return read_text(path, encoding=encoding or "cp1252", **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text_with_legacy_default)
    store = Store(tmp_path / "private")
    record = {"events": ["café"]}
    key = store.put("sessions", record)
    assert store.get("sessions", key) == record
    assert store.put("sessions", record) == key


def test_store_refuses_existing_unrelated_directory(tmp_path):
    (tmp_path / "keep.txt").write_text("keep")
    with pytest.raises(AutError, match="nonempty"):
        Store(tmp_path)
    assert (tmp_path / "keep.txt").read_text() == "keep"
    assert not (tmp_path / ".gitignore").exists()


def test_manifest_deduplicates_copied_sources_and_reports_missing_results(tmp_path):
    home = tmp_path / "home"
    folder = home / ".claude/projects/work"
    folder.mkdir(parents=True)
    raw = json.dumps({"timestamp": "2001-09-09T01:46:40Z", "type": "assistant",
        "sessionId": "s", "entrypoint": "cli",
        "message": {"content": [{"type": "tool_use", "id": "c", "name": "Bash",
                                 "input": {"command": "false"}}]}}) + "\n"
    for name in ("one", "copy"):
        write_completed_transcript(folder / f"{name}.jsonl", raw)
    report = audit(Store(tmp_path / "private"), home, days=90, limit=10, idle_s=0,
                   since_epoch=0)
    assert report["sessions"] == 1
    assert report["duplicates"] == 1
    assert report["calls"] == 1
    assert report["matched_results"] == 0
    assert report["complete_sessions"] == 0
    manifest = Store(tmp_path / "private").get("audits", report["audit_id"])
    assert len(manifest["session_ids"]) == 1


def test_store_rejects_path_traversal(tmp_path):
    store = Store(tmp_path / "private")
    with pytest.raises(AutError):
        store.get("sessions", "../secret")
    with pytest.raises(AutError):
        store.put("../escape", {})


def test_repeat_writes_use_json_identity_not_python_container_types(tmp_path):
    store = Store(tmp_path / "private")
    key = store.put("policies", {"rubrics": ("pass", "fail")})
    assert store.put("policies", {"rubrics": ("pass", "fail")}) == key
    assert store.get("policies", key) == {"rubrics": ["pass", "fail"]}


def test_nonfinite_or_nonobject_records_do_not_enter_store(tmp_path):
    store = Store(tmp_path / "private")
    for value in ({"score": float("nan")}, ["not", "an", "object"]):
        with pytest.raises(AutError, match="JSON"):
            store.put("cases", value)


def test_imported_codex_history_is_not_current_native_evidence(tmp_path):
    home = tmp_path / "home"
    folder = home / ".codex/sessions"
    folder.mkdir(parents=True)
    (home / ".codex/external_agent_session_imports.json").write_text(json.dumps({
        "records": [{"imported_thread_id": "s", "imported_at": 1_000_000_000}]}))
    records = [{"type": "session_meta", "payload": {"id": "s", "source": "cli"}},
        {"type": "response_item", "timestamp": "2001-09-09T01:46:40Z", "payload": {
            "type": "function_call", "call_id": "old", "name": "read", "arguments": "{}"}}]
    path = folder / "rollout-import.jsonl"
    write_completed_transcript(path, "".join(json.dumps(row) + "\n" for row in records))
    result = audit(Store(tmp_path / "private"), home, idle_s=0, since_epoch=0)
    assert result["sessions"] == 0
    assert result["no_recent_evidence"] == 1


def test_audit_excludes_automated_bodies_but_keeps_interactive_evidence(tmp_path, monkeypatch):
    from agent_usage_tracker.improve import evidence

    home = tmp_path / "home"
    folder = home / ".codex/sessions"
    folder.mkdir(parents=True)
    for name, source, thread_source in (
        ("automated", {"subagent": "review"}, None),
        ("delegated", "vscode", "subagent"),
        ("human", "cli", "user"),
    ):
        records = [{"type": "session_meta", "payload": {
            "id": name, "source": source, "thread_source": thread_source,
        }},
                   {"type": "event_msg", "timestamp": "2001-09-09T01:46:40Z",
                    "payload": {"type": "user_message", "message": name}}]
        path = folder / f"rollout-{name}.jsonl"
        write_completed_transcript(path, "".join(json.dumps(row) + "\n" for row in records))
    seen = []
    monkeypatch.setattr(evidence, "redact", lambda text: seen.append(text) or text)
    store = Store(tmp_path / "private")
    result = audit(store, home, idle_s=0, since_epoch=0)
    assert result["automated_sources"] == 2
    assert result["sessions"] == 1
    assert seen == ["human"]
    assert store.get("sessions", store.keys("sessions")[0])["events"][0]["text"] == "human"


def test_all_divergent_copies_are_ineligible_for_judging(tmp_path):
    from agent_usage_tracker.improve.judge import cases

    home = tmp_path / "home"
    folder = home / ".claude/projects/work"
    folder.mkdir(parents=True)
    for name in ("one", "two"):
        records = [{"type": "assistant", "timestamp": "2001-09-09T01:46:40Z",
            "sessionId": "same", "entrypoint": "cli", "message": {
                "content": [{"type": "text", "text": name}]}},
            {"type": "system", "timestamp": "2001-09-09T01:46:41Z",
             "sessionId": "same", "subtype": "turn_duration"}]
        path = folder / f"{name}.jsonl"
        write_completed_transcript(path, "".join(json.dumps(row) + "\n" for row in records))
    store = Store(tmp_path / "private")
    result = audit(store, home, idle_s=0, since_epoch=0)
    assert result["complete_sessions"] == 0
    rows = cases(store, result["audit_id"])
    assert len(rows) == 2
    assert all(not row["coverage"]["complete"] for row in rows)



def test_audit_recent_window_keeps_complete_observed_attempt_eligible(tmp_path, monkeypatch):
    from agent_usage_tracker.improve.judge import cases

    home = tmp_path / "home"
    folder = home / ".codex/sessions"
    folder.mkdir(parents=True)
    records = [
        {"type": "session_meta", "payload": {"id": "s", "source": "cli"}},
        *[{"type": "padding", "text": "x" * 500} for _ in range(20)],
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Check it"}},
        {"type": "response_item", "payload": {"type": "function_call", "call_id": "latest",
         "name": "exec_command", "arguments": "false"}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "latest",
         "output": "Process exited with code 1"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "Failed"}},
        {"type": "event_msg", "payload": {"type": "task_complete"}},
    ]
    for record in records:
        record["timestamp"] = "2026-11-12T10:00:00Z"
    path = folder / "rollout-long.jsonl"
    audit_time = 1_800_000_000
    write_text = Path.write_text

    def write_with_fast_file_clock(target, text, **options):
        length = write_text(target, text, **options)
        if target == path:
            os.utime(target, (audit_time + 1, audit_time + 1))
        return length

    monkeypatch.setattr(Path, "write_text", write_with_fast_file_clock)
    monkeypatch.setattr(improve_store, "time", SimpleNamespace(time=lambda: audit_time))
    write_completed_transcript(path, "".join(json.dumps(row) + "\n" for row in records))
    store = Store(tmp_path / "private")
    report = audit(store, home, idle_s=0, since_epoch=0, max_bytes=4096)
    observed = cases(store, report["audit_id"])
    assert len(observed) == 1
    assert observed[0]["coverage"]["complete"]
    assert not observed[0]["coverage"]["session_complete"]
    assert observed[0]["coverage"]["prefix_omitted"]


def test_a_stored_record_is_checked_by_its_own_bytes(tmp_path, monkeypatch):
    store = Store(tmp_path / "private")
    record = {"text": "café", "n": 1}
    key = store.put("cases", record)
    path = store.path("cases", key)
    stored = path.read_bytes().rstrip()

    def refuse(value):
        raise AssertionError("the record was serialised again")

    monkeypatch.setattr(improve_store, "digest", refuse)
    for ending in (b"\n", b"\r\n", b""):
        path.write_bytes(stored + ending)
        assert store.get("cases", key) == record


@pytest.mark.parametrize("change,error", [
    (lambda raw: json.dumps(json.loads(raw), indent=2).encode(), None),
    (lambda raw: raw.replace(b"1", b"2"), "changed"),
    (lambda raw: raw[:-1] + b"X", "invalid"),
    (lambda raw: raw.rstrip()[:-1], "invalid"),
    (lambda raw: b"\xef\xbb\xbf" + raw, "invalid"),
    (lambda raw: raw.replace(b"text", b"t\xffxt"), "invalid"),
    (lambda raw: raw.decode().encode("utf-16"), "invalid"),
    (lambda raw: b"", "invalid"),
    (lambda raw: b"[]\n", "changed"),
], ids=["reformatted", "value", "last-byte", "cut", "bom", "bad-utf8", "utf16", "empty", "list"])
def test_an_edited_record_opens_only_when_its_content_is_equal(tmp_path, change, error):
    store = Store(tmp_path / "private")
    record = {"text": "same", "n": 1}
    key = store.put("cases", record)
    path = store.path("cases", key)
    path.write_bytes(change(path.read_bytes()))
    if error is None:
        assert store.get("cases", key) == record
    else:
        with pytest.raises(AutError, match=error):
            store.get("cases", key)


def test_records_are_kept_only_inside_a_reading_once_block(tmp_path):
    store = Store(tmp_path / "private")
    case, session = store.put("cases", {"n": 1}), store.put("sessions", {"agent": "codex"})
    assert store.get("cases", case) is not store.get("cases", case)
    with pytest.raises(AutError, match="changed"), store.reading_once():
        assert store.get("cases", case) is store.get("cases", case)
        added = store.put("cases", {"n": 2})
        assert added in store.keys("cases") and store.get("cases", added) == {"n": 2}
        assert store.get("sessions", session) == {"agent": "codex"}
        for kind, key in (("cases", case), ("sessions", session)):
            store.path(kind, key).write_text("{}")
        assert store.get("cases", case) == {"n": 1}
        with pytest.raises(AutError, match="changed"):
            store.put("cases", {"n": 1})        # a write checks the file, not the kept record
        store.get("sessions", session)          # large records are never kept
    with pytest.raises(AutError, match="changed"):
        store.get("cases", case)
