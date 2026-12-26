"""Collector registry. Each collector exposes:

    collect(cfg, wm) -> Iterator[(events, advance_watermark)]

where each yield is (events for one source unit, a callback that advances that unit's
watermark). The runner pushes `events`, and only on a successful push calls the callback.
`wm` belongs to the collector: only its `describe` reads the keys, for `aut status`.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Generator, Iterator

from ..config import Config
from ..event import Batch, parse_ts
from . import activitywatch, claude_code, codex, cursor, cursor_api, cursor_cli, cursor_sdk, pi
from . import generic_sdk, t3
from ._util import FileSnapshot, describe_files, describe_full_scan, file_snapshot

# Each collect() pass reads at most _MAX_LINES (50k) new lines per file (see collectors/_util.py),
# so a consumer drains by re-running collect() until the watermark stops advancing. Bound the loop
# far above any real file so a misbehaving collector can't spin forever (50k lines/pass * this =
# an absurd ceiling, never hit in practice).
MAX_DRAIN_PASSES = 100_000

Collect = Callable[[Config, dict[str, Any]], Iterator[Batch]]
_USAGE_ONLY = frozenset({"usage"})      # no session or activity rows, see CONTRACT.md


@dataclass(frozen=True)
class Collector:
    collect: Collect
    describe: Callable[[Config, dict[str, Any]], str] = describe_files    # one line for `aut status`
    after_scan: Callable[[Config], object] | None = None        # never run by a dry run
    # What it can emit: a one-shot command is partial only if a collector it keeps rows from failed.
    rows: frozenset[str] = frozenset({"usage", "session", "activity"})


REGISTRY: dict[str, Collector] = {
    t3.NAME: Collector(t3.collect, t3.describe, rows=frozenset({"usage", "session", "activity"})),
    generic_sdk.NAME: Collector(generic_sdk.collect, generic_sdk.describe, rows=_USAGE_ONLY),
    claude_code.NAME: Collector(claude_code.collect),
    codex.NAME: Collector(codex.collect),
    cursor.NAME: Collector(cursor.collect, describe_full_scan, rows=_USAGE_ONLY),
    cursor_sdk.NAME: Collector(cursor_sdk.collect, describe_full_scan, rows=_USAGE_ONLY),
    cursor_api.NAME: Collector(cursor_api.collect, cursor_api.describe, rows=_USAGE_ONLY),
    cursor_cli.NAME: Collector(cursor_cli.collect, cursor_cli.describe),
    pi.NAME: Collector(pi.collect),
    activitywatch.NAME: Collector(activitywatch.collect, activitywatch.describe,
                                  activitywatch.purge, rows=frozenset({"time"})),
}


def _stamped(collect: Collect, cfg: Config, wm: dict[str, Any],
             snapshot: FileSnapshot, name: str) -> Generator[Batch, None, None]:
    linked = (name in t3.NATIVE_COLLECTORS and "t3" in cfg.agents
              and bool(cfg.t3_activity_since))
    read_at: datetime | None = None
    bindings: dict[tuple[str, str], list[t3.Binding]] = {}
    clients: set[tuple[str, str]] = set()

    def read_links() -> None:
        nonlocal read_at, bindings, clients
        read_at = datetime.now(timezone.utc)    # before the read: a run that starts meanwhile is newer
        bindings = t3.native_bindings(cfg)
        if name == codex.NAME:
            clients = t3.native_clients(cfg, wm)

    if linked and not snapshot.frozen:      # a later pass often has no rows, so it reads at its first
        read_links()
    with file_snapshot(snapshot):
        source = collect(cfg, wm)
    try:
        while True:
            try:
                with file_snapshot(snapshot):
                    events, advance_watermark = next(source)
            except StopIteration:
                return
            # A long native scan can reach app runs that started after its first snapshot.
            if linked and events and (read_at is None or any(
                    stamp and stamp.tzinfo and stamp >= read_at
                    for event in events if (stamp := parse_ts(event.ts)))):
                read_links()
            if bindings or clients:
                events = t3.canonicalize(list(events), bindings, clients,
                                         parse_ts(cfg.t3_activity_since))
            for e in events:
                e.machine = cfg.machine
            yield events, advance_watermark
    finally:
        with file_snapshot(snapshot):
            if close := getattr(source, "close", None):
                close()


def _seen(wm: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """What drain() compares to see that a pass changed wm. `files` can hold tens of MB, and a
    collector replaces its entries and never edits one in place, so a shallow copy shows every
    change. An _upgrade_state does edit entries, and it changes `state_v` with them."""
    files = wm.get("files")
    kept = dict(files) if isinstance(files, dict) else None
    rest = {k: v for k, v in wm.items() if k != "files" or kept is None}
    return kept, json.dumps(rest, sort_keys=True, default=str)


def drain(collect: Collect, cfg: Config, wm: dict[str, Any], name: str) -> Iterator[Iterator[Batch]]:
    """One iterator of batches per pass of collect() over wm, each row stamped with this machine,
    until a pass leaves wm unchanged. Native JSONL files stop at their first observed lengths;
    later files and writes wait until the next run. Full-scan collectors never mutate wm, so
    they settle after one pass. The consumer applies a pass's advances before asking for the next;
    what it does with a row (validate, dedup, send) is its own."""
    snapshot = FileSnapshot()
    before = _seen(wm)
    for _ in range(MAX_DRAIN_PASSES):
        batches = _stamped(collect, cfg, wm, snapshot, name)
        try:
            yield batches
        finally:
            batches.close()
            snapshot.restart_deferred()
        snapshot.frozen = True
        after = _seen(wm)
        if after == before:
            return
        before = after
    print(f"aut: warning: {name} hit the drain-pass cap ({MAX_DRAIN_PASSES}), so more rows remain "
          "unread: a scan continues from here next run; export and backfill would restart.",
          file=sys.stderr)


__all__ = ["REGISTRY", "Collect", "Collector", "drain"]
