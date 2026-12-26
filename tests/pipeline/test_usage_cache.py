"""Usage reports reuse parsed chunks of unchanged logs and give the same answer as a full parse."""

import csv
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path

import pytest

from agent_usage_tracker import scan, summary
from agent_usage_tracker.collectors import REGISTRY, _util, codex, drain, usage_cache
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


def test_only_code_a_collector_uses_changes_its_cache_key(tmp_path, monkeypatch):
    """Every aut update used to empty the cache, also one that only changed the backup command."""
    root = tmp_path / "agent_usage_tracker"
    shutil.copytree(Path(scan.__file__).parent, root, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(usage_cache, "__file__", str(root / "collectors" / "usage_cache.py"))

    def changed(module):
        before = {c: usage_cache._code_version.__wrapped__(c) for c in ("claude_code", "codex")}
        with (root / module).open("a", encoding="utf-8") as fh:
            fh.write("\nCHANGED = True\n")
        return {c for c, old in before.items() if usage_cache._code_version.__wrapped__(c) != old}

    assert changed("backup.py") == changed("summary.py") == changed("collectors/pi.py") == set()
    assert changed("collectors/codex.py") == {"codex"}
    assert changed("collectors/claude_code_activity.py") == {"claude_code"}
    for shared in ("event.py", "state.py", "repo_keys.py", "collectors/_util.py",
                   "collectors/usage_cache.py"):
        assert changed(shared) == {"claude_code", "codex"}, shared


def more_claude_logs(home, count):
    source = home / ".claude/projects/orchard/main.jsonl"
    for i in range(count):
        text = source.read_text(encoding="utf-8").replace('"uuid": "', f'"uuid": "{i}-')
        source.with_name(f"more-{i}.jsonl").write_text(text, encoding="utf-8")


def test_many_missing_chunks_are_read_by_several_processes(tmp_path, monkeypatch):
    cfg = replace(write_summary_logs(tmp_path), agents=("claude_code",))
    more_claude_logs(tmp_path, 12)
    settle(tmp_path)
    expected = uncached(cfg, monkeypatch)
    monkeypatch.setattr(usage_cache, "READ_AHEAD_AFTER", 1)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    real, read_here = _util.read_new_lines, []

    def count_reads(path, *args, **kwargs):
        read_here.append(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(_util, "read_new_lines", count_reads)
    assert report_and_export(cfg) == expected
    assert len(read_here) == 1          # the other processes read the rest


def test_a_failed_read_ahead_leaves_the_report_complete(tmp_path, monkeypatch, capsys):
    cfg = replace(write_summary_logs(tmp_path), agents=("claude_code",))
    more_claude_logs(tmp_path, 3)
    settle(tmp_path)
    expected = uncached(cfg, monkeypatch)
    monkeypatch.setattr(usage_cache, "READ_AHEAD_AFTER", 1)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)

    def no_processes(*args, **kwargs):
        raise OSError("no processes left")

    monkeypatch.setattr(scan, "ProcessPoolExecutor", no_processes)
    assert report_and_export(cfg) == expected
    assert "reading logs in parallel failed (OSError)" in capsys.readouterr().err


def run_script(tmp_path, body, **kwargs):
    """A script that reads ahead with two workers. Each worker runs the script's top level again."""
    script = tmp_path / "script.py"
    script.write_text("import os, time\nfrom agent_usage_tracker import scan\n"
                      "os.cpu_count = lambda: 2\n" + body, encoding="utf-8")
    return subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True, **kwargs)


def test_a_script_without_a_main_guard_does_not_run_again_in_every_worker(tmp_path, monkeypatch):
    """Python stops such a worker with an error. Hiding that error let every worker do all the work."""
    cfg = replace(write_summary_logs(tmp_path), agents=("claude_code",))
    more_claude_logs(tmp_path, 3)
    settle(tmp_path)
    monkeypatch.setenv("AUT_USAGE_CACHE", "off")
    written = scan.run_export(cfg, cfg.agents, io.StringIO())[0]
    done = run_script(tmp_path, f"""
import io
from pathlib import Path
from agent_usage_tracker.collectors import usage_cache
from agent_usage_tracker.config import Config
usage_cache.READ_AHEAD_AFTER = 3        # so a worker finds fewer missing chunks than that
cfg = Config(home=Path({str(tmp_path)!r}), webhook_url=None, webhook_secret=None, pg_dsn=None,
             agents=("claude_code",), machine="m")
print("report", scan.run_export(cfg, cfg.agents, io.StringIO())[0], flush=True)
""", stderr=subprocess.PIPE, env={**os.environ, "CLAUDE_CONFIG_DIR": str(tmp_path / ".claude"),
                                  "AUT_USAGE_CACHE": str(tmp_path / "usage.sqlite3")})
    out, err = done.communicate(timeout=60)
    assert out.split() == ["report", str(written)], err
    assert "needs an `if __name__" in err and "continuing with one process" in err


@pytest.mark.skipif(os.name == "nt", reason="waits for the workers to close an inherited stdout")
def test_read_ahead_workers_yield_the_cpu_and_end_with_a_killed_report(tmp_path):
    report = run_script(tmp_path, """
def busy(*args):
    print("worker", os.nice(0), flush=True)
    time.sleep(40)
    os._exit(1)                 # so that a failed test leaves nothing behind
scan._read_shard = busy
if __name__ == "__main__":
    scan.read_ahead("claude_code", None)
""")
    assert report.stdout is not None
    started = [report.stdout.readline().split() for _ in range(2)]
    report.kill()
    assert started == [["worker", str(min(os.nice(0) + 10, 19))]] * 2
    report.communicate(timeout=20)      # stdout closes when the last worker has ended


@needs_zstd
def test_shards_cover_every_log_once(tmp_path):
    cfg = replace(write_summary_logs(tmp_path), agents=("codex",))
    for i in range(6):
        _zst(tmp_path, f"a{i}", _rollout(f"session-{i}"))

    def ids(shard=None):
        with usage_reads(shard=shard):
            return sorted(row.event_id for batches in drain(REGISTRY["codex"].collect, cfg, {}, "codex")
                          for rows, advance in batches for row in (advance(), *rows)[1:])

    assert ids() and sorted(ids((0, 3)) + ids((1, 3)) + ids((2, 3))) == ids()


@needs_zstd
@pytest.mark.parametrize("meta_first", [True, False])
def test_parsing_an_archive_also_answers_who_wrote_it(tmp_path, monkeypatch, meta_first):
    """A first report opened every archive twice: T3's quarantine asked for its client again."""
    cfg = replace(write_summary_logs(tmp_path), agents=("codex",))
    meta, records = _meta("mirror", source="vscode", originator="T3 Code"), _rollout("mirror")[1:]
    path = str(_zst(tmp_path, "mirror", [meta, *records] if meta_first
                    else [records[0], meta, *records[1:]]))
    settle(tmp_path)
    expected = codex.rollout_client(path)
    assert expected.get("originator") == ("T3 Code" if meta_first else None)
    with usage_reads(shard=(0, 1)):
        for batches in drain(REGISTRY["codex"].collect, cfg, {}, "codex"):
            for _rows, advance in batches:
                advance()
        monkeypatch.setattr(codex, "_decompressed", lambda path: pytest.fail(f"{path} read again"))
        assert codex.rollout_client(path) == expected
