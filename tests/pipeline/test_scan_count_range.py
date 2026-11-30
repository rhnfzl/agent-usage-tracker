"""A token count the sink cannot store (Postgres bigint) must not travel with its batch.

One such row makes every INSERT of its batch fail, the watermark never passes it, and the collector
is wedged for good. The scan drops the row, counts it, and moves on.
"""

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest

from agent_usage_tracker import scan
from agent_usage_tracker.collectors import _util
from agent_usage_tracker.event import UsageEvent

INT64 = 2**63 - 1


def usage(event_id, **counts):
    return UsageEvent(event_id=event_id, ts="2026-11-30T10:00:00+00:00", agent="claude_code",
                      model="m", provider="anthropic", machine="m", **counts)


def run_pass(rows):
    sent, advanced = [], []
    run = scan._CollectorPass(scan._blank_agent_tally(), lambda batch: sent.extend(batch))
    run.take((rows, lambda: advanced.append(True)))
    run.flush()
    return run, sent, advanced


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens", "cache_read_tokens",
                                   "cache_write_tokens", "reasoning_tokens", "total_tokens"])
def test_a_count_above_int64_is_dropped_and_the_watermark_still_advances(field):
    good, bad = usage("good", input_tokens=5, total_tokens=5), usage("bad", total_tokens=1)
    setattr(bad, field, INT64 + 1)
    run, sent, advanced = run_pass([good, bad, usage("after", input_tokens=1, total_tokens=1)])
    assert [row.event_id for row in sent] == ["good", "after"]
    assert advanced == [True]
    assert run.diagnostics.snapshot()["skipped"] == {"malformed_records": 1}
    assert run.agg["events"] == 2 and run.agg["total"] == 6


def test_a_negative_count_is_dropped_too():
    run, sent, _ = run_pass([usage("neg", input_tokens=-1, total_tokens=-1)])
    assert sent == [] and run.agg["events"] == 0


def test_counts_at_the_int64_limit_are_kept():
    run, sent, _ = run_pass([usage("edge", input_tokens=INT64, total_tokens=INT64)])
    assert [row.event_id for row in sent] == ["edge"]


def test_the_csv_export_skips_rows_a_copy_load_would_reject(monkeypatch):
    rows = [usage("ok", input_tokens=1, total_tokens=1), usage("big", total_tokens=INT64 + 1)]
    monkeypatch.setattr(scan, "_one_shot_batches", lambda *args, **kw: iter([(rows, lambda: None)]))
    cfg = SimpleNamespace(agents=(), machine="m")
    monkeypatch.setattr(scan, "replace", lambda c, **kw: c)
    out = io.StringIO()
    written, skipped, _failed = scan.run_export(cfg, ["claude_code"], out)
    assert (written, skipped) == (1, 1)
    assert "big" not in out.getvalue()


def test_count_field_rejects_a_count_the_sink_cannot_store():
    assert _util.count_field({"n": INT64}, "n") == INT64
    for bad in (INT64 + 1, float(2**64), "9" * 30):
        with pytest.raises(ValueError):
            _util.count_field({"n": bad}, "n")
