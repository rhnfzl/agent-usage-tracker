"""Hermetic tests for the sink boundary: the connect point, the webhook fallback, and
the failures every urllib caller must survive.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import re
import sys
import tempfile
import types
from pathlib import Path

import pytest

from agent_usage_tracker import pricing, push, sink
from agent_usage_tracker.collectors import cursor_api
from agent_usage_tracker.config import AutError, Config
from agent_usage_tracker.event import (ActivityEvent, CollectorUnavailable, EventSession,
                                       UsageEvent)
from fake_psycopg import _fake_psycopg
from test_sink_sql import SINK_STACK

WEBHOOK = "https://hooks.example/h"
DSN = "postgresql://localhost/agents"


def _cfg(webhook: str | None = WEBHOOK, dsn: str | None = DSN, **kw) -> Config:
    return Config(machine="test", agents=(), webhook_url=webhook,
                  webhook_secret="s" if webhook else None, pg_dsn=dsn,
                  home=Path(tempfile.gettempdir()), **kw)


def _usage(session: bool = True) -> UsageEvent:
    return UsageEvent(event_id="u1", ts="2026-07-18T09:00:00Z", agent="fake", model="m",
                      provider="p", machine="test",
                      session=EventSession("s1", None, "interactive", None) if session else None)


def _act() -> ActivityEvent:
    return ActivityEvent(event_id="a1", ts="2026-07-18T09:00:00Z", agent="fake", kind="steer",
                         session_id="s1", turn_id=None, attrs={}, machine="test")


def _tables(log: list) -> list[str]:
    return [x if x == "commit" else x[0].split(" (")[0].removeprefix("INSERT INTO ") for x in log]


@contextlib.contextmanager
def _webhook(fn):
    with pytest.MonkeyPatch.context() as m:
        m.setattr(push, "post_webhook", fn)
        yield


def _raiser(exc):
    def post(url, secret, batch, headers=None):
        raise exc
    return post


def test_connect_warns_only_when_tls_is_not_required(monkeypatch) -> None:
    monkeypatch.delenv("PGHOST", raising=False)
    monkeypatch.delenv("PGSSLMODE", raising=False)
    cases = {
        "postgresql://agents_writer:hunter2@db.example:5432/agents": True,
        "postgresql://db.example/agents?sslmode=prefer": True,
        "host=db.example dbname=agents password=hunter2": True,
        "postgresql://db.example/agents?sslmode=require": False,
        "host=db.example sslmode='verify-full'": False,
        "postgresql://db.example/agents?sslmode=disable": False,    # the stated opt-out
        "postgresql://user:pw@localhost:15432/agents": False,       # an SSH tunnel
        "postgresql://127.0.0.1/agents": False,
        "dbname=agents": False,                                     # the local socket
        "postgresql:///agents?host=/var/run/postgresql": False,
        "postgresql://u:hunter2@%2Fvar%2Frun%2Fpostgresql/agents": False,    # libpq's other socket form
    }
    try:
        for dsn, warns in cases.items():
            sink._warn_if_plaintext.cache_clear()
            with contextlib.redirect_stderr(io.StringIO()) as err:
                sink._warn_if_plaintext(dsn)
                sink._warn_if_plaintext(dsn)                        # once per run
            assert err.getvalue().count("\n") == (1 if warns else 0), (dsn, err.getvalue())
            assert "hunter2" not in err.getvalue(), err.getvalue()
    finally:
        sink._warn_if_plaintext.cache_clear()


def test_a_warned_dsn_still_connects() -> None:
    log: list = []
    with _fake_psycopg(log), contextlib.redirect_stderr(io.StringIO()):
        push.insert_pg("postgresql://db.example/agents", [_act()])
    assert _tables(log) == ["agents.activity_event", "commit"], log
    sink._warn_if_plaintext.cache_clear()


@pytest.mark.parametrize("dsn, ours", [
    ("postgresql://db.example/agents?sslmode=require", True),
    ("host=db.example sslmode=require", True),
    ("postgresql://db.example/agents?sslmode=require&keepalives_idle=300", False),
    ("host=db.example sslmode=require keepalives = 0", False),
])
def test_connect_sends_keepalives_unless_the_dsn_sets_them(monkeypatch, dsn, ours) -> None:
    calls: list = []
    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(
        connect=lambda dsn, **kwargs: calls.append((dsn, kwargs))))
    sink.connect(dsn, 7)
    alive = {"keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3}
    assert calls == [(dsn, {"connect_timeout": 7, **(alive if ours else {})})]


def test_webhook_failure_warns_once_and_falls_back() -> None:
    log: list = []
    send = push.make_sender(_cfg())
    # BadStatusLine is no OSError: it must reach the fallback, not escape past it
    with _webhook(_raiser(http.client.BadStatusLine("garbled"))), _fake_psycopg(log), \
            contextlib.redirect_stderr(io.StringIO()) as err:
        send([_usage()])
        send([_usage()])
    assert err.getvalue().count("\n") == 1 and "webhook delivery failed" in err.getvalue()
    assert "BadStatusLine" in err.getvalue(), err.getvalue()
    assert _tables(log).count("agents.usage_event") == 2, log


def test_double_failure_reports_both_causes() -> None:
    log: list = []
    send = push.make_sender(_cfg())
    with _webhook(_raiser(RuntimeError("webhook HTTP 403"))), \
            _fake_psycopg(log, fail_on="usage_event"), \
            contextlib.redirect_stderr(io.StringIO()) as err:
        try:
            send([_usage()])
            raise AssertionError("a double failure must raise")
        except RuntimeError as exc:
            assert "insert failed" in str(exc)
    assert "webhook HTTP 403" in err.getvalue(), err.getvalue()
    assert "commit" not in log, log


def test_webhook_success_sends_every_other_row_over_pg() -> None:
    log: list = []
    posted: list = []
    send = push.make_sender(_cfg())
    with _webhook(lambda url, secret, b, h=None: posted.append(b)), _fake_psycopg(log), \
            contextlib.redirect_stderr(io.StringIO()) as err:
        send([_usage(), _act()])
    assert [e.event_id for e in posted[0]] == ["u1"]
    # one transaction, and never the usage rows the webhook already carried
    assert _tables(log) == ["agents.event_session", "agents.activity_event", "commit"], log
    assert err.getvalue() == "", err.getvalue()

    log.clear()
    with _webhook(lambda url, secret, b, h=None: None), _fake_psycopg(log):
        send([_usage(session=False)])
    assert log == [], "nothing but usage: no connection"


def test_half_cloudflare_config_warns_and_still_sends() -> None:
    for kw, warns in (({"cf_access_client_id": "id"}, True),
                      ({"cf_access_client_secret": "sec"}, True),
                      ({"cf_access_client_id": "id", "cf_access_client_secret": "sec"}, False),
                      ({}, False)):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            assert callable(push.make_sender(_cfg(**kw)))
        assert ("Cloudflare" in err.getvalue()) == warns, (kw, err.getvalue())


def test_heartbeat_warning_keeps_the_message_without_the_credential(monkeypatch) -> None:
    def broken(dsn, rows):
        raise RuntimeError("could not connect:\n  postgresql://aut:hunter2@db.example/agents")
    monkeypatch.setattr(push, "send_scan_rows", broken)
    with contextlib.redirect_stderr(io.StringIO()) as err:
        push.deliver_scan_rows(_cfg(), [{}], "label")
    text = err.getvalue()
    assert text.count("\n") == 1 and "label heartbeat not delivered: RuntimeError" in text, text
    assert "could not connect" in text and "hunter2" not in text, text


def test_require_pg() -> None:
    assert _cfg().require_pg("x") == DSN
    try:
        _cfg(dsn=None).require_pg("time add")
        raise AssertionError("no DSN must be an operator error")
    except AutError as exc:
        assert str(exc) == "time add needs transport.pg_dsn"


def test_truncated_body_is_a_handled_fetch_failure(monkeypatch) -> None:
    def truncated(*a, **k):
        raise http.client.IncompleteRead(b"")

    monkeypatch.setattr(pricing.urllib.request, "urlopen", truncated)
    assert pricing._fetch_json("https://prices.example/x") is None

    monkeypatch.setattr(cursor_api, "_auth", lambda cfg: ("cookie", 0))
    monkeypatch.setattr(cursor_api, "_post", truncated)
    try:
        list(cursor_api.collect(_cfg(cursor_api=True), {}))
        raise AssertionError("a failed fetch must report the source unavailable")
    except CollectorUnavailable as exc:
        assert "skipping this run" in str(exc), exc


def test_the_shipped_schema_creates_every_relation_the_contract_names():
    # CONTRACT.md documents the sink; the shipped SQL is the sink. A name only one of them has
    # means a user's fresh `docker compose up` misses something the docs promise.
    contract = (Path(__file__).parents[2] / "CONTRACT.md").read_text(encoding="utf-8")
    sql = "\n".join(f.read_text(encoding="utf-8") for f in sorted((SINK_STACK / "sql").glob("0*.sql")))
    created = set(re.findall(r"CREATE (?:OR REPLACE )?(?:TABLE|VIEW|MATERIALIZED VIEW|FUNCTION)"
                             r"(?: IF NOT EXISTS)? agents\.(\w+)", sql))
    named = set(re.findall(r"agents\.(\w+)", contract))
    assert named and named <= created, sorted(named - created)


def test_the_shipped_schema_takes_its_time_zone_from_the_install():
    # apply.sh replaces the placeholder with AUT_TZ; a literal zone would bucket days wrongly
    for f in (SINK_STACK / "sql").glob("*.sql"):
        code = "\n".join(line.split("--")[0] for line in f.read_text(encoding="utf-8").splitlines())
        assert not re.search(r"AT TIME ZONE '(?!@AUT_TZ@')", code), f.name
    assert "@AUT_TZ@" in (SINK_STACK / "apply.sh").read_text(encoding="utf-8")


def test_improvement_dashboard_separates_samples_and_labels_uncertainty():
    dashboard = json.loads((SINK_STACK / "grafana/dashboards/agents-effort.json").read_text())
    panels = dashboard["panels"][-3:]
    assert panels[0]["title"] == "Improvement loop (advisory)"
    rates = panels[1]
    assert len(rates["targets"]) == 3
    for target, trigger in zip(rates["targets"], ("control", "error_result", "merge")):
        sql = target["rawSql"]
        assert f"trigger = '{trigger}'" in sql and "harness" in sql
        assert "bool_and(qualified)" in sql and "(unqualified)" in sql
        assert "NULLIF(sum(passed + failed), 0)" in sql
    assert "not a prevalence estimate" in rates["description"]
    assert "not that it caused a change" in rates["description"]
    for panel in panels[1:]:
        for target in panel["targets"]:
            assert not re.search(r"\b(machine|case_id|session_id|rationale|commit)\b", target["rawSql"])
    assert "improve_adoption" in dashboard["annotations"]["list"][-1]["target"]["rawSql"]
