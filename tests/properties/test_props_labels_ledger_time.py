"""Properties that pin past fixes in ledger-zone day bucketing and in the label pipeline.

Covered: 5802ed7 and its cherry-pick 8db883c (ledger days, history steers, split sides),
053df33 and 026cdd2 (old replay jobs and records saved without a zone), 5cbb5f1 (episode days),
20f8966 (local estimate ids), 705b80d (revision ids, split sides of titles, precision bar),
e5cd33a (calibration for another prompt, episode day window).

Not covered here: 50aea14 and d19df08 (SQL that runs only on Postgres with Timescale;
tests/pipeline/test_sink_sql.py covers it under AUT_TEST_PG_DSN), 47d96d2 (the episode watermark
is SQL), the outcome unit timestamp, AW outage and Claude-only filters of 705b80d (they need a
Source with contract-3 attributes or a fake), and the git-days part of e5cd33a (it needs real git
repositories).

Day bucketing is checked with the machine zone chosen by Hypothesis too (``TZ`` plus
``time.tzset``), because the bug was the machine zone leaking into ledger days. The ledger zone is
passed explicitly to every helper that takes a zone. Windows has no ``time.tzset``, so the tests
that choose the machine zone are skipped there (``POSIX_ONLY``); the rest run everywhere.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from agent_usage_tracker import config, history_steers
from agent_usage_tracker.label import bakeoff, core, evalset, local, replay, run, tasks

ZONES = [
    "UTC",
    "Europe/Amsterdam",
    "Europe/London",
    "Atlantic/Reykjavik",
    "America/New_York",
    "Asia/Tokyo",
    "Asia/Kolkata",
    "Asia/Kathmandu",
    "Australia/Lord_Howe",
    "Pacific/Auckland",
    "Pacific/Kiritimati",
    "America/Havana",
    "Africa/Cairo",
    "Asia/Beirut",
    "America/Sao_Paulo",
]
ZONE = st.sampled_from(ZONES)

# machine_zone changes the machine zone through TZ and time.tzset, which Windows does not have.
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="time.tzset is POSIX-only")


def _midnight(d: date, tz: ZoneInfo) -> datetime:
    """The midnight that starts ledger day ``d`` in ``tz``."""
    return core.local_midnight(d, tz)


def _days(since: datetime, until: datetime, tz: ZoneInfo) -> list[date]:
    return list(core.local_days(since, until, tz))


@contextlib.contextmanager
def machine_zone(name: str) -> Iterator[None]:
    """Make ``name`` the machine's zone, as TZ does for a real process."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


def _cfg(home: Path, **kw: object) -> config.Config:
    base: dict[str, object] = dict(
        machine="t", agents=(), webhook_url=None, webhook_secret=None, pg_dsn=None, home=home
    )
    return config.Config(**{**base, **kw})  # type: ignore[arg-type]


# --- 5802ed7, 8db883c: one ledger day is one day, whatever the machine zone ---------------------


@given(
    machine=ZONE,
    tz_name=ZONE,
    first=st.dates(date(2015, 1, 1), date(2026, 12, 1)),
    n=st.integers(1, 40),
    data=st.data(),
)
@POSIX_ONLY
def test_label_days_are_ledger_days_in_any_zone(machine, tz_name, first, n, data):
    """5802ed7, 8db883c: local_midnight and local_days counted days in the machine's zone, so with
    ledger_timezone=Asia/Tokyo on a UTC machine one Tokyo day became two episode-day units. The
    midnights of ledger days d..d+n must give back exactly the days d..d+n-1, and every UTC
    instant between two of those midnights must fall on the ledger day that the zone names."""
    tz = ZoneInfo(tz_name)
    last = first + timedelta(days=n)
    with machine_zone(machine):
        start, end = _midnight(first, tz), _midnight(last, tz)
        assert _days(start, end, tz) == [first + timedelta(days=i) for i in range(n)]
        instant = datetime.fromtimestamp(
            data.draw(st.integers(int(start.timestamp()), int(end.timestamp()) - 1)), timezone.utc
        )
        day = instant.astimezone(tz).date()
        assert first <= day < last
        assert _midnight(day, tz) <= instant < _midnight(day + timedelta(days=1), tz)


# every function that puts a unit on a side of the gold split (a title is keyed by its id, 705b80d)
SPLIT_SIDES = ("fold", "final_test", "in_encoder_train_split")


@given(
    machine=ZONE,
    ledger=ZONE,
    day=st.dates(date(2024, 1, 1), date(2026, 12, 1)),
    x=st.integers(0, 86399),
    y=st.integers(0, 86399),
)
@POSIX_ONLY
def test_two_units_on_one_ledger_day_share_a_split_side_in_any_machine_zone(
    machine, ledger, day, x, y
):
    """5802ed7: the split keys named the machine's day, so two steers on one ledger day could land
    on different sides of a split when the machine zone and the ledger zone disagreed about where
    the day began. Any two instants on one ledger day must be on the same side of every split,
    whatever the machine zone."""
    tz = ZoneInfo(ledger)
    start = datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(timezone.utc)
    a = start + timedelta(seconds=x)
    b = start + timedelta(seconds=y)
    assume(a.astimezone(tz).date() == day == b.astimezone(tz).date())
    steer = tasks.TASKS["steer_intent"]
    first, second = steer.request("steer", "a", a, {}), steer.request("steer", "b", b, {})
    sides = [getattr(evalset, name) for name in SPLIT_SIDES]
    with machine_zone(machine):
        for side in sides:
            assert side(first, tz) == side(second, tz), side.__name__


@settings(max_examples=25)  # each example writes two history files
@POSIX_ONLY
@given(
    machine=ZONE,
    tz_name=ZONE,
    codex=st.lists(
        st.integers(
            int(datetime(2026, 2, 8, tzinfo=timezone.utc).timestamp()),
            int(datetime(2026, 10, 6, tzinfo=timezone.utc).timestamp()),
        ),
        max_size=12,
    ),
    claude=st.lists(
        st.integers(
            int(datetime(2026, 2, 28, tzinfo=timezone.utc).timestamp()),
            int(datetime(2026, 4, 22, tzinfo=timezone.utc).timestamp()),
        ),
        max_size=12,
    ),
)
def test_history_steer_estimates_bucket_by_ledger_day(machine, tz_name, codex, claude):
    """5802ed7, 8db883c: history-steers bucketed steers in the machine's zone and stamped the
    estimate at machine noon. Every estimate row must count the steers of one ledger day and sit
    at noon of that day in the ledger zone, for any machine zone."""
    tz = ZoneInfo(tz_name)
    with tempfile.TemporaryDirectory() as tmp, machine_zone(machine):
        home = Path(tmp)
        for rel, key, scale, stamps in (
            (".codex/history.jsonl", "ts", 1, codex),
            (".claude/history.jsonl", "timestamp", 1000, claude),
        ):
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            text_key = "text" if key == "ts" else "display"
            (home / rel).write_text(
                "".join(
                    json.dumps({text_key: "carry on with the export", key: t * scale}) + "\n"
                    for t in stamps
                )
            )
        rows = history_steers.estimates(_cfg(home, ledger_timezone=tz_name), set())
    for agent, stamps in (("codex", codex), ("claude_code", claude)):
        _rel, _tk, _key, _scale, first, last = history_steers.SOURCES[agent]
        want = Counter(
            d for d in (datetime.fromtimestamp(t, tz).date() for t in stamps) if first <= d <= last
        )
        got = {}
        for row in (r for r in rows if r.agent == agent):
            at = datetime.fromisoformat(row.ts)
            assert at.hour == 12 and at.utcoffset() == tz.utcoffset(at.replace(tzinfo=None))
            got[at.date()] = row.attrs["count"]
        assert got == dict(want)


# --- 053df33, 026cdd2: an old record or job goes on only when the zones agree ------------------


@given(saved=ZONE, current=ZONE)
def test_a_saved_record_holds_only_under_its_own_ledger_zone(saved, current):
    """053df33: gold, silver, eval records, encoders and choices record ledger_timezone, and a
    reader must leave out another zone's. A record with a zone holds exactly when it is the
    reader's zone, whatever the machine zone is."""
    assert config.record_zone_ok({"ledger_timezone": saved}, current) == (saved == current)


@settings(max_examples=10)  # the oracle checks every whole hour since 2024 in each example
@POSIX_ONLY
@given(machine=ZONE, zone=ZONE)
def test_a_record_without_a_zone_holds_only_where_the_machine_agrees_since_2024(machine, zone):
    """053df33: a record saved before the zone was recorded counted days in the machine's zone, so
    it holds only when that zone has the ledger zone's UTC offset at every whole hour since
    2024-01-01. The oracle below checks each hour directly, not by midnights."""
    tz = ZoneInfo(zone)
    start = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())
    stop = int(datetime.now(timezone.utc).timestamp())
    with machine_zone(machine):
        agrees = all(
            datetime.fromtimestamp(t, timezone.utc).astimezone().utcoffset()
            == datetime.fromtimestamp(t, tz).utcoffset()
            for t in range(start, stop + 1, 3600)
        )
        config._machine_agrees_since_2024.cache_clear()
        try:
            assert config.record_zone_ok({}, zone) == agrees
        finally:
            config._machine_agrees_since_2024.cache_clear()


@settings(max_examples=50)  # each example checks every hour of a range, a day either side
@POSIX_ONLY
@given(
    machine=ZONE,
    tz_name=ZONE,
    since=st.dates(date(2024, 1, 1), date(2026, 11, 1)),
    span=st.integers(0, 30),
    data=st.data(),
)
def test_old_replay_job_resumes_only_when_machine_days_match(machine, tz_name, since, span, data):
    """053df33, 026cdd2: a replay job saved before its zone was recorded counted days and hours in
    the machine zone. It may go on only when every instant of its range (a day either side) sits
    on the same calendar day in the machine zone and the ledger zone. Checking midnights alone
    slip through a DST jump just after the range. A machine whose zone is the ledger zone must
    always be let through."""
    until = since + timedelta(days=span)
    manifest = {"since": since.isoformat(), "until": until.isoformat()}
    cfg = _cfg(Path("."), ledger_timezone=tz_name)
    tz = ZoneInfo(tz_name)
    with machine_zone(machine):
        ok = replay._machine_days_match(manifest, cfg)
        if machine == tz_name:
            assert ok
        if ok:
            lo = datetime.combine(
                since - timedelta(days=1), datetime.min.time(), timezone.utc
            ).timestamp()
            hi = datetime.combine(
                until + timedelta(days=1), datetime.min.time(), timezone.utc
            ).timestamp()
            for t in data.draw(st.lists(st.floats(lo, hi), min_size=5, max_size=5)):
                moment = datetime.fromtimestamp(t, timezone.utc)
                assert moment.astimezone().date() == moment.astimezone(tz).date()


# --- 5cbb5f1: an episode day holds only what its episode and that local day hold ----------------

T0 = datetime(2026, 11, 2, 6, 0, tzinfo=timezone.utc)


def _at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


@settings(max_examples=50)  # each example builds and checks every episode-day unit
@POSIX_ONLY
@given(machine=ZONE, ledger=ZONE, data=st.data())
def test_episode_days_hold_only_rows_inside_their_episode_and_day(machine, ledger, data):
    """5cbb5f1: two episodes sharing a session each got every steer and activity row of that
    session, and a day's work crossed the episode's own start and end. Each (episode, day) unit
    must hold exactly the rows of its episode's sessions that fall inside the episode's span and
    on that day (the ledger day, which 5802ed7 made the day; the machine zone is not used), and
    every such steer on a wanted day must appear in each covering episode."""
    sessions = ["s1", "s2", "s3"]
    n_eps = data.draw(st.integers(1, 3))
    episodes = []
    for i in range(n_eps):
        first = data.draw(st.integers(0, 4 * 24 * 60))
        episodes.append(
            {
                "id": f"e{i}",
                "first_ts": _at(first),
                "last_ts": _at(first + data.draw(st.integers(0, 3 * 24 * 60))),
                "sessions": data.draw(st.sets(st.sampled_from(sessions), min_size=1)),
            }
        )
    of_session: dict[str, list] = {}
    for ep in episodes:
        for sid in sorted(ep["sessions"]):
            of_session.setdefault(sid, []).append(ep)
    rows = st.lists(
        st.tuples(st.sampled_from(sessions), st.integers(-60, 8 * 24 * 60)), max_size=15
    )
    steers = [
        {"event_id": f"u{i}", "session_id": s, "ts": _at(m)}
        for i, (s, m) in enumerate(data.draw(rows))
    ]
    acts = [
        {"event_id": f"a{i}", "session_id": s, "ts": _at(m)}
        for i, (s, m) in enumerate(data.draw(rows))
    ]
    zone = ZoneInfo(ledger)
    with machine_zone(machine):
        every = {r["ts"].astimezone(zone).date() for r in steers + acts}
        wanted = data.draw(st.sets(st.sampled_from(sorted(every)))) if every else set()
        days = tasks._episode_days(steers, acts, of_session, wanted, zone)
        by_id = {ep["id"]: ep for ep in episodes}
        for (eid, day), unit in days.items():
            ep = by_id[eid]
            assert day in wanted and unit["steers"]
            for r in unit["steers"] + unit["acts"]:
                assert r["session_id"] in ep["sessions"]
                assert ep["first_ts"] <= r["ts"] <= ep["last_ts"]
                assert r["ts"].astimezone(zone).date() == day
        for r in steers:
            day = r["ts"].astimezone(zone).date()
            for ep in of_session.get(r["session_id"], ()):
                inside = ep["first_ts"] <= r["ts"] <= ep["last_ts"] and day in wanted
                held = (ep["id"], day) in days and r in days[(ep["id"], day)]["steers"]
                assert held == inside
        for a in acts:
            day = a["ts"].astimezone(zone).date()
            for ep in of_session.get(a["session_id"], ()):
                unit = days.get((ep["id"], day))
                inside = unit is not None and ep["first_ts"] <= a["ts"] <= ep["last_ts"]
                assert (unit is not None and a in unit["acts"]) == inside


# --- 20f8966: a revised input is a new local-estimate event ------------------------------------

FACT_VALUES = st.one_of(st.text(max_size=12), st.integers(-5, 5), st.booleans())
FACTS = st.dictionaries(
    st.text("abcxyz", min_size=1, max_size=4), FACT_VALUES, min_size=1, max_size=4
)


def _local_event(facts: dict, score: float):
    req = tasks.TASKS["steer_intent"].request(
        "steer", "u", datetime(2026, 11, 5, tzinfo=timezone.utc), dict(facts)
    )
    labels = [c["id"] for c in req.candidates]
    rest = (1 - score) / (len(labels) - 1)
    res = core.Response(
        dist={k: (score if k == labels[0] else rest) for k in labels},
        chosen=labels[0],
        prob=score,
        below_tau=False,
        model_id="m",
        model_rev="r",
        prompt_ver="p",
        calib_ver="c",
    )
    backend = SimpleNamespace(
        row={"minimum_score": 0.5, "source_eval_sha256": "a" * 64},
        recipe={"members": []},
        policy_id="b" * 64,
    )
    return local.decorate(core.label_event(req, res), req, backend, score)


@given(
    first=FACTS,
    second=FACTS,
    s1=st.floats(0.05, 0.95),
    s2=st.floats(0.05, 0.95),
    order=st.randoms(use_true_random=False),
)
def test_local_estimate_id_follows_the_input_not_the_run(first, second, s1, s2, order):
    """20f8966: a local estimate's id ignored its input, so a revised unit under the same policy
    overwrote the old estimate at the sink, even when the new one came out 'unknown'. The same
    facts (in any key order) under one policy must keep one id and one input_hash whatever the
    score or run time; different facts must get a different id and hash."""
    keys = list(first)
    order.shuffle(keys)
    shuffled = {k: first[k] for k in keys}
    a = _local_event(first, s1)
    b = _local_event(shuffled, s2)
    assert a.event_id == b.event_id and a.attrs["input_hash"] == b.attrs["input_hash"]
    c = _local_event(second, s2)
    if json.dumps(first, sort_keys=True) != json.dumps(second, sort_keys=True):
        assert a.event_id != c.event_id and a.attrs["input_hash"] != c.attrs["input_hash"]
    else:
        assert a.event_id == c.event_id


# --- 705b80d: current label, event id, stable split sides and the precision bar ----------------

LABELLED_AT = st.one_of(
    st.none(),
    st.datetimes(datetime(2026, 11, 1), datetime(2026, 11, 9)).map(
        lambda d: d.isoformat(timespec="milliseconds") + "+00:00"
    ),
)


@given(
    rows=st.lists(
        st.tuples(
            st.integers(1, 3), LABELLED_AT, st.sampled_from(["stop", "framing"]), st.booleans()
        ),
        min_size=1,
        max_size=8,
        unique_by=lambda r: r[:2],
    ),
    order=st.randoms(use_true_random=False),
)
def test_current_label_is_the_newest_run_whatever_the_row_order(rows, order):
    """705b80d: a later calibrated run of a unit must win over an earlier uncalibrated one. With
    labelled_at on every row the current label is the one with the newest (task_ver,
    labelled_at), a row with no labelled_at loses, and the answer does not depend on row order."""

    def event(i, row):
        ver, at, label, below = row
        attrs = {
            "task": "steer_intent",
            "unit": "steer",
            "unit_id": "u",
            "task_ver": ver,
            "label": label,
            "below_tau": below,
            "p": 0.9,
            "model_id": "m",
        }
        if at is not None:
            attrs["labelled_at"] = at
        return (f"e{i:02d}", "2026-11-05T00:00:00+00:00", attrs)

    events = [event(i, r) for i, r in enumerate(rows)]
    shuffled = list(events)
    order.shuffle(shuffled)
    (got,) = core.current_labels(shuffled)
    want = max(events, key=lambda e: (e[2]["task_ver"], e[2].get("labelled_at") or "", e[0]))
    assert (got["label"], got["below_tau"], got["task_ver"]) == (
        want[2]["label"],
        want[2]["below_tau"],
        want[2]["task_ver"],
    )


@given(
    unit_id=st.text("abcdef0123", min_size=1, max_size=8),
    rev=st.one_of(st.none(), st.text("xyz", min_size=1, max_size=4)),
    other=st.text("xyz", min_size=1, max_size=4),
    at=LABELLED_AT,
    later=LABELLED_AT,
)
def test_label_event_id_follows_the_revision_not_the_run_time(unit_id, rev, other, at, later):
    """705b80d: an episode that changed was never re-asked, because its label id did not move.
    The id must change with the unit's revision, and must not change with labelled_at, so a rerun
    of an unchanged unit is still a no-op at the sink. The row keeps the run's labelled_at."""
    task = tasks.TASKS["soft_outcome"]
    ts = datetime(2026, 11, 5, tzinfo=timezone.utc)
    res = core.Response(
        dist={"resolved": 1.0},
        chosen="resolved",
        prob=1.0,
        below_tau=False,
        model_id="m",
        model_rev="r",
        prompt_ver="p",
        calib_ver="c",
    )

    def event(revision, run_at):
        req = task.request("episode", unit_id, ts, {}, rev=revision)
        return core.label_event(req, res, run_at)

    a, b, c = event(rev, at), event(rev, later), event(other, at)
    assert a.event_id == b.event_id
    assert (a.event_id == c.event_id) == (rev == other)
    if at is not None:
        assert a.attrs.get("labelled_at") == at



@given(
    unit_id=st.text("abcdef0123", min_size=1, max_size=8),
    seen=st.datetimes(
        datetime(2026, 1, 1), datetime(2026, 12, 31), timezones=st.just(timezone.utc)
    ),
    moved=st.integers(-90 * 24 * 60, 90 * 24 * 60),
    machine=ZONE,
)
@POSIX_ONLY
def test_a_window_title_keeps_its_split_side_when_its_first_sight_moves(
    unit_id, seen, moved, machine
):
    """705b80d: a title's ts is its first sight inside the window read, which moves from run to
    run, so splitting titles by that day let one title cross between calibration and report. A
    title's side of every split must follow its unit_id alone, whatever the machine zone."""
    task = tasks.TASKS["aw_title_relevance"]
    a = task.request("aw_title", unit_id, seen, {})
    b = task.request("aw_title", unit_id, seen + timedelta(minutes=moved), {})
    sides = [getattr(evalset, name) for name in SPLIT_SIDES]
    with machine_zone(machine):
        for side in sides:
            assert side(a, ZoneInfo(machine)) == side(b, ZoneInfo(machine)), side.__name__


PRECISION = st.one_of(st.none(), st.floats(0.0, 1.0))


@given(precisions=st.lists(PRECISION, min_size=1, max_size=5), floor=st.floats(0.5, 0.99))
def test_report_fails_the_bar_when_any_label_is_under_the_precision_floor(precisions, floor):
    """705b80d: the bake-off bar ignored precision, so a backend whose label was right too rarely
    at its tau could still be chosen. The bar must name exactly the labels whose precision at tau
    is under the floor; a label with no precision (no items at its tau) is not judged."""
    record = {
        "coverage": 1.0,
        "n_held": 1,
        "per_label": {
            f"l{i}": {"precision_at_tau": p, "recall_at_tau": None, "share_error_pp": 0.0}
            for i, p in enumerate(precisions)
        },
    }
    named = [f"l{i} precision {p}" for i, p in enumerate(precisions) if p is not None and p < floor]
    assert bakeoff.failures(record, floor, 0.0, 0.0) == named


# --- e5cd33a: a calibration for another prompt, and a window with no rebuild -------------------


@settings(max_examples=25)  # each example writes a label file
@given(
    task=st.sampled_from(sorted(tasks.TASKS)),
    version=st.integers(1, 5),
    saved_task=st.sampled_from(sorted(tasks.TASKS)),
    saved_version=st.integers(1, 5),
    saved_prompt=st.integers(0, 4) | st.none(),
)
def test_a_calibration_labels_only_the_prompt_it_was_chosen_for(
    task, version, saved_task, saved_version, saved_prompt
):
    """e5cd33a: load_choice trusted a saved tau and temperature after the task or prompt changed,
    so new prompts were labelled with stale calibration. A saved choice must apply exactly when
    its prompt_ver names this task, its version and the current PROMPT_VER, else the task runs
    uncalibrated (the default Choice, which no label passes)."""
    prompt_ver = None if saved_prompt is None else (f"{saved_task}@{saved_version}/p{saved_prompt}")
    entry = {"tau": {"stop": 0.7}, "prompt_ver": prompt_ver}
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "label.json").write_text(json.dumps({"tasks": {task: entry}}))
        with mock.patch.dict(os.environ, {"AUT_CONFIG": str(Path(tmp) / "config.toml")}):
            with contextlib.redirect_stderr(io.StringIO()):
                choice = core.load_choice(task, version)
    current = prompt_ver == f"{task}@{version}/p{core.PROMPT_VER}"
    assert choice.tau == ({"stop": 0.7} if current else {})


EPISODE_TASKS = sorted(run._EPISODE_TASKS)


@POSIX_ONLY
@given(
    machine=ZONE,
    since=st.datetimes(
        datetime(2026, 1, 1), datetime(2026, 12, 1), timezones=st.just(timezone.utc)
    ),
    ago=st.integers(0, 40 * 24 * 60),
    lag=st.none() | st.integers(0, 60 * 24 * 60),
    name=st.sampled_from(EPISODE_TASKS),
)
def test_episode_day_window_never_runs_past_the_rebuilt_days(machine, since, ago, lag, name):
    """e5cd33a: with no rebuild known (ready None) an episode task's window ran to today's
    midnight, so days whose episodes were not rebuilt yet were labelled and passed for good.
    Without a rebuild the window must be empty; with one it must stop at the midnight that starts
    the rebuilt day, and never at a later day than today's."""
    now = since + timedelta(minutes=ago)
    ready = None if lag is None else now - timedelta(minutes=lag)
    with machine_zone(machine):
        start, until = run._day_window(name, {}, since, now, ready=ready, tz=ZoneInfo(machine))
        zone = ZoneInfo(machine)

        def midnight(moment: datetime) -> datetime:
            # Where a zone skips midnight (Havana's spring forward), the day starts at 01:00.
            # The platform's own conversion lands an hour before that, on the previous day.
            return datetime.combine(moment.astimezone().date(), datetime.min.time(), zone)

        today = midnight(now)
        assert until >= start
        if ready is None:
            assert until == start
        else:
            rebuilt = midnight(ready)
            assert until <= max(start, rebuilt) and until <= max(start, today)
