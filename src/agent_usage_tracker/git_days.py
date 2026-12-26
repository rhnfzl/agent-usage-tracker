"""`aut git-days`: the owner's commits per ledger day (ledger_timezone), from every clone, to agents.git_commit_day.

Reads branches, remotes, tags and all registered worktree heads (no merges, stash or notes),
including detached heads outside scan roots, in each object store under [git_days] roots and,
over `ssh -o BatchMode=yes`, under each remote's roots, with the same hardened git (git_safe). No
fetch. A commit counts once (by SHA) when its author email is one of the owner's identities, or a
shared author's in a repo whose name matches that author's repo_regex; a bot never counts.
Only counts and completeness leave the Mac. Raw repo names, SHAs and emails stay in memory.
Salted commit identities and per-source coverage stay in a private local cache, with the commits of
each store, so a store whose refs did not change since the last run is not read again.

The table is insert-only and a day's latest scan wins, so a run inserts, with one scanned_at, the
days from `since` to yesterday that have no row yet or whose count went up. A stored day never goes
down by itself: a lower count is only counted in the summary, and `--allow-lower` rewrites it.
Partial scans retain known commits without inventing zero days. Each source keeps its last
complete coverage. Missing sources remain retry-eligible. `--allow-lower` requires a fresh
complete scan of every configured source and resets the private identity cache.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess  # nosec B404 # argv lists only; the remote script goes to ssh on stdin
import sys
import time
from dataclasses import dataclass, field
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable

from .config import AutError, Config, ledger_zone
from .git_safe import HARDENED_ENV, git_argv
from .git_day_cache import (Snapshot, Status, StoreMemory, common_dir, load_cache, merge_sources,
                            store_state)
from .push import JobBeat, job_heartbeat, redacted_error
from .sink import check_ledger_zone, connect, write_many
from .repo_keys import RepoKeys, require_readable_salt
from .state import _locked, atomic_write_text, collector_wm, load_state, save_state, state_path

NAME = "git_days"                   # its aut state entry and heartbeat collector
LOG_ARGS = ("log", "--branches", "--remotes", "--tags", "--no-merges", "--format=%H%x09%aI%x09%ae")
_PRUNE = ("node_modules", ".venv", "venv", "vendor", "__pycache__")
_MAX_DEPTH = 6                      # folders below a root; its .git sits one deeper
_BOT = re.compile(r"\[bot\]|^noreply@anthropic\.com$")
_STORE_VERSION = 1                  # raise when _take, _owned or repo_name changes: old entries drop out
MIN_STORE_SHARE = 0.5
KEEP_STORES = 5                     # good runs whose best store count the share rule uses
DUE_AFTER = timedelta(hours=20)
RETRY_AFTER = timedelta(hours=6)    # after an attempt that failed or was refused
LONG_PARTIAL = timedelta(days=2)    # reads partial for this long: a source is down, retry at DUE_AFTER
_REMOTE_SCAN_VERSION = 1           # retry older partial remote reads once after this repair
SSH_CONNECT_S = 10
REMOTE_TIMEOUT_S = 900
INSERT_SQL = "INSERT INTO agents.git_commit_day (day, commits, scanned_at, complete) VALUES (%s, %s, %s, %s)"
READ_ENV = {**HARDENED_ENV, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "LC_ALL": "C"}


def _read_argv(path: str, sub: str, *args: str) -> list[str]:
    # Configured physical roots authorize reads of shared clones, never wildcard or global trust.
    argv = git_argv(path, sub, *args)
    return [*argv[:3], "-c", "safe.directory=", "-c", f"safe.directory={path}", *argv[3:]]


def _read_git(path: str, sub: str, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(_read_argv(path, sub, *args), capture_output=True, text=True,
                              errors="replace", timeout=300, env={**os.environ, **READ_ENV})
    except (OSError, subprocess.SubprocessError):
        return None


@dataclass(slots=True)
class Found:
    stores: int = 0                 # distinct object stores read
    failed: int = 0                 # hosts and stores that could not be read
    commits: dict[str, date] = field(default_factory=dict)     # counted SHA -> local day
    sources: list[tuple[str, Found, bool]] = field(default_factory=list)
    memory: StoreMemory | None = None   # when set, the scan puts its commits there, salted


def repo_name(common: str) -> str:
    """The repo's folder name from its git common dir: /x/name/.git, /x/name.git, .git/modules/name."""
    p = PurePosixPath(common.replace("\\", "/"))
    return (p.parent.name if p.name == ".git" else p.name).removesuffix(".git")


def _owned(cfg: Config, email: str, repo: str) -> bool:
    if not email or _BOT.search(email):
        return False
    return email in cfg.git_days_identities or any(
        re.search(e, email, re.IGNORECASE) and re.search(r, repo)
        for e, r in cfg.git_days_shared_authors)


def _take(log: str, repo: str, cfg: Config, tz: tzinfo, into: dict[str, date]) -> None:
    for line in log.splitlines():
        sha, _, rest = line.partition("\t")
        when, _, email = rest.partition("\t")
        if sha in into or not _owned(cfg, email.strip().lower(), repo):
            continue
        try:
            into[sha] = datetime.fromisoformat(when).astimezone(tz).date()
        except ValueError:
            continue


def _store_key(memory: StoreMemory | None, where: str | list[str], state: str | None) -> str | None:
    """The salted key of a store in this state, or None when it must be read with git."""
    return memory.key("store/" + json.dumps([_STORE_VERSION, LOG_ARGS, _BOT.pattern, where, state])) \
        if memory and state else None


def _store_id(memory: StoreMemory | None, common: str | None) -> str | None:
    return _store_key(memory, common, store_state(common)) if memory and common else None


def _keep(found: Found, store: str | None, log: str, common: str, cfg: Config, tz: tzinfo) -> None:
    """Counts a store's log. With a store key, the next run can take its commits without git."""
    memory = found.memory
    if memory is None:
        _take(log, repo_name(common), cfg, tz, found.commits)
        return
    commits: dict[str, date] = {}
    _take(log, repo_name(common), cfg, tz, commits)
    memory.take(store, {memory.key("commit/" + sha): day.isoformat() for sha, day in commits.items()})


def _read_store(dirpath: str, cfg: Config, tz: tzinfo, found: Found, seen: set[str]) -> None:
    """Adds the commits of the store behind dirpath/.git, unless another folder already did."""
    memory, guess = found.memory, common_dir(dirpath)
    if guess in seen:
        return
    store = _store_id(memory, guess)
    if memory and guess and store in memory.known:
        seen.add(guess)
        found.stores += 1
        memory.take(store, memory.known[store])
        return
    rev = _read_git(dirpath, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = rev.stdout.strip() if rev is not None and rev.returncode == 0 else \
        "" if rev is not None and ("not a git repository" in rev.stderr or
                                  "invalid gitfile format" in rev.stderr) else None
    if common is None:
        found.failed += 1
        return
    physical = os.path.realpath(common) if common else ""
    if not common or physical in seen:
        return
    seen.add(physical)
    found.stores += 1
    wt = _read_git(dirpath, "worktree", "list", "--porcelain")
    if wt is None or wt.returncode:
        found.failed += 1
        return
    heads = [line[5:] for line in wt.stdout.splitlines()
             if line.startswith("HEAD ") and line[5:].strip("0")]
    log = _read_git(dirpath, *LOG_ARGS, *heads)
    if log is None or log.returncode:
        found.failed += 1
        return
    # A git that only warned (a ref it could not follow) may have read less, and so may one whose
    # refs moved while it read, even if they move back later: do not remember either.
    whole = physical == guess and not wt.stderr and not log.stderr \
        and store == _store_id(memory, guess)
    _keep(found, store if whole else None, log.stdout, common, cfg, tz)


def _no_git(path: str) -> bool:
    """Whether a folder of the last level can be left out: it holds no .git. Over half of all folders
    are there, and one lookup is much cheaper than a listing. False when a listing could still fail."""
    try:
        os.lstat(os.path.join(path, ".git"))
        return False
    except FileNotFoundError:       # os.access says nothing about a Windows folder's ACL
        return os.name != "nt" and os.access(path, os.R_OK)
    except OSError:
        return False


def _scan_local(cfg: Config, tz: tzinfo, found: Found) -> None:
    seen: set[str] = set()

    def unreadable(_exc: OSError) -> None:
        found.failed += 1

    for root in cfg.git_days_roots:
        base = os.path.realpath(os.path.expanduser(root))
        if base in cfg.git_days_exclude_dirs:
            continue
        if not os.path.isdir(base):         # missing or unmounted: its repos would read as zero
            found.failed += 1
            continue
        for dirpath, dirnames, filenames in os.walk(base, onerror=unreadable):
            depth = dirpath[len(base):].count(os.sep)
            if ".git" in dirnames or ".git" in filenames:
                _read_store(dirpath, cfg, tz, found, seen)
            dirnames[:] = [] if depth >= _MAX_DEPTH else \
                [n for n in dirnames if n not in (*_PRUNE, ".git") and
                 os.path.join(dirpath, n) not in cfg.git_days_exclude_dirs and
                 not (depth == _MAX_DEPTH - 1 and _no_git(os.path.join(dirpath, n)))]


_DIR = "\0"     # stands for the folder in a git argv; no real argument holds a NUL


def _sh(argv: list[str]) -> str:
    return " ".join('"$d"' if a == _DIR else '"safe.directory=$d"'
                    if a == "safe.directory=" + _DIR else shlex.quote(a) for a in argv)


def _sh_root(root: str) -> str:
    if root == "~" or root.startswith("~/"):
        return '"$HOME"' + (("/" + shlex.quote(root[2:])) if root[2:] else "")
    return shlex.quote(root)


# What store_state does, for a host: the `gits` on stdin, their common dirs from files alone, and one
# checksum run over the files that name each store's commits. \1<.git> \4<its common dir> \5<its pack
# names>, then "<crc> <size> <file>" lines. A plain path marks its store as one that git must read:
# a symlink or FIFO, an include or outside refs in a config, or a path that find, cksum or grep could
# not finish. When that happens in a group of paths, each is tried alone to find the one.
_SH_LIST = r"""
sums() {
  [ $# -eq 0 ] || find "$@" -type f -exec sh -c 'cksum "$@" && {
      grep -il -e "\[include" -e "refstorage.*:" "$@"; [ $? -lt 2 ]; }' sh {} + \
    -o ! -type f ! -type d -print || if [ $# -eq 1 ]; then printf '\n%s\n' "$1"; else
    echo; for p; do sums "$p"; done
  fi
}
list() {
  set --
  seen=$nl
  while IFS= read -r g; do
    if [ "$g" = "$fail" ]; then printf '\002\n'; continue; fi
    printf '\001%s\n' "$g"
    case $g in /*/.git) ;; *) continue ;; esac
    c=$g
    if [ -f "$g" ]; then
      l=; IFS= read -r l < "$g"
      case $l in
        "gitdir: /"*) c=${l#gitdir: } ;;
        "gitdir: "*) c=${g%/.git}/${l#gitdir: } ;;
        *) continue ;;
      esac
    fi
    cd -P "$c" && [ -f HEAD ] || continue
    c=$PWD
    if [ -e commondir ]; then
      [ -f commondir ] || continue
      l=; IFS= read -r l < commondir
      case $l in /*) ;; *) l=./$l ;; esac
      cd -P "$l" && [ "${c%/*}" = "$PWD/worktrees" ] || continue
      c=$PWD
    fi
    printf '\004%s\n' "$c"
    case $seen in *"$nl$c$nl"*) continue ;; esac
    seen=$seen$c$nl
    if [ ! -d refs ] || [ ! -r objects/pack ] || [ -e objects/info/alternates ] ||
        [ -L objects/info/alternates ] || { [ -e worktrees ] && [ ! -r worktrees ]; }; then
      printf '%s\n' "$c"; continue
    fi
    l=
    for f in objects/pack/*; do l="$l ${f##*/}"; done
    printf '\005%s\n' "$l"
    for w in "$c" "$c"/worktrees/* "$c"/worktrees/.[!.]* "$c"/worktrees/..?*; do
      [ -d "$w" ] || continue
      for f in HEAD gitdir config config.worktree packed-refs shallow info/grafts refs reftable; do
        [ -e "$w/$f" ] || [ -L "$w/$f" ] || continue
        set -- "$@" "$w/$f"
        [ $# -lt 200 ] || { sums "$@"; set --; }
      done
    done
  done
  cd /
  sums "$@"
}
"""


def _sh_start() -> str:
    """\\3 stands for a git older than 2.31 (no --path-format)."""
    env = " ".join(f"{k}={shlex.quote(v)}" for k, v in READ_ENV.items())
    return f"""export {env} LC_ALL=C
set -- $(git version)
v=${{3:-0.0}}
case $v in [0-9]*.[0-9]*) ;; *) v=0.0 ;; esac
maj=${{v%%.*}}; min=${{v#*.}}; min=${{min%%.*}}
if [ "$maj" -lt 2 ] || {{ [ "$maj" -eq 2 ] && [ "$min" -lt 31 ]; }}; then printf '\\003\\n'; exit 0; fi
fail=$(printf '\\002')
nl='
'
{_SH_LIST}"""


def remote_script(roots: Iterable[str], exclude_dirs: Iterable[str] = ()) -> str:
    """POSIX sh for the first call: finds what _scan_local finds and lists each store's checksums
    (_SH_LIST), with no git per store and no writable scratch space. \\2 marks a missing root or a
    folder find could not read. Other stderr stays separate and is never printed (it names paths)."""
    prune = " -o ".join(f"-name {n}" for n in _PRUNE)
    for path in exclude_dirs:
        pattern = "".join("\\" + c if c in "\\*?[]" else c for c in path)
        prune += " -o -path " + shlex.quote(pattern)
    return _sh_start() + f"""
for root in {" ".join(map(_sh_root, roots))}; do
  if [ -d "$root" ]; then
    root=$(CDPATH= cd "$root" && pwd -P) || {{ printf '\\002\\n'; continue; }}
    find -H "$root" -maxdepth {_MAX_DEPTH + 1} \\( {prune} \\) -prune \
-o -name .git -prune -print || printf '\\002\\n'
  else
    printf '\\002\\n'
  fi
done | list || exit 1
exit 0
"""


def read_script(gits: Iterable[str], known: Iterable[str]) -> str:
    """POSIX sh for the second call: reads the stores behind these .git paths, but not the `known`
    ones, which a stale .git can lead to. \\1<common dir> starts a store's log lines, \\2 marks a
    store git could not read (after an empty \\1 when git could not even name it, so that the store
    before it stays whole), \\4 a warning from git. A stale .git that holds no repository is
    skipped, as locally. Capture rev-parse errors in memory so read-only scans need no writable remote
    scratch space. After a \\6 line it lists the checksums again: refs may have moved meanwhile."""
    rev = _sh(_read_argv(_DIR, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    seen = shlex.quote("\n" + "".join(c + "\n" for c in known))
    return _sh_start() + f"""
gits() {{ printf '%s\\n' {" ".join(map(shlex.quote, gits))}; }}
warn() {{
  {{ err=$("$@" 2>&1 >&3 3>&-); rc=$?; }} 3>&1
  [ -z "$err" ] || printf '\\004\\n'
  return $rc
}}
seen={seen}
gits | while IFS= read -r g; do
  d=${{g%/.git}}
  if ! c=$({rev} 2>&1); then
    case $c in *"not a git repository"*|*"invalid gitfile format"*) ;; \
*) printf '\\001\\n\\002\\n' ;; esac
    continue
  fi
  case $c in /*) ;; *) printf '\\001\\n\\002\\n'; continue ;; esac
  [ -d "$c" ] || {{ printf '\\001\\n\\002\\n'; continue; }}
  case $seen in *"$nl$c$nl"*) continue ;; esac
  seen="$seen$c$nl"
  printf '\\001%s\\n' "$c"
  if ! heads=$(warn {_sh(_read_argv(_DIR, 'worktree', 'list', '--porcelain'))}); then
    printf '\\002\\n'; continue
  fi
  case $heads in *"$(printf '\\004')"*) printf '\\004\\n' ;; esac
  heads=$(printf '%s\\n' "$heads" | sed -n '/^HEAD 0*$/d;s/^HEAD //p')
  warn {_sh(_read_argv(_DIR, *LOG_ARGS))} $heads || printf '\\002\\n'
done || exit 1
printf '\\006\\n'
gits | list || exit 1
exit 0
"""


def _ssh_argv(host: str) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes",
            "-o", f"ConnectTimeout={SSH_CONNECT_S}",
            # ssh itself never notices a link that goes silent after connecting; end it in about 75 s
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4", host,
            "sh", "-s"]


def _ask(i: int, host: str, script: str, deadline: float, found: Found) -> list[str] | None:
    """The lines the script printed on the host, or None after a warning. Read as bytes, because its
    paths go back."""
    try:
        r = subprocess.run(  # nosec B603 # no shell here; the host is validated by config
            _ssh_argv(host), input=script.encode("utf-8", "surrogateescape"),
            capture_output=True, timeout=max(1.0, deadline - time.monotonic()))
        code: int | None = r.returncode
    except (OSError, subprocess.SubprocessError):
        code = None
    if code != 0:
        why = f"could not be read ({'no answer' if code is None else f'exit {code}'})"
    else:
        out = r.stdout.decode("utf-8", "surrogateescape")
        del r
        lines = out.split("\n")
        if "\x03" not in lines:
            return lines
        why = "has git older than 2.31 (or none)"
    found.failed += 1
    print(f"aut: warning: git-days: remotes[{i}] {why}; source coverage is incomplete", file=sys.stderr)
    return None


def _listed(out: Iterable[str]) -> tuple[list[tuple[str, str]], dict[str, str | None]]:
    """From _SH_LIST: each .git with its common dir ("" when only git can tell), and a digest of the
    checksums of each store, None when git must read it."""
    gits: list[tuple[str, str]] = []
    parts: dict[str, list[str]] = {}
    unclear: set[str] = set()
    for line in out:
        if line.startswith("\x01"):
            gits.append((line[1:], ""))
        elif line.startswith("\x04") and gits:
            gits[-1] = (gits[-1][0], line[1:])
            parts.setdefault(line[1:], [])
        elif line.startswith("\x05") and gits and gits[-1][1]:
            parts[gits[-1][1]].append(line)
        elif summed := re.fullmatch(r"(?:\d+ \d+ )?(/.*)", line):
            store = summed[1]
            while store and store not in parts:
                store = store.rpartition("/")[0]
            if store and line.startswith("/"):
                unclear.add(store)
            elif store:
                parts[store].append(line)
    return gits, {c: None if c in unclear or not any(p.endswith(f" {c}/HEAD") for p in lines) else
                  hashlib.sha256("\n".join(sorted(set(lines))).encode("utf-8", "surrogateescape")).hexdigest()
                  for c, lines in parts.items()}


def _scan_remote(i: int, host: str, roots: tuple[str, ...], cfg: Config, tz: tzinfo,
                 found: Found) -> None:
    deadline = time.monotonic() + REMOTE_TIMEOUT_S
    out = _ask(i, host, remote_script(roots, cfg.git_days_exclude_dirs), deadline, found)
    if out is None:
        return
    memory = found.memory
    gits, states = _listed(out)
    stores = {c: _store_key(memory, [host, c], state) for c, state in states.items()}
    known = {c: store for c, store in stores.items() if memory and store in memory.known}
    log: list[str] = []
    now: dict[str, str | None] = {}
    if ask := [g for g, c in gits if c not in known]:
        answer = _ask(i, host, read_script(ask, known), deadline, found)
        if answer is None:          # half an answer is none, as when the first call fails
            return
        end = answer.index("\x06")
        log, now = answer[:end], _listed(answer[end:])[1]
    found.failed += out.count("\x02")
    if memory:
        memory.kept = {}
        for store in known.values():
            memory.take(store, memory.known[store])
    found.stores += len(known)
    common, warned = "", False
    lines: list[str] = []
    for line in [*log, "\x01"]:
        if line.startswith("\x01") or line == "\x02":
            if common:
                # the rule of _read_store: nothing that git warned about or that moved meanwhile
                whole = line != "\x02" and not warned and states.get(common) == now.get(common)
                _keep(found, stores.get(common) if whole else None, "\n".join(lines), common, cfg, tz)
            common, lines, warned = "", [], False
            if line == "\x02":
                found.failed += 1
            elif line[1:]:
                found.stores += 1
                common = line[1:]
        elif line == "\x04":
            warned = True
        elif common:
            lines.append(line)


def scan_all(cfg: Config, tz: tzinfo, *, defer_remotes: bool = False,
             memory: StoreMemory | None = None) -> Found:
    found = Found()
    if cfg.git_days_roots:
        local = Found(memory=memory)
        _scan_local(cfg, tz, local)
        found.sources.append((json.dumps(['local', cfg.git_days_roots]), local, False))
    for i, (host, roots) in enumerate(cfg.git_days_remotes):
        identity = json.dumps(['remote', host, roots])
        remote = Found()
        if memory:                  # a host that is skipped or does not answer keeps its stores
            kept = memory.remotes.get(memory.key('source/' + identity), {})
            remote.memory = StoreMemory(memory.key, kept, kept)
        if not defer_remotes:
            _scan_remote(i, host, roots, cfg, tz, remote)
        found.sources.append((identity, remote, defer_remotes))
    for _, source, _ in found.sources:
        found.stores += source.stores
        found.failed += source.failed
        found.commits.update(source.commits)
    return found


def day_counts(commits: dict[str, date], since: date, until: date) -> dict[date, int]:
    """Every day from since to until, zeros included."""
    days = {since + timedelta(n): 0 for n in range((until - since).days + 1)}
    for day in commits.values():
        if day in days:
            days[day] += 1
    return days


def to_write(days: dict[date, int], stored: dict[date, int], *,
             allow_lower: bool = False) -> tuple[list[tuple[date, int]], list[int]]:
    """(rows: the days with no row yet or a higher count, the drop of each day that would go
    down). allow_lower: every changed day is a row."""
    rows, drops = [], []
    for d, n in sorted(days.items()):
        old = stored.get(d)
        if old is not None and n < old and not allow_lower:
            drops.append(old - n)
        elif old != n:
            rows.append((d, n))
    return rows, drops


def refusal(found: Found, prev_stores: list[int] | None, *,
            allow_lower: bool = False) -> str | None:
    """Why this scan must not write, or None. prev_stores: the last good runs' store counts."""
    if found.failed:
        return (f"{found.failed} root(s), host(s), folder(s) or object store(s) could not be read "
                "(a partial scan)")
    if not found.stores:
        return "the scan found no repositories"
    best = max(prev_stores or [0])
    if not allow_lower and found.stores < best * MIN_STORE_SHARE:
        return (f"fewer object stores than half the best of the last good runs ({found.stores} < "
                f"{best})")
    return None


def coverage_rows(days: dict[date, int], complete: dict[date, bool],
                  stored: dict[date, tuple[int, bool]], *,
                  allow_lower: bool = False) -> tuple[list[tuple[date, int, bool]], list[int]]:
    candidates = {d: n for d, n in days.items() if n or complete[d]}
    changed, drops = to_write(candidates, {d: n for d, (n, _) in stored.items()},
                              allow_lower=allow_lower)
    rows = [(d, n, complete[d]) for d, n in changed]
    rows.extend((d, n, True) for d, n in candidates.items()
                if complete[d] and stored.get(d) == (n, False))
    return sorted(rows), drops


def load_stored(dsn: str) -> dict[date, tuple[int, bool]]:
    with connect(dsn) as conn:
        return {d: (n, complete) for d, n, complete in
                conn.execute("SELECT day, commits, complete FROM agents.git_commits_daily").fetchall()}


def run(cfg: Config, *, dry_run: bool, allow_lower: bool = False, now: datetime | None = None,
        tz: tzinfo | None = None, local_only: bool = False,
        defer_remotes_until: date | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    # the heartbeat comes first, so the watchdog also sees a run that fails before the scan
    with job_heartbeat(cfg, NAME, datetime.now(timezone.utc), dry_run=dry_run) as beat:
        if not cfg.git_days_identities:
            raise AutError("git-days needs [git_days] identities in config.toml")
        dsn = None if dry_run else cfg.require_pg("git-days")
        if dsn:
            check_ledger_zone(dsn, cfg.ledger_timezone)
        tz = tz or ledger_zone(cfg)
        deferred = local_only or (defer_remotes_until is not None
                                  and now.astimezone(tz).date() < defer_remotes_until)
        cache_path = state_path().with_name('git-days-sources.json')
        if not dry_run:
            if cache_path.exists() and not RepoKeys(cfg.repo_key_salt, create=False).of('git-days'):
                raise AutError('git-days: restore the salt belonging to the identity cache')
            require_readable_salt(cfg.repo_key_salt, dsn, cfg.machine)
        keys = RepoKeys(cfg.repo_key_salt, create=not dry_run)
        if dry_run and not cache_path.exists() and keys.of('git-days') is None:
            keys = RepoKeys('git-days temporary preview; never persisted')

        def key(identity: str) -> str:
            value = keys.of('git-days/v1/' + identity)
            if value is None:
                raise AutError('git-days: a readable repository salt is required')
            return value

        policy = json.dumps([cfg.git_days_identities, cfg.git_days_shared_authors,
                             cfg.git_days_exclude_dirs, cfg.git_days_since.isoformat(), str(tz)])
        with nullcontext() if dry_run else _locked(cache_path, blocking=False):
            return _collect(cfg, now, tz, dsn, beat, cache_path, key, policy,
                            deferred=deferred, allow_lower=allow_lower)


def _collect(cfg: Config, now: datetime, tz: tzinfo, dsn: str | None, beat: JobBeat,
             cache_path: Path, key: Callable[[str], str], policy: str, *,
             deferred: bool, allow_lower: bool) -> dict[str, Any]:
    try:
        cache = load_cache(cache_path, key('policy/' + policy), reset=allow_lower)
    except ValueError as exc:
        raise AutError(str(exc)) from exc
    state = load_state()
    wm = collector_wm(state, NAME)
    kept = wm.get("stores")
    prev = [n for n in kept if isinstance(n, int)] if isinstance(kept, list) else []
    if dsn is not None and cfg.git_days_remotes and not deferred:
        wm.update(last_attempt=now.isoformat(), remote_scan_version=_REMOTE_SCAN_VERSION)
        save_state(state, [NAME])
    memory = StoreMemory(key, cache.pop('stores', {}), remotes=cache.pop('remote_stores', {}))
    found = scan_all(cfg, tz, defer_remotes=deferred, memory=memory)
    snapshots: list[Snapshot] = []
    for identity, source, skipped in found.sources:
        sid = key('source/' + identity)
        prior_source = cache['sources'].get(sid)
        history = prior_source['stores'] if prior_source else []
        why_source = refusal(source, history, allow_lower=allow_lower)
        commits = {key('commit/' + sha): day for sha, day in source.commits.items()}
        if source.memory:
            commits.update(source.memory.commits)
        status: Status = 'deferred' if skipped else 'complete' if why_source is None else \
            'partial' if commits else 'failed'
        snapshots.append(Snapshot(sid, status, commits, source.stores))
    partial = any(s.status != 'complete' for s in snapshots)
    why = None if partial else refusal(found, prev, allow_lower=allow_lower)
    if not found.stores and not cache['commits']:
        why = 'the scan found no repositories'
    if allow_lower and partial:
        why = '--allow-lower needs every configured source freshly complete'
    until = now.astimezone(tz).date() - timedelta(days=1)
    if why:
        if dsn is not None:
            raise AutError(f'git-days: not writing: {why}')
        return {'stores': found.stores, 'failed': found.failed,
                'days': day_counts({c: d for s in snapshots for c, d in s.commits.items()},
                                   cfg.git_days_since, until),
                'written': 0, 'refused': why, 'partial': partial, 'lowered': 0, 'lowered_by': 0}
    updated, complete = merge_sources(cache, snapshots, cfg.git_days_since, until,
                                       now, reset=allow_lower)
    source_ids = sorted(s.source_id for s in snapshots)
    if not partial:
        updated['baseline_sources'] = source_ids
    if prev and updated['baseline_sources'] != source_ids:
        # Old aggregate history must pass once for these sources before partial reads prove zeros.
        complete = dict.fromkeys(complete, False)
    days = day_counts({sha: date.fromisoformat(day) for sha, day in updated['commits'].items()},
                      cfg.git_days_since, until)
    report = {"stores": found.stores, "failed": found.failed, "days": days, "written": 0,
              "refused": None, "partial": partial, "complete": complete, "lowered": 0, "lowered_by": 0}
    if dsn is None:
        return report
    rows, drops = coverage_rows(days, complete, load_stored(dsn), allow_lower=allow_lower)
    report["lowered"], report["lowered_by"] = len(drops), sum(drops)
    write_many(dsn, INSERT_SQL, [(d, n, now, c) for d, n, c in rows])
    updated['stores'] = memory.kept
    updated['remote_stores'] = {
        s.source_id: source.memory.kept for s, (_, source, _) in zip(snapshots, found.sources)
        if source.memory and source.memory is not memory}
    atomic_write_text(cache_path, json.dumps(updated, sort_keys=True))
    beat.events = report["written"] = len(rows)
    wm.update(last_attempt=now.isoformat(), partial_pending=partial)
    if partial:
        beat.status, beat.error = 'degraded', 'GitSourcesPartial'
        if not deferred:            # remotes skipped on purpose say nothing about a source being down
            wm.update(partial_since=wm.get("partial_since") or now.isoformat(),
                      last_partial=now.isoformat())
    else:
        wm.pop("partial_since", None)
        wm.update(stores=([] if allow_lower else prev)[-(KEEP_STORES - 1):] + [found.stores],
                  last_ok=now.isoformat())
    save_state(state, [NAME])
    return report


def print_report(report: dict[str, Any], *, dry_run: bool) -> None:
    head = "git-days DRY-RUN (nothing written)" if dry_run else \
        f"git-days: wrote {report['written']} days"
    print(f"{head}: {report['stores']} object stores read, {report['failed']} could not be read")
    if report.get('partial'):
        print('    source coverage is incomplete; known commits retained, missing days remain unknown')
    if report.get("lowered"):
        print(f"    {report['lowered']} day(s) would go down ({report['lowered_by']:,} commits in "
              "all); not written. `aut git-days --allow-lower` rewrites them")
    if not dry_run:
        return
    years: dict[int, list[int]] = {}
    for day, n in report["days"].items():
        y = years.setdefault(day.year, [0, 0])
        y[0] += n
        y[1] += n > 0
    for year, (n, k) in sorted(years.items()):
        print(f"    {year}  {n:>7,} commits on {k} days")
    if report["refused"]:
        print(f"    a real run would not write: {report['refused']}")


def _older(stamp: object, now: datetime, gap: timedelta) -> bool:
    try:
        return now - datetime.fromisoformat(str(stamp)) >= gap
    except (TypeError, ValueError):         # never ran, or an unusable stamp
        return True


def run_if_due(cfg: Config, now: datetime | None = None, *,
               defer_remotes_until: date | None = None) -> None:
    """From `aut scan`: once the last good run is DUE_AFTER old and the last attempt RETRY_AFTER
    old, or DUE_AFTER when that attempt was one more partial read after LONG_PARTIAL of them. A
    fixed remote reader retries older partial attempts once. Never fails the scan.
    A manual `aut git-days` calls run() and always runs."""
    if not cfg.git_days_enabled:
        return
    try:
        now = now or datetime.now(timezone.utc)
        state = load_state()
        wm = collector_wm(state, NAME)
        deferred = (defer_remotes_until is not None
                    and now.astimezone(ledger_zone(cfg)).date() < defer_remotes_until)
        new_remote_reader = (wm.get("partial_pending") is True and bool(cfg.git_days_remotes)
                             and not deferred
                             and wm.get("remote_scan_version") != _REMOTE_SCAN_VERSION)
        # last_partial is only the last attempt when that one ended partial, not when it failed
        long_partial = (wm.get("last_partial") == wm.get("last_attempt")
                        and _older(wm.get("partial_since"), now, LONG_PARTIAL))
        retry = DUE_AFTER if long_partial else RETRY_AFTER
        if not ((wm.get('partial_pending') is True or _older(wm.get("last_ok"), now, DUE_AFTER))
                and (new_remote_reader or _older(wm.get("last_attempt"), now, retry))):
            return
        wm["last_attempt"] = now.isoformat()
        if cfg.git_days_remotes and not deferred:
            wm["remote_scan_version"] = _REMOTE_SCAN_VERSION
        save_state(state, [NAME])
        report = run(cfg, dry_run=False, defer_remotes_until=defer_remotes_until) \
            if defer_remotes_until else run(cfg, dry_run=False)
        print_report(report, dry_run=False)
    except Exception as exc:
        print(f"aut: warning: git-days did not run: {redacted_error(exc)}", file=sys.stderr)
