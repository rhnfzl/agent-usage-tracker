---
name: verify-episode-readiness
description: Check whether label progress waits for a successful episode rebuild that covers the scan.
---

# Verify episode readiness

A label job must wait for a rebuild that includes the scan before it advances the saved label date.
Advancing early skips a day permanently.

Run `./scripts/local-ci.sh check` (needs local Docker and `psql`). The `sink-sql` CI job runs the same SQL tests.

These tests in `tests/pipeline/test_sink_sql.py` pin the rule:

- `test_episode_watermark_matches_every_bounded_schedule`: the readiness query against a bounded model of scan, rebuild, and abort schedules.
- `test_label_cli_waits_for_a_rebuild_to_cover_the_scan`: the installed CLI against TimescaleDB.
- `test_refresh_receipt_spans_the_episode_rebuild`: the shipped refresh's receipt interval.
- `test_mutated_rebuild_cutoff_fails_the_model` and `test_mutated_receipt_start_fails_the_refresh_interval`: the two known defects, applied as mutations. Each must fail its check.

Code under test: `Source.episodes_ready` in `src/agent_usage_tracker/label/tasks.py`; `_day_window` and `_Run.advance` in `src/agent_usage_tracker/label/run.py`; `src/agent_usage_tracker/sink_stack/sql/refresh.sql`; the transitions in `tests/pipeline/episode_readiness_model.py`.

The model covers committed receipts with distinct timestamps and one source, sampled between steps.
Concurrent reads, clock skew, and network delivery are out of scope. The other SQL readiness tests cover multiple sources and legacy sinks.

When a covered file changes, rerun the tests above and check the model's transitions against the code.
