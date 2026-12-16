"""Usage reports reuse parsed chunks of unchanged logs and give the same answer as a full parse."""

import csv
import io
import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, replace
from datetime import date

import pytest

from agent_usage_tracker import scan, summary
from agent_usage_tracker.collectors import REGISTRY, _util, codex, drain
from agent_usage_tracker.collectors.usage_cache import cache_path, usage_only, usage_reads
from agent_usage_tracker.event import ActivityEvent, EventSession, UsageEvent
from codex_pi_helpers import _meta
from test_codex_archive import _rollout, _zst, needs_zstd
from test_summary import write_summary_logs

SINCE, UNTIL = date(2026, 6, 15), date(2026, 6, 16)


@pytest.fixture(autouse=True)
def private_config(tmp_path, monkeypatch):
    monkeypatch.setenv("AUT_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.delenv("AUT_USAGE_CACHE", raising=False)


def settle(home, age=3600):
    when = time.time() - age
    for path in home.rglob("*.jsonl*"):
        os.utime(path, (when, when))


def report_and_export(cfg):
    out = io.StringIO()
    exported = scan.run_export(cfg, cfg.agents, out)
    return summary.build_summary(cfg, since=SINCE, until=UNTIL), exported, out.getvalue()


def uncached(cfg, monkeypatch):
    monkeypatch.setenv("AUT_USAGE_CACHE", "off")
    try:
        return report_and_export(cfg)
    finally:
        monkeypatch.delenv("AUT_USAGE_CACHE")


def no_log_reads(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("a cached chunk was read again")

    monkeypatch.setattr(_util, "read_new_lines", fail)


@pytest.mark.parametrize("max_lines", [50000, 1])
def test_settled_logs_are_answered_from_the_cache(tmp_path, monkeypatch, max_lines):
    monkeypatch.setattr(_util, "_MAX_LINES", max_lines)
    cfg = write_summary_logs(tmp_path)
    settle(tmp_path)
    expected = uncached(cfg, monkeypatch)
    assert not cache_path().exists()
    assert report_and_export(cfg) == expected
    assert cache_path().exists()
    if os.name != "nt":  # Windows has no POSIX modes
        assert cache_path().stat().st_mode & 0o777 == 0o600
    no_log_reads(monkeypatch)
    assert report_and_export(cfg) == expected


@needs_zstd
@pytest.mark.parametrize("max_lines", [50000, 2])
def test_settled_archives_are_not_decompressed_again(tmp_path, monkeypatch, max_lines):
    """Each report started zstd twice for every compressed Codex rollout: once for its rows, once
    for the client T3's quarantine needs."""
    monkeypatch.setattr(codex, "ARCHIVE_MAX_LINES", max_lines)
    cfg = replace(write_summary_logs(tmp_path), agents=("codex", "t3"),
                  t3_activity_since="2026-07-18T00:00:00Z")
    _zst(tmp_path, "cli", _rollout("from-cli"))
    mirror = _rollout("from-t3")
    _zst(tmp_path, "t3", [_meta("from-t3", source="vscode", originator="T3 Code"), *mirror[1:]])
    settle(tmp_path)
    expected = uncached(cfg, monkeypatch)
    rows = list(csv.DictReader(io.StringIO(expected[2])))
    assert [r["kind"] for r in rows].count("human") == 2        # the mirror's prompts are dropped
    assert [r["kind"] for r in rows].count("agent") == 4
    assert report_and_export(cfg) == expected
    real = codex._decompressed
    monkeypatch.setattr(codex, "_decompressed", lambda path: pytest.fail(f"{path} read again"))
    assert report_and_export(cfg) == expected
    monkeypatch.setattr(codex, "_decompressed", real)
    _zst(tmp_path, "cli", _rollout("from-cli", ("one more", "and more", "and again")))
    settle(tmp_path, age=1800)
    expected = uncached(cfg, monkeypatch)
    assert report_and_export(cfg) == expected                   # a replaced archive is read again
    assert len(expected[2].splitlines()) == len(rows) + 1 + 2


def test_a_changed_log_is_parsed_again(tmp_path, monkeypatch):
    cfg = write_summary_logs(tmp_path)
    settle(tmp_path)
    report_and_export(cfg)
    log = tmp_path / ".claude/projects/orchard/main.jsonl"
    record = {"type": "assistant", "uuid": "new", "requestId": "new", "timestamp":
              "2026-06-15T09:00:00Z", "cwd": "/example/orchard", "sessionId": "session",
              "message": {"id": "new", "model": "model-a",
                          "usage": {"input_tokens": 7, "output_tokens": 0}}}
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
    settle(tmp_path, age=1800)
    expected = uncached(cfg, monkeypatch)
    assert expected[0]["totals"]["tokens"]["total_tokens"] == 27
    assert report_and_export(cfg) == expected


def test_recently_written_logs_are_not_kept(tmp_path):
    cfg = write_summary_logs(tmp_path)
    report_and_export(cfg)
    assert not cache_path().exists()


def test_an_unreadable_cache_falls_back_to_parsing(tmp_path, monkeypatch, capsys):
    cfg = write_summary_logs(tmp_path)
    settle(tmp_path)
    expected = uncached(cfg, monkeypatch)
    cache_path().write_bytes(b"not a database")
    assert report_and_export(cfg) == expected
    assert "usage cache is unusable" in capsys.readouterr().err


def test_a_report_that_stops_early_keeps_its_chunks_and_locks_nobody_out(tmp_path):
    cfg = write_summary_logs(tmp_path)
    settle(tmp_path)
    with usage_reads():
        claude_rows(tmp_path, cfg)
        with closing(sqlite3.connect(cache_path(), timeout=0)) as other:     # the first is open
            assert other.execute("SELECT count(*) FROM chunk").fetchone()[0] > 0
            other.execute("DELETE FROM chunk")
            other.commit()


def test_cached_rows_keep_every_exported_column(tmp_path, monkeypatch):
    cfg = write_summary_logs(tmp_path)
    settle(tmp_path)
    report_and_export(cfg)
    no_log_reads(monkeypatch)
    out = io.StringIO()
    scan.run_export(cfg, cfg.agents, out)
    rows = list(csv.DictReader(io.StringIO(out.getvalue())))
    assert {r["agent"] for r in rows} == {"claude_code", "pi"}
    assert {r["model"] for r in rows} == {"model-a", "model-b"}


def test_usage_payload_is_every_field_but_the_session():
    row = UsageEvent("id", "2026-06-15T10:00:00Z", "codex", "model-a", "openai", "agent", 1, 2, 3,
                     4, None, 10, 0.5, "orchard", "machine",
                     EventSession("session", None, "interactive", "turn"))
    expected = asdict(row)
    del expected["session"]
    assert list(row.to_dict().items()) == list(expected.items())


def claude_rows(home, cfg):
    rows = []
    for batches in drain(REGISTRY["claude_code"].collect, cfg, {}, "claude_code"):
        for events, advance in batches:
            rows.extend(events)
            advance()
    return rows


def test_usage_only_reads_skip_activity_but_keep_usage_rows(tmp_path):
    cfg = write_summary_logs(tmp_path)
    log = tmp_path / ".claude/projects/orchard/work.jsonl"
    base = {"cwd": "/example/orchard", "sessionId": "work", "entrypoint": "cli"}
    records = [
        dict(base, type="user", uuid="u1", promptId="p1", timestamp="2026-06-15T08:00:00Z",
             message={"role": "user", "content": "commit the change"}),
        dict(base, type="assistant", uuid="a1", requestId="r1", timestamp="2026-06-15T08:00:05Z",
             message={"id": "m1", "model": "model-a", "usage": {"input_tokens": 4, "output_tokens": 1},
                      "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                   "input": {"command": "git commit -m change"}}]}),
        dict(base, type="system", subtype="turn_duration", uuid="s1", durationMs=5000,
             timestamp="2026-06-15T08:00:10Z"),
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    full = claude_rows(tmp_path, cfg)
    assert not usage_only()
    with usage_reads():
        assert usage_only()
        reduced = claude_rows(tmp_path, cfg)

    def usage(rows):
        return [asdict(r) for r in rows if isinstance(r, UsageEvent)]

    assert usage(reduced) == usage(full)
    assert any(isinstance(r, ActivityEvent) and r.kind == "turn" for r in full)
    assert not any(isinstance(r, ActivityEvent) and r.kind == "turn" for r in reduced)
