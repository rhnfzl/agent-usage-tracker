"""Covered turn snapshots grow without changing identity or replacing a newer copy."""

import json
from dataclasses import asdict, replace

import pytest

from agent_usage_tracker import push
from fake_psycopg import _fake_psycopg
from test_sink import _act


class Cursor:
    def __init__(self, existing, can_update=True):
        self.existing = existing
        self.can_update = can_update
        self.privilege_checks = 0
        self.updates = []
        self.inserts = []
        self.locks = []
        self.statements = 0

    def execute(self, sql, params):
        self.statements += 1
        if not self.can_update and ("FOR UPDATE" in sql or sql.startswith("UPDATE")):
            raise AssertionError("INSERT+SELECT role cannot execute privileged SQL")
        if "advisory" in sql:
            self.locks.extend(params[0])
        elif "ANY(" in sql:
            self.read_ids = params[0]
        elif "has_column_privilege" in sql:
            self.privilege_checks += 1

    def fetchall(self):
        # One stored history, given as (ts, agent, kind, machine, attrs), under the first id read.
        return [(self.read_ids[0], ts, agent, kind, attrs)
                for ts, agent, kind, _machine, attrs in self.existing]

    def fetchone(self):
        return (self.can_update,)

    def executemany(self, sql, params):
        self.statements += 1
        if sql.startswith("UPDATE"):
            if not self.can_update:
                raise AssertionError("INSERT+SELECT role cannot execute privileged SQL")
            self.updates.extend((sql, row) for row in params)
        else:
            self.inserts.extend(params)


@pytest.mark.parametrize("old_sources,new_sources,old_calls,new_calls,allowed", [
    (["a"], ["a", "b"], 1, 2, True),
    (["a", "b"], ["a"], 2, 1, False),
    (["a"], ["b"], 1, 2, False),
    (["a", "b"], ["a", "b"], 2, 1, False),
    (None, ["a", "b"], 1, 2, True),
    (None, ["a"], 2, 1, False),
])
def test_snapshot_coverage_gates_updates(old_sources, new_sources, old_calls, new_calls, allowed):
    attrs = {"tool_calls": old_calls, "tool_errors": 0}
    if old_sources is not None:
        attrs["revision_sources"] = old_sources
    cur = Cursor([("legacy-end-ts", "fake", "turn", "test", attrs)])
    row = replace(_act(), kind="turn", attrs={"tool_calls": new_calls, "tool_errors": 0,
                                               "revision_sources": new_sources})
    push._write_activities(cur, [asdict(row)])
    assert bool(cur.updates) == allowed
    assert not cur.inserts
    assert len(cur.locks) == 1
    if allowed:
        assert "legacy-end-ts" in cur.updates[0][1]
        assert json.loads(cur.updates[0][1][0]) == row.attrs


GROWN = {"tool_calls": 4, "tool_errors": 1, "by_tool": {"bash": 3, "read": 1},
         "max_identical_run": 3, "retry_flag": True, "runaway_flag": False,
         "message_count": 9, "hook_blocks": 2, "revision_sources": ["a", "b"]}


@pytest.mark.parametrize("change,allowed", [
    ({}, True),                                                    # identical: nothing to refuse
    ({"tool_calls": 5, "by_tool": {"bash": 4, "read": 1}}, True),  # a later, larger snapshot
    ({"message_count": 3}, False),                                 # fewer messages
    ({"hook_blocks": 0}, False),
    ({"max_identical_run": 1, "retry_flag": False}, False),        # a shorter longest run
    ({"retry_flag": False}, False),                                # a flag only turns on
    ({"by_tool": {"bash": 3, "read": 0}}, False),                  # a tool count that shrank
    ({"by_tool": {"bash": 3}}, False),                             # a tool that vanished
    ({"by_tool": {"bash": 3, "read": 1, "edit": 1}}, True),        # a new tool
    ({"message_count": "9"}, False),                               # wrong type fails closed
    ({"by_tool": ["bash"]}, False),
    ({"by_tool": {"bash": 3, "read": -1}}, False),
])
def test_snapshot_coverage_requires_every_aggregate_to_hold(change, allowed):
    assert push._snapshot_covers(GROWN, {**GROWN, **change}) is allowed


def test_a_snapshot_that_adds_an_aggregate_the_old_one_lacked_is_covering():
    old = {"tool_calls": 2, "tool_errors": 0, "revision_sources": ["a"]}
    assert push._snapshot_covers(old, {**old, "message_count": 3, "by_tool": {"bash": 2}})


def test_same_sources_but_a_smaller_aggregate_never_replaces_the_stored_snapshot():
    cur = Cursor([("ts", "fake", "turn", "test", GROWN)])
    shorter = {**GROWN, "message_count": 2, "by_tool": {"bash": 3, "read": 1}}
    row = replace(_act(), kind="turn", attrs=shorter)
    push._write_activities(cur, [asdict(row)])
    assert not cur.updates and not cur.inserts


def test_snapshot_identity_collision_fails_closed():
    cur = Cursor([("ts", "another-agent", "turn", "test", {})])
    row = replace(_act(), kind="turn", attrs={"revision_sources": ["a"]})
    with pytest.raises(push.DeliveryError, match="identity"):
        push._write_activities(cur, [asdict(row)])


def _turn(event_id, calls, sources, **changes):
    return asdict(replace(_act(), event_id=event_id, kind="turn", attrs={
        "tool_calls": calls, "tool_errors": 0, "revision_sources": sources}, **changes))


def test_statements_do_not_grow_with_the_batch():
    """Each statement is a network round trip: the row-by-row loop made 1,500 of them here."""
    cur = Cursor([])
    push._write_activities(cur, [_turn(f"turn{i:03}", 1, ["a"]) for i in reversed(range(500))])
    assert cur.statements == 3                          # lock, read, insert
    assert cur.locks == [f"turn{i:03}" for i in range(500)]    # one order for every writer
    assert len(cur.inserts) == 500


def test_a_repeated_event_id_compares_with_the_row_before_it():
    cur = Cursor([])
    push._write_activities(cur, [_turn("t", 1, ["a"]), _turn("t", 3, ["a", "b"], ts="later"),
                                 _turn("t", 2, ["a", "b"])])
    assert [row[1] for row in cur.inserts] == [_act().ts]
    [(_, (attrs, event_id, ts))] = cur.updates
    assert (json.loads(attrs)["tool_calls"], event_id, ts) == (3, "t", _act().ts)


def test_every_stored_row_of_an_event_id_is_updated_and_checked():
    """Older Pi rows left one event_id under several timestamps."""
    old = {"tool_calls": 1, "tool_errors": 0, "revision_sources": ["a"]}
    grown = _turn("t", 2, ["a", "b"])
    rows = [("start-ts", "fake", "turn", "test", old), ("end-ts", "fake", "turn", "test", old)]
    cur = Cursor(rows)
    push._write_activities(cur, [grown])
    assert [params[1:] for _, params in cur.updates] == [("t", "start-ts"), ("t", "end-ts")]
    assert not cur.inserts
    other = ("other-ts", "another-agent", "turn", "test", old)
    for stored in ([other, rows[0]], [rows[0], other]):
        cur = Cursor(stored)
        with pytest.raises(push.DeliveryError, match="identity"):
            push._write_activities(cur, [grown])
        assert not cur.updates


def test_an_invalid_snapshot_stops_the_batch_before_any_write():
    cur = Cursor([])
    with pytest.raises(push.DeliveryError, match="revision source"):
        push._write_activities(cur, [_turn("a", 1, ["a"]), _turn("b", 1, [])])
    assert not cur.inserts and not cur.updates


def test_plain_activity_stays_insert_only():
    cur = Cursor([])
    push._write_activities(cur, [asdict(_act())])
    assert len(cur.inserts) == 1
    assert not cur.locks and not cur.updates


def test_copied_session_can_extend_a_snapshot_without_changing_its_machine():
    cur = Cursor([("ts", "fake", "turn", "old-machine", {
        "tool_calls": 1, "tool_errors": 0, "revision_sources": ["a"]})])
    row = replace(_act(), kind="turn", machine="new-machine", attrs={
        "tool_calls": 2, "tool_errors": 0, "revision_sources": ["a", "b"]})
    push._write_activities(cur, [asdict(row)])
    assert len(cur.updates) == 1
    assert "SET attrs=" in cur.updates[0][0]
    assert not cur.inserts


def test_insert_only_role_accepts_initial_snapshot_without_privilege_query():
    cur = Cursor([], can_update=False)
    row = replace(_act(), kind="turn", attrs={"revision_sources": ["a"]})
    assert push._write_activities(cur, [asdict(row)]) == []
    assert len(cur.inserts) == 1
    assert cur.privilege_checks == 0


def test_missing_update_privilege_defers_then_replays_without_starving_other_rows(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AUT_STATE", str(tmp_path / "state.json"))
    cur = Cursor([("legacy-end-ts", "fake", "turn", "test",
                   {"tool_calls": 1, "revision_sources": ["a"]})], can_update=False)

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def cursor(self):
            class Context:
                def __enter__(self):
                    return cur

                def __exit__(self, *args):
                    pass
            return Context()

        def commit(self):
            pass

    monkeypatch.setattr(push, "connect", lambda *args: Connection())
    full = replace(_act(), kind="turn", attrs={"tool_calls": 2,
                                               "revision_sources": ["a", "b"]})
    push.send_activity_rows("postgresql://x", [full, replace(_act(), event_id="ordinary")])
    assert push.outbox_status() == {"activity": 1}
    assert not cur.updates
    assert len(cur.inserts) == 1
    assert "UPDATE(attrs)" in capsys.readouterr().err
    # A blocked row at the front must not prevent later batches from reaching the sink.
    push._queue_rest([replace(_act(), event_id=f"later{i}") for i in range(501)])
    from test_sink import _cfg
    assert push.replay_outbox(_cfg(webhook=None)) == 501
    assert push.outbox_status() == {"activity": 1}
    assert len(cur.inserts) == 502
    cur.can_update = True
    assert push.replay_outbox(_cfg(webhook=None)) == 1
    assert push.outbox_status() == {}
    assert len(cur.updates) == 1


def test_deferral_storage_failure_never_acknowledges_snapshot(monkeypatch):
    row = replace(_act(), kind="turn", attrs={"revision_sources": ["a"]})
    monkeypatch.setattr(push, "_write_activities", lambda cur, rows: rows)

    def fail(batch):
        raise push.DeliveryError("outbox storage failure")

    monkeypatch.setattr(push, "_queue_rest", fail)
    log = []
    with _fake_psycopg(log), pytest.raises(push.DeliveryError, match="storage failure"):
        push.send_activity_rows("postgresql://x", [row])
    assert log[-1] == "commit"
