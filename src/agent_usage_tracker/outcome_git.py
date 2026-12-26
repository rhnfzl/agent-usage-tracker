"""What a local clone says about a commit, read with git (and, for squash merges, gh).

The read side of `aut outcomes`: finding the clones under outcome_repo_roots, fetching them, and
reading landings, patch-id twins, reverts and surviving lines. Every read says when git failed, so
a caller never mistakes a failed read for an empty answer. Clone paths stay in memory for the run.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess  # nosec B404 # argv lists only, no shell in this module
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from glob import escape as glob_escape
from glob import glob
from typing import Any, NamedTuple, TypeVar
from urllib.parse import urlsplit

from .git_safe import git_argv, git_env
from .repo_keys import RepoKeys, repo_identity

DAY = 86400
DECIDE_S = 14 * DAY          # undecided until day 14; also the revert and survival window
FETCH_TIMEOUT_S = 30
PATCH_ID_TIMEOUT_S = 600     # one clone's `git log -p | git patch-id`; a giant repo takes minutes
WORKERS = 8                  # git and gh calls in flight at once
SILENT_CALLS = 8             # a host with this many timeouts and no answer is asked one at a time ...
SILENT_TRIES = 3             # ... and no more once this many of those lone calls time out too
BLAME_FILES = 30             # survival blames at most this many files per commit
_REVERTS = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
_SKIP_DIRS = {"node_modules", ".venv", "venv", "__pycache__", ".git", ".tox"}
_MAX_DEPTH = 6
# A partial clone asks its remote for every full sha it lacks, one connection each.
_LOCAL_ONLY = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
_Job = TypeVar("_Job")
_Answer = TypeVar("_Answer")


def run_git(path: str, *args: str, inp: str | None = None, timeout: float = 300,
            env: dict[str, str] | None = None) -> str | None:
    """stdout of a git command, or None when it fails or times out."""
    try:
        r = subprocess.run(  # nosec B603 # no shell; refs and paths are vetted by the callers
            git_argv(path, *args), input=inp, capture_output=True, text=True,
            errors="replace", timeout=timeout, env={**git_env(), **(env or {})})
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


@dataclass(slots=True)
class Clone:
    path: str                 # a worktree of the repo (held in memory only)
    key: str | None           # repo_key of its origin
    github_slug: str | None   # owner/repo when origin is on github.com (for gh)
    default: str | None       # origin/HEAD's target ref, or an origin main/master/develop
    fetched_at: float = 0.0   # when origin was last fetched (FETCH_HEAD, or this run's fetch)
    readable: bool = True     # False: git failed reading its refs, so `default` says nothing
    host: str | None = None   # scheme://host[:port] of origin (memory only), None for a local path


def default_ref(path: str, *, timeout: float = 10) -> tuple[str | None, bool]:
    """(origin's default branch, whether git answered); never a local branch, so unpushed work is
    never merged. for-each-ref exits 0 for an absent ref, so a None from it is a real failure.
    A clone's origin/HEAD can name anything: `ref: --ext-diff` would reach git log as a flag and run
    a repo-defined diff driver, so a target outside origin's refs is ignored."""
    head, *fallbacks = ("refs/remotes/origin/HEAD", "refs/remotes/origin/main",
                        "refs/remotes/origin/master", "refs/remotes/origin/develop")
    out = run_git(path, "for-each-ref", "--format=%(refname) %(symref)", head, *fallbacks,
                  timeout=timeout)
    if out is None:
        return None, False
    refs = dict(line.partition(" ")[::2] for line in out.splitlines())
    target = refs.get(head, "")
    if target.startswith("refs/remotes/origin/"):
        return target, True
    return next((r for r in fallbacks if r in refs), None), True


_default_ref = default_ref


def _common_dir(path: str) -> str | None:
    """The git common dir of the .git at path; "" when git says no repository is there (a stale
    .git holds nothing), None when git failed, so a repository there may hold commits."""
    try:
        r = subprocess.run(  # nosec B603 # constant args after -C path, no shell
            git_argv(path, "rev-parse", "--path-format=absolute", "--git-common-dir"),
            capture_output=True, text=True, errors="replace", timeout=10,
            env={**git_env(), "LC_ALL": "C"})    # the message below is translated
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode == 0:
        return r.stdout.strip()
    # an invalid .git file marks a folder and holds no repository (uv's cache keeps one in each sdist)
    return "" if ("not a git repository" in r.stderr
                  or "invalid gitfile format" in r.stderr) else None


def _origin_ids(url: str, keys: RepoKeys) -> tuple[str | None, str | None]:
    """(repo_key, owner/repo when on github.com) of origin's URL; neither without a usable one."""
    if not url:
        return None, None
    try:
        ident = repo_identity(url)
    except ValueError:
        return None, None
    return keys.of(ident), (ident.removeprefix("github.com/")
                            if ident.startswith("github.com/") else None)


def _host(url: str) -> str | None:
    """scheme://host[:port] of a remote URL without its credentials, None for a local path. The
    scheme counts: a network that drops ssh often still lets https through to the same host."""
    if "://" in url:
        try:
            u = urlsplit(url)
        except ValueError:
            return None
        netloc = u.netloc.rpartition("@")[2]
        return f"{u.scheme}://{netloc}".lower() if netloc else None
    # [user@]host:path, and [::1]:path; one letter is a Windows drive
    m = re.match(r"(?:[^/:@]*@)?(\[[^/\]]+\]|[^/:]{2,}):", url)
    return f"ssh://{m[1]}".lower() if m else None


def _origin_url(path: str) -> str | None:
    """origin's URL, "" for a clone without one, None when git failed to say."""
    remotes = run_git(path, "remote", timeout=10)
    if remotes is None or "origin" not in remotes.split():
        return None if remotes is None else ""
    return run_git(path, "remote", "get-url", "origin", timeout=10)


def _clone_at(path: str, common: str, keys: RepoKeys) -> Clone:
    url = _origin_url(path)
    origin = (url or "").strip()
    key, slug = _origin_ids(origin, keys)
    heads = glob(os.path.join(glob_escape(common), "FETCH_HEAD")) + glob(
        os.path.join(glob_escape(common), "worktrees", "*", "FETCH_HEAD"))
    default, readable = _default_ref(path)
    return Clone(path, key, slug, default, max((os.path.getmtime(h) for h in heads), default=0.0),
                 readable and url is not None, _host(origin))


def _linked_worktree(path: str) -> bool:
    """Whether path's .git is a file naming .../worktrees/<name> (a submodule's is in modules/)."""
    try:
        with open(os.path.join(path, ".git"), encoding="utf-8", errors="replace") as f:
            gitdir = f.read().strip()
    except OSError:                          # a directory, as in a normal clone, or unreadable
        return False
    return os.path.basename(os.path.dirname(gitdir)) == "worktrees"


def _repos_under(base: str, pool: ThreadPoolExecutor) -> list[tuple[str, str | None]]:
    """(folder, _common_dir) of each .git under base, in os.walk's order. Each level is read in
    threads: opening a folder and starting git are mostly waiting."""
    def look(path: str) -> tuple[str | None, list[str]]:
        # os.walk for one folder only, so an unreadable or vanished one is treated as it does
        _, dirs, files = next(os.walk(path), (path, [], []))
        common = _common_dir(path) if ".git" in dirs or ".git" in files else ""
        if path[len(base):].count(os.sep) >= _MAX_DEPTH or (common and _linked_worktree(path)):
            return common, []    # a linked worktree is the same repository: do not walk its checkout
        subdirs = [os.path.join(path, n) for n in dirs if n not in _SKIP_DIRS]
        return common, [d for d in subdirs if not os.path.islink(d)]

    looked: dict[str, tuple[str | None, list[str]]] = {}
    level = [base]
    while level:
        # git calls side by side can pass a time limit that one alone meets: a failed one gets a
        # turn to itself, before the walk goes below it
        found = [look(p) if f[0] is None else f for p, f in zip(level, list(pool.map(look, level)))]
        looked.update(zip(level, found))
        level = [d for _, subdirs in found for d in subdirs]
    out, stack = [], [base]
    while stack:
        path = stack.pop()
        common, subdirs = looked[path]
        if common != "":
            out.append((path, common))
        stack.extend(reversed(subdirs))
    return out


def find_clones(roots: list[str], keys: RepoKeys) -> list[Clone]:
    """One Clone per repository (worktrees of one repo share a git common dir). A repository git
    could not identify is an unreadable Clone: dropping it would make its commits look gone."""
    def read(repo: tuple[str, str | None]) -> Clone:
        path, common = repo
        if common is None:
            return Clone(path, None, None, None, readable=False)
        return _clone_at(path, common, keys)

    seen: set[str] = set()
    todo: list[tuple[str, str | None]] = []
    with ThreadPoolExecutor(WORKERS) as pool:
        for root in roots:
            for path, common in _repos_under(os.path.expanduser(root), pool):
                if common is None:
                    todo.append((path, None))
                elif (real := os.path.realpath(common)) not in seen:
                    seen.add(real)
                    todo.append((path, common))
        clones = list(pool.map(read, todo))
    return [c if c.readable or t[1] is None else read(t) for c, t in zip(clones, todo)]


class SilentHosts:
    """The hosts that never answered in this run, and their timeouts. One answer clears a host for
    the rest of the run. A failure that comes back in time (a deleted remote, no login) is neither.
    None (no host) is always asked. Pool threads share this: each update is one atomic operation."""

    def __init__(self) -> None:
        self._up: set[str | None] = {None}
        self._late: dict[str | None, list[str]] = {}      # the repo of each timeout
        self._alone: dict[str | None, list[str]] = {}     # the repo of each lone timeout

    def heard(self, host: str | None, repo: str, answer: bool | None, *, alone: bool) -> None:
        """answer: True when host answered, None when it did not in time, False for a failure."""
        if answer:
            self._up.add(host)
        elif answer is None:
            self._late.setdefault(host, []).append(repo)
            if alone:
                self._alone.setdefault(host, []).append(repo)

    def silent(self, host: str | None) -> bool:
        return host not in self._up and len(self._late.get(host, ())) >= SILENT_CALLS

    def dead(self, host: str | None) -> bool:
        return self.silent(host) and len(self._alone.get(host, ())) >= SILENT_TRIES

    def tries(self, host: str | None, repo: str) -> tuple[int, int]:
        """Sorts the repo to try alone next first: one slow repo says little about its host."""
        return self._alone.get(host, []).count(repo), self._late.get(host, []).count(repo)


def ask_all(jobs: list[_Job], where: Callable[[_Job], tuple[str | None, str]],
            ask: Callable[[_Job], tuple[bool | None, _Answer]],
            hosts: SilentHosts) -> dict[int, _Answer]:
    """index -> the answer to jobs[index], WORKERS at a time, without the jobs of a dead host.
    where: a job's (host, repo). ask: (SilentHosts.heard's answer, the answer to return)."""
    got: dict[int, _Answer] = {}

    def one(i: int, alone: bool = False) -> None:
        host, repo = where(jobs[i])
        if alone or not hosts.silent(host):
            answer, got[i] = ask(jobs[i])
            hosts.heard(host, repo, answer, alone=alone)

    with ThreadPoolExecutor(WORKERS) as pool:
        while left := [i for i, j in enumerate(jobs) if i not in got and not hosts.dead(where(j)[0])]:
            if todo := [i for i in left if not hosts.silent(where(jobs[i])[0])]:
                list(pool.map(one, todo))
            else:      # the link to itself, another repo each time: an answer reopens the pool
                one(min(left, key=lambda i: hosts.tries(*where(jobs[i]))), alone=True)
    return got


def _fetch(path: str) -> bool | None:
    """Fetch origin's refs and nothing else: no gc or maintenance (it could prune objects later
    runs need), no FETCH_HEAD, no submodules, no prompt. On timeout SIGTERM the process group so
    git removes its lock files, then SIGKILL, and return None: the remote did not answer."""
    cmd = git_argv(path, "fetch", "--quiet", "--no-tags", "--no-auto-maintenance",
                   "--no-write-fetch-head", "--no-recurse-submodules", "origin")
    try:
        p = subprocess.Popen(  # nosec B603 # constant args after -C path, no shell
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, env=git_env())
    except OSError:
        return False
    try:
        return p.wait(timeout=FETCH_TIMEOUT_S) == 0
    except subprocess.TimeoutExpired:
        # Windows has no process groups or SIGKILL: there kill() ends git itself
        kill = (lambda s: os.killpg(p.pid, s)) if hasattr(os, "killpg") else (lambda s: p.kill())
        for sig, wait in ((signal.SIGTERM, 5), (getattr(signal, "SIGKILL", signal.SIGTERM), None)):
            try:
                kill(sig)
                p.wait(timeout=wait)
                break
            except (OSError, subprocess.TimeoutExpired):
                pass        # already gone, or it ignored SIGTERM: on to SIGKILL
        return None


def fetch_clones(clones: list[Clone]) -> tuple[int, int]:
    """`git fetch` each clone, FETCH_TIMEOUT_S each; (ok, failed). A failure is retried once. The
    clones left of a host that never answers are not asked, and count as failed."""
    hosts = SilentHosts()

    def where(c: Clone) -> tuple[str | None, str]:
        return c.host, c.key or c.path

    def fetch(c: Clone) -> tuple[bool | None, bool]:
        got = _fetch(c.path)
        if got:
            c.fetched_at = time.time()
        return got, bool(got)

    done = ask_all(clones, where, fetch, hosts)
    # The pool shares one link inside each time limit: a clone that failed gets it to itself once.
    left = [c for i, c in enumerate(clones) if not done.get(i)]
    ok = len(clones) - len(left)
    while left := [c for c in left if not hosts.dead(c.host)]:
        c = left.pop(min(range(len(left)), key=lambda i: hosts.tries(*where(left[i]))))
        answer, got = fetch(c)
        hosts.heard(*where(c), answer, alone=True)
        ok += got
    return ok, len(clones) - ok


def resolve_shas(clone: Clone, shas: list[str]) -> dict[str, ResolvedCommit] | None:
    """sha (as stored, possibly abbreviated) -> its full sha and committer time, for those it
    holds; None when git failed."""
    # A lookup git misses costs far more than a listed name: ask only about prefixes the clone holds.
    listed = run_git(clone.path, "cat-file", "--batch-all-objects", "--unordered", "--buffer",
                     "--batch-check=%(objectname)", env=_LOCAL_ONLY)
    if listed is not None:    # a failed listing says nothing: look every sha up
        width = listed.find("\n") + 1 or 1    # same-width lines; slicing saves splitlines' memory
        near = {s[:7] for s in shas}.intersection(
            listed[i:i + 7] for i in range(0, len(listed), width))
        shas = [s for s in shas if s[:7] in near]
        if not shas:
            return {}
    out = run_git(clone.path, "cat-file", "--batch-check",
               inp="".join(f"{s}^{{commit}}\n" for s in shas), env=_LOCAL_ONLY)
    if out is None:
        return None
    full = {}
    for s, line in zip(shas, out.splitlines()):
        p = line.split()
        if len(p) == 3 and p[1] == "commit":
            full[s] = p[0]
    if not full:
        return {}
    log = run_git(clone.path, "log", "--no-walk=unsorted", "--stdin", "--format=%H %ct",
               inp="".join(f"{f}\n" for f in set(full.values())))
    if log is None:
        return None
    ct = dict(line.split() for line in log.splitlines() if line.strip())
    return {s: ResolvedCommit(f, int(ct[f])) for s, f in full.items() if f in ct}


def _patch_ids(path: str, args: list[str], inp: str | None = None) -> dict[str, str] | None:
    """full sha -> stable patch id for the commits `git log -p <args>` prints; None when git failed
    or took over PATCH_ID_TIMEOUT_S, and then neither process stays behind."""
    procs: list[subprocess.Popen[Any]] = []
    try:
        with tempfile.TemporaryFile() as revs:  # a file, so writing the revs can never block on git
            revs.write((inp or "").encode())
            revs.seek(0)
            log = subprocess.Popen(  # nosec B603 # no shell; args are flags and a vetted default ref
                git_argv(path, "log", "-p", "--format=commit %H", *args),
                stdin=revs, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=git_env())
        procs.append(log)
        pid = subprocess.Popen(  # nosec B603 # constant args after -C path, no shell
            git_argv(path, "patch-id", "--stable"), stdin=log.stdout,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=git_env())
        procs.append(pid)
        if log.stdout:     # always set with stdout=PIPE; the check narrows its type
            log.stdout.close()
        out, _ = pid.communicate(timeout=PATCH_ID_TIMEOUT_S)
        log.wait(timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()
    if log.returncode or pid.returncode:
        return None
    return {c: p for p, c in (line.split() for line in out.splitlines() if line.strip())}


@dataclass(slots=True)
class CloneRead:
    """What one clone says about its anchors, read once per run. Not ok: a git read failed, so
    nothing here may decide a commit."""
    ok: bool = False
    tip_t: int = 0
    on_default: dict[str, int] = field(default_factory=dict)  # commit -> when it landed
    on_branch: set[str] = field(default_factory=set)
    twin: dict[str, str] = field(default_factory=dict)        # off-default full sha -> twin on default
    reverted: dict[str, list[int]] = field(default_factory=dict)  # reverted sha -> revert times

    def reverted_between(self, full: str, start: float, end: float) -> bool:
        return any(start <= t <= end for x, times in self.reverted.items()
                   if full.startswith(x) for t in times)


def _landings(log: str) -> tuple[int, dict[str, int]]:
    """From `git log --format='%H %ct %P' <default>`: (tip time, commit -> when it landed = committer
    time of the first-parent commit that brought it in; oldest first, so each commit gets its first
    landing)."""
    par, ct = {}, {}
    for line in log.splitlines():
        h, t, *ps = line.split()
        par[h], ct[h] = ps, int(t)
    tip = log.split(None, 1)[0] if log else None
    fp: list[str] = []
    at = tip
    while at in par:
        fp.append(at)
        at = par[at][0] if par[at] else None
    on_default: dict[str, int] = {}
    for f in reversed(fp):
        stack = [f]
        while stack:
            x = stack.pop()
            if x not in on_default:
                on_default[x] = ct[f]
                stack.extend(q for q in par.get(x, ()) if q in par)
    return (ct[tip] if tip else 0), on_default


def _twins(path: str, default: str, since: int, off: list[str]) -> dict[str, str] | None:
    """off-default full sha -> the commit on default with its patch id; None when git failed."""
    on_default = _patch_ids(path, ["--no-merges", f"--since=@{since}", default])
    theirs = _patch_ids(path, ["--no-walk=unsorted", "--stdin"], "".join(f"{f}\n" for f in off))
    if on_default is None or theirs is None:
        return None
    by_pid = {p: c for c, p in on_default.items()}
    return {c: by_pid[p] for c, p in theirs.items() if p in by_pid and by_pid[p] != c}


def _reverted(log: str) -> dict[str, list[int]]:
    """From `git log --format=%ct%n%B%x00`: reverted sha -> every time it was reverted."""
    reverted: dict[str, list[int]] = {}
    for chunk in log.split("\0"):
        head, _, body = chunk.strip().partition("\n")
        for x in _REVERTS.findall(body) if head.isdigit() else ():
            reverted.setdefault(x, []).append(int(head))
    return reverted


def read_clone(clone: Clone, since: int, off_default: list[str]) -> CloneRead:
    d, path = clone.default, clone.path
    log = run_git(path, "log", "--format=%H %ct %P", d) if d else ""
    branches = run_git(path, "rev-list", "--branches", "--remotes", *([f"^{d}"] if d else []))
    rv = run_git(path, "log", "--branches", "--remotes", f"--since=@{since}",
              "--grep=This reverts commit", "--format=%ct%n%B%x00")
    if not clone.readable or log is None or branches is None or rv is None:
        return CloneRead()
    tip_t, on_default = _landings(log)
    off = [f for f in off_default if f not in on_default]
    twin = _twins(path, d, since, off) if d and off else {}
    if twin is None:
        return CloneRead()
    return CloneRead(True, tip_t, on_default, set(branches.split()), twin, _reverted(rv))


class GitFailed(Exception):
    """A git read failed, so survival was not measured (which is not the same as 0 lines alive)."""


def _added_files(numstat: str) -> list[tuple[int, str]]:
    """(lines added, path) from `git show --numstat -z`, the first BLAME_FILES that added any."""
    files = []
    for item in numstat.split("\0"):
        a, _, rest = item.strip("\n").partition("\t")
        f = rest.partition("\t")[2]
        if a.isdigit() and int(a) > 0 and f:
            files.append((int(a), f))
    return files[:BLAME_FILES]


def _lines_alive(path: str, base: str, target: str, file: str) -> int:
    """How many lines of file at base git blame attributes to target."""
    bl = run_git(path, "blame", "--porcelain", base, "--", file, timeout=120)
    if bl is not None:
        return sum(1 for line in bl.splitlines() if line.startswith(target + " "))
    # blame also fails on a path that is no file at base: that one really has 0 lines alive
    tree = run_git(path, "ls-tree", base, "--", file)
    if tree is None or " blob " in tree.partition("\t")[0]:
        raise GitFailed
    return 0


def survival(clone: Clone, target: str, merge_t: float) -> float | None:
    """Share of target's added lines still attributed to it on the default branch 14 days after
    the merge (first BLAME_FILES files). None for a merge or root commit or a commit adding no
    lines. Raises GitFailed when git could not answer."""
    path, default = clone.path, clone.default
    if not default:
        raise GitFailed
    parents = run_git(path, "rev-list", "--parents", "-n", "1", target)
    if parents is None:
        raise GitFailed
    if len(parents.split()) != 2:
        return None
    base = run_git(path, "rev-list", "-1", "--first-parent", f"--before=@{int(merge_t + DECIDE_S)}",
                default)
    raw = run_git(path, "show", "--numstat", "-z", "--no-renames", "--format=", target)
    if base is None or raw is None:
        raise GitFailed
    base = base.strip()
    if not base:
        return None
    files = _added_files(raw)
    added = sum(a for a, _ in files)
    if not added:
        return None
    alive = sum(_lines_alive(path, base, target, f) for _, f in files)
    return round(min(1.0, alive / added), 4)


def gh_merged(github_slug: str, sha: str) -> bool | None:
    """True when a merged PR of github_slug contains sha; None when gh is missing or fails.
    Raises TimeoutError when GitHub did not answer in time."""
    if not shutil.which("gh"):
        return None
    try:
        r = subprocess.run(  # nosec B603, B607 # no shell; slug and sha are values of their flags
            ["gh", "pr", "list", "--repo", github_slug, "--state", "merged", "--search",
             sha, "--json", "number", "--limit", "1"], capture_output=True,
            text=True, timeout=FETCH_TIMEOUT_S)
        return bool(json.loads(r.stdout)) if r.returncode == 0 else None
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError from exc
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


class ResolvedCommit(NamedTuple):
    full: str
    committed: int
