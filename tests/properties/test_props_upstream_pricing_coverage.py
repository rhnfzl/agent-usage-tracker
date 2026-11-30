"""Hypothesis properties that pin past bug fixes in price estimates and local reports, coverage
warnings and alert rearming, setup recovery, the local review page, and the scan wrapper's SSH
routes.

Each test names the commits whose defect it guards.
"""

from __future__ import annotations

import argparse
import http.server
import io
import json
import os
import socket
import socketserver
import string
import tempfile
from contextlib import contextmanager, redirect_stderr
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

from hypothesis import given, settings
from hypothesis import strategies as st

from agent_usage_tracker import (coverage, local_page, observations, overview, quota, scan,
                                 scheduled, setup_cli, setup_schedule, summary)
from agent_usage_tracker.collectors import codex
from agent_usage_tracker.config import Config, load_config
from agent_usage_tracker.event import UsageEvent
from agent_usage_tracker.observation_report import build_report as build_observation_report
from agent_usage_tracker.pricing import COMPONENT_RATES, read_price_snapshot
from agent_usage_tracker.usage_price import PriceTally, price_usage

COMPONENTS = tuple(field for field, _ in COMPONENT_RATES)
RATE_FIELDS = tuple(field for _, field in COMPONENT_RATES)
RATE = st.floats(min_value=0, max_value=1, allow_nan=False, allow_infinity=False)
COUNT = st.integers(-1000, 1000)
NAME = st.from_regex(r"[a-z][a-z0-9]{0,8}", fullmatch=True)
NOW = datetime(2026, 11, 21, 12, tzinfo=timezone.utc)
MISSING = {"code": "source_payload_missing", "source_id": "collector:cursor", "severity": "warning"}
TEXT = st.characters(blacklist_categories=("Cs",))


def _config(home: Path, **options: Any) -> Config:
    base: dict[str, Any] = dict(machine="prop", agents=("codex",), webhook_url=None,
                                webhook_secret=None, pg_dsn=None, home=home)
    return Config(**{**base, **options})


def _drain(collect: Any, cfg: Config) -> list[Any]:
    rows: list[Any] = []
    with redirect_stderr(io.StringIO()):
        for batch, commit in collect(cfg, {}):
            rows.extend(batch)
            commit()
    return rows


@contextmanager
def _isolated_home(home: Path) -> Iterator[None]:
    """HOME at `home`, with the config and state overrides removed, restored on exit."""
    env = {"HOME": str(home), "USERPROFILE": str(home)}
    with mock.patch.dict(os.environ, env):
        for key in ("AUT_CONFIG", "AUT_STATE", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
            os.environ.pop(key, None)
        yield


@contextmanager
def _state_in(home: Path) -> Iterator[None]:
    with mock.patch.dict(os.environ, {"AUT_STATE": str(home / "state" / "state.json")}):
        yield


def _setup_args(*args: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    setup_cli.register(parser.add_subparsers(required=True))
    return parser.parse_args(["setup", *args])


def _observation(collector: str, skipped: dict[str, int]) -> dict[str, Any]:
    return {"collector": collector, "status": "ok", "error": None,
            "started_at": NOW.isoformat(), "finished_at": NOW.isoformat(),
            "usage_events": 0, "human_classifications": 0, "activity": {},
            "diagnostics": {"skipped": skipped, "clients": [], "client_overflow": False}}


# --- price estimates (133e237) -----------------------------------------------------------------


@settings(max_examples=25)
@given(values=st.lists(COUNT, min_size=5, max_size=5), index=st.integers(0, 4),
       rates=st.fixed_dictionaries({field: RATE for field in RATE_FIELDS}))
def test_a_negative_count_is_never_priced_and_coverage_stays_non_negative(values, index, rates):
    """133e237: a negative token count was priced from its positive parts, and a negative total
    made coverage negative. Such a row is unpriced, and its coverage is never negative."""
    values[index] = -1 - abs(values[index])
    counts, total = values[:4], values[4]
    row = UsageEvent("bad", None, "codex", "m", None, input_tokens=counts[0],
                     output_tokens=counts[1], cache_read_tokens=counts[2],
                     cache_write_tokens=counts[3], total_tokens=total)
    quote = price_usage(row, {"m": rates})
    assert quote.known_cost is None and quote.priced == 0
    assert quote.denominator >= 0 and quote.unattributed >= 0
    tally = PriceTally()
    tally.add(quote)
    result = tally.result()
    assert result["coverage_tokens"] >= 0 and result["unpriced_tokens"] >= 0
    assert result["unpriced_events"] == 1 and result["estimated_api_cost_usd"] is None


@settings(max_examples=25)
@given(provider=NAME, base=NAME, has_exact=st.booleans(), tokens=st.integers(1, 1000),
       exact=st.floats(min_value=0, max_value=1, allow_nan=False, allow_infinity=False))
def test_an_exact_model_rate_key_beats_the_canonical_one(provider, base, has_exact, tokens, exact):
    """133e237: a tracker model string with a provider prefix and other casing was priced from the
    canonical entry even when the price file had an exact entry for it."""
    key = f"{provider}/{base}"
    canonical = exact + 0.5
    rates: dict[str, dict[str, float]] = {base: {"output_cost": canonical}}
    if has_exact:
        rates[key] = {"output_cost": exact}
    row = UsageEvent("e", None, "codex", key.upper(), None, output_tokens=tokens,
                     total_tokens=tokens)
    quote = price_usage(row, rates)
    expected = exact if has_exact else canonical
    assert quote.known_cost == Decimal(str(expected)) * tokens
    assert quote.priced == tokens


@settings(max_examples=8)
@given(provider=NAME, base=NAME, tokens=st.integers(1, 1000))
def test_an_exact_override_with_no_rates_stays_unpriced_and_is_not_filled_from_the_canonical(
        provider, base, tokens):
    """133e237: an exact price entry with no rates was dropped when the price file was read, so
    the canonical entry priced the model instead."""
    key = f"{provider}/{base}"
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "prices.json"
        path.write_text(json.dumps({key: {}, base: {"output_cost": 0.02, "input_cost": 0.01}}))
        rates, _ = read_price_snapshot(path)
    row = UsageEvent("e", None, "codex", key.upper(), None, input_tokens=tokens,
                     output_tokens=tokens, total_tokens=2 * tokens)
    quote = price_usage(row, rates)
    assert quote.priced == 0 and quote.known_cost is None
    assert quote.denominator == 2 * tokens


@settings(max_examples=25)
@given(data=st.data(), counts=st.tuples(*([st.integers(0, 10**6)] * 4)),
       rates=st.fixed_dictionaries({field: RATE for field in RATE_FIELDS}))
def test_reasoning_inside_output_is_never_charged_again(data, counts, rates):
    """01e71e2: reasoning_tokens is a subset of output_tokens, yet the cost charged it at the
    output rate on top of output. Reasoning never changes the price, and each token class is
    priced once. (The removed metrics.cost_of has no pre-fix red here; see the report.)"""
    input_tokens, output_tokens, cache_read, cache_write = counts
    base = UsageEvent("e", None, "codex", "m", None, input_tokens=input_tokens,
                      output_tokens=output_tokens, cache_read_tokens=cache_read,
                      cache_write_tokens=cache_write, total_tokens=sum(counts))
    reasoning = data.draw(st.integers(0, output_tokens))
    with_reasoning = replace(base, reasoning_tokens=reasoning)
    expected = sum((Decimal(str(rates[field])) * n
                    for (_, field), n in zip(COMPONENT_RATES, counts)), Decimal(0))
    quote = price_usage(with_reasoning, {"m": rates})
    assert quote.known_cost == expected
    assert quote == price_usage(base, {"m": rates})


# --- native counts and partial logged costs (323446f) -----------------------------------------


@settings(max_examples=4)
@given(reasoning=st.one_of(st.just("absent"), st.none(), st.integers(0, 500)))
def test_codex_reasoning_is_unknown_exactly_when_the_source_omits_it(reasoning):
    """323446f: an absent reasoning_output_tokens was stored as a measured zero. Presence decides
    whether reasoning is known, and the event id is the same as for an explicit zero."""

    def collect_one(value: object) -> list[UsageEvent]:
        usage: dict[str, object] = {"input_tokens": 10, "output_tokens": 5}
        if value != "absent":
            usage["reasoning_output_tokens"] = value
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            path = home / ".codex/sessions/rollout-reasoning.jsonl"
            path.parent.mkdir(parents=True)
            records = [{"type": "session_meta", "payload": {"id": "session"}},
                       {"type": "event_msg", "timestamp": "2026-06-15T12:00:00Z",
                        "payload": {"type": "token_count",
                                    "info": {"last_token_usage": usage}}}]
            path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
            return [r for r in _drain(codex.collect, _config(home)) if r.kind == "agent"]

    [row] = collect_one(reasoning)
    if reasoning in ("absent", None):
        assert row.reasoning_tokens is None
        assert row.event_id == collect_one(0)[0].event_id
    else:
        assert row.reasoning_tokens == reasoning


@settings(max_examples=5)
@given(values=st.fixed_dictionaries({field: st.integers(0, 500) for field in COMPONENTS}),
       omitted=st.lists(st.sampled_from(COMPONENTS), unique=True))
def test_manifest_components_a_run_omits_are_unknown_not_a_measured_zero(values, omitted):
    """323446f: a Cursor SDK run whose manifest omits a token split was summed as a measured zero,
    so the local summary claimed a split it never observed. The total still counts."""
    usage: dict[str, int] = {field: value for field, value in values.items()
                             if field not in omitted}
    usage["total_tokens"] = 1000
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        manifest = home / "manifest.json"
        manifest.write_text(json.dumps({"ticket": "fixture", "runs": [
            {"model": "m", "finished_at": "2026-06-15T12:00:00Z", "usage": usage}]}))
        cfg = Config("fixture", ("cursor_sdk",), None, None, None, home, ledger_timezone="UTC",
                     repo_key_salt="fixture-only", cursor_sdk_manifests=str(manifest))
        report = summary.build_summary(cfg, since=date(2026, 6, 15), until=date(2026, 6, 16),
                                       prices_path=home / "missing")
    totals = report["totals"]
    for field in COMPONENTS:
        if field in omitted:
            assert totals["tokens"][field] is None
            assert totals["unknown_events"][field] == 1
        else:
            assert totals["tokens"][field] == values[field]
            assert totals["unknown_events"][field] == 0
    assert totals["tokens"]["total_tokens"] == 1000


@settings(max_examples=25)
@given(logged=st.one_of(st.none(), st.floats(0, 1000, allow_nan=False, allow_infinity=False)),
       missing=st.integers(0, 5))
def test_a_partial_logged_cost_is_labelled_as_a_subtotal(logged, missing):
    """323446f: a logged-cost total that skipped events without a logged cost was labelled as the
    full logged cost."""
    pricing = {"priced_tokens": 0, "unpriced_tokens": 0, "coverage_tokens": 0,
               "known_api_cost_usd": None, "estimated_api_cost_usd": None}
    report: Any = {
        "totals": {"logged_cost_usd": logged, "pricing": pricing,
                   "unknown_events": {"logged_cost_usd": missing}},
        "prices_by_model": [], "rate_status": "ok", "rate_synced_at": None,
        "rate_age_seconds": None,
    }
    page = overview._pricing(report)
    partial = logged is not None and missing > 0
    assert ("Known logged subtotal (USD)" in page) == partial
    assert ("Logged cost (USD)" in page) == (not partial)
    assert (f"{missing:,} event" in page) == (missing > 0)


# --- setup recovery and source coverage (d90fc7b) ---------------------------------------------

BROKEN_CONFIG = st.text(alphabet=TEXT.filter(lambda c: c not in '[]"\'\r\n'), max_size=40).map(
    lambda text: "[" + text)
HOSTNAME = st.from_regex(r"[a-z][a-z0-9-]{0,14}[a-z0-9]", fullmatch=True)


@settings(max_examples=4)
@given(broken=BROKEN_CONFIG)
def test_uninstall_removes_the_managed_timer_whatever_the_config_holds(broken):
    """d90fc7b: a config that failed to load stopped `setup --uninstall` before it reached the
    timer, so a broken config kept the scheduled scan running."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        path = home / ".config/agent-usage-tracker/config.toml"
        path.parent.mkdir(parents=True)
        path.write_text(broken, encoding="utf-8")
        actions: list[str] = []

        def change(action: str, _executable: object) -> str:
            actions.append(action)
            return "removed"

        with _isolated_home(home), mock.patch.object(setup_schedule, "change", change):
            report = setup_cli.receipt(_setup_args("--uninstall", "--json"))
        assert actions == ["uninstall"]
        assert report["configured"]["status"] == "unreadable"
        assert path.read_text(encoding="utf-8") == broken


@settings(max_examples=4)
@given(host=HOSTNAME)
def test_applying_the_starter_keeps_the_machine_identity_of_any_host(host):
    """d90fc7b: the starter pinned machine = "local", so `setup --apply` changed the identity that
    later scans were filed under."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        with _isolated_home(home), mock.patch(
                "agent_usage_tracker.config.socket.gethostname",
                return_value=f"{host}.local"):
            before = load_config()
            setup_cli.receipt(_setup_args("--apply", "--json"))
            after = load_config()
    assert before.machine == host
    assert (after.machine, after.agents) == (before.machine, before.agents)


@settings(max_examples=5)
@given(unsupported=st.integers(0, 4), unavailable=st.integers(0, 4))
def test_unsupported_and_unavailable_sdk_usage_reaches_the_coverage_report(unsupported,
                                                                           unavailable):
    """d90fc7b: unsupported and unavailable SDK usage records were logged but never reached the
    coverage report, so a source that dropped them looked complete."""
    if not (unsupported or unavailable):
        return
    skipped = {key: value for key, value in (("unsupported_usage", unsupported),
                                             ("unavailable_usage", unavailable)) if value}
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        with _state_in(home):
            coverage.save_scan_observations([_observation("generic_sdk", skipped)])
            report = coverage.build_report(_config(home / "home", agents=("generic_sdk",)),
                                           now=NOW)
    assert {"code": "source_payload_missing", "source_id": "collector:generic_sdk",
            "severity": "warning"} in report["issues"]
    collector = next(c for c in report["collectors"] if c["collector"] == "generic_sdk")
    assert collector["observation"]["diagnostics"]["skipped"] == skipped


@settings(max_examples=3)
@given(percent=st.sampled_from([None, 0, 50, 100]), quota_first=st.booleans())
def test_a_quota_capture_never_takes_the_primary_claude_usage_stream(percent, quota_first):
    """d90fc7b: quota captures were stored as the primary usage stream, so a statusline capture
    made the Claude usage import of the same account conflict or go missing."""
    usage_row = {"version": 1, "kind": "usage", "id": "claude-usage",
                 "timestamp": NOW.isoformat(), "output_tokens": 4}
    payload = {"rate_limits": {"five_hour": {
        "used_percentage": percent, "resets_at": int((NOW + timedelta(hours=3)).timestamp())}}}
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        db, cache = home / "observe.sqlite3", home / "quota-cache.json"

        def capture() -> None:
            quota.capture_claude_quota(payload, scope="269861f9-62d4-4db0-befb-85130ba5ead2",
                                       db=db, cache=cache, observed_at=NOW)

        def import_usage() -> dict[str, Any]:
            return observations.ingest(db, [usage_row], source="claude_code", stream="usage",
                                       role="primary")

        with _state_in(home):
            if quota_first:
                capture()
                usage = import_usage()
            else:
                usage = import_usage()
                capture()
            report = build_observation_report(db, now=NOW.isoformat())
    assert usage["accepted"] == 1
    assert report["coverage"]["additive_usage"] == 1


# --- coverage alerts and rearming (8584a02, da67389) -------------------------------------------


@settings(max_examples=25)
@given(absent_hours=st.lists(st.integers(1, 720), min_size=1, max_size=3, unique=True),
       extra=st.integers(1, 720))
def test_a_warning_that_returns_alerts_only_when_expired_or_within_a_day_of_first_sighting(
        absent_hours, extra):
    """8584a02: a warning absent from the last report kept its old first sighting after its
    retained entry expired, so when it came back after a week it never alerted again. It is new
    when its entry has expired (a week after it was last seen) or it is within a day of it."""
    points = sorted(absent_hours)
    back = points[-1] + extra
    alerts, _ = coverage.alert_state({"issues": [MISSING]}, {"alerts": {}}, NOW)
    for hours in points:
        alerts, text = coverage.alert_state({"issues": []}, {"alerts": alerts},
                                            NOW + timedelta(hours=hours))
        assert text is None
    _, text = coverage.alert_state({"issues": [MISSING]}, {"alerts": alerts},
                                   NOW + timedelta(hours=back))
    expired = back >= coverage.ALERT_FORGET_DAYS * 24
    fresh = back < coverage.ALERT_HOURS
    assert (text is not None) == (expired or fresh)


def _is_json_object(text: str) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


@settings(max_examples=4)
@given(garbage=st.text(alphabet=TEXT, max_size=40).filter(lambda t: not _is_json_object(t)))
def test_a_damaged_receipt_file_is_not_a_first_report(garbage):
    """da67389: a damaged coverage.json counted as a first report, so the baseline quietly knew
    today's issues and a new warning did not alert."""
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        cfg = _config(home / "home")
        with _state_in(home):
            coverage.report_path().parent.mkdir(parents=True, exist_ok=True)
            coverage.report_path().write_text(garbage, encoding="utf-8")
            assessment = {"generated_at": NOW.isoformat(), "issues": [MISSING]}
            with mock.patch.object(coverage, "build_report", return_value=assessment), \
                    redirect_stderr(io.StringIO()):
                row = scan._record_coverage(cfg, [])
    assert row is not None and row["status"] == coverage.ALERT_STATUS
    assert row["error"] and "payloads missing" in row["error"]


@settings(max_examples=6)
@given(saved_minutes=st.integers(1, 120), incoming_minutes=st.integers(0, 240))
def test_an_assessment_older_than_the_saved_one_sends_no_coverage_row(saved_minutes,
                                                                      incoming_minutes):
    """da67389: an overlapping scan whose assessment was older than the saved one still sent a
    coverage row. Such a scan sends none, and a newer one's row is ordered by its assessment."""
    if saved_minutes == incoming_minutes:
        return
    now = datetime.now(timezone.utc)
    saved_at = now - timedelta(minutes=saved_minutes)
    incoming_at = now - timedelta(minutes=incoming_minutes)
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        cfg = _config(home / "home")
        with _state_in(home), redirect_stderr(io.StringIO()):
            coverage.save_report({"generated_at": saved_at.isoformat(), "issues": []})
            assessment = {"generated_at": incoming_at.isoformat(), "issues": []}
            with mock.patch.object(coverage, "build_report", return_value=assessment):
                row = scan._record_coverage(cfg, [])
            saved = json.loads(coverage.report_path().read_text(encoding="utf-8"))
    if incoming_at < saved_at:
        assert row is None
        assert saved["generated_at"] == saved_at.isoformat()
    else:
        assert row is not None and row["finished_at"] == incoming_at


@settings(max_examples=4)
@given(gap_hours=st.integers(1, 6 * 24))
def test_a_later_save_keeps_the_first_sighting_of_a_warning_still_present(gap_hours):
    """da67389: alert state was merged from a copy read before the save, so a save that did not
    carry it could erase a warning's first sighting. The merge now happens inside save_report,
    under the report lock, from the saved file. The first save carries the state as the old
    caller did; the later save does not."""
    first_at = NOW
    later_at = NOW + timedelta(hours=gap_hours)
    key = "source_payload_missing:collector:cursor"
    seeded = {key: {"first_seen": first_at.isoformat(), "last_seen": first_at.isoformat()}}
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        with _state_in(home):
            coverage.save_report({"generated_at": first_at.isoformat(), "issues": [MISSING],
                                  "alerts": seeded})
            first_seen = json.loads(coverage.report_path().read_text())["alerts"][key]["first_seen"]
            coverage.save_report({"generated_at": later_at.isoformat(), "issues": [MISSING]})
            saved = json.loads(coverage.report_path().read_text(encoding="utf-8"))
    assert saved.get("alerts", {}).get(key, {}).get("first_seen") == first_seen


# --- local review page and scan-wrapper SSH routes (dbd9ab6, 781cd4d) --------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    pass


@settings(max_examples=25)
@given(octets=st.tuples(*([st.integers(0, 255)] * 4)), port=st.integers(0, 65535))
def test_a_numeric_bind_address_names_its_server_without_a_lookup(octets, port):
    """dbd9ab6: the review page's server asked the resolver for the name of its bind address before
    it could start, so a slow or missing DNS stalled the page. A numeric address is its own name.
    The seam is local_page.HTTPServer, the class the page starts, before and after the fix."""
    host = ".".join(str(octet) for octet in octets)
    no_bind = mock.patch.object(socketserver.TCPServer, "server_bind", lambda self: None)
    # Windows refuses listen() on a socket that was never bound
    no_listen = mock.patch.object(socketserver.TCPServer, "server_activate", lambda self: None)
    no_lookup = mock.patch.object(socket, "getfqdn", side_effect=AssertionError("name lookup"))
    no_reverse = mock.patch.object(socket, "gethostbyaddr",
                                   side_effect=AssertionError("name lookup"))
    with no_bind, no_listen, no_lookup, no_reverse:
        server = local_page.HTTPServer((host, port), _Handler)
        try:
            assert server.server_name == host and server.server_port == port
        finally:
            server.server_close()


@settings(max_examples=5)
@given(token=st.text(alphabet=string.ascii_letters + string.digits, min_size=8, max_size=32))
def test_the_review_page_starts_without_a_name_lookup_for_any_token(token):
    """dbd9ab6: the review page waited for a name lookup of 127.0.0.1 before it printed its URL."""
    urls: list[str] = []
    no_lookup = mock.patch.object(socket, "getfqdn", side_effect=AssertionError("name lookup"))
    no_loop = mock.patch.object(http.server.HTTPServer, "serve_forever", lambda self: None)
    with no_lookup, no_loop:
        local_page.serve(token, lambda tail: b"page", lambda form: b"done", "{url}",
                         open_browser=False, on_ready=urls.append)
    assert len(urls) == 1
    assert urls[0].startswith("http://127.0.0.1:") and urls[0].endswith(f"/{token}")


def _run_routes(primary: str, fallbacks: list[str], up: str | None,
                conf: Path) -> tuple[int, list[str], list[str]]:
    """Run scheduled._run with fake ssh and aut processes. An ssh route whose target is `up`
    listens; any other ssh route exits at once. Returns (rc, ssh targets, aut subcommands)."""
    attempts: list[str] = []
    commands: list[str] = []
    listening = {"up": False}

    class FakeProcess:
        def __init__(self, argv: list[str], stdout: object = None, stderr: object = None) -> None:
            self.code: int | None = 0
            if argv[0] == "ssh":
                attempts.append(argv[-1])
                self.code = None if argv[-1] == up else 255
                listening["up"] = listening["up"] or argv[-1] == up
            else:
                commands.append(argv[1])

        def poll(self) -> int | None:
            return self.code

        def wait(self, timeout: float | None = None) -> int | None:
            return self.code

        def terminate(self) -> None:
            self.code = -15

        def kill(self) -> None:
            self.code = -9

    env = {"AUT_BIN": "/fake/aut", "AUT_TUNNEL_HOST": primary,
           "AUT_TUNNEL_SPEC": "15432:db:5432", "AUT_TUNNEL_FALLBACK_HOSTS": " ".join(fallbacks)}
    with mock.patch.dict(os.environ, env), \
            mock.patch.object(scheduled.shutil, "which", lambda name: f"/fake/{name}"), \
            mock.patch.object(scheduled.subprocess, "Popen", FakeProcess), \
            mock.patch.object(scheduled, "_listening", lambda port: listening["up"]):
        for name in ("AUT_IMPROVE_PUBLISH", "AUT_LABEL", "AUT_LABEL_MODE"):
            os.environ.pop(name, None)
        rc = scheduled._run(conf, io.StringIO())
    return rc, attempts, commands


ROUTE = st.from_regex(r"[a-z]{1,8}", fullmatch=True)


@settings(max_examples=10)
@given(routes=st.lists(ROUTE, min_size=1, max_size=4, unique=True), data=st.data())
def test_fallback_routes_are_tried_in_order_and_retry_is_armed_only_when_all_fail(routes, data):
    """781cd4d: only the primary route was tried, so a sink reachable by its LAN address still
    armed the retry marker when Tailscale was down. Routes are tried in order, the first one that
    listens wins, and the retry is armed only when every route fails."""
    up_index = data.draw(st.integers(-1, len(routes) - 1))
    up = None if up_index < 0 else routes[up_index]
    with tempfile.TemporaryDirectory() as d:
        conf = Path(d) / "conf"
        conf.mkdir()
        rc, attempts, commands = _run_routes(routes[0], routes[1:], up, conf)
        retry = (conf / "retry-pending").exists()
    if up is None:
        assert (rc, attempts, commands, retry) == (1, routes, [], True)
    else:
        assert attempts == routes[: up_index + 1]
        assert (rc, commands[0], retry) == (0, "scan", False)


@settings(max_examples=10)
@given(bad=st.from_regex(r"-[a-z]{1,8}", fullmatch=True), position=st.integers(0, 2))
def test_no_tunnel_route_that_starts_with_a_dash_reaches_ssh(bad, position):
    """781cd4d: a route that began with '-' was handed to ssh as an option. The wrapper refuses to
    scan, so no ssh route runs, whichever route holds the bad name."""
    routes = ["db", "lan", "vpn"]
    routes[position] = bad
    with tempfile.TemporaryDirectory() as d:
        conf = Path(d) / "conf"
        conf.mkdir()
        rc, attempts, commands = _run_routes(routes[0], routes[1:], None, conf)
        retry = (conf / "retry-pending").exists()
    assert (rc, attempts, commands, retry) == (2, [], [], False)
