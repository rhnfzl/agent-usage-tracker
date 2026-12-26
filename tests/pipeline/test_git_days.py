"""`aut git-days`: the owner's commits per local day, counts only, to agents.git_commit_day.

Locks the rules:
  - only the configured identities count; a shared author only in repos whose name matches; a bot
    never; a SHA once across every store; nothing before `since`, nothing after yesterday, zeros
    included;
  - a run writes only days that are missing or went up, all with one scanned_at; a lower day is
    only counted in the summary unless --allow-lower;
  - a partial scan (a missing root, a failed host, folder or store, an old remote git), zero stores
    or under half the best recent run's stores writes nothing and keeps the last good state;
  - `aut scan` runs it at most once per 20 h when enabled, retries a failure after 6 h (a
    source that stays unreadable for two days: once per 20 h), and its failure never fails the scan;
  - no repo name, SHA or email reaches the output;
  - a store whose refs did not change is not read again, here or on a remote host, and the answer is
    that of a full read.
"""

from __future__ import annotations

import itertools
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_usage_tracker import cli, git_days, push, scan
from agent_usage_tracker.config import AutError, Config, load_config
from agent_usage_tracker.git_day_cache import StoreMemory, common_dir, store_state
from agent_usage_tracker.state import load_state, save_state
from fake_psycopg import _fake_psycopg

TZ = timezone(timedelta(hours=1))           # a fixed zone: Windows CI has no tz database
NOW = datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc)      # yesterday is 2026-11-05
ME, ALIAS, SHARED, BOT = "me@example.com", "Me@Example.org", "shared@example.invalid", \
    "claude[bot]@users.noreply.github.com"


@pytest.fixture(autouse=True)
def _sink_zone_matches(monkeypatch):
    # the zone check reads a real sink; tests/pipeline/test_sink_sql.py covers it
    monkeypatch.setattr(git_days, "check_ledger_zone", lambda dsn, zone: None)


def _cfg(tmp: Path, **kw) -> Config:
    base = dict(machine="t", agents=(), webhook_url=None, webhook_secret=None,
                pg_dsn="postgresql://x", home=tmp, git_days_enabled=True,
                repo_key_salt="synthetic-test-key-for-git-day-cache",
                git_days_since=date(2026, 11, 1),
                git_days_identities=(ME, ALIAS.lower()),
                git_days_shared_authors=((r"^shared@", r"^demo_.*_tool$"),),
                git_days_roots=(str(tmp / "projects"),))
    base.update(kw)
    return Config(**base)  # type: ignore[arg-type]


def _g(repo: Path, *args: str, email: str = ME, when: str | None = None) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="a", GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_NAME="a",
               GIT_COMMITTER_EMAIL=email, GIT_CONFIG_NOSYSTEM="1")
    if sys.platform != "win32":     # no signing or hooks from the user's config (Windows: no /dev/null)
        env["GIT_CONFIG_GLOBAL"] = os.devnull
    if when:
        env.update(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def _repo(path: Path, commits: list[tuple[str, str]]) -> None:
    """commits: (author email, ISO author date)."""
    path.mkdir(parents=True)
    _g(path, "init", "-q", "-b", "main")
    for i, (email, when) in enumerate(commits):
        _g(path, "commit", "-q", "--allow-empty", "-m", f"c{i}", email=email, when=when)


@pytest.fixture(scope="session")
def repo_template(tmp_path_factory):
    """Build the fixed Git histories once per pytest worker."""
    p = tmp_path_factory.mktemp("git-days-repos")
    _repo(p / "app", [(ME, "2026-11-02T10:00:00+00:00"),
                      (ALIAS, "2026-11-02T23:30:00+00:00"),      # 00:30 on 11-03 at +01:00
                      (SHARED, "2026-11-03T10:00:00+00:00"),     # shared, but not its repo
                      (BOT, "2026-11-03T11:00:00+00:00"),
                      ("someone@else.com", "2026-11-04T10:00:00+00:00"),
                      (ME, "2026-10-31T10:00:00+00:00"),         # before since
                      (ME, "2026-11-06T08:00:00+00:00")])        # today: not yet
    _repo(p / "demo_fn_tool", [(SHARED, "2026-11-04T10:00:00+00:00")])
    _repo(p / "app" / "node_modules" / "dep", [(ME, "2026-11-04T10:00:00+00:00")])
    return p


@pytest.fixture
def world(tmp_path, monkeypatch, repo_template):
    """Give each test its own repos, linked worktree and scan state."""
    p = tmp_path / "projects"
    shutil.copytree(repo_template, p)
    # Git writes absolute paths on both sides of a linked worktree.
    _g(p / "app", "worktree", "add", "-q", str(p / "app-wt"), "-b", "wt")
    monkeypatch.setenv("AUT_STATE", str(tmp_path / "state.json"))
    return tmp_path


EXPECTED = {date(2026, 11, 1): 0, date(2026, 11, 2): 1, date(2026, 11, 3): 1,
            date(2026, 11, 4): 1, date(2026, 11, 5): 0}


def test_local_scan_counts_only_the_owner_per_local_day(world):
    found = git_days.scan_all(_cfg(world), TZ)
    assert (found.stores, found.failed) == (2, 0)      # the worktree and node_modules are not stores
    assert git_days.day_counts(found.commits, date(2026, 11, 1), date(2026, 11, 5)) == EXPECTED


def test_a_sha_in_two_stores_counts_once(world):
    subprocess.run(["git", "clone", "-q", str(world / "projects" / "app"),
                    str(world / "projects" / "copy")], check=True, capture_output=True)
    found = git_days.scan_all(_cfg(world), TZ)
    assert found.stores == 3
    assert git_days.day_counts(found.commits, date(2026, 11, 1), date(2026, 11, 5)) == EXPECTED


@pytest.mark.parametrize("remote", [False, True])
def test_detached_worktree_heads_count_even_outside_scan_roots(world, monkeypatch, remote):
    if remote and sys.platform == "win32":
        pytest.skip("the remote script is POSIX sh")
    repo = world / "projects" / "app"
    detached = world / "outside"
    _g(repo, "worktree", "add", "-q", "--detach", str(detached))
    _g(detached, "commit", "-q", "--allow-empty", "-m", "detached linked work",
       when="2026-11-05T10:00:00+00:00")
    _g(repo, "checkout", "-q", "--detach")
    _g(repo, "commit", "-q", "--allow-empty", "-m", "detached main work",
       when="2026-11-05T11:00:00+00:00")
    cfg = _cfg(world)
    if remote:
        monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
        cfg = _cfg(world, git_days_roots=(),
                   git_days_remotes=(("local", (str(world / "projects"),)),))
    found = git_days.scan_all(cfg, TZ)
    assert (found.stores, found.failed) == (2, 0)
    expected = {**EXPECTED, date(2026, 11, 5): 2}
    assert git_days.day_counts(found.commits, date(2026, 11, 1), date(2026, 11, 5)) == expected


@pytest.mark.parametrize("remote", [False, True])
def test_empty_repos_and_unborn_heads_are_zero_not_partial_reads(world, monkeypatch, remote):
    if remote and sys.platform == "win32":
        pytest.skip("the remote script is POSIX sh")
    empty = world / "projects" / "empty"
    empty.mkdir()
    _g(empty, "init", "-q", "-b", "main")
    _g(world / "projects" / "app", "checkout", "-q", "--orphan", "unborn")
    cfg = _cfg(world)
    if remote:
        monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
        cfg = _cfg(world, git_days_roots=(), git_days_remotes=(("local", (str(world / "projects"),)),))
    found = git_days.scan_all(cfg, TZ)
    assert (found.stores, found.failed) == (3, 0)
    assert git_days.day_counts(found.commits, date(2026, 11, 1), date(2026, 11, 5)) == EXPECTED


def test_bots_never_count_even_when_a_pattern_matches_them(world):
    cfg = _cfg(world, git_days_shared_authors=((r".*", r".*"),))
    found = git_days.scan_all(cfg, TZ)
    days = git_days.day_counts(found.commits, date(2026, 11, 1), date(2026, 11, 5))
    assert days[date(2026, 11, 3)] == 2         # the shared author now counts, the bot still not
    assert days[date(2026, 11, 4)] == 2         # anyone matches .*: someone@else and the shared author


def test_write_only_changed_and_missing_days():
    days = {date(2026, 11, 1): 0, date(2026, 11, 2): 3, date(2026, 11, 3): 1, date(2026, 11, 4): 0}
    stored = {date(2026, 11, 1): 0, date(2026, 11, 2): 2, date(2026, 11, 4): 0}
    assert git_days.to_write(days, stored) == ([(date(2026, 11, 2), 3), (date(2026, 11, 3), 1)], [])


@pytest.mark.parametrize("stores, failed, prev, refused", [
    (0, 0, None, "no repositories"), (4, 1, None, "could not be read"),
    (4, 0, [9], "fewer object stores"), (5, 0, [9], None), (3, 0, None, None),
    (4, 0, [10, 6], "fewer object stores"), (4, 0, [7, 6], None)])     # the best run, not the last
def test_refusal(stores, failed, prev, refused):
    why = git_days.refusal(git_days.Found(stores=stores, failed=failed), prev)
    assert (why is None) if refused is None else (refused in (why or ""))


def _stored_rows(monkeypatch, stored: dict[date, int]) -> list:
    log: list = []
    monkeypatch.setattr(git_days, "load_stored", lambda dsn: {
        d: (n, True) if isinstance(n, int) else n for d, n in stored.items()})
    monkeypatch.setattr(push, "send_scan_rows", lambda dsn, rows: log.append(("beat", rows)))
    return log


def test_run_writes_with_one_scanned_at_and_saves_the_store_count(world, monkeypatch, capsys):
    log = _stored_rows(monkeypatch, {date(2026, 11, 1): 0, date(2026, 11, 2): 0})      # 11-02 goes up
    with _fake_psycopg(log):
        report = git_days.run(_cfg(world), dry_run=False, now=NOW, tz=TZ)
    git_days.print_report(report, dry_run=False)
    (sql, rows), = [x for x in log if isinstance(x, tuple) and x[0] != "beat"]
    assert "INSERT INTO agents.git_commit_day (day, commits, scanned_at, complete)" in sql
    assert [r[:2] for r in rows] == [(date(2026, 11, d), n) for d, n in
                                     ((2, 1), (3, 1), (4, 1), (5, 0))]
    assert {r[2] for r in rows} == {NOW}
    wm = load_state()["collectors"]["git_days"]
    assert wm["stores"] == [2] and wm["last_ok"] == NOW.isoformat()
    beat, = [x[1] for x in log if isinstance(x, tuple) and x[0] == "beat"]
    assert beat[0]["collector"] == "git_days" and beat[0]["events"] == 4
    out = capsys.readouterr()
    for secret in (ME, "app", "demo", _g(world / "projects" / "app", "rev-parse", "HEAD")[:7]):
        assert secret not in out.out + out.err


def test_a_shrunken_scan_writes_nothing_and_keeps_the_state(world, monkeypatch):
    (world / "state.json").write_text(json.dumps({"collectors": {"git_days": {"stores": [9]}}}))
    log = _stored_rows(monkeypatch, {})
    with _fake_psycopg(log), pytest.raises(AutError, match="fewer object stores"):
        git_days.run(_cfg(world), dry_run=False, now=NOW, tz=TZ)
    assert not [x for x in log if isinstance(x, tuple) and x[0] != "beat"]
    assert load_state()["collectors"]["git_days"] == {"stores": [9]}


def test_no_identities_is_refused_before_any_scan(world):
    with pytest.raises(AutError, match="identities"):
        git_days.run(_cfg(world, git_days_identities=()), dry_run=True, now=NOW, tz=TZ)


def test_dry_run_prints_year_totals_and_touches_nothing(world, monkeypatch, capsys):
    monkeypatch.setattr(git_days, "load_stored", lambda dsn: pytest.fail("a dry run read the sink"))
    monkeypatch.setattr(push, "send_scan_rows", lambda dsn, rows: pytest.fail("heartbeat"))
    git_days.print_report(git_days.run(_cfg(world, pg_dsn=None), dry_run=True, now=NOW, tz=TZ),
                          dry_run=True)
    out = capsys.readouterr().out
    assert "2026" in out and "3 commits on 3 days" in out and "2 object stores" in out
    assert not (world / "state.json").exists()


class _Proc:
    def __init__(self, rc: int, out: bytes = b"") -> None:
        self.returncode, self.stdout, self.stderr = rc, out, b""


def test_remote_is_read_over_batch_ssh_and_a_failed_host_blocks_the_write(world, monkeypatch):
    calls: list = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        if argv[-3] == "down":
            return _Proc(255)
        if len(calls) == 1:         # the list of clones; the second call reads them
            return _Proc(0, b"\x01/srv/x/demo_ui_tool/.git\n\x01/srv/y/.git\n")
        return _Proc(0, f"\x01/srv/x/demo_ui_tool/.git\nabc\t2026-11-05T10:00:00+00:00"
                        f"\t{SHARED}\n\x01/srv/y/.git\nabc\t2026-11-05T10:00:00+00:00\t{ME}\n"
                        "\x06\n".encode())

    monkeypatch.setattr(git_days.subprocess, "run", fake_run)
    cfg = _cfg(world, git_days_roots=(), git_days_remotes=(("vm", ("~/p",)), ("down", ("/q",))))
    found = git_days.scan_all(cfg, TZ)
    assert [argv[-3] for argv, _ in calls] == ["vm", "vm", "down"]
    for argv, _ in calls:
        assert argv[:2] == ["ssh", "-o"] and "BatchMode=yes" in argv \
            and any(a.startswith("ConnectTimeout=") for a in argv) and argv[-2:] == ["sh", "-s"]
        assert "ClearAllForwardings=yes" in argv
        options = argv[:-3]                 # ssh reads options only before the host
        assert "ServerAliveInterval=15" in options and "ServerAliveCountMax=4" in options
    assert b'"$HOME"/' in calls[0][1]["input"] and b"core.fsmonitor=" in calls[1][1]["input"]
    assert (found.stores, found.failed) == (2, 1)
    assert git_days.day_counts(found.commits, date(2026, 11, 5), date(2026, 11, 5)) == \
        {date(2026, 11, 5): 1}              # one SHA, counted once
    assert "could not be read" in (git_days.refusal(found, None) or "")


@pytest.mark.skipif(sys.platform == "win32", reason="the remote script is POSIX sh")
def test_the_remote_script_reads_the_same_as_the_local_scan(world, monkeypatch):
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
    cfg = _cfg(world, git_days_roots=(),
               git_days_remotes=(("local", (str(world / "projects"),)),))
    found = git_days.scan_all(cfg, TZ)
    assert (found.stores, found.failed) == (2, 0)
    assert git_days.day_counts(found.commits, date(2026, 11, 1), date(2026, 11, 5)) == EXPECTED


@pytest.mark.skipif(sys.platform == "win32", reason="the remote script is POSIX sh")
@pytest.mark.parametrize("scratch_failure", ["creation", "stderr_write"])
def test_remote_scan_needs_no_writable_scratch_and_keeps_real_failures(
        world, monkeypatch, scratch_failure):
    expected = git_days.scan_all(_cfg(world), TZ)
    real_git = shutil.which("git")
    assert real_git is not None
    errors = {
        "stale": "fatal: not a git repository (or any of the parent directories): .git",
        "invalid": "fatal: invalid gitfile format: invented/.git",
        "permission": "fatal: Permission denied",
        "unknown": "fatal: unexpected object store failure",
    }
    failures = {}
    for name, error in errors.items():
        repo = world / "projects" / name
        (repo / ".git").mkdir(parents=True)
        failures[str(repo)] = error
    shim = world / "no-scratch"
    shim.mkdir()
    (shim / "mktemp").write_text("#!/bin/sh\nexit 1\n")
    (shim / "mktemp").chmod(0o755)
    (shim / "git").write_text(
        f"#!{sys.executable}\n"
        "import errno, os, stat, sys\n"
        f"errors = {failures!r}\n"
        "args = sys.argv[1:]\n"
        "path = args[args.index('-C') + 1] if '-C' in args else None\n"
        "if 'rev-parse' in args and path in errors:\n"
        "    try:\n"
        f"        if {scratch_failure == 'stderr_write'!r} and "
        "stat.S_ISREG(os.fstat(2).st_mode):\n"
        "            raise OSError(errno.ENOSPC, 'No space left on device')\n"
        "        os.write(2, (errors[path] + '\\n').encode())\n"
        "    except OSError:\n"
        "        pass\n"
        "    sys.exit(128)\n"
        f"os.execv({real_git!r}, [{real_git!r}, *args])\n")
    (shim / "git").chmod(0o755)
    # Creation fails in one arm. The other reproduces an inode with no writable data blocks.
    if scratch_failure == "stderr_write":
        (shim / "mktemp").unlink()
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
    cfg = _cfg(world, git_days_roots=(),
               git_days_remotes=(("local", (str(world / "projects"),)),))
    found = git_days.scan_all(cfg, TZ)
    assert (found.stores, found.failed) == (2, 2)
    assert found.commits == expected.commits
    assert git_days.day_counts(found.commits, date(2026, 11, 1), date(2026, 11, 5)) == EXPECTED
    assert "could not be read" in (git_days.refusal(found, None) or "")


@pytest.mark.skipif(sys.platform == "win32", reason="the remote script is POSIX sh")
@pytest.mark.parametrize("output", ["valid", "warning", "missing", "relative"])
def test_remote_success_requires_an_absolute_common_directory(world, monkeypatch, output):
    real_git = shutil.which("git")
    assert real_git is not None
    shim = world / "git-output"
    shim.mkdir()
    (shim / "git").write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        f"mode = {output!r}\n"
        "if 'rev-parse' in args and mode != 'valid':\n"
        "    if mode == 'warning':\n"
        f"        result = subprocess.run([{real_git!r}, *args], capture_output=True)\n"
        "        os.write(1, result.stdout)\n"
        "        os.write(2, b'warning: invented diagnostic\\n')\n"
        "    else:\n"
        f"        print({str(world / 'missing-common-dir')!r} if mode == 'missing' else '.')\n"
        "    sys.exit(0)\n"
        f"os.execv({real_git!r}, [{real_git!r}, *args])\n")
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
    cfg = _cfg(world, git_days_roots=(),
               git_days_remotes=(("local", (str(world / "projects" / "app"),)),))
    found = git_days.scan_all(cfg, TZ)
    assert (found.stores, found.failed) == ((1, 0) if output == "valid" else (0, 1))
    if output == "valid":
        local = git_days.scan_all(_cfg(world, git_days_roots=cfg.git_days_remotes[0][1]), TZ)
        assert found.commits == local.commits
    else:
        assert found.commits == {}


@pytest.mark.skipif(sys.platform == "win32", reason="shared-repo scan uses POSIX sh and symlinks")
@pytest.mark.parametrize("remote", [False, True])
def test_shared_reads_are_exact_scoped_hardened_and_offline(world, monkeypatch, remote):
    outside = world / "outside"
    _repo(outside, [(ME, "2026-11-05T10:00:00+00:00")])
    (world / "projects" / "escape").symlink_to(outside, target_is_directory=True)
    marker = world / "executed"
    _g(world / "projects" / "app", "config", "core.fsmonitor", f"touch {marker}")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "https:ssh:file")
    monkeypatch.setenv("GIT_NO_LAZY_FETCH", "0")
    assert subprocess.run(["git", "-C", str(world / "projects" / "app"), "status"],
                          capture_output=True).returncode != 0
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
    cfg = _cfg(world, git_days_roots=() if remote else (str(world / "projects"),),
               git_days_remotes=(("local", (str(world / "projects"),)),) if remote else ())
    found = git_days.scan_all(cfg, TZ)
    assert (found.stores, found.failed) == (2, 0)
    assert git_days.day_counts(found.commits, date(2026, 11, 1), date(2026, 11, 5)) == EXPECTED
    assert not marker.exists()
    argv = git_days._read_argv(str(world / "projects" / "app"), "log")
    assert "safe.directory=" in argv and not any(a.endswith("=*") for a in argv)
    assert git_days.READ_ENV["GIT_ALLOW_PROTOCOL"] == ""
    assert git_days.READ_ENV["GIT_NO_LAZY_FETCH"] == "1"


def test_run_if_due_respects_enabled_and_the_20_hour_gap(world, monkeypatch):
    ran: list = []
    monkeypatch.setattr(git_days, "run", lambda cfg, dry_run: ran.append(1) or
                        {"stores": 1, "failed": 0, "days": {}, "written": 0, "refused": None})
    git_days.run_if_due(_cfg(world, git_days_enabled=False), now=NOW)
    (world / "state.json").write_text(json.dumps(
        {"collectors": {"git_days": {"last_ok": (NOW - timedelta(hours=19)).isoformat()}}}))
    git_days.run_if_due(_cfg(world), now=NOW)
    assert ran == []
    git_days.run_if_due(_cfg(world), now=NOW + timedelta(hours=2))
    assert ran == [1]


def test_a_failing_git_days_never_fails_the_scan(world, monkeypatch, capsys):
    conf = world / "config.toml"
    conf.write_text('machine = "t"\nagents = ["claude_code"]\n[git_days]\nenabled = true\n'
                    f'identities = ["{ME}"]\nroots = ["{(world / "projects").as_posix()}"]\n')
    monkeypatch.setenv("AUT_CONFIG", str(conf))
    monkeypatch.setenv("HOME", str(world))
    monkeypatch.setenv("USERPROFILE", str(world))
    monkeypatch.setattr(scan, "make_sender", lambda cfg: lambda rows: None)

    def boom(cfg, dry_run):
        raise RuntimeError("sink down")

    monkeypatch.setattr(git_days, "run", boom)
    assert cli.main(["scan"]) == 0
    assert "git-days did not run" in capsys.readouterr().err


def test_config_reads_the_git_days_table(tmp_path, monkeypatch):
    conf = tmp_path / "config.toml"
    conf.write_text('[git_days]\nenabled = true\nsince = "2023-01-02"\n'
                    'identities = ["A@B.com"]\nroots = ["/r"]\n'
                    'shared_authors = [{email_regex = "^u@", repo_regex = "^s_"}]\n'
                    'remotes = [{host = "vm1", roots = ["~/p"]}]\n')
    monkeypatch.setenv("AUT_CONFIG", str(conf))
    cfg = load_config()
    assert cfg.git_days_enabled and cfg.git_days_since == date(2023, 1, 2)
    assert cfg.git_days_identities == ("a@b.com",) and cfg.git_days_roots == ("/r",)
    assert cfg.git_days_shared_authors == (("^u@", "^s_"),)
    assert cfg.git_days_remotes == (("vm1", ("~/p",)),)
    conf.write_text("")
    assert not load_config().git_days_enabled and load_config().git_days_since == date(2022, 2, 3)


@pytest.mark.parametrize("body, msg", [
    ('remotes = [{host = "-oProxyCommand=x", roots = ["/p"]}]', "host"),
    ('shared_authors = [{email_regex = "(", repo_regex = "x"}]', "email_regex"),
    ('identities = "me@x"', "identities")])
def test_bad_git_days_config_is_refused_by_name(tmp_path, monkeypatch, body, msg):
    conf = tmp_path / "config.toml"
    conf.write_text(f"[git_days]\n{body}\n")
    monkeypatch.setenv("AUT_CONFIG", str(conf))
    with pytest.raises(AutError, match=msg) as err:
        load_config()
    assert "ProxyCommand" not in str(err.value)


# --- a partial scan, never-lower days, refs, backoff, heartbeat, config --------------------------

def _posix_unreadable_ok() -> bool:
    return sys.platform != "win32" and hasattr(os, "geteuid") and os.geteuid() != 0


def test_a_missing_root_keeps_positive_counts_and_unknown_zero_days(world, monkeypatch):
    cfg = _cfg(world, git_days_roots=(str(world / "projects"), str(world / "gone")))
    found = git_days.scan_all(cfg, TZ)
    assert (found.stores, found.failed) == (2, 1)
    log = _stored_rows(monkeypatch, {})
    with _fake_psycopg(log):
        report = git_days.run(cfg, dry_run=False, now=NOW, tz=TZ)
    (_, rows), = [x for x in log if isinstance(x, tuple) and x[0] != "beat"]
    assert report['partial'] and len(rows) == 3
    assert all(n == 1 and not c for _, n, _, c in rows)


def test_local_only_retains_counts_and_never_contacts_remotes(world, monkeypatch):
    cfg = _cfg(world, git_days_remotes=(("office", ("~/projects",)),))
    monkeypatch.setattr(git_days, "_scan_remote", lambda *a: pytest.fail("office contact"))
    log = _stored_rows(monkeypatch, {})
    with _fake_psycopg(log):
        report = git_days.run(cfg, dry_run=False, local_only=True, now=NOW, tz=TZ)
    (_, rows), = [x for x in log if isinstance(x, tuple) and x[0] != "beat"]
    assert [(r[0], r[1], r[3]) for r in rows] == [
        (date(2026, 11, d), 1, False) for d in (2, 3, 4)]
    assert report["partial"] is True
    assert "last_ok" not in load_state()["collectors"]["git_days"]
    cache = (world / "git-days-sources.json").read_text()
    assert ME not in cache and "office" not in cache and str(world) not in cache
    assert _g(world / "projects" / "app", "rev-parse", "HEAD") not in cache


def test_partial_sources_accumulate_and_then_complete_without_double_counting(world, monkeypatch):
    cfg = _cfg(world, git_days_remotes=(("office", ("~/projects",)),))
    d = date(2026, 11, 2)
    monkeypatch.setattr(git_days, "_scan_local", lambda c, t, f: (
        setattr(f, "stores", 1), f.commits.update({"shared": d})))
    monkeypatch.setattr(git_days, "_scan_remote", lambda *a: pytest.fail("deferred"))
    log = _stored_rows(monkeypatch, {})
    with _fake_psycopg(log):
        git_days.run(cfg, dry_run=False, local_only=True, now=NOW, tz=TZ)
    monkeypatch.setattr(git_days, "_scan_local", lambda c, t, f: setattr(f, "failed", 1))
    monkeypatch.setattr(git_days, "_scan_remote", lambda i, h, r, c, t, f: (
        setattr(f, "stores", 1), f.commits.update({"shared": d, "office-only": d})))
    log = _stored_rows(monkeypatch, {d: (1, False)})
    with _fake_psycopg(log):
        report = git_days.run(cfg, dry_run=False, now=NOW, tz=TZ)
    (_, rows), = [x for x in log if isinstance(x, tuple) and x[0] != "beat"]
    assert (d, 2, NOW, True) in rows
    assert report["days"][d] == 2
    assert report["partial"] is True  # fresh failure stays retry-eligible


def test_alternating_partial_sources_cannot_bypass_legacy_store_guard(world, monkeypatch):
    (world / 'state.json').write_text(json.dumps({'collectors': {'git_days': {'stores': [100]}}}))
    cfg = _cfg(world, git_days_remotes=(('office', ('~/projects',)),))
    d = date(2026, 11, 2)
    monkeypatch.setattr(git_days, '_scan_local', lambda c, t, f: (
        setattr(f, 'stores', 1), f.commits.update({'local': d})))
    monkeypatch.setattr(git_days, '_scan_remote', lambda i, h, r, c, t, f: setattr(f, 'failed', 1))
    with _fake_psycopg(_stored_rows(monkeypatch, {})):
        first = git_days.run(cfg, dry_run=False, now=NOW, tz=TZ)
    assert not any(first['complete'].values())
    monkeypatch.setattr(git_days, '_scan_local', lambda c, t, f: setattr(f, 'failed', 1))
    monkeypatch.setattr(git_days, '_scan_remote', lambda i, h, r, c, t, f: setattr(f, 'stores', 1))
    log = _stored_rows(monkeypatch, {d: (1, False)})
    with _fake_psycopg(log):
        second = git_days.run(cfg, dry_run=False, now=NOW, tz=TZ)
    assert not any(second['complete'].values())
    assert not [x for x in log if isinstance(x, tuple) and x[0] != 'beat']


def test_partial_attempt_uses_six_hour_retry_despite_recent_complete_run(world, monkeypatch):
    (world / 'state.json').write_text(json.dumps({'collectors': {'git_days': {
        'last_ok': NOW.isoformat(), 'last_attempt': (NOW + timedelta(hours=1)).isoformat(),
        'partial_pending': True}}}))
    calls = []
    monkeypatch.setattr(git_days, 'run', lambda cfg, dry_run: calls.append(1) or
                        {'stores': 1, 'failed': 1, 'written': 0})
    git_days.run_if_due(_cfg(world), now=NOW + timedelta(hours=7))
    assert calls == [1]


def test_a_source_that_stays_down_is_retried_daily_and_a_fresh_failure_after_six_hours(
        world, monkeypatch):
    cfg = _cfg(world, git_days_remotes=(("local", ("~/projects",)),))
    remote = "failed"
    monkeypatch.setattr(git_days, "_scan_local", lambda c, t, f: (
        setattr(f, "stores", 1), f.commits.update({"local": date(2026, 11, 2)})))
    monkeypatch.setattr(git_days, "_scan_remote",
                        lambda i, h, r, c, t, f: setattr(f, remote, 1))
    (world / "state.json").write_text(json.dumps({"collectors": {"git_days": {
        "last_ok": (NOW - timedelta(days=9)).isoformat(), "remote_scan_version": 1}}}))
    real, ran = git_days.run, []

    def scans(start: int, end: int, fail: bool = False) -> list[int]:
        """The hours at which a scan every 3 h ran git-days."""
        ran.clear()
        for hour in range(start, end, 3):
            now = NOW + timedelta(hours=hour)

            def run(cfg, dry_run):
                ran.append(hour)
                if fail:
                    raise AutError("database down")
                return real(cfg, dry_run=dry_run, now=now, tz=TZ)

            monkeypatch.setattr(git_days, "run", run)
            git_days.run_if_due(cfg, now=now)
        return list(ran)

    with _fake_psycopg(_stored_rows(monkeypatch, {})):
        assert scans(0, 48) == [0, 6, 12, 18, 24, 30, 36, 42]   # a long gap before it is no reason
        assert scans(48, 120) == [63, 84, 105]
        assert scans(120, 139, fail=True) == [126, 132, 138]    # a new kind of failure
        remote = "stores"
        assert scans(141, 150) == [144]                         # the host is back
        remote = "failed"
        assert scans(150, 180) == [165, 171, 177]


@pytest.mark.parametrize("remotes,current_version,limit,immediate", [
    (True, False, None, True), (True, True, None, False),
    (False, False, None, False), (True, False, date(2026, 11, 7), False),
    (True, False, date(2026, 11, 5), True), (True, False, date(2026, 11, 6), True),
])
def test_new_remote_reader_retries_pending_work_once(
        world, monkeypatch, remotes, current_version, limit, immediate):
    wm = {"last_ok": NOW.isoformat(),
          "last_attempt": (NOW - timedelta(hours=1)).isoformat(), "partial_pending": True}
    if current_version:
        wm["remote_scan_version"] = 1
    (world / "state.json").write_text(json.dumps({"collectors": {"git_days": wm}}))
    cfg = _cfg(world, git_days_remotes=(("local", ("~/projects",)),) if remotes else ())
    calls = []

    def failed_run(cfg, dry_run, **kw):
        calls.append(1)
        raise AutError("still unavailable")

    monkeypatch.setattr(git_days, "run", failed_run)
    kwargs = {"defer_remotes_until": limit} if limit else {}
    git_days.run_if_due(cfg, now=NOW, **kwargs)
    assert len(calls) == int(immediate)
    git_days.run_if_due(cfg, now=NOW + timedelta(hours=1), **kwargs)
    assert len(calls) == int(immediate)
    if immediate:
        assert load_state()["collectors"]["git_days"]["remote_scan_version"] == 1
        git_days.run_if_due(cfg, now=NOW + timedelta(hours=6), **kwargs)
        assert len(calls) == 2


@pytest.mark.parametrize("dry_run,local_only,deferred,records_version", [
    (False, False, False, True), (False, True, False, False),
    (False, False, True, False), (True, False, False, False),
])
def test_remote_reader_version_records_only_actual_attempts(
        world, monkeypatch, dry_run, local_only, deferred, records_version):
    cfg = _cfg(world, git_days_remotes=(("local", ("~/projects",)),))
    (world / "state.json").write_text(json.dumps({"collectors": {"git_days": {
        "partial_pending": True, "last_attempt": (NOW - timedelta(hours=1)).isoformat()}}}))
    before = (world / "state.json").read_bytes()
    monkeypatch.setattr(git_days, "_scan_remote",
                        lambda i, h, r, c, t, f: setattr(f, "stores", 1))
    log = _stored_rows(monkeypatch, {})
    with _fake_psycopg(log):
        git_days.run(cfg, dry_run=dry_run, now=NOW, tz=TZ, local_only=local_only,
                     defer_remotes_until=date(2099, 1, 1) if deferred else None)
    wm = load_state()["collectors"]["git_days"]
    assert (wm.get("remote_scan_version") == 1) is records_version
    if dry_run:
        assert (world / "state.json").read_bytes() == before


def test_unexpected_manual_remote_failure_records_attempt_and_preserves_backoff(world, monkeypatch):
    cfg = _cfg(world, git_days_roots=(), git_days_remotes=(("local", ("~/projects",)),))
    (world / "state.json").write_text(json.dumps({"collectors": {"git_days": {
        "partial_pending": True, "last_attempt": (NOW - timedelta(hours=1)).isoformat()}}}))

    def fail_remote(*args):
        raise RuntimeError("unexpected reader failure")

    monkeypatch.setattr(git_days, "_scan_remote", fail_remote)
    with _fake_psycopg(_stored_rows(monkeypatch, {})):
        with pytest.raises(RuntimeError, match="unexpected reader"):
            git_days.run(cfg, dry_run=False, now=NOW, tz=TZ)
    wm = load_state()["collectors"]["git_days"]
    assert wm["remote_scan_version"] == 1 and wm["last_attempt"] == NOW.isoformat()
    calls = []
    monkeypatch.setattr(git_days, "run", lambda *a, **kw: calls.append(1))
    git_days.run_if_due(cfg, now=NOW + timedelta(hours=1))
    assert calls == []


def test_current_reader_does_not_rescan_recent_healthy_work(world, monkeypatch):
    cfg = _cfg(world, git_days_remotes=(("local", ("~/projects",)),))
    (world / "state.json").write_text(json.dumps({"collectors": {"git_days": {
        "partial_pending": False, "last_ok": NOW.isoformat(), "last_attempt": NOW.isoformat(),
        "remote_scan_version": 1}}}))
    monkeypatch.setattr(git_days, "run", lambda *a, **kw: pytest.fail("healthy work rescanned"))
    git_days.run_if_due(cfg, now=NOW)
    git_days.run_if_due(cfg, now=NOW + timedelta(hours=19))


def test_same_count_completeness_upgrade_and_no_partial_downgrade():
    d = date(2026, 11, 2)
    assert git_days.coverage_rows({d: 2}, {d: True}, {d: (2, False)}) == ([(d, 2, True)], [])
    assert git_days.coverage_rows({d: 2}, {d: False}, {d: (2, True)}) == ([], [])
    assert git_days.coverage_rows({d: 0}, {d: False}, {}) == ([], [])
    assert git_days.coverage_rows({d: 3}, {d: False}, {d: (2, True)}) == ([(d, 3, False)], [])


def test_remote_deferral_expires_at_ledger_midnight(world, monkeypatch):
    cfg = _cfg(world, git_days_remotes=(("office", ("~/projects",)),))
    called = []
    monkeypatch.setattr(git_days, "_scan_remote", lambda *a: called.append(1))
    limit = date(2026, 11, 10)
    git_days.scan_all(cfg, TZ, defer_remotes=True)
    assert not called
    git_days.scan_all(cfg, TZ)
    assert called == [1]
    args = cli._build_parser().parse_args(["--git-defer-remotes-until", limit.isoformat(), "scan"])
    assert args.git_defer_remotes_until == limit
    called.clear()
    monkeypatch.setattr(git_days, '_scan_remote', lambda i, h, r, c, t, f: (
        called.append(1), setattr(f, 'stores', 1)))
    before = datetime(2026, 11, 9, 22, 59, 59, tzinfo=timezone.utc)
    assert git_days.run(cfg, dry_run=True, defer_remotes_until=limit, now=before, tz=TZ)['partial']
    assert called == []
    after = before + timedelta(seconds=1)
    assert not git_days.run(cfg, dry_run=True, defer_remotes_until=limit, now=after, tz=TZ)['partial']
    assert called == [1]


def test_existing_identity_cache_requires_its_salt_and_policy_before_scanning(world, monkeypatch):
    _stored_rows(monkeypatch, {})
    with _fake_psycopg([]):
        git_days.run(_cfg(world), dry_run=False, now=NOW, tz=TZ)
    original = (world / 'git-days-sources.json').read_bytes()
    monkeypatch.setattr(git_days, 'scan_all', lambda *a, **kw: pytest.fail('invalid cache scanned'))
    with pytest.raises(AutError, match='salt'):
        git_days.run(_cfg(world, repo_key_salt=None), dry_run=False, now=NOW, tz=TZ)
    assert not (world / 'repo_key.salt').exists()
    with pytest.raises(AutError, match='salt/policy'):
        git_days.run(_cfg(world, git_days_since=date(2026, 10, 1)), dry_run=False, now=NOW, tz=TZ)
    assert (world / 'git-days-sources.json').read_bytes() == original


def test_allow_lower_refuses_a_deferred_source(world, monkeypatch):
    _stored_rows(monkeypatch, {})
    cfg = _cfg(world, git_days_remotes=(('office', ('~/projects',)),))
    monkeypatch.setattr(git_days, '_scan_remote', lambda *a: pytest.fail('office contact'))
    with pytest.raises(AutError, match='freshly complete'):
        git_days.run(cfg, dry_run=False, local_only=True, allow_lower=True, now=NOW, tz=TZ)
    assert not (world / 'git-days-sources.json').exists()


def test_failed_delivery_does_not_advance_source_cache(world, monkeypatch):
    _stored_rows(monkeypatch, {})
    def fail(*args):
        raise RuntimeError("delivery failed")
    monkeypatch.setattr(git_days, "write_many", fail)
    with pytest.raises(RuntimeError, match="delivery failed"):
        git_days.run(_cfg(world), dry_run=False, now=NOW, tz=TZ)
    assert not (world / "git-days-sources.json").exists()


@pytest.mark.skipif(not _posix_unreadable_ok(), reason="needs POSIX permissions, not as root")
def test_an_unreadable_folder_under_a_root_is_a_failure(world):
    blocked = world / "projects" / "blocked"
    blocked.mkdir()
    blocked.chmod(0)
    try:
        assert git_days.scan_all(_cfg(world), TZ).failed == 1
    finally:
        blocked.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="the remote script is POSIX sh")
def test_the_remote_script_reports_a_missing_root_and_find_errors(world, monkeypatch):
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
    roots = (str(world / "projects"), str(world / "gone"))
    cfg = _cfg(world, git_days_roots=(), git_days_remotes=(("local", roots),))
    assert (lambda f: (f.stores, f.failed))(git_days.scan_all(cfg, TZ)) == (2, 1)
    if _posix_unreadable_ok():
        blocked = world / "projects" / "blocked"
        blocked.mkdir()
        blocked.chmod(0)
        try:
            cfg = _cfg(world, git_days_roots=(),
                       git_days_remotes=(("local", (str(world / "projects"),)),))
            assert git_days.scan_all(cfg, TZ).failed == 1
        finally:
            blocked.chmod(0o755)


@pytest.mark.skipif(not _posix_unreadable_ok(), reason="needs POSIX permissions, not as root")
@pytest.mark.parametrize("remote", [False, True])
def test_explicit_exclusions_are_literal_and_other_read_errors_still_fail(world, monkeypatch, remote):
    root = world / "projects"
    blocked = root / "foreign[1]"
    blocked.mkdir()
    (blocked / "child").mkdir()
    blocked.chmod(0o744)
    # The bracket in the excluded name must not also exclude a different owner's clone.
    _repo(root / "foreign1", [(ME, "2026-11-05T10:00:00+00:00")])
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
    cfg = _cfg(world, git_days_roots=() if remote else (str(root),),
               git_days_remotes=(("local", (str(root),)),) if remote else (),
               git_days_exclude_dirs=(str(blocked),))
    try:
        found = git_days.scan_all(cfg, TZ)
        assert (found.stores, found.failed) == (3, 0)
        blocked.chmod(0)
        assert git_days.scan_all(cfg, TZ).failed == 0
        assert git_days.scan_all(_cfg(world), TZ).failed > 0
    finally:
        blocked.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="remote reads use POSIX sh")
@pytest.mark.parametrize("remote", [False, True])
def test_a_configured_root_can_itself_be_excluded(world, monkeypatch, remote):
    root = str((world / "projects" / "app").resolve())
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
    cfg = _cfg(world, git_days_roots=() if remote else (root,),
               git_days_remotes=(("local", (root,)),) if remote else (),
               git_days_exclude_dirs=(root,))
    found = git_days.scan_all(cfg, TZ)
    assert (found.stores, found.failed) == (0, 0)
    assert git_days.refusal(found, None) == "the scan found no repositories"


@pytest.mark.skipif(sys.platform == "win32", reason="the remote script is POSIX sh")
def test_a_remote_git_older_than_2_31_is_refused(world, monkeypatch, capsys):
    shim = world / "oldgit"
    shim.mkdir()
    (shim / "git").write_text("#!/bin/sh\necho 'git version 2.25.1'\n")
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
    cfg = _cfg(world, git_days_roots=(), git_days_remotes=(("local", (str(world / "projects"),)),))
    found = git_days.scan_all(cfg, TZ)
    assert (found.stores, found.failed) == (0, 1)
    assert "older than 2.31" in capsys.readouterr().err


def test_stash_and_notes_are_not_commits_but_tags_are(world):
    app = world / "projects" / "app"
    when = "2026-11-04T12:00:00+00:00"
    (app / "x.txt").write_text("x")
    _g(app, "stash", "-u", "-q", when=when)
    _g(app, "notes", "add", "-m", "n", "HEAD", when=when)
    _g(app, "checkout", "-q", "-b", "gone")
    _g(app, "commit", "-q", "--allow-empty", "-m", "tagged", when="2026-11-05T12:00:00+00:00")
    _g(app, "tag", "keep")
    _g(app, "checkout", "-q", "main")
    _g(app, "branch", "-q", "-D", "gone")
    found = git_days.scan_all(_cfg(world), TZ)
    assert git_days.day_counts(found.commits, date(2026, 11, 1), date(2026, 11, 5)) == \
        {**EXPECTED, date(2026, 11, 5): 1}


def test_a_stored_day_never_goes_down_unless_allowed():
    days = {date(2026, 11, 1): 1, date(2026, 11, 2): 3, date(2026, 11, 3): 0, date(2026, 11, 4): 2}
    stored = {date(2026, 11, 1): 4, date(2026, 11, 2): 2, date(2026, 11, 3): 2}
    assert git_days.to_write(days, stored) == ([(date(2026, 11, 2), 3), (date(2026, 11, 4), 2)],
                                               [3, 2])
    assert git_days.to_write(days, stored, allow_lower=True) == (sorted(days.items()), [])


def test_run_keeps_lower_days_and_reports_only_their_count(world, monkeypatch, capsys):
    log = _stored_rows(monkeypatch, {date(2026, 11, 2): 5, date(2026, 11, 3): 1})
    with _fake_psycopg(log):
        report = git_days.run(_cfg(world), dry_run=False, now=NOW, tz=TZ)
    git_days.print_report(report, dry_run=False)
    (_, rows), = [x for x in log if isinstance(x, tuple) and x[0] != "beat"]
    assert [r[:2] for r in rows] == [(date(2026, 11, 1), 0), (date(2026, 11, 4), 1),
                                     (date(2026, 11, 5), 0)]
    out = capsys.readouterr().out
    assert "1 day(s) would go down (4 commits in all)" in out and "--allow-lower" in out
    log = _stored_rows(monkeypatch, {date(2026, 11, 2): 5})
    with _fake_psycopg(log):
        git_days.run(_cfg(world), dry_run=False, allow_lower=True, now=NOW, tz=TZ)
    (_, rows), = [x for x in log if isinstance(x, tuple) and x[0] != "beat"]
    assert (date(2026, 11, 2), 1) in [r[:2] for r in rows]


def test_the_store_history_keeps_the_last_five_good_runs(world, monkeypatch):
    (world / "state.json").write_text(json.dumps(
        {"collectors": {"git_days": {"stores": [3, 3, 3, 3, 3]}}}))
    with _fake_psycopg(_stored_rows(monkeypatch, {})):
        git_days.run(_cfg(world), dry_run=False, now=NOW, tz=TZ)
    assert load_state()["collectors"]["git_days"]["stores"] == [3, 3, 3, 3, 2]
    with _fake_psycopg(_stored_rows(monkeypatch, {})):
        git_days.run(_cfg(world), dry_run=False, allow_lower=True, now=NOW, tz=TZ)
    assert load_state()["collectors"]["git_days"]["stores"] == [2]   # a deliberate reset


def test_a_failed_run_from_scan_backs_off_six_hours(world, monkeypatch, capsys):
    ran: list = []

    def boom(cfg, dry_run):
        ran.append(1)
        raise AutError("down")

    monkeypatch.setattr(git_days, "run", boom)
    git_days.run_if_due(_cfg(world), now=NOW)
    assert load_state()["collectors"]["git_days"]["last_attempt"] == NOW.isoformat()
    git_days.run_if_due(_cfg(world), now=NOW + timedelta(hours=5))
    assert ran == [1]
    git_days.run_if_due(_cfg(world), now=NOW + timedelta(hours=7))
    assert ran == [1, 1]
    assert "git-days did not run" in capsys.readouterr().err


def test_an_early_failure_still_sends_the_heartbeat(world, monkeypatch, capsys):
    log = _stored_rows(monkeypatch, {})
    with pytest.raises(AutError, match="identities"):
        git_days.run(_cfg(world, git_days_identities=()), dry_run=False, now=NOW, tz=TZ)
    beat, = [x[1] for x in log if isinstance(x, tuple) and x[0] == "beat"]
    assert beat[0]["collector"] == "git_days" and beat[0]["status"] == "error"
    with pytest.raises(AutError, match="pg_dsn"):
        git_days.run(_cfg(world, pg_dsn=None), dry_run=False, now=NOW, tz=TZ)
    assert "git_days heartbeat not sent" in capsys.readouterr().err   # it tried; no DSN to send by


def test_a_dst_change_day_in_amsterdam(tmp_path, monkeypatch):
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        ams = zoneinfo.ZoneInfo("Europe/Amsterdam")
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("no time zone database here")
    p = tmp_path / "projects"
    _repo(p / "app", [(ME, "2026-03-28T23:30:00+00:00"),      # 00:30 CET on 03-29
                      (ME, "2026-03-29T22:30:00+00:00"),      # 00:30 CEST on 03-30 (+1 would say 03-29)
                      (ME, "2026-10-24T22:30:00+00:00"),      # 00:30 CEST on 10-25
                      (ME, "2026-10-25T23:30:00+00:00")])     # 00:30 CET on 10-26
    found = git_days.scan_all(_cfg(tmp_path), ams)
    assert sorted(found.commits.values()) == [date(2026, 3, 29), date(2026, 3, 30),
                                              date(2026, 10, 25), date(2026, 10, 26)]


@pytest.mark.parametrize("value, want", [
    ("2023-01-02", date(2023, 1, 2)), ("2023-01-02T10:00:00", date(2023, 1, 2)),
    ("2023-01-02T10:00:00+02:00", date(2023, 1, 2)), ('"2023-01-02"', date(2023, 1, 2))])
def test_since_takes_a_toml_date_datetime_or_string(tmp_path, monkeypatch, value, want):
    conf = tmp_path / "config.toml"
    conf.write_text(f"[git_days]\nsince = {value}\n")
    monkeypatch.setenv("AUT_CONFIG", str(conf))
    assert load_config().git_days_since == want


@pytest.mark.parametrize("body, msg", [
    ("since = 5", "since"), ('since = "yesterday"', "since"),
    ('remotes = [{host = "vm1", roots = []}]', r"remotes\[0\]\.roots")])
def test_bad_since_or_empty_remote_roots_is_refused(tmp_path, monkeypatch, body, msg):
    conf = tmp_path / "config.toml"
    conf.write_text(f"[git_days]\n{body}\n")
    monkeypatch.setenv("AUT_CONFIG", str(conf))
    with pytest.raises(AutError, match=msg):
        load_config()


# --- stores that did not change ------------------------------------------------------------------

def _salted(identity: str) -> str:
    return "salted " + identity


class _Scans:
    """Scans with last run's stores remembered; each must give the answer of a full scan."""

    def __init__(self, world: Path, monkeypatch, remote: bool = False) -> None:
        self.cfg, self.kept, self.calls = _cfg(world), {}, []
        real, real_ask = git_days._read_git, git_days._ask
        monkeypatch.setattr(git_days, "_read_git",
                            lambda path, sub, *a: self.calls.append(sub) or real(path, sub, *a))
        if remote:
            monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
            monkeypatch.setattr(git_days, "_ask", lambda *a: self._read(a[2], real_ask(*a)))
            self.cfg = _cfg(world, git_days_roots=(),
                            git_days_remotes=(("vm", self.cfg.git_days_roots),))

    def _read(self, script: str, answer: list[str] | None) -> list[str] | None:
        if answer is not None and "\ngits()" in script:
            self.calls += ["rev-parse"] + [
                "log" for line in answer[:answer.index("\x06")] if line.startswith("\x01/")]
        return answer

    def scan(self) -> tuple[git_days.Found, dict[str, date]]:
        """(what was found, the salted commits) of a scan that takes and leaves remembered stores."""
        source = "salted source/" + json.dumps(["remote", *self.cfg.git_days_remotes[0]]) \
            if self.cfg.git_days_remotes else ""
        found = git_days.scan_all(self.cfg, TZ, memory=StoreMemory(
            _salted, {} if source else self.kept, remotes={source: self.kept}))
        memory = found.sources[0][1].memory
        self.kept = memory.kept
        return found, memory.commits

    def logs(self) -> int:
        """How many stores this scan read with git."""
        full = git_days.scan_all(self.cfg, TZ)
        self.calls.clear()
        found, commits = self.scan()
        assert not found.commits and (found.stores, found.failed) == (full.stores, full.failed)
        assert commits == {"salted commit/" + sha: d for sha, d in full.commits.items()}
        return self.calls.count("log")


@pytest.fixture(params=["local", "remote"])
def scans(world, monkeypatch, request):
    if request.param == "remote" and sys.platform == "win32":
        pytest.skip("the remote script is POSIX sh")
    s = _Scans(world, monkeypatch, request.param == "remote")
    assert s.logs() == 2 and s.logs() == 0 and s.calls == []       # unchanged: not one git process
    return s


@pytest.fixture
def git_shim(world, monkeypatch):
    """Puts sh lines in front of every git that a remote script starts. $* holds its arguments."""
    def put(lines: str) -> None:
        shim = world / "shim"
        shim.mkdir()
        (shim / "git").write_text(f"#!/bin/sh\nreal={shutil.which('git')}\n{lines}\n"
                                  'exec "$real" "$@"\n')
        (shim / "git").chmod(0o755)
        monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    return put


_serial = itertools.count()


def _new(repo: Path, *parent: str) -> str:
    """A commit of the owner's that no ref names yet."""
    return _g(repo, "commit-tree", _g(repo, "rev-parse", "HEAD^{tree}"), "-m", str(next(_serial)),
              *(x for p in parent for x in ("-p", p)), when="2026-11-05T10:00:00+00:00")


def test_every_kind_of_ref_change_reads_that_store_again(world, scans):
    app, out = world / "projects" / "app", world / "outside"

    def linked_ref() -> None:       # refs/worktree/* of a linked worktree lie in its own folder
        _g(out, "update-ref", "refs/worktree/x", _new(app))

    steps = {
        "commit": lambda: _g(app, "commit", "-q", "--allow-empty", "-m", "x"),
        "remote ref": lambda: _g(app, "update-ref", "refs/remotes/origin/a/b", _new(app)),
        "remote ref gone": lambda: _g(app, "update-ref", "-d", "refs/remotes/origin/a/b"),
        "tag": lambda: _g(app, "tag", "t", _new(app)),
        "packed": lambda: _g(app, "pack-refs", "--all"),
        "packed ref moved": lambda: _g(app, "update-ref", "refs/tags/t", _new(app)),
        "worktree": lambda: _g(app, "worktree", "add", "-q", "--detach", str(out)),
        "detached work": lambda: _g(out, "commit", "-q", "--allow-empty", "-m", "y"),
        "own ref": linked_ref,
        "HEAD on it": lambda: _g(out, "symbolic-ref", "HEAD", "refs/worktree/x"),
        "it moves": linked_ref,
        "worktree gone": lambda: _g(app, "worktree", "remove", "--force", str(out)),
        "odd ref": lambda: _g(app, "update-ref", "refs/odd/x", _new(app)),
        "HEAD on odd ref": lambda: _g(app, "symbolic-ref", "HEAD", "refs/odd/x"),
        "odd ref moves": lambda: _g(app, "update-ref", "refs/odd/x", _new(app)),
        "reset": lambda: _g(app, "update-ref", "refs/heads/main", "main~3"),
        "replaced": lambda: _g(app, "replace", "main", _new(app)),
        "shallow": lambda: (app / ".git" / "shallow").write_bytes(
            _g(app, "rev-parse", "main").encode() + b"\n"),
        "config": lambda: _g(app, "config", "some.key", "x"),
        "worktree config": lambda: (app / ".git" / "config.worktree").write_bytes(b"[some]\n\tkey = y\n"),
    }
    for what, step in steps.items():
        step()
        assert (scans.logs(), scans.logs()) == (1, 0), what


def test_a_ref_rewritten_with_the_same_size_and_time_is_seen(world, scans):
    ref = world / "projects" / "app" / ".git" / "refs" / "heads" / "main"
    before = ref.stat()
    ref.write_bytes(_new(world / "projects" / "app", "main").encode() + b"\n")
    os.utime(ref, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert ref.stat().st_size == before.st_size and scans.logs() == 1


@pytest.mark.parametrize("moves", ["back, and undone later", "forward after the log"])
def test_a_store_whose_refs_move_while_git_reads_is_read_again(world, scans, monkeypatch, moves):
    app = world / "projects" / "app"
    tip = _new(app, "main")
    _g(app, "update-ref", "refs/heads/main", tip)
    if scans.cfg.git_days_remotes:
        ask = git_days._ask
        moved = _new(app, "main")

        def moving_host(i, host, script, *rest):
            if "\ngits()" in script:
                back = moves.startswith("back")
                where = "gits | while" if back else "printf '\\006\\n'"
                move = f"git -C {app} update-ref refs/heads/main {'main~1' if back else moved}\n"
                assert script.count(where) == 1
                script = script.replace(where, move + where)
            return ask(i, host, script, *rest)

        with monkeypatch.context() as m:
            m.setattr(git_days, "_ask", moving_host)
            _, commits = scans.scan()
        assert ("salted commit/" + tip in commits) is moves.startswith("forward")
        if moves.startswith("back"):
            _g(app, "update-ref", "refs/heads/main", tip)
        assert (scans.logs(), scans.logs()) == (1, 0)
        return
    real = git_days._read_git

    def moving(path, sub, *args):
        if sub == "worktree" and moves.startswith("back"):
            _g(app, "update-ref", "refs/heads/main", "main~1")
        r = real(path, sub, *args)
        if sub == "log" and moves.startswith("forward"):
            _g(app, "update-ref", "refs/heads/main", _new(app, "main"))
        return r

    with monkeypatch.context() as m:
        m.setattr(git_days, "_read_git", moving)
        _, commits = scans.scan()
    assert ("salted commit/" + tip in commits) is moves.startswith("forward")
    if moves.startswith("back"):
        _g(app, "update-ref", "refs/heads/main", tip)
    assert (scans.logs(), scans.logs()) == (1, 0)       # each equal to a full scan


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
@pytest.mark.parametrize("name", ["refs/heads/pipe", "packed-refs", "info/grafts", "commondir"])
def test_a_fifo_in_a_store_is_left_to_git_and_never_opened(world, name):
    app = world / "projects" / "app"
    (app / ".git" / "info").mkdir(exist_ok=True)
    os.mkfifo(app / ".git" / name)
    got: list = []
    # in a thread, because opening the FIFO would block this test for ever
    reader = threading.Thread(daemon=True, target=lambda: got.append(
        common_dir(str(app)) if name == "commondir" else store_state(str(app / ".git"))))
    reader.start()
    reader.join(20)
    assert got == [None]


def test_grafts_and_refs_kept_elsewhere_are_not_missed(world, scans):
    app = world / "projects" / "app"
    (app / ".git" / "info").mkdir(exist_ok=True)
    (app / ".git" / "info" / "grafts").write_bytes(_g(app, "rev-parse", "main").encode() + b"\n")
    assert scans.logs() == 1                            # the graft hides all older commits
    (app / ".git" / "info" / "grafts").unlink()
    scans.logs()
    assert scans.logs() == 0 and store_state(str(app / ".git"))
    _g(app, "config", "extensions.refStorage", "files:///elsewhere")
    assert store_state(str(app / ".git")) is None


def test_a_stray_file_among_the_worktrees_does_not_stop_the_remembering(world, scans):
    (world / "projects" / "app" / ".git" / "worktrees" / ".DS_Store").write_bytes(b"x")
    assert scans.logs() == 0


@pytest.mark.parametrize("name", [".wt", "..wt"])
def test_a_worktree_whose_name_starts_with_a_dot_is_noticed(world, scans, name):
    """Older gits name one after its folder, dot included."""
    linked = world / "projects" / "app" / ".git" / "worktrees"
    (linked / "app-wt").rename(linked / name)
    (world / "projects" / "app-wt" / ".git").unlink()       # hidden on Windows: cannot be overwritten
    (world / "projects" / "app-wt" / ".git").write_bytes(f"gitdir: {(linked / name).as_posix()}\n".encode())
    assert (scans.logs(), scans.logs()) == (1, 0)
    (linked / name / "HEAD").write_bytes(_new(world / "projects" / "app").encode() + b"\n")
    assert (scans.logs(), scans.logs()) == (1, 0)


def test_a_new_store_version_drops_what_was_kept(world, scans, monkeypatch):
    monkeypatch.setattr(git_days, "_STORE_VERSION", git_days._STORE_VERSION + 1)
    assert (scans.logs(), scans.logs()) == (2, 0)


def test_a_reftable_store_is_remembered_and_read_after_a_change(world, scans):
    app = world / "projects" / "app"
    _g(app, "worktree", "remove", "--force", str(world / "projects" / "app-wt"))
    try:
        _g(app, "refs", "migrate", "--ref-format=reftable")
    except subprocess.CalledProcessError:
        pytest.skip("this git cannot migrate refs")
    assert (scans.logs(), scans.logs()) == (1, 0)
    _g(app, "worktree", "add", "-q", "--detach", str(world / "outside"))
    assert (scans.logs(), scans.logs()) == (1, 0)
    _g(world / "outside", "commit", "-q", "--allow-empty", "-m", "x")
    assert (scans.logs(), scans.logs()) == (1, 0)


@pytest.mark.parametrize("elsewhere", ["alternates", "include"])
def test_a_store_that_depends_on_files_outside_it_is_read_every_time(world, scans, elsewhere):
    app = world / "projects" / "app"
    if elsewhere == "alternates":
        (app / ".git" / "objects" / "info" / "alternates").write_bytes(
            (world / "projects" / "demo_fn_tool" / ".git" / "objects").as_posix().encode() + b"\n")
    else:
        _g(app, "config", "include.path", str(world / "more"))
    assert (scans.logs(), scans.logs()) == (1, 1)


@pytest.mark.skipif(not _posix_unreadable_ok(), reason="needs POSIX permissions, not as root")
@pytest.mark.parametrize("name", ["refs/heads", "refs/heads/main", "packed-refs", "worktrees",
                                  "worktrees/app-wt/HEAD", "objects/pack"])
def test_refs_that_cannot_be_read_are_left_to_git(world, scans, name):
    path = world / "projects" / "app" / ".git" / name
    if name == "packed-refs":
        path.write_text("")
    mode = path.stat().st_mode
    path.chmod(0)
    try:
        for _ in range(2):
            scans.logs()                                        # as a full scan, without a crash
            assert "rev-parse" in scans.calls and len(scans.kept) == 1
    finally:
        path.chmod(mode)
    assert scans.logs() == 1 and len(scans.kept) == 2


def test_a_failed_read_is_not_remembered_and_a_repaired_store_counts_again(world, scans):
    app = world / "projects" / "app"
    sha = _new(app, "main")
    loose = app / ".git" / "objects" / sha[:2] / sha[2:]
    ref = app / ".git" / "refs" / "heads" / "late"
    held = world / "held"
    shutil.move(loose, held)
    ref.write_bytes(sha.encode() + b"\n")       # as in a half-finished copy: the ref came first
    assert (scans.logs(), scans.logs()) == (1, 1)
    loose.parent.mkdir(exist_ok=True)
    shutil.move(held, loose)
    assert (scans.logs(), scans.logs()) == (1, 0)


@pytest.mark.parametrize("warns", ["log", "worktree"])
def test_a_warning_from_git_is_not_remembered(world, scans, monkeypatch, git_shim, warns):
    if scans.cfg.git_days_remotes:
        git_shim(f'case " $* " in *" {warns} "*) echo "warning: ignoring broken ref" >&2 ;; esac')
    real = git_days._read_git

    def warned(path, sub, *args):
        r = real(path, sub, *args)
        if sub == warns:
            r.stderr = "warning: ignoring broken ref"
        return r

    monkeypatch.setattr(git_days, "_read_git", warned)
    _g(world / "projects" / "app", "tag", "t")
    assert (scans.logs(), scans.logs()) == (1, 1)


def test_lost_packs_are_noticed_and_a_lost_loose_object_keeps_the_counted_commits(world, scans):
    """The contract's choice: the refs still name the same commits, all counted when they were read."""
    app = world / "projects" / "app"
    sha = _g(app, "rev-parse", "main")
    shutil.move(app / ".git" / "objects" / sha[:2] / sha[2:], world / "lost")
    full, (found, _) = git_days.scan_all(scans.cfg, TZ), scans.scan()
    assert (full.stores, full.failed) == (2, 1) and (found.stores, found.failed) == (2, 0)
    tool = world / "projects" / "demo_fn_tool"
    _g(tool, "gc", "-q")
    assert scans.scan()[0].failed == 0
    for pack in list((tool / ".git" / "objects" / "pack").glob("*.pack")):
        shutil.move(pack, world / pack.name)
    assert scans.scan()[0].failed == 1


def test_moved_deleted_and_damaged_clones_match_a_full_scan(world, scans):
    projects = world / "projects"
    (projects / "app" / "sub" / ".git").mkdir(parents=True)     # git looks further up: the same store
    assert scans.logs() == 0
    (projects / "app" / "sub" / ".git" / "HEAD").write_text("junk")
    assert scans.logs() == 0
    shutil.move(projects / "demo_fn_tool", projects / "other")  # the name no longer matches the rule
    assert (scans.logs(), scans.logs()) == (1, 0)
    (projects / "app-wt" / ".git").unlink()      # git hides it on Windows, where a hidden file cannot be overwritten
    (projects / "app-wt" / ".git").write_text("gitdir: " + str(world / "nowhere"))
    assert scans.logs() == 0
    outside = world / "outside"
    _repo(outside, [(ME, "2026-11-05T10:00:00+00:00")])
    _g(outside, "worktree", "add", "-q", "--detach", str(projects / "linked"))
    assert (scans.logs(), scans.logs()) == (1, 0)
    shutil.rmtree(outside / ".git" / "worktrees")               # its only way in is gone
    assert scans.logs() == 0
    shutil.move(projects / "other", world / "elsewhere")
    assert scans.logs() == 0 and len(scans.kept) == 1


def test_the_last_level_is_looked_up_not_listed(world, monkeypatch):
    last = world / "projects" / "1" / "2" / "3" / "4" / "5"
    _repo(last / "clone", [(ME, "2026-11-05T10:00:00+00:00")])
    _repo(last / "clone" / "too-deep", [(ME, "2026-11-05T11:00:00+00:00")])
    (last / "plain").mkdir()
    blocked = [last / "no-list", last / "no-enter", last / "neither"] if _posix_unreadable_ok() else []
    for folder, mode in zip(blocked, (0o300, 0o400, 0)):
        folder.mkdir()
        folder.chmod(mode)
    listed, real = [], os.scandir
    try:
        with monkeypatch.context() as patch:    # put back at once: pytest itself lists the folder later
            patch.setattr(os, "scandir", lambda path: listed.append(Path(path).name) or real(path))
            found = git_days.scan_all(_cfg(world), TZ)
    finally:
        for folder in blocked:
            folder.chmod(0o755)
    assert found.stores == 3 and found.failed == (2 if blocked else 0)      # 0o400 lists: empty
    assert git_days.day_counts(found.commits, date(2026, 11, 5), date(2026, 11, 5)) == \
        {date(2026, 11, 5): 1}
    assert "clone" in listed and "too-deep" not in listed
    assert ("plain" in listed) is (sys.platform == "win32")


def _run(cfg: Config, monkeypatch, *, days: int = 0, **kw) -> dict:
    with _fake_psycopg(_stored_rows(monkeypatch, {})):
        return git_days.run(cfg, **{"dry_run": False, "now": NOW + timedelta(days=days), "tz": TZ, **kw})


def test_the_next_run_starts_no_git_and_stores_nothing_raw(world, monkeypatch):
    cfg, path = _cfg(world), world / "git-days-sources.json"
    first = _run(cfg, monkeypatch)
    text = path.read_text()
    assert len(json.loads(text)["stores"]) == 2
    sha = _g(world / "projects" / "app", "rev-parse", "HEAD")
    for raw in (ME, SHARED, "app", "demo", "projects", sha):
        assert raw not in text
    calls: list = []
    real = git_days._read_git
    monkeypatch.setattr(git_days, "_read_git", lambda *a: calls.append(a[1]) or real(*a))
    assert _run(cfg, monkeypatch) == first and calls == []
    # the commit of 11-06 was too late for the first run and must not be lost to the second
    later = _run(cfg, monkeypatch, days=1)
    assert later["days"][date(2026, 11, 6)] == 1 and not later["partial"] and calls == []
    before = path.read_bytes()
    assert _run(cfg, monkeypatch, dry_run=True)["days"] == first["days"] and calls == []
    _g(world / "projects" / "app", "commit", "-q", "--allow-empty", "-m", "x",
       when="2026-11-05T10:00:00+00:00")
    assert _run(cfg, monkeypatch, dry_run=True)["days"][date(2026, 11, 5)] == 1
    assert path.read_bytes() == before
    calls.clear()
    _run(cfg, monkeypatch, allow_lower=True)
    assert calls.count("log") == 2                      # a deliberate reset reads everything


def test_a_refused_dry_run_still_shows_the_days_it_found(world, monkeypatch):
    state = load_state()
    git_days.collector_wm(state, git_days.NAME)["stores"] = [100]
    save_state(state, [git_days.NAME])
    report = _run(_cfg(world), monkeypatch, dry_run=True)
    assert report["refused"] and report["days"] == EXPECTED


def test_a_local_commit_kept_from_last_time_and_read_remotely_counts_once(world, monkeypatch):
    cfg = _cfg(world, git_days_remotes=(("office", ("~/projects",)),))
    sha = _g(world / "projects" / "app", "rev-list", "--max-parents=0", "HEAD")
    monkeypatch.setattr(git_days, "_scan_remote", lambda i, h, r, c, t, f: (
        setattr(f, "stores", 1), f.commits.update({sha: date(2026, 11, 2)})))
    first = _run(cfg, monkeypatch)
    assert first["days"] == EXPECTED and _run(cfg, monkeypatch) == first


@pytest.fixture
def remote_scans(world, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("the remote script is POSIX sh")
    s = _Scans(world, monkeypatch, remote=True)
    assert s.logs() == 2 and s.logs() == 0 and s.calls == []
    return s


def test_odd_remote_paths_are_sent_back_exactly(world, remote_scans):
    names = ["with space", "it's $HOME `x`", "a*b[c]?", "back\\slash", "-n", "cr\rhere", "caf\u00e9"]
    if sys.platform == "linux":
        names.append(os.fsdecode(b"\xff\xfe"))       # macOS allows UTF-8 names only
    for n, name in enumerate(names):
        _repo(world / "projects" / name / "r", [(ME, f"2026-11-05T{10 + n}:00:00+00:00")])
    heads = [str(world / "projects" / name / "r" / ".git" / "HEAD") for name in names]
    listed = subprocess.run(["cksum", *heads], capture_output=True, check=True).stdout.split(b"\n")
    # uutils cksum (Ubuntu 26.04) rewrites a backslash, a CR and bad UTF-8: git reads those every time
    again = sum(not any(line.endswith(b" " + os.fsencode(head)) for line in listed) for head in heads)
    assert again in (0, 3)
    assert (remote_scans.logs(), remote_scans.logs()) == (len(names), again)
    assert len(remote_scans.kept) == 2 + len(names) - again
    found = git_days.scan_all(remote_scans.cfg, TZ)
    assert (found.stores, found.failed) == (2 + len(names), 0)
    assert found.commits == git_days.scan_all(_cfg(world), TZ).commits
    _g(world / "projects" / names[1] / "r", "tag", "t")
    assert (remote_scans.logs(), remote_scans.logs()) == (1 + again, again)


@pytest.mark.parametrize("answer", ["exit 255", "cut off", "silence"])
def test_a_lost_second_call_counts_nothing_and_forgets_nothing(
        world, remote_scans, monkeypatch, answer):
    _g(world / "projects" / "app", "tag", "t", _new(world / "projects" / "app"))
    kept, real, hosts, clock = remote_scans.kept, subprocess.run, [], [1000.0]

    def drop(argv, **kw):
        r = real(argv, **kw)
        if b"\ngits()" not in kw["input"]:
            clock[0] += 300             # what the first call took
            return r
        hosts.append(kw["timeout"])
        if answer == "silence":
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return _Proc(255, r.stdout[:-40] if answer == "cut off" else b"")

    with monkeypatch.context() as m:
        m.setattr(git_days.subprocess, "run", drop)
        m.setattr(git_days, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        found, commits = remote_scans.scan()
    assert (found.stores, found.failed, found.commits, commits) == (0, 1, {}, {})
    assert remote_scans.kept == kept
    assert hosts == [git_days.REMOTE_TIMEOUT_S - 300]       # both calls share one limit
    assert (remote_scans.logs(), remote_scans.logs()) == (1, 0)


def test_a_remote_git_that_dies_without_a_word_is_not_remembered(world, remote_scans, git_shim):
    killed = world / "killed"
    git_shim(f'case " $* " in *"/app"*" log "*) [ ! -e "{killed}" ] || '
             '{ "$real" "$@" | head -n 1; exit 137; } ;; esac')
    _g(world / "projects" / "app", "tag", "t", _new(world / "projects" / "app"))
    killed.touch()
    assert remote_scans.logs() == 1 and len(remote_scans.kept) == 1
    killed.unlink()
    assert (remote_scans.logs(), remote_scans.logs()) == (1, 0)


def test_a_broken_remote_clone_does_not_make_git_read_its_neighbour_again(world, remote_scans):
    clones = [world / "projects" / name for name in ("app", "demo_fn_tool")]
    for broken, other in (clones, clones[::-1]):        # find lists them in any order
        config = broken / ".git" / "config"
        good = config.read_bytes()
        config.write_bytes(b"[broken\n")
        _g(other, "tag", "t")
        assert (remote_scans.logs(), remote_scans.logs()) == (1, 0)
        config.write_bytes(good)
        assert remote_scans.logs() == 1


@pytest.mark.parametrize("tool", ["cksum", "grep", "find"])
def test_an_unfinished_remote_checksum_leaves_the_store_to_git(world, remote_scans, monkeypatch, tool):
    shim = world / "tools"
    shim.mkdir()
    # works, but fails for the one clone, as when it was killed half way
    (shim / tool).write_text(f"#!/bin/sh\n{shutil.which(tool)} \"$@\"; rc=$?\n"
                             'case "$*" in *-maxdepth*) ;; *demo_fn_tool*) exit 137 ;; esac\nexit $rc\n')
    (shim / tool).chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}{os.pathsep}{os.environ['PATH']}")
    assert (remote_scans.logs(), remote_scans.logs()) == (1, 1) and len(remote_scans.kept) == 1


def test_more_refs_and_worktrees_than_one_group_of_paths(world, remote_scans):
    app = world / "projects" / "app"
    linked = app / ".git" / "worktrees"
    for n in range(100):                # as `git worktree add` leaves them, but much faster
        (linked / f"w{n}").mkdir()
        for name in ("HEAD", "gitdir", "commondir"):
            shutil.copy(linked / "app-wt" / name, linked / f"w{n}")
    assert remote_scans.logs() == 1
    (linked / "w7" / "HEAD").write_text(_new(app) + "\n")
    assert (remote_scans.logs(), remote_scans.logs()) == (1, 0)


def test_an_old_remote_git_is_refused_even_when_nothing_changed(
        world, remote_scans, git_shim, capsys):
    git_shim('[ "$1" != version ] || { echo "git version 2.30.9"; exit 0; }')
    kept = remote_scans.kept
    found, commits = remote_scans.scan()
    assert (found.stores, found.failed, commits) == (0, 1, {}) and remote_scans.kept == kept
    assert "older than 2.31" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="the remote script is POSIX sh")
def test_a_remote_keeps_its_stores_while_it_is_skipped_or_down(world, monkeypatch, capfd):
    path = world / "git-days-sources.json"
    cfg = _cfg(world, git_days_roots=(), git_days_remotes=(("vm-one", (str(world / "projects"),)),))
    scripts: list = []
    real, up = git_days._ask, ["sh", "-s"]
    monkeypatch.setattr(git_days, "_ask", lambda *a: scripts.append(a[2]) or real(*a))
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: up)

    def kept() -> dict:
        (stores,), text = json.loads(path.read_text())["remote_stores"].values(), path.read_text()
        for raw in (ME, SHARED, "app", "demo", "projects", "vm-one"):
            assert raw not in text
        return stores

    first = _run(cfg, monkeypatch)
    stores = kept()
    assert len(stores) == 2 and len(scripts) == 2
    assert _run(cfg, monkeypatch) == first and len(scripts) == 3        # no second call
    assert _run(cfg, monkeypatch, local_only=True)["partial"] and len(scripts) == 3
    assert kept() == stores
    up[:] = ["sh", "-c", "exit 255"]
    assert _run(cfg, monkeypatch)["partial"] and kept() == stores and len(scripts) == 4
    up[:] = ["sh", "-s"]
    assert _run(cfg, monkeypatch) == first and len(scripts) == 5
    _run(cfg, monkeypatch, allow_lower=True)
    assert len(scripts) == 7 and kept() == stores       # a deliberate reset reads everything
    assert _run(_cfg(world), monkeypatch) and json.loads(path.read_text())["remote_stores"] == {}
    assert str(world) not in capfd.readouterr().err


def test_a_remote_store_without_all_its_checksums_is_left_to_git():
    listed = ["motd", "\x01/p/a/.git", "\x04/p/a/.git", "\x05 x.pack", "1 5 /p/a/.git/HEAD",
              "2 41 /p/a/.git/refs/heads/main"]
    gits, states = git_days._listed(listed)
    assert gits == [("/p/a/.git", "/p/a/.git")] and states["/p/a/.git"]
    assert git_days._listed([*listed[:4], listed[5], listed[4], listed[4]])[1] == states   # any order
    assert git_days._listed(listed[:4] + listed[5:])[1] == {"/p/a/.git": None}
    assert git_days._listed([*listed, "/p/a/.git/refs/heads/pipe"])[1] == {"/p/a/.git": None}


@pytest.mark.skipif(sys.platform == "win32", reason="the remote script is POSIX sh")
def test_two_hosts_with_the_same_paths_do_not_share_stores(world, monkeypatch):
    monkeypatch.setattr(git_days, "_ssh_argv", lambda host: ["sh", "-s"])
    root = (str(world / "projects"),)
    _run(_cfg(world, git_days_remotes=(("one", root), ("two", root))), monkeypatch)
    kept = json.loads((world / "git-days-sources.json").read_text())
    one, two = kept["remote_stores"].values()
    assert (len(one), len(two)) == (2, 2)
    assert not one.keys() & two.keys() and not kept["stores"].keys() & (one.keys() | two.keys())


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_a_remote_ref_that_is_no_regular_file_leaves_the_store_to_git(world, remote_scans, kind):
    app = world / "projects" / "app"
    ref = app / ".git" / "refs" / "heads" / "odd"
    if kind == "fifo":
        os.mkfifo(ref)                  # a checksum of it would wait for ever
    else:
        (world / "elsewhere").write_text(_new(app) + "\n")
        ref.symlink_to(world / "elsewhere")
    assert remote_scans.logs() == 1 and len(remote_scans.kept) == 1
    if kind == "symlink":
        (world / "elsewhere").write_text(_new(app) + "\n")
    assert remote_scans.logs() == 1
    ref.unlink()
    assert (remote_scans.logs(), remote_scans.logs()) == (1, 0)
