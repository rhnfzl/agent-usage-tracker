"""`aut evidence capture --session ID` saves the main sessions a caller names, of any age."""

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone

import pytest

from agent_usage_tracker.cli import main
from agent_usage_tracker.improve import store as module
from agent_usage_tracker.improve.evidence import read_session
from agent_usage_tracker.improve.store import Store

OLD, OTHER, HELPER, APP, LIVE = (f"0000000{n}-1111-7222-8333-444444444444" for n in range(5))
needs_zstd = pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is not installed")


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("AUT_SESSION_OBSERVABILITY_URL", raising=False)
    monkeypatch.setattr(module.t3, "snapshots", lambda *a, **kw: pytest.fail("T3 has its own ids"))
    return home


def claude(home, session, text="hello", *, entrypoint="cli", completed_at=1_000_000_000):
    path = home / ".claude" / "projects" / "demo" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "timestamp": "2001-09-09T01:00:00Z", "type": "user", "sessionId": session, "uuid": "u",
        "entrypoint": entrypoint, "cwd": "/work", "message": {"role": "user", "content": text}}) + "\n")
    if completed_at:
        os.utime(path, (completed_at, completed_at))


def codex(home, session, text="hello", *, source="cli", padding=0):
    path = home / ".codex/sessions/2001/09/09" / f"rollout-2001-09-09T01-00-00-{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [("session_meta", {"id": session, "cwd": "/work", "source": source}),
            *[("padding", {"text": "x" * 500})] * padding,
            ("event_msg", {"type": "user_message", "message": text}),
            ("event_msg", {"type": "task_complete", "turn_id": "turn"})]
    path.write_text("".join(json.dumps({"type": kind, "timestamp": "2001-09-09T01:00:00Z",
                                        "payload": payload}) + "\n" for kind, payload in rows))
    os.utime(path, (1_000_000_000, 1_000_000_000))
    return path


def compress(path, *, keep=False):
    archive = path.with_name(path.name + ".zst")
    subprocess.run(["zstd", "-q", *([] if keep else ["--rm"]), "-o", str(archive), str(path)], check=True)
    os.utime(archive, (1_000_000_000, 1_000_000_000))
    return archive


def capture(capsys, tmp_path, *sessions, code=0):
    root = tmp_path / "private"
    args = [part for session in sessions for part in ("--session", session)]
    assert main(["evidence", "--root", str(root), "capture", *args]) == code
    out = capsys.readouterr()
    if code:
        return out.err
    report = json.loads(out.out)
    store = Store(root, read_only=True)
    audit = store.get("audits", report["audit_id"])
    return report, audit, [store.get("sessions", key) for key in audit["session_ids"]]


def test_saves_only_the_named_sessions_whatever_their_age(home, tmp_path, capsys):
    claude(home, OLD)
    claude(home, OTHER)
    report, audit, saved = capture(capsys, tmp_path, OLD)
    assert [row["session_id"] for row in saved] == [OLD]
    assert "not_saved" not in report
    assert audit["source_policy"]["session_ids"] == [OLD]
    assert "days" not in audit["source_policy"]     # never reused as the scheduled recent sample


def test_accepts_an_id_with_the_prefix_another_tool_prints(home, tmp_path, capsys):
    claude(home, OLD)
    _, _, saved = capture(capsys, tmp_path, f"2001-09-09T01-00-00-000Z_{OLD.upper()}")
    assert [row["session_id"] for row in saved] == [OLD]


def test_says_why_a_named_session_is_not_saved(home, tmp_path, capsys):
    claude(home, OLD)
    claude(home, LIVE, completed_at=None)
    codex(home, HELPER, source={"subagent": {"thread_spawn": {}}})
    report, _, saved = capture(capsys, tmp_path, OLD, LIVE, HELPER, OTHER, "agent-a22bf7b23bb2075bd")
    assert [row["session_id"] for row in saved] == [OLD]
    reasons = report["not_saved"]
    assert set(reasons) == {LIVE, HELPER, OTHER, "agent-a22bf7b23bb2075bd"}
    assert "still active" in reasons[LIVE]
    assert "sub-agent" in reasons[HELPER] and "sub-agent" in reasons["agent-a22bf7b23bb2075bd"]
    assert "no log" in reasons[OTHER]


def test_fails_with_the_reason_when_nothing_was_saved(home, tmp_path, capsys):
    assert "no log" in capture(capsys, tmp_path, OLD, code=1)
    assert not Store(tmp_path / "private").keys("audits")


def test_a_named_session_that_an_app_started_is_saved(home, tmp_path, capsys):
    claude(home, APP, entrypoint="sdk-ts")
    _, _, saved = capture(capsys, tmp_path, APP)
    assert [row["origin"] for row in saved] == ["automated"]


def test_a_copy_imported_from_another_agent_points_to_the_original(home, tmp_path, capsys, monkeypatch):
    codex(home, OLD)
    monkeypatch.setattr(module.codex, "imported_until", lambda _: {OLD: datetime.now(timezone.utc)})
    assert "imported from another agent" in capture(capsys, tmp_path, OLD, code=1)


def test_named_sessions_stay_local_when_a_receiver_is_configured(home, tmp_path, capsys, monkeypatch):
    from agent_usage_tracker.improve import session_observability

    claude(home, OLD)
    monkeypatch.setenv("AUT_SESSION_OBSERVABILITY_URL", "https://receiver.example.test")
    monkeypatch.setattr(session_observability, "publish", lambda *a: pytest.fail("sent a named session"))
    report, _, _ = capture(capsys, tmp_path, OLD)
    assert "observability" not in report


def test_two_spellings_of_one_id_name_one_session(home, tmp_path, capsys):
    claude(home, OLD)
    report, _, saved = capture(capsys, tmp_path, OLD, f"export_{OLD}")
    assert len(saved) == 1 and "not_saved" not in report


def test_a_sub_agent_stays_one_after_an_automation_prompt(home, tmp_path, capsys):
    prompt = "Automation: nightly\nAutomation ID: nightly\n"
    assert module.codex.is_scheduled_automation(prompt)
    codex(home, HELPER, prompt, source={"subagent": {"thread_spawn": {}}})
    assert "sub-agent" in capture(capsys, tmp_path, HELPER, code=1)


def test_a_project_and_named_sessions_do_not_mix(home, tmp_path):
    with pytest.raises(module.AutError, match="not both"):
        module.audit(Store(tmp_path / "private"), home, project=tmp_path, session_ids=[OLD])


@needs_zstd
def test_reads_a_compressed_codex_log(home, tmp_path, capsys):
    compress(codex(home, OLD, "find me"))
    _, _, saved = capture(capsys, tmp_path, OLD)
    assert [event["text"] for event in saved[0]["events"] if event["kind"] == "prompt"] == ["find me"]


@needs_zstd
def test_a_log_kept_in_both_forms_is_saved_once(home, tmp_path, capsys):
    compress(codex(home, OLD), keep=True)
    report, _, saved = capture(capsys, tmp_path, OLD)
    assert len(saved) == 1 and "not_saved" not in report


@needs_zstd
@pytest.mark.parametrize("limit", [2048, 1 << 20])
def test_a_compressed_log_reads_like_its_plain_copy(home, limit):
    plain = codex(home, OLD, padding=20)
    archive = compress(plain, keep=True)
    rows = [read_session(path, "codex", max_bytes=limit, recent=True) for path in (plain, archive)]
    for row in rows:
        del row["source"]["path"]
    assert rows[0] == rows[1]
    assert bool(rows[0]["coverage"].get("prefix_omitted")) == (limit == 2048)


def test_a_damaged_archive_is_reported(home, tmp_path, capsys):
    path = codex(home, OLD)
    path.rename(path.with_name(path.name + ".zst"))
    assert "could not be read" in capture(capsys, tmp_path, OLD, code=1)
