"""The sink layer's SQL, run against a real Postgres. Skipped unless AUT_TEST_PG_DSN is set.

Run: `AUT_TEST_PG_DSN=postgresql://postgres:pw@127.0.0.1:5432/scratch pytest tests/pipeline/test_sink_sql.py`
(one literal IP address and port, no PG* variables set). The DSN must be a
superuser on a scratch database of a TimescaleDB server, with `psql` on PATH: the fixture applies
the shipped schema (sink_stack/apply.sh, the same script `docker compose up` runs), and refuses to
touch a database that already has an `agents` schema. It creates the agents_writer and agents_ro
roles on that server if they are missing, and drops the ones it created at the end.
"""

from __future__ import annotations

import ipaddress
import json
import os
import random
import shutil
import subprocess  # nosec B404 # fixed argv, the shipped apply script
import sysconfig
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st

import agent_usage_tracker
from agent_usage_tracker import (episode_store, git_days, improve_publish, inspector, outcomes,
                                 pricing, push, summary)
from agent_usage_tracker.config import DEFAULT_LEDGER_TZ, AutError, Config
from agent_usage_tracker.event import (ActivityEvent, EventSession, TimeInterval,
                                       UsageEvent)
from agent_usage_tracker.label import run as label_run
from agent_usage_tracker.label import tasks as label_tasks
from agent_usage_tracker.label.context import AGENTS as CONTEXT_AGENTS
from agent_usage_tracker.label.tasks import Source
from agent_usage_tracker.sink import check_ledger_zone, connect, write_many
from episode_readiness_model import Step, expected_watermarks, schedules
from price_fixture import (CATALOG, LEGACY_RATES, PRICE_DAY, PRICE_MODEL,
                           legacy_price_rows, price_config, price_rows)

DSN = os.environ.get("AUT_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AUT_TEST_PG_DSN is not set")

SINK_STACK = Path(agent_usage_tracker.__file__).parent / "sink_stack"

T0 = datetime(2026, 6, 15, 12, tzinfo=timezone.utc)
DAY = T0.astimezone().date().isoformat()
EPISODE = uuid.UUID("0f0f0f0f-0000-4000-8000-000000000001")


def _psql_env(dsn: str) -> dict[str, str]:
    """The environment that sends psql to exactly the server and database the scratch check reads.

    Checked before the first connection: anything libpq could resolve differently for psycopg and
    for psql (an inherited PG* variable, an unknown key, a second host to fail over to) stops here.
    """
    from psycopg.conninfo import conninfo_to_dict
    if not shutil.which("psql"):
        pytest.fail("AUT_TEST_PG_DSN is set but psql is not on PATH: the schema is applied with psql")
    if inherited := sorted(k for k in os.environ if k.startswith("PG")):
        pytest.fail(f"unset {inherited}: put the whole connection in AUT_TEST_PG_DSN")
    info = conninfo_to_dict(dsn)
    names = {"host": "PGHOST", "port": "PGPORT", "user": "PGUSER", "password": "PGPASSWORD",
             "dbname": "PGDATABASE", "sslmode": "PGSSLMODE"}
    if unknown := sorted(set(info) - set(names)):
        pytest.fail(f"AUT_TEST_PG_DSN uses {unknown}: the test passes only {sorted(names)} to psql")
    # A hostname can resolve to several servers, and a missing host or port falls back to client
    # build defaults, so both clients could reach different servers: one literal endpoint only.
    host, port = str(info.get("host", "")), str(info.get("port", ""))
    try:
        literal = host.startswith("/") or bool(ipaddress.ip_address(host))
    except ValueError:
        literal = False
    if not literal or "," in host or not port.isdigit():
        pytest.fail("AUT_TEST_PG_DSN must name one IP address (or socket directory) and one port, "
                    "for example postgresql://postgres:pw@127.0.0.1:5432/scratch")
    # No role passwords: apply.sh then leaves existing roles alone, so a test against a server
    # that also holds a real sink cannot lock its collectors and Grafana out.
    env = {k: v for k, v in os.environ.items() if k not in ("AUT_WRITER_PASSWORD", "AUT_RO_PASSWORD")}
    return env | {names[k]: str(v) for k, v in info.items()} | {"AUT_TZ": DEFAULT_LEDGER_TZ}


@pytest.fixture(scope="module")
def dsn():
    env = _psql_env(DSN)
    with connect(DSN) as conn:
        if conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = 'agents'").fetchone():
            pytest.fail("AUT_TEST_PG_DSN already has an agents schema: use a scratch database")
        roles = ("agents_writer", "agents_ro")
        had = {r for (r,) in conn.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)",
                                          (list(roles),))}
    try:
        run = subprocess.run(["sh", str(SINK_STACK / "apply.sh")], env=env, capture_output=True,
                             text=True, check=False)  # nosec B603 B607
        assert run.returncode == 0, run.stderr[-4000:]
        yield DSN
    finally:
        with connect(DSN) as conn:
            conn.execute("DROP SCHEMA IF EXISTS agents CASCADE")
            for role in (r for r in roles if r not in had):  # roles are server-wide: drop ours only
                if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                    conn.execute(f'DROP OWNED BY "{role}"')
                    conn.execute(f'DROP ROLE "{role}"')
            conn.commit()


def test_the_sink_records_its_zone_and_a_collector_in_another_zone_stops(dsn):
    check_ledger_zone(dsn, DEFAULT_LEDGER_TZ)
    with pytest.raises(AutError, match="set ledger_timezone"):
        check_ledger_zone(dsn, "Pacific/Auckland")


def test_agents_ro_reads_hours_in_the_sink_zone(dsn):
    with connect(dsn) as conn:
        # per database: a test database must not change the zone of a real sink on the server
        assert conn.execute("SELECT setconfig FROM pg_db_role_setting s JOIN pg_roles r "
                            "ON r.oid = s.setrole JOIN pg_database d ON d.oid = s.setdatabase "
                            "WHERE r.rolname = 'agents_ro' AND d.datname = current_database()"
                            ).fetchone()[0] == [f"TimeZone={DEFAULT_LEDGER_TZ}"]


def _rows(dsn: str, table: str) -> int:
    with connect(dsn) as conn:
        return conn.execute(f"SELECT count(*) FROM agents.{table}").fetchone()[0]


def _activity(eid: str, kind: str, session: str = "s1", **attrs) -> ActivityEvent:
    return ActivityEvent(event_id=eid, ts=T0.isoformat(), agent="claude_code", kind=kind,
                         session_id=session, turn_id=None, attrs=attrs, machine="t")


def test_covered_snapshots_update_legacy_rows_without_duplicate_timestamps(dsn):
    from dataclasses import replace
    legacy = replace(_activity("legacy-pi-turn", "turn", tool_calls=1, tool_errors=0), agent="pi")
    push.send_activity_rows(dsn, [legacy])
    corrected = replace(legacy, ts=(T0 - timedelta(minutes=1)).isoformat(),
                        attrs={"tool_calls": 2, "tool_errors": 1,
                               "revision_sources": ["a", "b"]})
    push.send_activity_rows(dsn, [corrected])
    stale = replace(corrected, attrs={"tool_calls": 1, "tool_errors": 0,
                                     "revision_sources": ["a"]})
    push.send_activity_rows(dsn, [stale, corrected])
    with connect(dsn) as conn:
        rows = conn.execute("SELECT ts, attrs FROM agents.activity_event WHERE event_id=%s",
                            (legacy.event_id,)).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == T0
    assert rows[0][1] == corrected.attrs


def _snapshot(eid: str, calls: int) -> ActivityEvent:
    return _activity(eid, "turn", tool_calls=calls, tool_errors=0,
                     revision_sources=[f"s{i:02}" for i in range(calls)])


def _calls(dsn: str, prefix: str) -> list[tuple[str, int]]:
    with connect(dsn) as conn:
        return conn.execute("SELECT event_id, (attrs->>'tool_calls')::int FROM agents.activity_event "
                            "WHERE starts_with(event_id, %s) ORDER BY 1", (prefix,)).fetchall()


def test_a_repeated_snapshot_in_one_batch_is_one_row_with_the_largest_copy(dsn):
    from dataclasses import replace
    later = replace(_snapshot("dup-turn", 3), ts=(T0 + timedelta(minutes=1)).isoformat())
    push.send_activity_rows(dsn, [_snapshot("dup-turn", 1), later, _snapshot("dup-turn", 2)])
    assert _calls(dsn, "dup-turn") == [("dup-turn", 3)]


def test_a_writer_that_waited_for_the_lock_sees_what_the_other_one_committed(dsn):
    """Lock and read must stay two statements: one statement would read from before the wait."""
    with ThreadPoolExecutor(1) as pool, connect(dsn) as first, connect(dsn) as watch:
        with first.cursor() as cur:
            push._write_activities(cur, [asdict(_snapshot("wait-turn", 1))])
        second = pool.submit(push.send_activity_rows, dsn, [_snapshot("wait-turn", 2)])
        try:
            deadline = time.monotonic() + 30
            while not watch.execute("SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                                    "AND NOT granted").fetchone():
                assert not second.done() and time.monotonic() < deadline
                time.sleep(0.01)
        finally:
            first.commit()                  # also frees the second writer when the wait fails
        second.result(timeout=30)
    assert _calls(dsn, "wait-turn") == [("wait-turn", 2)]


def test_concurrent_snapshot_writers_keep_the_largest_copy_of_every_turn(dsn):
    """Batches name the same turns in different orders: no deadlock, no lost or repeated row."""
    def write(writer: int) -> None:
        for calls in range(1 + writer % 2, 9, 2):
            turns = [_snapshot(f"race-{i:02}", calls) for i in range(40)]
            push.send_activity_rows(dsn, turns[::-1] if writer % 4 > 1 else turns)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(write, range(4)))
    assert _calls(dsn, "race-") == [(f"race-{i:02}", 8) for i in range(40)]


def test_insert_only_writer_defers_corrections_until_column_grant(dsn):
    from dataclasses import replace
    role = "snapshot_writer_" + uuid.uuid4().hex
    password = uuid.uuid4().hex
    # The scratch DSN uses a role in its URI; preserve the endpoint and database.
    from urllib.parse import urlsplit, urlunsplit
    uri = urlsplit(dsn)
    writer_dsn = urlunsplit(uri._replace(
        netloc=f"{role}:{password}@" + uri.netloc.rsplit("@", 1)[-1]))
    with connect(dsn) as conn:
        conn.execute(f'CREATE ROLE "{role}" LOGIN PASSWORD \'{password}\'')
        conn.execute(f'GRANT USAGE ON SCHEMA agents TO "{role}"')
        conn.execute(f'GRANT INSERT, SELECT ON agents.activity_event TO "{role}"')
        conn.commit()
    try:
        first = replace(_activity("restricted-turn", "turn", tool_calls=1, tool_errors=0,
                                  revision_sources=["a"]), agent="cursor_cli")
        push.send_activity_rows(writer_dsn, [first])
        corrected = replace(first, attrs={"tool_calls": 2, "tool_errors": 0,
                                          "revision_sources": ["a", "b"]})
        push.send_activity_rows(writer_dsn, [corrected, _activity("restricted-ordinary", "commit")])
        cfg = Config(machine="t", agents=(), pg_dsn=writer_dsn, webhook_url=None,
                     webhook_secret=None, home=Path("."))
        assert push.outbox_status() == {"activity": 1}
        assert push.replay_outbox(cfg) == 0
        assert push.outbox_status() == {"activity": 1}
        with connect(dsn) as conn:
            assert conn.execute("SELECT attrs->>'tool_calls' FROM agents.activity_event "
                                "WHERE event_id='restricted-turn'").fetchone()[0] == "1"
            assert conn.execute("SELECT count(*) FROM agents.activity_event "
                                "WHERE event_id='restricted-ordinary'").fetchone()[0] == 1
            conn.execute(f'GRANT UPDATE(attrs) ON agents.activity_event TO "{role}"')
            conn.commit()
        assert push.replay_outbox(cfg) == 1
        assert push.outbox_status() == {}
        with connect(dsn) as conn:
            assert conn.execute("SELECT attrs->>'tool_calls' FROM agents.activity_event "
                                "WHERE event_id='restricted-turn'").fetchone()[0] == "2"
    finally:
        with connect(dsn) as conn:
            conn.execute(f'DROP OWNED BY "{role}"')
            conn.execute(f'DROP ROLE "{role}"')
            conn.commit()


def test_estimates_from_another_zone_are_found_and_the_named_delete_removes_only_them(dsn):
    from agent_usage_tracker import history_steers as hs
    zone = ZoneInfo(DEFAULT_LEDGER_TZ)
    noon = datetime(2026, 4, 8, 12, tzinfo=zone)               # written in the ledger zone
    other = datetime(2026, 4, 9, 12, tzinfo=timezone.utc)       # written on a UTC machine
    rows = [ActivityEvent(event_id=f"est-{t.date()}", ts=t.isoformat(), agent="codex",
                          kind="steer_estimate", session_id=None, turn_id=None,
                          attrs={"count": 1, "source": "history"}, machine="t") for t in (noon, other)]
    push.send_activity_rows(dsn, rows[:1])
    assert hs.foreign_estimates(dsn, DEFAULT_LEDGER_TZ) == 0
    push.send_activity_rows(dsn, rows[1:])
    assert hs.foreign_estimates(dsn, DEFAULT_LEDGER_TZ) == 1
    with connect(dsn) as conn:
        conn.execute(hs.drop_foreign_sql(DEFAULT_LEDGER_TZ))
        left = conn.execute("SELECT event_id FROM agents.activity_event "
                            "WHERE kind = 'steer_estimate'").fetchall()
        conn.execute("DELETE FROM agents.activity_event WHERE kind = 'steer_estimate'")
        conn.commit()
    assert left == [("est-2026-04-08",)]


def test_scan_rows_insert_once(dsn):
    session = EventSession("s1", None, "interactive", "t1")
    batch = [UsageEvent(event_id="u1", ts=T0.isoformat(), agent="claude_code", model="m",
                        provider="p", input_tokens=1, total_tokens=1, machine="t", session=session),
             _activity("steer1", "steer", via="typed"),
             TimeInterval(event_id="i1", ts=T0.isoformat(),
                          end_ts=(T0 + timedelta(minutes=5)).isoformat(), source="manual", app=None,
                          title=None, category=None, work_relevant=True, attrs={}, machine="t")]
    for _ in range(2):                 # the second pass is a re-delivery: ON CONFLICT swallows it
        push.insert_pg(dsn, batch)
    counts = {t: _rows(dsn, t) for t in ("usage_event", "event_session", "time_interval")}
    assert counts == {"usage_event": 1, "event_session": 1, "time_interval": 1}
    push.send_activity_rows(dsn, [batch[1]])
    push.send_session_rows(dsn, [batch[0]])


def test_heartbeat_inserts(dsn):
    cfg = Config(machine="t", agents=(), webhook_url=None, webhook_secret=None, pg_dsn=dsn,
                 home=Path("."))
    row = push.scan_row(cfg, "claude_code", T0, newest_ts=T0)
    for _ in range(2):
        push.send_scan_rows(dsn, [row])
    assert _rows(dsn, "collector_scan") == 1


def test_git_daily_coverage_round_trip(dsn):
    day = T0.date()
    for n, complete, seconds in ((3, False, 0), (3, True, 1), (2, False, 2)):
        write_many(dsn, git_days.INSERT_SQL, [(day, n, T0 + timedelta(seconds=seconds), complete)])
    assert git_days.load_stored(dsn) == {day: (3, True)}
    write_many(dsn, git_days.INSERT_SQL, [(day, 5, T0 + timedelta(seconds=3), False)])
    assert git_days.load_stored(dsn) == {day: (5, False)}
    rows, drops = git_days.coverage_rows({day: 5}, {day: True}, git_days.load_stored(dsn))
    assert rows == [(day, 5, True)] and not drops
    write_many(dsn, git_days.INSERT_SQL, [(d, n, T0 + timedelta(seconds=4), c) for d, n, c in rows])
    assert git_days.load_stored(dsn) == {day: (5, True)}


def _scan_status_check(dsn: str, statuses: str) -> None:
    with connect(dsn) as conn:
        conn.execute("ALTER TABLE agents.collector_scan DROP CONSTRAINT collector_scan_status_check")
        conn.execute("ALTER TABLE agents.collector_scan ADD CONSTRAINT collector_scan_status_check "
                     f"CHECK (status IN ({statuses})) NOT VALID")  # new rows only
        conn.commit()


def test_a_degraded_heartbeat_is_stored_as_degraded(dsn):
    cfg = Config(machine="deg-new", agents=(), webhook_url=None, webhook_secret=None, pg_dsn=dsn,
                 home=Path("."))
    push.send_scan_rows(dsn, [push.scan_row(cfg, "aw", T0, status="degraded", error="OSError")])
    with connect(dsn) as conn:
        assert conn.execute("SELECT status FROM agents.collector_scan WHERE machine = 'deg-new'"
                            ).fetchall() == [("degraded",)]


def test_a_degraded_heartbeat_does_not_lose_the_scan_on_an_older_ok_error_check(dsn):
    # a sink deployed before 'degraded' existed refuses it; the scan must still land, as error
    cfg = Config(machine="deg", agents=(), webhook_url=None, webhook_secret=None, pg_dsn=dsn,
                 home=Path("."))
    _scan_status_check(dsn, "'ok', 'error'")
    try:
        push.send_scan_rows(dsn, [push.scan_row(cfg, "aw", T0, status="degraded", error="OSError"),
                                  push.scan_row(cfg, "pi", T0)])
    finally:
        _scan_status_check(dsn, "'ok', 'error', 'degraded'")
    with connect(dsn) as conn:
        assert conn.execute("SELECT collector, status, error FROM agents.collector_scan WHERE "
                            "machine = 'deg' ORDER BY 1").fetchall() \
            == [("aw", "error", "OSError"), ("pi", "ok", None)]


def test_outcome_reads_and_writes(dsn):
    push.send_activity_rows(dsn, [_activity("c1", "commit", sha="abcdef1234", repo_key="k1",
                                            amend=False)])
    rows = outcomes.load_rows(dsn)
    assert ("abcdef1234", "k1", False) in [(r["sha"], r["repo_key"], r["amend"]) for r in rows]
    for state, at in (("open", T0), ("merged", T0 + timedelta(days=1))):
        outcomes.insert_outcomes(dsn, [{"sha": "abcdef1234", "repo_key": "k1", "state": state,
                                "survival": 0.5, "decided_at": at}])
    assert outcomes.load_stored(dsn) == {("abcdef1234", "k1"): ("merged", 0.5)}
    outcomes.insert_manual_outcome(dsn, {"session_id": "s1", "outcome": "shipped", "ts": T0,
                                         "repo_key": "k1"})
    assert _rows(dsn, "manual_outcome") == 1


@pytest.fixture(scope="module")
def episode(dsn):
    with connect(dsn) as conn:
        conn.execute("INSERT INTO agents.episode VALUES (%s, %s, %s, 1, 1, 1, 1, 0, 'shipped', "
                     "'git', false)", (EPISODE, T0, T0 + timedelta(hours=1)))
        conn.execute("INSERT INTO agents.episode_member VALUES (%s, 's1', 'seed', %s)",
                     (EPISODE, ["k1"]))
        conn.commit()
    return EPISODE


def test_episode_store(dsn, episode):
    eps = episode_store.load_month(dsn, T0 - timedelta(days=1), T0 + timedelta(days=1))
    assert [m["session_id"] for m in eps[0]["members"]] == ["s1"]
    episode_store.insert_corrections(dsn, [{
        "id": str(uuid.uuid4()), "ts": T0, "action": "confirm", "a_session": "s1", "b_session": None,
        "attrs": {"repo_keys": ["k1"]}}])
    assert episode_store.answered_sessions(dsn, ["s1", "s2"]) == {"s1"}


@pytest.mark.parametrize("selector", [("episode", "0f0f"), ("day", DAY),
                                      ("label", f"{EPISODE}:2026-06-15")])
def test_inspector_fetch(dsn, episode, selector):
    push.send_activity_rows(dsn, [_activity("steer2", "steer", via="typed"),
                                  _activity("c2", "commit", sha="abcdef1234", repo_key="k1")])
    raw = inspector.fetch(dsn, *selector)
    assert [ep["id"] for ep in raw["episodes"]] == [str(EPISODE)]
    assert inspector.build(raw)["episodes"], "the rows the sink returns fit what build reads"


def test_label_source_reads_and_note(dsn, episode):
    cfg = Config(machine="t", agents=(), webhook_url=None, webhook_secret=None, pg_dsn=dsn,
                 home=Path("."))
    push.send_activity_rows(dsn, [_activity("l1", "label", unit_id="steer2", task="steer_intent"),
                                  _activity("t1", "turn", duration_ms=5),
                                  _activity("steer3", "steer", via="typed")])
    src = Source(cfg)
    since, until = T0 - timedelta(days=1), T0 + timedelta(days=1)
    assert "steer3" in {r["event_id"] for r in src.steers(since)}
    assert [m["session_id"] for m in src.episodes(since)[0]["members"]] == ["s1"]
    assert "turn" in {a["kind"] for a in src.activity(["s1"], since, until)}
    assert {"unit_id": "steer2", "task": "steer_intent"} in [a for _e, _t, a in
                                                            src.labels(since, until)]
    assert src.episodes_ready() == T0 + timedelta(hours=1)     # no rebuild row: the newest episode
    with connect(dsn) as conn:
        for machine, collector, at in (("t", "claude_code", T0 + timedelta(hours=2)),
                                       ("sink", "episode_link", T0 + timedelta(hours=3)),
                                       ("t", "claude_code", T0 + timedelta(hours=4))):
            conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                         "finished_at, status, events, human) VALUES (%s, %s, %s, %s, 'ok', 0, 0)",
                         (machine, collector, at, at + timedelta(minutes=1)))
        conn.commit()
    assert src.episodes_ready() == T0 + timedelta(hours=2)     # the last scan the rebuild saw
    for text in ("first", "second"):   # the first draft is kept
        label_run._insert_note(dsn, date(2026, 6, 15), text, "m")
    with connect(dsn) as conn:
        assert conn.execute("SELECT text FROM agents.daily_note").fetchall() == [("first",)]


def test_episode_readiness_excludes_scans_completed_during_the_rebuild(dsn):
    cfg = Config(machine="snapshot-test", agents=(), webhook_url=None, webhook_secret=None,
                 pg_dsn=dsn, home=Path("."))
    before, during = T0 + timedelta(hours=3), T0 + timedelta(hours=4, minutes=10)
    rows = [
        ("snapshot-test", "claude_code", before, before + timedelta(minutes=1), "ok"),
        ("snapshot-test", "claude_code", during, during + timedelta(minutes=1), "ok"),
        ("other-machine", "claude_code", during, during + timedelta(minutes=1), "ok"),
        ("sink", "episode_link", T0 + timedelta(hours=4), T0 + timedelta(hours=5), "ok"),
        ("sink", "episode_link", T0 + timedelta(hours=6), T0 + timedelta(hours=7), "error"),
    ]
    with connect(dsn) as conn:
        for row in rows:
            conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                         "finished_at, status, events, human) VALUES (%s, %s, %s, %s, %s, 0, 0)", row)
        conn.commit()
    assert Source(cfg).episodes_ready() == before
    with connect(dsn) as conn:
        conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                     "finished_at, status, events, human) VALUES ('sink', 'episode_link', "
                     "%s, %s, 'ok', 0, 0)", (T0 + timedelta(hours=8), T0 + timedelta(hours=9)))
        conn.commit()
    assert Source(cfg).episodes_ready() == during


def test_a_rebuild_without_a_covered_machine_scan_does_not_use_another_episode(dsn):
    cfg = Config(machine="uncovered-test", agents=(), webhook_url=None, webhook_secret=None,
                 pg_dsn=dsn, home=Path("."))
    with connect(dsn) as conn:
        conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                     "finished_at, status, events, human) VALUES ('sink', 'episode_link', "
                     "%s, %s, 'ok', 0, 0)", (T0 + timedelta(hours=20), T0 + timedelta(hours=21)))
        conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                     "finished_at, status, events, human) VALUES ('uncovered-test', 'claude_code', "
                     "%s, %s, 'ok', 0, 0)",
                     (T0 + timedelta(hours=20, minutes=10), T0 + timedelta(hours=20, minutes=11)))
        conn.execute("INSERT INTO agents.episode VALUES (%s, %s, %s, 1, 1, 1, 0, 0, 'no_code', "
                     "'git', false)", (uuid.UUID("0f0f0f0f-0000-4000-8000-000000000004"),
                                       T0 + timedelta(hours=22), T0 + timedelta(hours=23)))
        conn.commit()
    assert Source(cfg).episodes_ready() is None


@pytest.fixture
def record_episode_scans(dsn):
    machines = []

    def new_machine():
        machine = f"episode-verification-{uuid.uuid4().hex}"
        machines.append(machine)
        return machine

    def record(machine, collector, start, finish):
        with connect(dsn) as conn:
            conn.execute(
                "INSERT INTO agents.collector_scan (machine, collector, started_at, finished_at, status) "
                "VALUES (%s, %s, %s, %s, 'ok')",
                (machine, collector, start, finish),
            )
            conn.commit()

    try:
        yield new_machine, record
    finally:
        with connect(dsn) as conn:
            conn.execute("DELETE FROM agents.collector_scan WHERE machine = ANY(%s)", (machines,))
            conn.commit()


def test_episode_watermark_matches_every_bounded_schedule(dsn, record_episode_scans):
    new_machine, record = record_episode_scans
    epoch = datetime.now(timezone.utc) + timedelta(days=1)
    traces = list(schedules())
    assert len(traces) == 28
    for case, steps in enumerate(traces):
        machine = new_machine()
        source = Source(Config(machine=machine, agents=(), webhook_url=None, webhook_secret=None,
                               pg_dsn=dsn, home=Path(".")))
        origin = epoch + timedelta(seconds=case * 10)
        record(machine, "episode_link", origin - timedelta(seconds=1), origin)
        scan_start = rebuild_start = origin
        prefix = []
        for tick, (step, expected_tick) in enumerate(
            zip(steps, expected_watermarks(steps), strict=True), start=1
        ):
            at = origin + timedelta(seconds=tick)
            prefix.append(step.name)
            match step:
                case Step.START_SCAN:
                    scan_start = at
                case Step.FINISH_SCAN:
                    record(machine, "claude_code", scan_start, at)
                case Step.START_REBUILD:
                    rebuild_start = at
                case Step.PUBLISH_REBUILD:
                    record(machine, "episode_link", rebuild_start, at)
            expected = None if expected_tick is None else origin + timedelta(seconds=expected_tick)
            assert source.episodes_ready() == expected, " → ".join(prefix)


# The rebuild cutoff is the rebuild's start. Counting a scan that finished after the rebuild began
# as covered lets label progress advance too early.
REBUILD_CUTOFF = "rebuilt AS (SELECT max(started_at) AS started_at"
MUTANT_CUTOFF = "rebuilt AS (SELECT max(finished_at) AS started_at"


def test_mutated_rebuild_cutoff_fails_the_model(dsn, record_episode_scans, monkeypatch):
    shipped = label_tasks._sql
    mutated = []

    def with_finish_cutoff(dsn_, sql, params):
        if REBUILD_CUTOFF in sql:
            mutated.append(sql)
            sql = sql.replace(REBUILD_CUTOFF, MUTANT_CUTOFF)
        return shipped(dsn_, sql, params)

    monkeypatch.setattr(label_tasks, "_sql", with_finish_cutoff)
    with pytest.raises(AssertionError):
        test_episode_watermark_matches_every_bounded_schedule(dsn, record_episode_scans)
    assert mutated, "the readiness query no longer has the cutoff this test mutates"


def test_label_cli_waits_for_a_rebuild_to_cover_the_scan(record_episode_scans, tmp_path):
    new_machine, record = record_episode_scans
    machine = new_machine()
    today = datetime.now(ZoneInfo(DEFAULT_LEDGER_TZ)).replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    config = tmp_path / "config.toml"
    config.write_text(
        f'machine = "{machine}"\nhome = {json.dumps(str(tmp_path))}\n'
        '[transport]\npg_dsn = "env:AUT_TEST_PG_DSN"\n',
        encoding="utf-8",
    )
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({"collectors": {"label": {"work_category": yesterday.isoformat()}}}),
        encoding="utf-8",
    )
    environment = os.environ | {
        "AUT_CONFIG": str(config),
        "AUT_STATE": str(state),
        "XDG_DATA_HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path),
    }
    aut = shutil.which("aut", path=sysconfig.get_path("scripts"))
    assert aut, "Install the project to get the aut console script."
    command = [aut, "label", "run", "--task", "work_category"]

    record(machine, "episode_link", today - timedelta(minutes=2), today + timedelta(minutes=2))
    record(machine, "claude_code", today, today + timedelta(minutes=1))
    waiting = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=20)
    assert json.loads(state.read_text())["collectors"]["label"]["work_category"] == yesterday.isoformat()
    assert waiting.returncode != 0, waiting.stdout + waiting.stderr
    assert "waiting for the episode rebuild" in waiting.stderr

    record(machine, "episode_link", today + timedelta(minutes=3), today + timedelta(minutes=4))
    resumed = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=20)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert json.loads(state.read_text())["collectors"]["label"]["work_category"] == today.isoformat()


@pytest.mark.parametrize("agent", ["codex", "pi", "cursor_cli"])
def test_local_episode_readiness_uses_supported_collectors_without_expanding_the_teacher(dsn, agent):
    cfg = Config(machine=f"local-only-{agent}", agents=(agent,), webhook_url=None,
                 webhook_secret=None, pg_dsn=dsn, home=Path("."))
    scanned = T0 + timedelta(hours=29)
    with connect(dsn) as conn:
        conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                     "finished_at, status, events, human) VALUES (%s, %s, %s, %s, 'ok', 0, 0)",
                     (cfg.machine, agent, scanned, scanned + timedelta(minutes=1)))
        conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                     "finished_at, status, events, human) VALUES (%s, 'episode_link', "
                     "%s, %s, 'ok', 0, 0)",
                     (f"sink-{agent}", T0 + timedelta(hours=30), T0 + timedelta(hours=31)))
        conn.commit()
    assert Source(cfg, local_context=True).episodes_ready() == scanned
    assert Source(cfg).episodes_ready() is None


def test_local_episode_readiness_waits_for_stale_and_uncovered_mixed_collectors(dsn):
    cfg = Config(machine="mixed-collectors", agents=("claude_code", "codex", "pi"),
                 webhook_url=None, webhook_secret=None, pg_dsn=dsn, home=Path("."))
    claude, codex, pi = (T0 + timedelta(days=n) for n in (3, 4, 2))
    with connect(dsn) as conn:
        for collector, at, status in (("claude_code", claude, "ok"), ("codex", codex, "ok"),
                                      ("pi", codex, "error")):
            conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                         "finished_at, status, events, human) VALUES (%s, %s, %s, %s, %s, 0, 0)",
                         (cfg.machine, collector, at, at + timedelta(minutes=1), status))
        conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                     "finished_at, status, events, human) VALUES ('sink-mixed', 'episode_link', "
                     "%s, %s, 'ok', 0, 0)", (T0 + timedelta(days=10), T0 + timedelta(days=10, hours=1)))
        conn.commit()
    assert Source(cfg, local_context=True).episodes_ready() is None
    assert Source(cfg).episodes_ready() == claude
    with connect(dsn) as conn:
        conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                     "finished_at, status, events, human) VALUES (%s, 'pi', %s, %s, 'ok', 0, 0)",
                     (cfg.machine, pi, pi + timedelta(minutes=1)))
        conn.commit()
    assert Source(cfg, local_context=True).episodes_ready() == pi


def test_local_episode_readiness_waits_for_a_session_without_scan_receipts(dsn):
    cfg = Config(machine="missing-scan", agents=("claude_code", "pi"), webhook_url=None,
                 webhook_secret=None, pg_dsn=dsn, home=Path("."))
    scanned = T0 + timedelta(days=2)
    with connect(dsn) as conn:
        conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                     "finished_at, status, events, human) VALUES (%s, 'claude_code', "
                     "%s, %s, 'ok', 0, 0)", (cfg.machine, scanned, scanned + timedelta(minutes=1)))
        conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                     "finished_at, status, events, human) VALUES ('sink-missing', 'episode_link', "
                     "%s, %s, 'ok', 0, 0)", (T0 + timedelta(days=12), T0 + timedelta(days=12, hours=1)))
        conn.execute("INSERT INTO agents.event_session (event_id,machine,agent,session_id,run_origin) "
                     "VALUES ('missing-scan-pi',%s,'pi','unscanned-session','interactive')", (cfg.machine,))
        conn.commit()
    assert Source(cfg, local_context=True).episodes_ready() is None
    assert Source(cfg).episodes_ready() == scanned


def test_inspect_day_means_a_member_row_that_day_not_span_overlap(dsn, episode):
    wide = uuid.UUID("0f0f0f0f-0000-4000-8000-000000000002")
    with connect(dsn) as conn:
        conn.execute("INSERT INTO agents.episode VALUES (%s, %s, %s, 1, 1, 0, 0, 0, 'open', 'git', "
                     "false)", (wide, T0 - timedelta(days=5), T0 + timedelta(days=5)))
        conn.execute("INSERT INTO agents.episode_member VALUES (%s, 's9', 'seed', %s)", (wide, []))
        conn.commit()
    push.send_activity_rows(dsn, [_activity("s9a", "steer", "s9", via="typed")])
    a_quiet_day = (T0.astimezone() - timedelta(days=2)).date().isoformat()
    assert inspector.fetch(dsn, "day", a_quiet_day)["episodes"] == []
    assert str(wide) in [ep["id"] for ep in inspector.fetch(dsn, "day", DAY)["episodes"]]


@pytest.mark.parametrize("reopen_during_scoring", [False, True])
def test_mature_outcome_runner_reads_and_rechecks_real_episode_rows(
        dsn, tmp_path, monkeypatch, reopen_during_scoring):
    import json
    from dataclasses import replace
    from agent_usage_tracker.event import make_event_id
    from agent_usage_tracker.label import local
    from label_helpers import _env

    eid = uuid.uuid4()
    sid = f"sql-{eid}"
    at, end = T0, T0+timedelta(minutes=1)
    with connect(dsn) as conn:
        conn.execute("INSERT INTO agents.episode VALUES (%s,%s,%s,1,1,1,0,0,'no_code','git',false)",
                     (eid, at, end))
        conn.execute("INSERT INTO agents.episode_member VALUES (%s,%s,'seed',%s)", (eid, sid, []))
        conn.commit()
    push.send_activity_rows(dsn, [ActivityEvent(event_id=make_event_id("claude_code", "steer", sid),
        ts=at.isoformat(), agent="claude_code", kind="steer", session_id=sid, turn_id=None,
        attrs={"via": "typed"}, machine="t")])
    directory = tmp_path / ".claude/projects/p"
    directory.mkdir(parents=True)
    (directory/f"{sid}.jsonl").write_text("\n".join(json.dumps(row) for row in [
        {"type": "user", "uuid": sid, "timestamp": at.isoformat(), "sessionId": sid,
         "message": {"content": "answer the synthetic question"}},
        {"type": "assistant", "uuid": sid+"-reply", "timestamp": end.isoformat(),
         "sessionId": sid, "message": {"content": "synthetic answer complete"}}]))
    cfg = Config(machine="t", agents=(), webhook_url=None, webhook_secret=None, pg_dsn=dsn,
                 home=tmp_path, repo_key_salt="synthetic-sql-salt", label_mature_outcomes=True)
    row = {"minimum_score": .5, "source_eval_sha256": "a"*64,
           "recipe": {"id": "synthetic", "members": []}}
    monkeypatch.setattr(label_run, "load_policy", lambda: ({}, "b"*64))
    scored = []

    class Model(local.LocalBackend):
        def __init__(self):
            super().__init__("soft_outcome", row, "b"*64, cfg)

        def prepare_requests(self, requests, deadline):
            pass

        def distribution(self, request):
            scored.append(request.unit_id)
            if reopen_during_scoring:
                with connect(dsn) as conn:
                    conn.execute("UPDATE agents.episode SET outcome='shipped' WHERE episode_id=%s", (eid,))
                    conn.commit()
            return {candidate["id"]: float(candidate["id"] == "resolved")
                    for candidate in request.candidates}

    with _env(tmp_path):
        now = end+timedelta(days=40)
        disabled = replace(cfg, label_mature_outcomes=False)
        assert label_run.run_label(disabled, ["soft_outcome"], local_estimates=True, now=now,
            backend_for=lambda task, choice: Model())["soft_outcome"]["rows"] == 0
        result = label_run.run_label(cfg, ["soft_outcome"], local_estimates=True, now=now,
            backend_for=lambda task, choice: Model())["soft_outcome"]
        assert scored == [str(eid)]
        with connect(dsn) as conn:
            labels = conn.execute("SELECT attrs->>'label' FROM agents.activity_event WHERE "
                "kind='label' AND attrs->>'task'='working.local.soft_outcome' "
                "AND attrs->>'unit_id'=%s", (str(eid),)).fetchall()
        assert labels == ([] if reopen_during_scoring else [("resolved",)])
        assert result["rows"] == (0 if reopen_during_scoring else 1)
        if not reopen_during_scoring:
            result = label_run.run_label(cfg, ["soft_outcome"], local_estimates=True,
                now=now+timedelta(days=1), backend_for=lambda task, choice: Model())["soft_outcome"]
            assert result["rows"] == 0 and scored == [str(eid)]


def _refresh_receipt_interval(dsn, job):
    """Run the refresh lines; return (before, observed, started, finished) for its receipt, where
    `observed` is when the episode table was truncated."""
    with connect(dsn) as conn:
        conn.execute("CREATE TEMP TABLE rebuild_probe (observed_at timestamptz)")
        conn.execute("""
            CREATE FUNCTION pg_temp.record_rebuild_time() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                INSERT INTO rebuild_probe VALUES (clock_timestamp());
                RETURN NULL;
            END;
            $$
        """)
        conn.execute("""
            CREATE TRIGGER record_rebuild_time AFTER TRUNCATE ON agents.episode
            FOR EACH STATEMENT EXECUTE FUNCTION pg_temp.record_rebuild_time()
        """)
        before, = conn.execute("SELECT clock_timestamp()").fetchone()
        conn.execute("\n".join(line for line in job if not line.startswith("\\")))
        observed, = conn.execute("SELECT observed_at FROM rebuild_probe").fetchone()
        receipts = conn.execute(
            "SELECT started_at, finished_at FROM agents.collector_scan "
            "WHERE machine = 'sink' AND collector = 'episode_link' AND status = 'ok' "
            "AND finished_at >= %s", (before,),
        ).fetchall()
        conn.rollback()
    [(started, finished)] = receipts
    return before, observed, started, finished


def test_refresh_receipt_spans_the_episode_rebuild(dsn):
    job = (SINK_STACK / "sql" / "refresh.sql").read_text(encoding="utf-8").splitlines()
    before, observed, started, finished = _refresh_receipt_interval(dsn, job)
    assert before <= started <= observed < finished


def test_mutated_receipt_start_fails_the_refresh_interval(dsn):
    # The receipt must start when the rebuild started, not when the receipt is written.
    job = (SINK_STACK / "sql" / "refresh.sql").read_text(encoding="utf-8").splitlines()
    mutant = [line.replace("VALUES ('sink', 'episode_link', refresh_started_at, clock_timestamp()",
                           "VALUES ('sink', 'episode_link', clock_timestamp(), clock_timestamp()")
              for line in job]
    assert mutant != job, "the receipt INSERT changed: update this mutation"
    before, observed, started, finished = _refresh_receipt_interval(dsn, mutant)
    assert not before <= started <= observed < finished


def test_refresh_deletes_claude_code_relogs_and_keeps_other_duplicates(dsn):
    session = EventSession("s-relog", None, "interactive", "t1")

    def usage(eid: str, ts: datetime, agent: str, tokens: int) -> UsageEvent:
        return UsageEvent(event_id=eid, ts=ts.isoformat(), agent=agent, model="m", provider="p",
                          input_tokens=tokens, total_tokens=tokens, machine="t", session=session)

    later = T0 + timedelta(seconds=3, microseconds=123456)
    old = T0 - timedelta(days=60)      # plain history in another chunk
    push.insert_pg(dsn, [usage(f"old{i}", old + timedelta(seconds=i), "claude_code", 1)
                         for i in range(400)]
                   + [usage("relog", T0 + timedelta(microseconds=654321), "claude_code", 10), usage("relog", later, "claude_code", 12),
                      usage("odd", T0, "codex", 5), usage("odd", later, "codex", 5)])
    job = (SINK_STACK / "sql" / "refresh.sql").read_text(encoding="utf-8").splitlines()
    with connect(dsn) as conn:
        conn.execute("SELECT compress_chunk(c, if_not_compressed => true) "
                     "FROM show_chunks('agents.usage_event') c")
        conn.commit()
        # A delete that decompresses the old chunk's 400 rows fails past this limit.
        conn.execute("SET timescaledb.max_tuples_decompressed_per_dml_transaction = 200")
        # Kolkata prints as IST, which Postgres reads back as UTC+2: the keys must not round-trip.
        conn.execute("SET DateStyle = 'SQL, DMY'")
        conn.execute("SET TimeZone = 'Asia/Kolkata'")
        for _ in range(2):             # the second run finds nothing left to delete
            conn.execute("\n".join(line for line in job if not line.startswith("\\")))
            conn.commit()
        rows = conn.execute("SELECT event_id, total_tokens FROM agents.usage_event "
                            "WHERE event_id IN ('relog', 'odd') ORDER BY 1, 2").fetchall()
        assert conn.execute("SELECT count(*) FROM agents.usage_event "
                            "WHERE event_id LIKE 'old%'").fetchone()[0] == 400
    # the re-log keeps the copy usage_event_dedup keeps; a Codex duplicate stays for the audit
    assert rows == [("odd", 5), ("odd", 5), ("relog", 12)]


def test_improve_publish_sql_retries_latest_zeros_grants_and_dashboard(dsn):
    from psycopg.errors import InsufficientPrivilege
    reapplied = subprocess.run(["sh", str(SINK_STACK / "apply.sh")], env=_psql_env(dsn),
                               capture_output=True, text=True)
    assert reapplied.returncode == 0, reapplied.stderr[-4000:]
    row = ("2026-11-20", "avoidable_recovery", 1, "codex", "control", 1, 2, 3, False, T0)
    adoption = ("0123456789abcdef", T0, "Use the CI test entrypoint", "instruction",
                ["avoidable_recovery"], 53)
    with connect(dsn) as conn:
        conn.execute("SET ROLE agents_writer")
        for _ in range(2):
            conn.execute(improve_publish.SCORE_SQL, row)
            conn.execute(improve_publish.ADOPT_SQL, adoption)
        conn.execute(improve_publish.SCORE_SQL, (*row[:5], 0, 0, 0, False, T0 + timedelta(seconds=1)))
        conn.execute("RESET ROLE")
        conn.execute("SET ROLE agents_ro")
        assert conn.execute("SELECT passed, failed, unknown FROM agents.improve_score_latest "
                            "WHERE rubric_id = 'avoidable_recovery'").fetchall() == [(0, 0, 0)]
        assert conn.execute("SELECT count(*) FROM agents.improve_adoption").fetchone() == (1,)
        for sql in ("SELECT * FROM agents.improve_score_daily",
                    "INSERT INTO agents.improve_adoption(adoption_id) VALUES ('forbidden')"):
            with pytest.raises(InsufficientPrivilege), conn.transaction():
                conn.execute(sql)
        dashboard = json.loads((SINK_STACK / "grafana/dashboards/agents-effort.json").read_text())
        queries = [t["rawSql"] for p in dashboard["panels"][-2:] for t in p["targets"]]
        queries += [dashboard["annotations"]["list"][-1]["target"]["rawSql"]]
        for sql in queries:
            sql = sql.replace("$__timeFrom()", "'2026-01-01'::timestamptz")
            sql = sql.replace("$__timeTo()", "'2027-01-01'::timestamptz")
            sql = sql.replace("$__timeFilter(adopted_at)", "adopted_at >= '2026-01-01'")
            conn.execute(sql).fetchall()


def test_shipped_price_panels_reconcile_with_local_summary(dsn, tmp_path, monkeypatch):
    rows = price_rows()
    push.insert_pg(dsn, rows)
    push.insert_pg(dsn, rows)
    path = tmp_path / "prices.json"
    assert pricing.sync_prices(path, pg_dsn=dsn, fetch=lambda _: CATALOG) == 3
    rates, _ = pricing.read_price_snapshot(path)
    with connect(dsn) as conn:
        synced_at = conn.execute(
            "SELECT synced_at FROM agents.model_price WHERE model_key = 'model-a'"
        ).fetchone()[0]
    pricing.load_sink_prices(dsn, rates, synced_at)
    pricing.load_sink_prices(dsn, {"model-a": {"output_cost": 99}}, synced_at - timedelta(days=1))
    before = path.read_bytes()
    with pytest.raises(AutError, match="keeping the existing"):
        pricing.sync_prices(path, pg_dsn=dsn, fetch=lambda _: None)
    assert path.read_bytes() == before
    cfg = price_config(tmp_path, monkeypatch, rows + rows)
    report = summary.build_summary(cfg, since=PRICE_DAY, until=PRICE_DAY + timedelta(days=1),
                                   prices_path=path)
    totals = report["totals"]["pricing"]
    assert report["totals"]["events"] == 3
    assert totals["estimated_api_cost_usd"] is None

    dashboard = json.loads((SINK_STACK / "grafana/dashboards/agents-usage.json").read_text())
    panel_sql = {panel["id"]: panel["targets"][0]["rawSql"] for panel in dashboard["panels"]
                 if 24 <= panel["id"] <= 29}

    def run_panel(conn, panel_id):
        # Substitute Grafana's macros; execute the query from the shipped dashboard.
        sql = panel_sql[panel_id].replace(
            "$__timeFilter(ts)",
            "ts BETWEEN '2026-06-15 00:00:00+00' AND '2026-06-15 23:59:59+00'",
        )
        for field, values in (
            ("machine", "'pricing-fixture'"),
            ("agent", "'claude_code'"),
            ("model", f"'{PRICE_MODEL}','model-b','codex-auto-review'"),
        ):
            sql = sql.replace("${" + field + ":sqlstring}", values)
        result = conn.execute(sql)
        if panel_id in (28, 29):
            assert [column.name for column in result.description][7:9] == [
                "Known logged USD", "Events missing logged cost"]
        return result.fetchall()

    with connect(dsn) as conn:
        assert conn.execute(
            "SELECT count(*), min(synced_at), max(synced_at) FROM agents.model_price"
        ).fetchone() == (3, synced_at, synced_at)
        assert conn.execute(
            "SELECT has_table_privilege('agents_writer', 'agents.model_price', 'INSERT'), "
            "has_table_privilege('agents_ro', 'agents.model_price', 'UPDATE')"
        ).fetchone() == (False, False)
        conn.execute("SET ROLE agents_ro")
        assert conn.execute(
            "SELECT agents.price_model_key(%s), agents.price_model_key(%s), "
            "agents.price_model_key(%s)", (PRICE_MODEL, "abc@", "@")
        ).fetchone() == tuple(pricing.normalize_model_key(key) for key in (PRICE_MODEL, "abc@", "@"))
        projected = conn.execute("""
            SELECT model, coverage_tokens, priced_tokens, unpriced_tokens, unattributed_tokens,
                   known_api_cost_usd, estimated_api_cost_usd, logged_cost_usd
            FROM agents.usage_price
            WHERE machine = 'pricing-fixture' ORDER BY model
        """).fetchall()
        local = {m["model"]: m for m in report["prices_by_model"]}
        assert len(projected) == len(local) == 3
        for model, denom, priced, unpriced, unattributed, known, complete, logged in projected:
            rec = local[model]
            assert (denom, priced, unpriced, unattributed) == (
                rec["coverage_tokens"], rec["priced_tokens"], rec["unpriced_tokens"],
                rec["unattributed_tokens"])
            assert known == (Decimal(rec["known_api_cost_usd"])
                             if rec["known_api_cost_usd"] is not None else None)
            assert complete == (Decimal(rec["estimated_api_cost_usd"])
                                if rec["estimated_api_cost_usd"] is not None else None)
            assert logged == (Decimal("0.125") if model == PRICE_MODEL else None)
        assert run_panel(conn, 24) == [(Decimal(totals["known_api_cost_usd"]),)]
        assert float(run_panel(conn, 25)[0][0]) == pytest.approx(80 / 97)
        assert run_panel(conn, 26) == [(17,)]
        assert run_panel(conn, 27)[0][-1] == Decimal("1.01")
        table_model = {row[0]: row for row in run_panel(conn, 28)}
        assert table_model["model-b"][1:9] == (1, 22, 15, 7, Decimal("0.4"), None, None, 1)
        assert table_model["codex-auto-review"][1:9] == (1, 10, 0, 10, None, None, None, 1)
        aggregate, = run_panel(conn, 29)
        assert aggregate[:9] == ("claude_code", 3, 97, 80, 17, Decimal("1.01"), None,
                                Decimal("0.125"), 2)
        assert aggregate[9] is not None
        conn.execute("RESET ROLE")
        assert conn.execute(
            "SELECT count(*) FILTER (WHERE est_cost_usd IS NULL), sum(est_cost_usd) "
            "FROM agents.usage_cost WHERE event_id LIKE 'price-%'"
        ).fetchone() == (2, Decimal("0.61"))


def test_legacy_price_rows_match_local_pricing_and_prefer_exact_alias(dsn):
    from agent_usage_tracker.usage_price import price_usage

    rows = legacy_price_rows()
    push.insert_pg(dsn, rows)
    pricing.load_sink_prices(dsn, LEGACY_RATES, T0)
    with connect(dsn) as conn:
        quotes = conn.execute("""
            SELECT event_id, coverage_tokens, priced_tokens, unpriced_tokens,
                   known_api_cost_usd, estimated_api_cost_usd
            FROM agents.usage_price WHERE machine = 'legacy-pricing'
        """).fetchall()
    fixed = {
        "legacy-override": (5, 4, 1, Decimal("2"), None),
        "legacy-negative": (10, 0, 10, None, None),
        "legacy-no-valid-counts": (0, 0, 0, None, None),
    }
    assert {event_id: tuple(values) for event_id, *values in quotes} == fixed
    for row in rows:
        quote = price_usage(row, LEGACY_RATES)
        assert (quote.denominator, quote.priced, quote.denominator - quote.priced,
                quote.known_cost) == fixed[row.event_id][:4]


def test_price_view_looks_up_each_model_once_and_filters_time_before_the_dedup(dsn):
    start = datetime(2002, 1, 3, 12, tzinfo=timezone.utc)
    rows = [UsageEvent(event_id=f"price-plan-{day}-{i}",
                       ts=(start + timedelta(days=day, seconds=i)).isoformat(), agent="codex",
                       model=f"plan-{i % 2}", provider="p", input_tokens=1, total_tokens=1,
                       machine="t") for day in (0, 30) for i in range(200)]
    window = "ts BETWEEN '2002-01-03' AND '2002-01-05'"
    scans = []

    def collect(node):
        scans.append(node)
        for child in node.get("Plans", []):
            collect(child)

    try:
        push.insert_pg(dsn, rows)
        with connect(dsn) as conn:
            conn.execute("ANALYZE agents.usage_event")
            models = conn.execute("SELECT count(*) FROM (SELECT DISTINCT model "
                                  "FROM agents.usage_event) m").fetchone()[0]
            chunks = {name for (name,) in conn.execute(
                "SELECT DISTINCT c.relname FROM agents.usage_event u "
                f"JOIN pg_class c ON c.oid = u.tableoid WHERE {window}")}
            collect(conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) SELECT sum(known_api_cost_usd) "
                                 f"FROM agents.usage_price WHERE {window}").fetchone()[0][0]["Plan"])
    finally:
        _delete_usage(dsn, "price-plan-%")
    assert models < 200
    assert [n["Actual Loops"] for n in scans if n.get("Relation Name") == "model_price"] == [models]
    assert {n["Relation Name"] for n in scans
            if "Relation Name" in n and n["Alias"].split("_")[0] == "u"} == chunks


def test_apply_ends_open_grafana_sessions_once_when_it_turns_parallel_hash_off(dsn):
    from urllib.parse import urlsplit, urlunsplit

    from psycopg.errors import AdminShutdown
    password = uuid.uuid4().hex
    uri = urlsplit(dsn)
    ro_dsn = urlunsplit(uri._replace(
        netloc=f"agents_ro:{password}@" + uri.netloc.rsplit("@", 1)[-1]))

    def apply():
        run = subprocess.run(["sh", str(SINK_STACK / "apply.sh")], env=_psql_env(dsn),
                             capture_output=True, text=True)
        assert run.returncode == 0, run.stderr[-4000:]

    with connect(dsn) as conn:
        if conn.execute("SELECT rolpassword FROM pg_authid WHERE rolname = 'agents_ro'").fetchone()[0]:
            pytest.skip("agents_ro has a password: this server also holds a real sink")
        conn.execute(f"ALTER ROLE agents_ro PASSWORD '{password}'")
        conn.execute(f'ALTER DATABASE "{conn.info.dbname}" RESET enable_parallel_hash')
        conn.commit()
    try:
        before = connect(ro_dsn)
        assert before.execute("SHOW enable_parallel_hash").fetchone() == ("on",)
        apply()
        with pytest.raises(AdminShutdown):
            before.execute("SELECT 1")
        with connect(ro_dsn) as after:
            assert after.execute("SHOW enable_parallel_hash").fetchone() == ("off",)
            apply()   # every later `docker compose up` leaves Grafana's sessions alone
            assert after.execute("SELECT 1").fetchone() == (1,)
    finally:
        with connect(dsn) as conn:
            conn.execute("ALTER ROLE agents_ro PASSWORD NULL")
            conn.commit()


# Hypothesis properties for the sink SQL fixes below. Each uses its own event ids or machines and
# removes them afterwards. The refresh job is global, so its properties count only their own rows.
REFRESH_DATESTYLES = ("SQL, DMY", "SQL, MDY", "German, DMY", "Postgres, DMY")
REFRESH_ZONES = ("Asia/Kolkata", "America/New_York", "Australia/Sydney", "Europe/Berlin")
OLD_HISTORY = datetime(2001, 1, 3, 12, tzinfo=timezone.utc)   # its own chunk, compressed


def _refresh_job() -> str:
    lines = (SINK_STACK / "sql" / "refresh.sql").read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.startswith("\\"))


def _copy(event_id: str, ts: datetime, agent: str, tokens: int, machine: str) -> UsageEvent:
    return UsageEvent(event_id=event_id, ts=ts.isoformat(), agent=agent, model="m", provider="p",
                      input_tokens=tokens, total_tokens=tokens, machine=machine)


def _delete_usage(dsn: str, pattern: str) -> None:
    with connect(dsn) as conn:
        conn.execute("DELETE FROM agents.usage_event WHERE event_id LIKE %s", (pattern,))
        conn.commit()


@settings(max_examples=10, deadline=None)
@given(events=st.lists(st.lists(st.tuples(st.integers(0, 600), st.integers(0, 40)),
                                min_size=2, max_size=4, unique_by=lambda copy: copy[0]),
                       min_size=1, max_size=4))
def test_dedup_view_keeps_one_complete_row_per_event_id(dsn, events):
    """c70f54a: one row per event_id, the copy with the largest total_tokens (a tie goes to the
    later ts). A re-logged message lands under several timestamps with cumulative counts, so each
    smaller copy is a prefix of the complete one. c70f54a settled this in report.dedup_by_event;
    the agents.usage_event_dedup view now carries the rule and must return only that row."""
    prefix = f"dedup-{uuid.uuid4().hex}-"
    rows, expected = [], {}
    for g, copies in enumerate(events):
        eid = f"{prefix}{g}"
        rows += [_copy(eid, T0 + timedelta(seconds=off), "claude_code", tok, "m-dedup")
                 for off, tok in copies]
        best_off, best_tok = max(copies, key=lambda copy: (copy[1], copy[0]))
        expected[eid] = (T0 + timedelta(seconds=best_off), best_tok)
    try:
        push.insert_pg(dsn, rows)
        with connect(dsn) as conn:
            got = conn.execute("SELECT event_id, ts, total_tokens FROM agents.usage_event_dedup "
                               "WHERE event_id LIKE %s", (prefix + "%",)).fetchall()
    finally:
        _delete_usage(dsn, prefix + "%")
    assert len(got) == len(expected)
    assert {eid: (ts, total) for eid, ts, total in got} == expected


@settings(max_examples=2, deadline=None)
@example(datestyle="SQL, DMY", zone="Asia/Kolkata", first_us=1_234_567, gap=90, tokens=(3, 9))
@given(datestyle=st.sampled_from(REFRESH_DATESTYLES), zone=st.sampled_from(REFRESH_ZONES),
       first_us=st.integers(0, 10**12), gap=st.integers(1, 3600),
       tokens=st.tuples(st.integers(0, 40), st.integers(0, 40)).filter(lambda t: t[0] != t[1]))
def test_refresh_relog_delete_finds_its_copy_under_any_session_datestyle_and_zone(
        dsn, datestyle, zone, first_us, gap, tokens):
    """50aea14: the refresh writes a re-log's key as UTC ISO text. In a session whose DateStyle
    and zone abbreviation Postgres reads back differently (IST is Israel for the input parser),
    the key used to shift and the delete missed the copy, so both copies survived."""
    eid = f"tz-{uuid.uuid4().hex}"
    first = T0 + timedelta(microseconds=first_us)
    second = first + timedelta(seconds=gap)
    rows = [_copy(eid, first, "claude_code", tokens[0], "m-tz"),
            _copy(eid, second, "claude_code", tokens[1], "m-tz")]
    kept = max((tokens[0], first), (tokens[1], second))
    try:
        push.insert_pg(dsn, rows)
        with connect(dsn) as conn:
            conn.execute("SELECT set_config('DateStyle', %s, false), "
                         "set_config('TimeZone', %s, false)", (datestyle, zone))
            conn.execute(_refresh_job())
            conn.commit()
            # read back in ISO: psycopg itself cannot parse the session's DateStyle text
            conn.execute("SELECT set_config('DateStyle', 'ISO, MDY', false), "
                         "set_config('TimeZone', 'UTC', false)")
            left = conn.execute("SELECT total_tokens, ts FROM agents.usage_event "
                                "WHERE event_id = %s", (eid,)).fetchall()
    finally:
        _delete_usage(dsn, eid)
    assert left == [kept]


_RELOG_GROUP = st.tuples(
    st.sampled_from(["claude_code", "codex"]), st.booleans(),
    st.lists(st.tuples(st.integers(0, 3600), st.integers(0, 40)), min_size=2, max_size=3,
             unique_by=lambda copy: copy[0]))


@settings(max_examples=2, deadline=None)
@example(groups=[("claude_code", False, [(0, 3), (1, 9)]), ("codex", True, [(0, 4), (5, 4)])])
@given(groups=st.lists(_RELOG_GROUP, min_size=1, max_size=4))
def test_refresh_deletes_only_single_machine_claude_code_relogs(dsn, groups):
    """d19df08: the refresh deletes the copies of a Claude Code re-log that usage_event_dedup does
    not keep, and nothing else. A duplicate from another agent, or from two machines, is left for
    audit_daily to report, so it must survive the refresh."""
    prefix = f"relog-{uuid.uuid4().hex}-"
    rows, expected = [], []
    for g, (agent, two_machines, copies) in enumerate(groups):
        eid = f"{prefix}{g}"
        machines = ("m-a", "m-b") if two_machines else ("m-a",)
        rows += [_copy(eid, T0 + timedelta(seconds=off), agent, tok, machines[i % len(machines)])
                 for i, (off, tok) in enumerate(copies)]
        if agent == "claude_code" and not two_machines:
            off, tok = max(copies, key=lambda copy: (copy[1], copy[0]))
            expected.append((eid, T0 + timedelta(seconds=off), tok))
        else:
            expected += [(eid, T0 + timedelta(seconds=off), tok) for off, tok in copies]
    try:
        push.insert_pg(dsn, rows)
        with connect(dsn) as conn:
            conn.execute(_refresh_job())
            conn.commit()
            got = conn.execute("SELECT event_id, ts, total_tokens FROM agents.usage_event "
                               "WHERE event_id LIKE %s", (prefix + "%",)).fetchall()
    finally:
        _delete_usage(dsn, prefix + "%")
    assert sorted(got) == sorted(expected)


@settings(max_examples=2, deadline=None)
@given(relogs=st.lists(st.tuples(st.integers(0, 3600), st.integers(0, 40), st.integers(0, 40))
                       .filter(lambda r: r[1] != r[2]), min_size=1, max_size=3))
def test_refresh_relog_delete_fits_the_decompression_limit_on_compressed_history(dsn, relogs):
    """e63d3bd: the refresh deletes each re-logged copy by its literal key, so it decompresses only
    the batch holding that row. A joined DELETE decompressed whole compressed chunks of old history
    and failed past timescaledb.max_tuples_decompressed_per_dml_transaction. Under that limit the
    refresh must succeed, delete exactly the copies, and leave the 60 old rows alone."""
    prefix = f"pold-{uuid.uuid4().hex}-"
    old = [_copy(f"{prefix}old{i}", OLD_HISTORY + timedelta(seconds=i), "claude_code", 1, "m-old")
           for i in range(60)]
    rows, expected = list(old), []
    for g, (off, low, high) in enumerate(relogs):
        eid, first = f"{prefix}{g}", T0 + timedelta(seconds=off)
        second = first + timedelta(seconds=1)
        rows += [_copy(eid, first, "claude_code", low, "m-pold"),
                 _copy(eid, second, "claude_code", high, "m-pold")]
        expected.append((eid, second, high) if high > low else (eid, first, low))
    try:
        push.insert_pg(dsn, rows)
        with connect(dsn) as conn:
            conn.execute("SELECT compress_chunk(c, if_not_compressed => true) "
                         "FROM show_chunks('agents.usage_event') c")
            conn.commit()
            conn.execute("SET timescaledb.max_tuples_decompressed_per_dml_transaction = 40")
            conn.execute(_refresh_job())
            conn.commit()
            got = conn.execute("SELECT event_id, ts, total_tokens FROM agents.usage_event "
                               "WHERE event_id LIKE %s", (prefix + "%",)).fetchall()
    finally:
        _delete_usage(dsn, prefix + "%")
    old_left = [row for row in got if row[0].startswith(f"{prefix}old")]
    assert len(old_left) == len(old) == 60
    assert sorted(row for row in got if row not in old_left) == sorted(expected)


def _watermark(scans: list[tuple[str, datetime, datetime, str]], sessions: list[str],
               rebuilt: datetime, context: frozenset[str] | set[str]) -> datetime | None:
    """The model of Source.episodes_ready for one machine: every observed source needs a successful
    scan finished before the newest successful rebuild started; the watermark is the oldest of
    those latest scans, and any source without one holds it at None."""
    needed = {c for c, *_ in scans if c in context} | {a for a in sessions if a in context}
    ready = []
    for collector in needed:
        covered = [start for c, start, finish, status in scans
                   if c == collector and status == "ok" and finish <= rebuilt]
        if not covered:
            return None
        ready.append(max(covered))
    return min(ready, default=None)


_SCAN = st.tuples(st.sampled_from(sorted(CONTEXT_AGENTS)), st.integers(0, 240),
                  st.integers(0, 30), st.sampled_from(["ok", "ok", "error"]))
_REBUILD = st.tuples(st.integers(0, 240), st.integers(0, 30),
                     st.sampled_from(["ok", "ok", "error"]))


@settings(max_examples=10, deadline=None)
@given(scans=st.lists(_SCAN, max_size=8, unique_by=lambda s: (s[0], s[1] + s[2])),
       rebuilds=st.lists(_REBUILD, min_size=1, max_size=3, unique_by=lambda r: r[0] + r[1]),
       sessions=st.lists(st.sampled_from(sorted(CONTEXT_AGENTS)), max_size=3, unique=True))
def test_episode_watermark_waits_for_each_source_scan_finished_before_the_rebuild_started(
        dsn, scans, rebuilds, sessions):
    """47d96d2: a scan that finishes while the sink's rebuild runs is not in that rebuild, so it
    cannot move the watermark. Scans of this machine count only when finished before the newest
    successful rebuild started, one per observed source, and a source with no such scan holds the
    watermark (None). Another machine's scans never count. Teacher paths see Claude Code only."""
    assume(any(status == "ok" for _, _, status in rebuilds))
    base = datetime.now(timezone.utc) + timedelta(days=60)   # later than every other fixture row
    machine, rebuild_machine = f"prop-{uuid.uuid4().hex}", f"sink-prop-{uuid.uuid4().hex}"
    scan_times = [(c, base + timedelta(minutes=s), base + timedelta(minutes=s + d), status)
                  for c, s, d, status in scans]
    rebuilt = max(base + timedelta(minutes=s) for s, _, status in rebuilds if status == "ok")
    try:
        with connect(dsn) as conn:
            for c, start, finish, status in scan_times:
                conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                             "finished_at, status, events, human) "
                             "VALUES (%s, %s, %s, %s, %s, 0, 0)",
                             (machine, c, start, finish, status))
            for s, d, status in rebuilds:
                conn.execute("INSERT INTO agents.collector_scan (machine, collector, started_at, "
                             "finished_at, status, events, human) "
                             "VALUES (%s, 'episode_link', %s, %s, %s, 0, 0)",
                             (rebuild_machine, base + timedelta(minutes=s),
                              base + timedelta(minutes=s + d), status))
            for i, agent in enumerate(sessions):
                conn.execute("INSERT INTO agents.event_session (event_id, machine, agent, "
                             "session_id, run_origin) VALUES (%s, %s, %s, 's', 'interactive')",
                             (f"{machine}-s{i}", machine, agent))
            conn.commit()
        cfg = Config(machine=machine, agents=(), webhook_url=None, webhook_secret=None,
                     pg_dsn=dsn, home=Path("."))
        assert Source(cfg).episodes_ready() == _watermark(
            scan_times, sessions, rebuilt, {"claude_code"})
        assert Source(cfg, local_context=True).episodes_ready() == _watermark(
            scan_times, sessions, rebuilt, CONTEXT_AGENTS)
    finally:
        with connect(dsn) as conn:
            conn.execute("DELETE FROM agents.collector_scan WHERE machine = %s OR machine = %s",
                         (machine, rebuild_machine))
            conn.execute("DELETE FROM agents.event_session WHERE machine = %s", (machine,))
            conn.commit()


# The split as it was: five rows per usage row, then one group per day and token type.
SPLIT_PER_ROW = """
SELECT time_bucket('1 day', ts, current_setting('TimeZone')) AS time, t.kind AS metric,
       sum(t.val) AS tokens
FROM agents.usage_event e
CROSS JOIN LATERAL (VALUES
  ('input', e.input_tokens),
  ('output_excl_reasoning', e.output_tokens - coalesce(e.reasoning_tokens, 0)),
  ('cache_read', e.cache_read_tokens), ('cache_write', e.cache_write_tokens),
  ('reasoning', coalesce(e.reasoning_tokens, 0))) AS t(kind, val)
WHERE machine = 'day-panels'
GROUP BY 1, t.kind ORDER BY time ASC, metric ASC"""


def test_day_panels_keep_their_numbers_and_split_days_instead_of_rows(dsn):
    dashboard = json.loads((SINK_STACK / "grafana/dashboards/agents-usage.json").read_text())
    panels = {p["id"]: p["targets"][0]["rawSql"] for p in dashboard["panels"]
              if p["id"] in (6, 9, 10, 11, 12)}
    for panel_id, sql in panels.items():
        sql = sql.replace("$__timeFilter(ts)", "ts BETWEEN '2026-10-01Z' AND '2026-11-30Z'")
        for field, values in (("machine", "'day-panels'"), ("agent", "'claude_code','codex'"),
                              ("model", "'m','unknown'")):
            sql = sql.replace("${" + field + ":sqlstring}", values)
        panels[panel_id] = sql
    split = panels[11]

    with connect(dsn) as conn:
        # Every 30 minutes across the days the clocks go back in Amsterdam and the Azores.
        # The first days have no reasoning count at all, which must still show as 0.
        conn.execute("""
            INSERT INTO agents.usage_event (event_id, ts, machine, agent, kind, model, input_tokens,
                output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, total_tokens)
            SELECT 'day-panels-' || i, '2026-10-22Z'::timestamptz + i * interval '30 minutes',
                   'day-panels', CASE WHEN i % 3 = 0 THEN 'codex' ELSE 'claude_code' END,
                   CASE WHEN i % 7 = 0 THEN 'human' ELSE 'agent' END,
                   CASE WHEN i % 5 > 0 THEN 'm' END,
                   i, 2 * i, 3 * i, 4 * i, CASE WHEN i % 3 = 0 AND i > 200 THEN i END, 10 * i
            FROM generate_series(1, 600) i""")
        for zone in ("Europe/Amsterdam", "America/Sao_Paulo", "Asia/Kolkata", "UTC"):
            conn.execute("SELECT set_config('TimeZone', %s, true)", (zone,))
            for sql in panels.values():
                old = SPLIT_PER_ROW if sql is split else sql.replace(
                    "date_trunc('day', ts)", "time_bucket('1 day', ts, current_setting('TimeZone'))")
                result, expected = conn.execute(sql), conn.execute(old)
                assert [c.name for c in result.description] == [c.name for c in expected.description]
                rows = result.fetchall()
                assert rows == expected.fetchall()
                assert rows

        # The Azores repeat the hour after midnight. time_bucket put its first pass in the day before.
        conn.execute("SET LOCAL TimeZone = 'Atlantic/Azores'")
        days = [(time.date(), tokens) for time, metric, tokens in conn.execute(split)
                if metric == "input"]
        assert days == conn.execute(
            "SELECT ts::date, sum(input_tokens) FROM agents.usage_event "
            "WHERE machine = 'day-panels' GROUP BY 1 ORDER BY 1").fetchall()

        plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + split).fetchone()[0][0]["Plan"]
        conn.rollback()  # leave no rows for other tests

    def nodes(node):
        yield node
        for child in node.get("Plans", []):
            yield from nodes(child)

    assert [n["Actual Loops"] for n in nodes(plan) if n["Node Type"] == "Values Scan"] == [len(days)]


def _follow_through(activity, shipped, commits):
    """The rule, one commit at a time: the last episode shipped strictly before the commit, and more
    than 30 days from it to the repo's first activity strictly after it."""
    def quiet(repo, ts):
        last = max((s for r, s in shipped if r == repo and s < ts), default=None)
        return last is not None and min(a for r, a in activity if r == repo and a > last) \
            > last + timedelta(days=30)
    return sorted((ts, repo or "", quiet(repo, ts)) for repo, ts in commits)


def _rows_read(plan: dict) -> int:
    seen = sum(plan.get(k, 0) for k in ("Actual Rows", "Rows Removed by Filter",
                                        "Rows Removed by Join Filter")) * plan["Actual Loops"]
    return int(seen) + sum(map(_rows_read, plan.get("Plans", ())))


def _check_follow_through(dsn, activity, shipped, extra=()):
    """Compare the view with the rule. activity: (repo, day, kind); shipped: (repo, day); extra:
    activity the view must leave out of the answer, as (repo, day, kind, session, sha)."""
    def at(day):
        return T0 + timedelta(days=day)
    rows = [(r, d, k, "ft", f"{i:07x}") for i, (r, d, k) in enumerate(activity)] + list(extra)
    with connect(dsn) as conn:
        conn.execute("SET LOCAL timezone = 'UTC'")
        for table in ("activity_event", "event_session", "episode", "commit_outcome"):
            conn.execute(f"DELETE FROM agents.{table}")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO agents.activity_event (event_id, ts, machine, agent, kind, session_id, "
                "attrs) VALUES (%s, %s, 't', 'claude_code', %s, %s, %s)",
                [(f"ft{i}", at(d), k, session,
                  json.dumps({"repo_key": r} | ({"sha": sha} if k == "commit" else {})))
                 for i, (r, d, k, session, sha) in enumerate(rows)])
            for repo, day in shipped:
                episode_id = uuid.uuid4()
                cur.execute("INSERT INTO agents.episode VALUES (%s, %s, %s, 1, 1, 1, 1, 0, "
                            "'shipped', 'git', false)", (episode_id, at(day), at(day)))
                cur.execute("INSERT INTO agents.episode_member VALUES (%s, 'ft', 'seed', %s)",
                            (episode_id, [repo]))
        conn.execute("INSERT INTO agents.event_session (event_id, machine, agent, session_id, "
                     "run_origin) VALUES ('ft', 't', 'claude_code', 'ft-scripted', 'subagent')")
        conn.execute("INSERT INTO agents.commit_outcome VALUES ('5bbbbbb', 'k', 'superseded', "
                     "NULL, %s)", (T0,))
        for table in ("activity_event", "episode", "episode_member"):
            conn.execute(f"ANALYZE agents.{table}")
        got = conn.execute("SELECT ts, coalesce(repo_key, ''), follow_through "
                           "FROM agents.follow_through_commit").fetchall()
        plan = conn.execute("EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) "
                            "SELECT * FROM agents.follow_through_commit").fetchone()[0][0]["Plan"]
        conn.rollback()
    counted = [(r, at(d)) for r, d, _k, session, _sha in rows if r and session == "ft"]
    assert sorted(got) == _follow_through(counted, [(r, at(d)) for r, d in shipped],
                                          [(r, at(d)) for r, d, k in activity if k == "commit"])
    return got, _rows_read(plan)


def test_follow_through_counts_a_commit_only_after_more_than_30_quiet_days(dsn):
    got, _ = _check_follow_through(
        dsn,
        [("quiet", -1, "commit"), ("quiet", 31, "commit"), ("quiet", 32, "commit"),
         ("exactly-30", 30, "commit"),
         ("busy", 1, "link"), ("busy", 40, "commit"),
         ("active-as-it-shipped", 0, "link"), ("active-as-it-shipped", 31, "commit"),
         ("commit-as-the-next-one-shipped", 40, "commit"),
         ("shipped-again", 36, "commit"), ("two-episodes-at-once", 31, "commit"),
         ("never-shipped", 50, "commit"), (None, 60, "commit"), ("", 61, "commit"),
         ("scripted-between", 31, "commit"), ("superseded-between", 31, "commit")],
        [("quiet", 0), ("exactly-30", 0), ("busy", 0), ("active-as-it-shipped", 0),
         ("commit-as-the-next-one-shipped", 0), ("commit-as-the-next-one-shipped", 40),
         ("shipped-again", 0), ("shipped-again", 35), ("two-episodes-at-once", 0),
         ("two-episodes-at-once", 0), ("scripted-between", 0), ("superseded-between", 0),
         ("no-activity-since", 0)],
        [("quiet", 33, "commit", "ft", "0000001ABC"),              # the same commit, logged again
         ("scripted-between", 1, "commit", "ft-scripted", "5aaaaaa"),
         ("superseded-between", 1, "commit", "ft", "5bbbbbb")])    # gone from git, still activity
    assert sorted((repo, (ts - T0).days) for ts, repo, follow in got if follow) == [
        ("active-as-it-shipped", 31), ("commit-as-the-next-one-shipped", 40), ("quiet", 31),
        ("quiet", 32), ("scripted-between", 31), ("two-episodes-at-once", 31)]


def test_follow_through_reads_a_busy_repo_a_fixed_number_of_times(dsn):
    rng = random.Random(7)
    kinds = ("commit", "link", "pr")
    # Whole days, so that activity and shipped episodes often fall on the same instant.
    activity = [(f"r{r}", rng.randrange(400), rng.choice(kinds)) for r in range(40) for _ in range(8)]
    shipped = [(f"r{r}", rng.randrange(400)) for r in range(40) for _ in range(4)]
    activity += [("busy", rng.randrange(400), rng.choice(kinds)) for _ in range(1500)]
    shipped += [("busy", rng.randrange(400)) for _ in range(300)]
    got, read = _check_follow_through(dsn, activity, shipped)
    assert {follow for *_, follow in got} == {True, False}
    # A lookup per shipped episode or per commit reads far more than 100 times the input here.
    assert read < 40 * (len(activity) + len(shipped))
