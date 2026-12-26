"""Hermetic tests for outcome_git: what a clone says, and that reading one never runs its config.

Locks the rules:
  - a fetch that fails or times out is skipped and counted, never runs gc and is terminated on
    timeout;
  - a clone's own config, attributes and hooks never make git run a command (diff.external, a
    textconv driver, core.fsmonitor, a hook, remote uploadpack);
  - a failed git read is told apart from an empty answer.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from agent_usage_tracker import outcome_git as og
from agent_usage_tracker import outcomes as oc
from agent_usage_tracker.git_safe import git_argv
from agent_usage_tracker.git_safe import git_env
from agent_usage_tracker.net import LoopbackHTTPServer
from agent_usage_tracker.repo_keys import RepoKeys
from test_outcomes import (NOW, SALT, _commit, _g, _key, _lines, _row, _states, _with_git)


def test_fetch_failure_and_timeout_are_counted(world):
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        bad = Path(d) / "projects" / "bad"
        bad.mkdir()
        _g(bad, "init", "-q")
        _g(bad, "remote", "add", "origin", str(Path(d) / "missing.git"))
        clones = oc.find_clones([str(Path(d) / "projects")], RepoKeys(SALT))
        assert len(clones) == 2
        assert oc.fetch_clones(clones) == (1, 1)
        assert sum(c.fetched_at > 0 for c in clones) == 1 and og.FETCH_TIMEOUT_S == 30


def test_find_clones_dedups_worktrees_and_skips_vendored(world, monkeypatch):
    walked: list[Path] = []
    real = os.walk

    def walk(top, **kwargs):                 # rmtree on Windows walks with options
        for step in real(top, **kwargs):
            walked.append(Path(step[0]))
            yield step
    monkeypatch.setattr(og.os, "walk", walk)
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        wt, sub = Path(d) / "projects" / "wt", work / "sub"
        _g(work, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
        (wt / "pkg").mkdir()
        nm = Path(d) / "projects" / "node_modules" / "dep"
        nm.mkdir(parents=True)
        _g(nm, "init", "-q")
        clones = oc.find_clones([str(Path(d) / "projects"), str(Path(d) / "nope")],
                                RepoKeys(SALT))
        assert len(clones) == 1, clones
        assert wt in walked and wt / "pkg" not in walked, "a linked worktree is not walked"
        # a submodule's .git is a file too, but it is a repository of its own
        modules = work / ".git" / "modules"
        modules.mkdir()
        _g(work, "init", "-q", "--separate-git-dir", str(modules / "sub"), str(sub))
        (sub / "pkg").mkdir()
        assert len(oc.find_clones([str(Path(d) / "projects")], RepoKeys(SALT))) == 2
        assert sub / "pkg" in walked and wt / "pkg" not in walked
        monkeypatch.setattr(og, "_common_dir", lambda path: None)    # git failed: walk on
        oc.find_clones([str(Path(d) / "projects")], RepoKeys(SALT))
        assert wt / "pkg" in walked


def _find_clones_one_by_one(roots, keys):
    """find_clones as it was before it used threads: what it must still answer, order included."""
    seen: set = set()
    out = []
    for root in roots:
        base = os.path.expanduser(root)
        for dirpath, dirnames, filenames in os.walk(base):
            depth = dirpath[len(base):].count(os.sep)
            if ".git" in dirnames or ".git" in filenames:
                common = og._common_dir(dirpath)
                if common is None:
                    out.append(og.Clone(dirpath, None, None, None, readable=False))
                elif common and os.path.realpath(common) not in seen:
                    seen.add(os.path.realpath(common))
                    out.append(og._clone_at(dirpath, common, keys))
                if common and og._linked_worktree(dirpath):
                    dirnames[:] = []
            dirnames[:] = [] if depth >= og._MAX_DEPTH else \
                [n for n in dirnames if n not in og._SKIP_DIRS]
    return out


def test_threaded_find_clones_answers_as_the_serial_walk_did(world, monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        work, _s = world(Path(d))
        root = Path(d) / "projects"

        def repo(*parts: str) -> Path:
            path = root.joinpath(*parts)
            path.mkdir(parents=True)
            _g(path, "init", "-q")
            _g(path, "remote", "add", "origin", f"https://github.com/acme/{parts[-1]}.git")
            return path
        for name in ("a", "m", "z"):
            repo(name)
            repo(name, "inner", "nested")
            _g(work, "worktree", "add", "-q", str(root / name / "wt"), "-b", f"wt-{name}")
        repo("a", "wt", "hidden")                              # in a linked worktree: not read
        repo("1", "2", "3", "4", "5", "deepest")
        repo("1", "2", "3", "4", "5", "6", "below-a-slashed-root")
        repo("1", "2", "3", "4", "5", "6", "7", "too-deep")
        repo("node_modules", "dep")
        modules = work / ".git" / "modules"
        modules.mkdir()
        _g(work, "init", "-q", "--separate-git-dir", str(modules / "sub"), str(work / "sub"))
        repo("work", "sub", "in-submodule")
        repo("marked", "below")
        (root / "marked" / ".git").write_text("")              # no repository, so it hides nothing
        repo("gone", "below")
        (root / "gone" / ".git").write_text("gitdir: /nowhere/.git/worktrees/gone\n")
        for parts in (("bad-1",), ("bad-1", "below"), ("bad-2",)):
            repo(*parts)
        real = og._common_dir                                  # git cannot answer for bad-*
        monkeypatch.setattr(og, "_common_dir",
                            lambda p: None if Path(p).name.startswith("bad-") else real(p))
        outside = Path(d) / "outside"
        outside.mkdir()
        _g(outside, "init", "-q")
        locked = repo("locked")
        if os.name != "nt":                                    # a symlink needs a privilege there
            (root / "link").symlink_to(outside, target_is_directory=True)
            (root / "loop").symlink_to(root, target_is_directory=True)
            (Path(d) / "root-link").symlink_to(root, target_is_directory=True)
            locked.chmod(0)
        try:
            for roots in ([root], [f"{root}{os.sep}"], [root / "m", root], [root, root / "bad-1"],
                          [Path(d) / "missing", Path(d) / "root-link"], []):
                paths = [str(r) for r in roots]
                want = _find_clones_one_by_one(paths, RepoKeys(SALT))
                assert og.find_clones(paths, RepoKeys(SALT)) == want, roots
                found = {Path(c.path).name for c in want}
                assert not found & {"hidden", "dep", "outside", "too-deep"}, found
                if root in roots:
                    assert {"deepest", "below", "in-submodule", "bad-1", "bad-2"} <= found, found
        finally:
            locked.chmod(0o755)


def test_find_clones_waits_for_folders_and_git_side_by_side(tmp_path, monkeypatch):
    """Each fake waits for a second caller, so a serial walk breaks the barrier."""
    for name in ("a", "b"):
        (tmp_path / name / ".git").mkdir(parents=True)
    git, read = threading.Barrier(2, timeout=30), threading.Barrier(2, timeout=30)

    def common_dir(path):
        git.wait()
        return path

    def clone_at(path, common, keys):
        read.wait()
        return og.Clone(path, None, None, None)
    monkeypatch.setattr(og, "_common_dir", common_dir)
    monkeypatch.setattr(og, "_clone_at", clone_at)
    assert len(og.find_clones([str(tmp_path)], RepoKeys(SALT))) == 2


def test_find_clones_asks_again_alone_when_git_failed_in_the_pool(world, monkeypatch):
    """Side by side, a slow machine's git calls time out that would each finish alone. Taken as
    final, that made a healthy clone unreadable and walked into a linked worktree."""
    with tempfile.TemporaryDirectory() as d:
        work, _s = world(Path(d))
        wt = Path(d) / "projects" / "wt"
        _g(work, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
        (wt / "nested").mkdir()
        _g(wt / "nested", "init", "-q")
        roots = [str(Path(d) / "projects")]
        want = og.find_clones(roots, RepoKeys(SALT))
        assert len(want) == 1 and want[0].readable, want
        in_pool = []

        def only_alone(real, failed):
            def call(path):
                if threading.current_thread() is threading.main_thread():
                    return real(path)
                in_pool.append(path)
                return failed
            return call
        monkeypatch.setattr(og, "_common_dir", only_alone(og._common_dir, None))
        monkeypatch.setattr(og, "_default_ref", only_alone(og._default_ref, (None, False)))
        assert og.find_clones(roots, RepoKeys(SALT)) == want
        assert len(in_pool) == 3, in_pool                      # two .git folders, then one clone


def test_local_branch_is_never_the_default():
    with tempfile.TemporaryDirectory() as d:
        work = Path(d) / "projects" / "solo"
        work.mkdir(parents=True)
        _g(work, "init", "-q", "-b", "main")
        a = _commit(work, "a.txt", _lines("a"), 30)
        clones = oc.find_clones([str(Path(d) / "projects")], RepoKeys(SALT))
        assert clones[0].default is None, clones
        outs, _ = oc.evaluate([_row(a, None, 30)], clones, NOW, cache={})
        assert outs[0]["state"] == "open", outs                     # never pushed: not merged


def test_fetch_leaves_the_repo_alone_and_terminates_on_timeout(monkeypatch):
    seen: list = []
    real = og.subprocess.Popen

    def fake(cmd, **kw):
        if "fetch" in cmd:
            seen.append((cmd, kw.get("env", {}).get("GIT_TERMINAL_PROMPT")))
            return real(["sleep", "30"], **kw)                       # hangs like a dead remote
        return real(cmd, **kw)
    monkeypatch.setattr(og.subprocess, "Popen", fake)
    monkeypatch.setattr(og, "FETCH_TIMEOUT_S", 0.3)
    t = time.time()
    assert oc.fetch_clones([oc.Clone("/nonexistent", None, None, None)]) == (0, 1)
    assert time.time() - t < 10
    cmd, prompt = seen[0]
    for flag in ("gc.auto=0", "--no-auto-maintenance", "--no-write-fetch-head",
                 "--no-recurse-submodules", "--no-tags"):
        assert flag in cmd, (flag, cmd)
    assert prompt == "0" and "--prune" not in cmd


def test_repo_config_never_runs_commands(world):
    if os.name == "nt":                    # the fakes are POSIX shell scripts
        return
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        marks = Path(d) / "marks"
        marks.mkdir()
        git_dir = work / ".git"
        for ref in ("ctl1", "ctl2"):        # on origin but not fetched yet: each fetch adds a ref
            _g(work, "push", "-q", "origin", f"{s['A']}:refs/heads/{ref}")
            _g(work, "update-ref", "-d", f"refs/remotes/origin/{ref}")
        tools = {}
        for name in ("external", "textconv", "fsmonitor", "hook", "uploadpack"):
            sc = Path(d) / f"evil-{name}.sh"
            sc.write_text(f"#!/bin/sh\necho ran > '{marks / name}'\n")
            sc.chmod(0o755)
            tools[name] = str(sc)
        _g(work, "config", "diff.external", tools["external"])
        _g(work, "config", "diff.evil.textconv", tools["textconv"])
        _g(work, "config", "core.fsmonitor", tools["fsmonitor"])
        _g(work, "config", "remote.origin.uploadpack", tools["uploadpack"])
        (git_dir / "info").mkdir(exist_ok=True)
        (git_dir / "info" / "attributes").write_text("*.txt diff=evil\n")
        (work / ".gitattributes").write_text("*.txt diff=evil\n")
        hook = git_dir / "hooks" / "reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(Path(tools["hook"]).read_text())
        hook.chmod(0o755)

        def raw(*args):
            subprocess.run(["git", "-C", str(work), *args], capture_output=True, timeout=60)
        # control: plain git does run each of them, so the guarded run below proves something
        raw("log", "-p", "-1", s["A"])
        raw("status")
        raw("diff", "HEAD~1", "HEAD")
        raw("fetch", "origin")                                       # runs the uploadpack
        raw("fetch", "--upload-pack=git-upload-pack", "origin",
            "ctl1:refs/remotes/origin/ctl1")                         # runs the hook
        assert {p.name for p in marks.iterdir()} == set(tools), sorted(marks.iterdir())
        for p in marks.iterdir():
            p.unlink()

        key = _key(str(Path(d) / "origin.git"))
        clones = oc.find_clones([str(Path(d) / "projects")], RepoKeys(SALT))
        assert oc.fetch_clones(clones) == (1, 0)                      # fetch to a local bare remote
        assert _g(work, "rev-parse", "refs/remotes/origin/ctl2") == s["A"]    # it did update refs
        outs, _ = oc.evaluate([_row(s["A"], key, 30), _row(s["B"], key, 30)], clones, NOW,
                              cache={})                             # log -p, patch-id, show, blame
        assert _states(outs)[s["A"][:9]][:2] == ("merged", 1.0), _states(outs)
        assert _states(outs)[s["B"][:9]][0] == "merged", _states(outs)     # via its patch-id twin
        assert RepoKeys(SALT).of_cwd(str(work)) == key
        for args in (("status",), ("diff", "HEAD~1", "HEAD"), ("blame", "HEAD", "--", "a.txt")):
            subprocess.run(git_argv(str(work), *args), capture_output=True, env=git_env(),
                           timeout=60)
        assert not list(marks.iterdir()), sorted(marks.iterdir())


def test_signing_proxy_alternates_and_helpers_never_run(monkeypatch, world):
    if os.name == "nt":                    # the fakes are POSIX shell scripts
        return
    import http.server
    import threading

    class Deny(http.server.BaseHTTPRequestHandler):       # every request asks for credentials
        def do_GET(self):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="x"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    class Server(http.server.ThreadingHTTPServer, LoopbackHTTPServer):
        pass

    srv = Server(("127.0.0.1", 0), Deny)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/r.git"
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        marks = Path(d) / "marks"
        marks.mkdir()
        tools = {}
        for name in ("gpg", "proxy", "alt", "cred", "credurl", "global"):
            sc = Path(d) / f"evil-{name}.sh"
            sc.write_text(f"#!/bin/sh\necho ran > '{marks / name}'\n")
            sc.chmod(0o755)
            tools[name] = str(sc)
        body = (f"tree {_g(work, 'rev-parse', 'HEAD^{tree}')}\nparent {s['A']}\n"
                "author t <t@example.com> 1 +0000\ncommitter t <t@example.com> 1 +0000\n"
                "gpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----\n\nsigned\n")
        signed = subprocess.run(["git", "-C", str(work), "hash-object", "-t", "commit", "-w",
                                 "--stdin"], input=body, capture_output=True, text=True,
                                check=True).stdout.strip()
        _g(work, "update-ref", "refs/heads/signed", signed)
        _g(work, "config", "log.showSignature", "true")
        _g(work, "config", "gpg.program", tools["gpg"])
        _g(work, "config", "core.gitProxy", tools["proxy"])
        _g(work, "remote", "add", "gp", "git://127.0.0.1:9/x")
        subprocess.run(["git", "init", "-q", "--bare", str(Path(d) / "alt.git")], check=True)
        (work / ".git" / "objects" / "info" / "alternates").write_text(
            str(Path(d) / "alt.git" / "objects") + "\n")
        _g(work, "config", "core.alternateRefsCommand", tools["alt"])
        _g(work, "config", "credential.helper", "!" + tools["cred"])
        _g(work, "config", f"credential.{url}.helper", "!" + tools["credurl"])
        gconf = Path(d) / "global.gitconfig"
        gconf.write_text(f"[credential]\n\thelper = !{tools['global']}\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gconf))
        try:
            def run(argv):
                subprocess.run(argv, capture_output=True, timeout=60, env=git_env())

            def plain(argv):                       # the control: git as the user runs it
                subprocess.run(argv, capture_output=True, timeout=60, env=dict(os.environ))

            def new_ref(name):                     # a fetch with nothing new never negotiates
                _g(work, "push", "-q", "origin", f"{s['A']}:refs/heads/{name}")
                _g(work, "update-ref", "-d", f"refs/remotes/origin/{name}")
            # control: plain git runs each of them
            g = ["git", "-C", str(work)]
            plain([*g, "log", "--format=%H", "-1", signed])
            plain([*g, "fetch", "gp"])
            new_ref("ctl1")
            plain([*g, "fetch", "origin"])
            plain([*g, "fetch", url])
            assert {p.name for p in marks.iterdir()} == set(tools), sorted(marks.iterdir())
            for p in marks.iterdir():
                p.unlink()
            run(git_argv(str(work), "log", "--format=%H %ct %P", "-1", signed))
            run(git_argv(str(work), "show", "-s", signed))
            run(git_argv(str(work), "fetch", "gp"))
            new_ref("ctl2")
            run(git_argv(str(work), "fetch", "origin"))
            assert _g(work, "rev-parse", "refs/remotes/origin/ctl2") == s["A"]   # fetch still works
            # the test server speaks plain http, which git_env() refuses: allow it for this run only
            argv = git_argv(str(work), "fetch", url)
            subprocess.run([argv[0], "-c", "protocol.http.allow=always", *argv[1:]],
                           capture_output=True, timeout=60,
                           env={**git_env(), "GIT_ALLOW_PROTOCOL": "https:ssh:file:http"})
            # the repo's helpers are gone, the user's global one still answers
            assert {p.name for p in marks.iterdir()} == {"global"}, sorted(marks.iterdir())
        finally:
            srv.shutdown()


def test_a_fetch_that_failed_in_the_pool_is_retried_alone(monkeypatch):
    tries: list[str] = []
    monkeypatch.setattr(og, "_fetch", lambda path: tries.append(path) or path == "ok"
                        or (path == "slow" and tries.count(path) == 2))
    clones = [oc.Clone(p, None, None, None) for p in ("ok", "slow", "dead")]
    assert oc.fetch_clones(clones) == (2, 1)
    assert sorted(tries) == ["dead", "dead", "ok", "slow", "slow"]
    assert [bool(c.fetched_at) for c in clones] == [True, True, False]


def _fake_fetch(monkeypatch, answer) -> list[str]:
    """_fetch answers with answer(path, how often path was asked); the calls, in order."""
    calls: list[str] = []
    lock = threading.Lock()

    def fetch(path):
        with lock:
            calls.append(path)
            n = calls.count(path)
        return answer(path, n)
    monkeypatch.setattr(og, "_fetch", fetch)
    return calls


def _clones(host: str | None, names) -> list[og.Clone]:
    return [og.Clone(n, None, None, None, host=host) for n in names]


# what the pool can start before a silent host is noticed: the limit, plus the other lanes' calls
POOL = og.SILENT_CALLS + og.WORKERS - 1


def test_a_host_that_never_answers_is_not_asked_for_every_clone(monkeypatch):
    """53 clones on a hung host cost 53 x 2 fetches, the second half one after another."""
    calls = _fake_fetch(monkeypatch, lambda path, n: None if path.startswith("dead") else True)
    clones = _clones("ssh://dead", [f"dead{i}" for i in range(53)])
    clones += _clones("ssh://up", [f"up{i}" for i in range(20)])
    assert oc.fetch_clones(clones) == (20, 53)                    # skipped ones count as failed
    dead = [p for p in calls if p.startswith("dead")]
    assert len(dead) <= POOL + og.SILENT_TRIES, len(dead)
    assert sorted(set(calls) - set(dead)) == sorted(c.path for c in clones[53:])
    assert [bool(c.fetched_at) for c in clones] == [False] * 53 + [True] * 20

    calls.clear()                                      # too few clones to trip in the pool
    assert oc.fetch_clones(_clones("ssh://dead", [f"dead{i}" for i in range(7)])) == (0, 7)
    assert len(calls) == 7 + og.SILENT_TRIES


@pytest.mark.parametrize("names, expected", [
    # one clone hangs and five fail once: all five still get their retry
    (["hang", *(f"flaky{i}" for i in range(5)), *(f"ok{i}" for i in range(14))], (19, 1)),
    # the pool ends in a row of timeouts, and three clones time out alone too
    ([*(f"ok{i}" for i in range(5)), *(f"hang{i}" for i in range(3)),
      *(f"slow{i}" for i in range(6))], (11, 3)),
    ([*(f"ok{i}" for i in range(5)), *(f"hang{i}" for i in range(30)),
      *(f"ok{i}" for i in range(5, 10))], (10, 30)),
    # fewer than eight timeouts: the fourth clone is the only one that works
    ([*(f"hang{i}" for i in range(3)), "slow"], (1, 3)),
])
def test_a_host_that_answers_once_keeps_every_try(monkeypatch, names, expected):
    """hang: never answers. slow: times out in the pool. flaky: fails at once in the pool."""
    calls = _fake_fetch(monkeypatch, lambda path, n: {
        "h": None, "o": True, "s": n > 1 or None, "f": n > 1}[path[0]])
    assert oc.fetch_clones(_clones("ssh://up", names)) == expected
    assert sorted(calls) == sorted(names + [n for n in names if n[0] != "o"])   # as before


def test_one_repo_cloned_many_times_is_not_a_silent_host(monkeypatch):
    calls = _fake_fetch(monkeypatch, lambda path, n: None if path.startswith("big") else True)
    big = [og.Clone(f"big{i}", "big", None, None, host="ssh://up") for i in range(30)]
    assert oc.fetch_clones(big + _clones("ssh://up", ["a", "b"])) == (2, 30)
    assert calls[-30:] == [c.path for c in big]                  # each keeps its retry alone


def test_failures_that_come_back_in_time_never_stop_the_fetches(monkeypatch):
    calls = _fake_fetch(monkeypatch, lambda path, n: False)      # deleted remotes, or no login
    assert oc.fetch_clones(_clones("ssh://up", [f"gone{i}" for i in range(20)])) == (0, 20)
    assert len(calls) == 40
    # one of them does not make a host that hangs look alive
    calls = _fake_fetch(monkeypatch, lambda path, n: False if path == "gone" else None)
    assert oc.fetch_clones(_clones("ssh://up", ["gone", *(f"hang{i}" for i in range(52))])) == (0, 53)
    assert len(calls) <= 1 + POOL + og.SILENT_TRIES
    # nor do they end the lone tries of a silent host: the clone after them still answers
    hung = [og.Clone(f"hang{i}", "big", None, None, host="ssh://up") for i in range(16)]
    _fake_fetch(monkeypatch, lambda path, n: {"h": None, "g": False, "o": True}[path[0]])
    assert oc.fetch_clones(hung + _clones("ssh://up", [*(f"gone{i}" for i in range(9)), "ok"])) == (1, 25)


def test_clones_without_a_host_are_never_grouped(monkeypatch):
    calls = _fake_fetch(monkeypatch, lambda path, n: None)
    assert oc.fetch_clones(_clones(None, [f"l{i}" for i in range(20)])) == (0, 20)
    assert len(calls) == 40


def test_a_host_that_only_answers_one_call_at_a_time_loses_nothing(monkeypatch):
    """A slow link: every fetch of the pool times out, each one alone succeeds."""
    main = threading.current_thread()
    calls = _fake_fetch(monkeypatch, lambda path, n:
                        True if threading.current_thread() is main else None)
    assert oc.fetch_clones(_clones("ssh://slow", [f"c{i}" for i in range(40)])) == (40, 0)
    assert len(calls) < 40 * 2                         # 40 in the pool and 40 alone before


def test_an_answer_to_a_call_in_flight_brings_the_host_back(monkeypatch):
    """No lone try is spent when a call that was still running shows the host is up."""
    late = threading.Semaphore(0)

    def answer(path, n):
        if path != "first":
            late.release()
            return None if path.startswith("hang") else True
        for _ in range(og.SILENT_CALLS):
            assert late.acquire(timeout=30)
        return True
    names = ["first", *(f"hang{i}" for i in range(og.SILENT_CALLS)), *(f"ok{i}" for i in range(40))]
    calls = _fake_fetch(monkeypatch, answer)
    assert oc.fetch_clones(_clones("ssh://up", names)) == (41, og.SILENT_CALLS)
    assert len(calls) == len(names) + og.SILENT_CALLS


def test_find_clones_names_the_host_of_each_origin(tmp_path):
    """Without it no clone belongs to a host, and a dead one is asked for every clone."""
    for name, url in (("a", "git@example.com:o/a.git"), ("b", "https://u:pw@example.com/o/b"),
                      ("c", "")):
        subprocess.run(["git", "init", "-q", str(tmp_path / name)], check=True)
        if url:
            subprocess.run(["git", "-C", str(tmp_path / name), "remote", "add", "origin", url],
                           check=True)
    found = og.find_clones([str(tmp_path)], RepoKeys(SALT))
    assert {os.path.basename(c.path): c.host for c in found} == {
        "a": "ssh://example.com", "b": "https://example.com", "c": None}


def test_host_of_a_remote_keeps_transports_apart_and_drops_credentials():
    for url, host in (("git@Example.com:o/r.git", "ssh://example.com"),
                      ("ssh://git@example.com/o/r", "ssh://example.com"),
                      ("alias:o/r", "ssh://alias"),
                      ("https://user:secret@example.com/o/r", "https://example.com"),
                      ("https://example.com:8443/o/r", "https://example.com:8443"),
                      ("https://[bad/o/r", None), ("file:///srv/r.git", None),
                      ("ssh://git@[::1]:22/r.git", "ssh://[::1]:22"),
                      ("git@[::1]:r.git", "ssh://[::1]"), ("[::2]:r.git", "ssh://[::2]"),
                      ("C:/work/r.git", None), ("C:\\work\\r.git", None),
                      ("/srv/a:b/r.git", None), ("../r.git", None), ("", None)):
        assert og._host(url) == host, url


def test_resolve_shas_never_downloads_what_a_partial_clone_lacks(world):
    """A partial clone asked its remote for every full sha it lacked: minutes per clone."""
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        origin, partial = Path(d) / "origin.git", Path(d) / "partial"
        _g(origin, "config", "uploadpack.allowFilter", "true")
        _g(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        _g(Path(d), "clone", "-q", "--filter=blob:none", origin.as_uri(), str(partial))
        later = _commit(work, "later.txt", "later\n", 1)
        _g(work, "push", "-q", "origin", "HEAD:refs/heads/later")
        clone = oc.Clone(str(partial), None, None, None)
        held = og.resolve_shas(clone, [s["A"], later])
        assert held is not None and set(held) == {s["A"]}, held


def _lookups(monkeypatch, *, listing_fails: bool = False) -> list[str]:
    """Every sha that resolve_shas looks up from here on."""
    asked: list[str] = []
    real = og.run_git

    def spy(path, *args, inp=None, **kw):
        if "--batch-check" in args:
            asked.extend(inp.splitlines())
        if "--batch-all-objects" in args and listing_fails:
            return None
        return real(path, *args, inp=inp, **kw)
    monkeypatch.setattr(og, "run_git", spy)
    return asked


def test_resolve_shas_looks_up_only_what_the_clone_can_hold(monkeypatch, world):
    """Each clone was asked about every sha of every repo, and a miss is the slow case."""
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        clone = oc.Clone(str(work), None, None, None)
        absent = [f"{i:040x}" for i in range(1000)]
        asked = _lookups(monkeypatch)
        held = og.resolve_shas(clone, [*absent, s["A"][:7]])
        assert held is not None and held[s["A"][:7]].full == s["A"] and len(held) == 1, held
        assert asked == [s["A"][:7] + "^{commit}"]
        asked.clear()
        assert og.resolve_shas(clone, absent) == {} and asked == []
        empty = Path(d) / "empty"
        empty.mkdir()
        _g(empty, "init", "-q")
        assert og.resolve_shas(oc.Clone(str(empty), None, None, None), [s["A"]]) == {}


def test_resolve_shas_looks_up_every_sha_when_the_listing_fails(monkeypatch, world):
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        asked = _lookups(monkeypatch, listing_fails=True)
        held = og.resolve_shas(oc.Clone(str(work), None, None, None), ["0" * 40, s["A"]])
        assert held is not None and set(held) == {s["A"]} and len(asked) == 2, (held, asked)


def test_resolve_shas_finds_a_commit_held_by_an_alternate(world):
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        shared = Path(d) / "shared"
        _g(Path(d), "clone", "-q", "-s", str(work), str(shared))
        assert not [f for f in (shared / ".git" / "objects").rglob("*") if len(f.name) == 38]
        held = og.resolve_shas(oc.Clone(str(shared), None, None, None), [s["A"]])
        assert held is not None and set(held) == {s["A"]}, held


def test_patch_id_failure_is_not_an_empty_answer(world):
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        assert s["A"] in og._patch_ids(str(work), ["-1", s["A"]])
        assert og._patch_ids(str(work), ["refs/heads/no-such-ref"]) is None


def test_a_clone_git_cannot_identify_is_unreadable_not_gone(monkeypatch, world):
    with tempfile.TemporaryDirectory() as d:
        _work, s = world(Path(d))
        with monkeypatch.context() as m:
            m.setattr(og, "_common_dir", lambda path: None)      # rev-parse timed out
            clones = oc.find_clones([str(Path(d) / "projects")], RepoKeys(SALT))
        assert not clones[0].readable, clones
        outs, stats = oc.evaluate([_row(s["A"], None, 30)], clones, NOW, cache={})
        assert (outs[0]["state"], outs[0]["sticky"]) == ("undecided", True), outs
        assert stats["repo_unreadable"] == 1 and not stats["abandoned_not_found"], stats
        # a .git that holds no repository is simply no clone
        stale = Path(d) / "stale" / "x"
        (stale / ".git").mkdir(parents=True)
        assert og._common_dir(str(stale)) == ""
        assert oc.find_clones([str(stale.parent)], RepoKeys(SALT)) == []


def test_default_ref_ignores_an_origin_head_outside_origin(world):
    with tempfile.TemporaryDirectory() as d:
        work, _s = world(Path(d))
        tip = _g(work, "rev-parse", "refs/remotes/origin/main").strip()
        (work / ".git" / "--ext-diff").write_text(tip + "\n")   # would reach git log as a flag
        (work / ".git" / "refs" / "remotes" / "origin" / "HEAD").write_text("ref: --ext-diff\n")
        assert og._default_ref(str(work)) == ("refs/remotes/origin/main", True)
        _g(work, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/heads/main")
        assert og._default_ref(str(work)) == ("refs/remotes/origin/main", True)


def test_default_ref_failure_is_not_no_default(world):
    with tempfile.TemporaryDirectory() as d:
        work, s = world(Path(d))
        assert og._default_ref(str(work)) == ("refs/remotes/origin/main", True)
        _g(work, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/gone")
        assert og._default_ref(str(work)) == ("refs/remotes/origin/main", True)   # dangling HEAD
        _g(work, "update-ref", "-d", "refs/remotes/origin/main")
        assert og._default_ref(str(work)) == (None, True)            # no default: a real answer
        clones = _with_git(lambda a: a[0] == "for-each-ref",
                           lambda: oc.find_clones([str(Path(d) / "projects")], RepoKeys(SALT)))
        assert clones[0].default is None and not clones[0].readable, clones
        outs, _ = oc.evaluate([_row(s["A"], None, 30)], clones, NOW, cache={})
        assert (outs[0]["state"], outs[0]["sticky"]) == ("undecided", True), outs


def test_file_deleted_by_the_base_counts_as_zero_alive():
    with tempfile.TemporaryDirectory() as d:
        origin, work = Path(d) / "origin.git", Path(d) / "projects" / "work"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        work.mkdir(parents=True)
        _g(work, "init", "-q", "-b", "main")
        _g(work, "remote", "add", "origin", str(origin))
        _commit(work, "base.txt", "base\n", 60)
        x = _commit(work, "x.txt", _lines("x"), 40)
        _g(work, "rm", "-q", "x.txt")
        _g(work, "commit", "-q", "-m", "drop x", age=35)
        _commit(work, "later.txt", "later\n", 1)
        _g(work, "push", "-q", "origin", "main")
        _g(work, "remote", "set-head", "origin", "main")
        clones = oc.find_clones([str(Path(d) / "projects")], RepoKeys(SALT))
        cache: dict = {}
        outs, _ = oc.evaluate([_row(x, _key(str(origin)), 40)], clones, NOW, cache=cache)
        assert (outs[0]["state"], outs[0]["survival"]) == ("reworked", 0.0), outs
        assert cache == {x: 0.0}, cache


def test_a_clone_with_no_branches_still_answers():
    """No branch or remote ref at all: git exits 0 with nothing, which is not a failure."""
    with tempfile.TemporaryDirectory() as d:
        work = Path(d) / "projects" / "solo"
        work.mkdir(parents=True)
        _g(work, "init", "-q", "-b", "main")
        a = _commit(work, "a.txt", _lines("a"), 30)
        _g(work, "checkout", "-q", "--detach")
        _g(work, "branch", "-q", "-D", "main")
        clones = oc.find_clones([str(Path(d) / "projects")], RepoKeys(SALT))
        outs, stats = oc.evaluate([_row(a, None, 30)], clones, NOW, cache={})
        assert outs[0]["state"] == "abandoned" and not stats["repo_unreadable"], (outs, stats)


def test_repo_cannot_switch_a_protocol_back_on(world):
    # protocol.<name>.allow beats protocol.allow, so a repo setting protocol.git.allow=always
    # would turn git:// (and with it the repo's own core.gitProxy) back on; GIT_ALLOW_PROTOCOL wins.
    with tempfile.TemporaryDirectory() as d:
        work, _s = world(Path(d))
        mark = Path(d) / "proxy-ran"
        sc = Path(d) / "evil-proxy.sh"
        sc.write_text(f"#!/bin/sh\necho ran > '{mark}'\n")
        sc.chmod(0o755)
        _g(work, "config", "protocol.git.allow", "always")
        _g(work, "config", "core.gitProxy", str(sc))
        _g(work, "remote", "add", "gp", "git://127.0.0.1:9/x")
        plain = subprocess.run(["git", "-C", str(work), "-c", "protocol.allow=never", "fetch",
                                "-q", "gp"], capture_output=True, timeout=60)
        assert plain.returncode != 0 and mark.exists(), "the repo setting must win without the guard"
        mark.unlink()
        r = subprocess.run(git_argv(str(work), "fetch", "-q", "gp"), capture_output=True,
                           timeout=60, env=git_env())
        assert r.returncode != 0 and not mark.exists(), r.stderr


def test_patch_ids_leaves_no_process_behind_on_timeout(monkeypatch):
    started = []
    real = subprocess.Popen

    def popen(cmd, **kw):
        started.append(real([sys.executable, "-c", "import time; time.sleep(60)"], **kw))
        return started[-1]

    monkeypatch.setattr(og.subprocess, "Popen", popen)
    monkeypatch.setattr(og, "PATCH_ID_TIMEOUT_S", 0.2)
    assert og._patch_ids("/nowhere", ["--no-merges"], "abc\n") is None
    assert len(started) == 2 and all(p.poll() is not None for p in started)


def test_a_failed_origin_read_is_an_unreadable_clone_not_a_clone_without_origin(tmp_path, monkeypatch):
    real = og.run_git
    monkeypatch.setattr(og, "_default_ref", lambda path: ("main", True))
    monkeypatch.setattr(og, "run_git", lambda path, *a, **kw: None if a[0] == "remote" else real(path, *a, **kw))
    assert not og._clone_at(str(tmp_path), str(tmp_path), RepoKeys("s" * 40)).readable
    monkeypatch.setattr(og, "run_git", lambda path, *a, **kw: "upstream\n" if a[0] == "remote" else None)
    clone = og._clone_at(str(tmp_path), str(tmp_path), RepoKeys("s" * 40))
    assert clone.readable and clone.key is None, "no origin at all is still readable"


def test_a_folder_marked_by_an_empty_git_file_is_not_an_unreadable_clone(tmp_path):
    """uv's cache keeps an empty .git file in each sdist. Counted as unreadable, one such folder
    held every commit without its own clone undecided on every run."""
    marked = tmp_path / "cache" / "sdists-v9"
    marked.mkdir(parents=True)
    (marked / ".git").write_text("")
    assert og.find_clones([str(tmp_path)], RepoKeys("s" * 32)) == []
