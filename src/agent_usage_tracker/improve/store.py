"""Private content-addressed evidence and an append-only progress journal."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from _thread import start_new_thread
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache, partial
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Any

from ..collectors import claude_code, codex, cursor_cli, pi
from ..config import AutError
from ..event import CollectorUnavailable
from ..git_safe import git_argv, git_env
from ..state import _locked, atomic_write_text
from .digests import canonical, digest
from .evidence import BYTE_LIMIT, read_session
from . import cursor_evidence, t3
from .turn_revisions import RECORD_KIND, lookup as lookup_turn_revision


class Store:
    def __init__(self, root: Path, *, read_only: bool = False) -> None:
        self.root = root.expanduser().resolve()
        self.read_only = read_only
        self._kept: dict[tuple[str, str], dict[str, Any]] | None = None
        marker = self.root / ".aut-improve"
        if read_only:
            if not self.root.is_dir() or not marker.is_file():
                raise AutError(f"no improvement store at {self.root}")
            if marker.read_text() != "1\n":
                raise AutError("improve: unsupported private store version")
            return
        if self.root.exists() and any(self.root.iterdir()) and not marker.is_file():
            raise AutError("improve: refusing a nonempty directory without its private marker")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        if marker.exists() and marker.read_text() != "1\n":
            raise AutError("improve: unsupported private store version")
        if not marker.exists():
            atomic_write_text(marker, "1\n")
        atomic_write_text(self.root / ".gitignore", "*\n")

    def path(self, kind: str, key: str) -> Path:
        if not re.fullmatch(r"[a-z_]{1,40}", kind) or not re.fullmatch(r"[a-f0-9]{64}", key):
            raise AutError("improve: invalid record identity")
        path = self.root / kind / f"{key}.json"
        if not path.resolve().is_relative_to(self.root):
            raise AutError("improve: record path escapes its private store")
        return path

    def put(self, kind: str, value: dict[str, Any]) -> str:
        if self.read_only:
            raise AutError("improve: store is read-only")
        try:
            if not isinstance(value, dict):
                raise ValueError("record is not an object")
            key = digest(value)
        except (TypeError, ValueError) as exc:
            raise AutError("improve: record must be a finite JSON object") from exc
        path = self.path(kind, key)
        with _locked(self.root / "write"):
            if path.exists():
                self._read(kind, key)       # the file itself, also inside reading_once()
            else:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                atomic_write_text(path, canonical(value) + "\n")
        return key

    @contextmanager
    def reading_once(self) -> Iterator[None]:
        """Inside the block each record is read and checked once. The caller must not change a
        record it got, because the next reader gets the same object."""
        self._kept = {}
        try:
            yield
        finally:
            self._kept = None

    def get(self, kind: str, key: str) -> dict[str, Any]:
        if self._kept is not None and (kind, key) in self._kept:
            return self._kept[kind, key]
        value = self._read(kind, key)
        if self._kept is not None and kind != "sessions":   # sessions are too large to keep
            self._kept[kind, key] = value
        return value

    def _read(self, kind: str, key: str) -> dict[str, Any]:
        path = self.path(kind, key)
        try:
            with path.open("rb") as stream:
                raw = stream.read()
            value = json.loads(raw.decode("utf-8"))
            # put() stored the hashed text plus a newline. A reformatted equal record still opens.
            valid = isinstance(value, dict) and (
                hashlib.sha256(raw.rstrip()).hexdigest() == key or digest(value) == key)
        except (OSError, TypeError, ValueError) as exc:
            raise AutError("improve: private record is missing or invalid") from exc
        if not valid:
            raise AutError("improve: private record changed; refusing to continue")
        return value

    def session_agent(self, key: str) -> Any:
        """The agent a session names, from its first bytes and without the hash check.
        `agent` is the first field of a stored session; any other shape gets a full get()."""
        try:
            with self.path("sessions", key).open("rb") as stream:
                found = re.match(rb'\{"agent": "([a-z0-9_]+)"', stream.read(100))
        except OSError:
            found = None
        return found[1].decode() if found else self.get("sessions", key).get("agent")

    def keys(self, kind: str) -> list[str]:
        self.path(kind, "0" * 64)
        return sorted(p.stem for p in (self.root / kind).glob("*.json"))

    def append(self, kind: str, **attrs: Any) -> None:
        if self.read_only:
            raise AutError("improve: store is read-only")
        row = {"at": datetime.now(timezone.utc).isoformat(), "kind": kind, **attrs}
        with _locked(self.root / "journal"):
            fd = os.open(self.root / "events.jsonl", os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(canonical(row) + "\n")
                stream.flush()
                os.fsync(stream.fileno())


def repository(path: Path) -> str | None:
    try:
        result = subprocess.run(git_argv(str(path), "rev-parse", "--path-format=absolute",
                                         "--git-common-dir"),
                                capture_output=True, text=True, timeout=5, env=git_env())
        return str(Path(result.stdout.strip()).resolve()) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _source_session(path: Path, agent: str, budget: int) -> str | None:
    if agent == "cursor_cli":
        return path.parent.name
    try:
        with path.open("rb") as stream:
            record = json.loads(stream.readline(min(budget, 65536)))
        meta = record.get("payload", {}) if agent == "codex" else record
        session = (meta.get("id") or meta.get("session_id")) if agent == "codex" \
            else meta.get("id" if agent == "pi" else "sessionId", path.stem)
        return session if isinstance(session, str) else None
    except (OSError, ValueError, AttributeError):
        return None


_HEADER_THREADS = 8


def _source_sessions(sources: list[tuple[str, Path]],
                     budget: int) -> dict[tuple[str, Path], str | None]:
    """The _source_session of each (agent, path). Threads read them: opening a log is mostly
    waiting for the disk or a virus scanner."""
    found: dict[tuple[str, Path], str | None] = {}
    todo = sources[:]
    done: SimpleQueue[tuple[tuple[str, Path], str | None | BaseException]] = SimpleQueue()

    def read() -> None:
        while True:
            try:
                source = todo.pop()
            except IndexError:
                return
            try:
                done.put((source, _source_session(source[1], source[0], budget)))
            except BaseException as exc:    # the waiting thread raises it
                done.put((source, exc))

    # No thread pool: a Ctrl-C or the audit's deadline that lands in its Python-level locks can
    # leave one locked, and the exit then hangs. These calls are C, and nothing waits for the threads.
    try:
        for started in range(min(_HEADER_THREADS, len(sources))):
            try:
                start_new_thread(read, ())
            except RuntimeError:        # the system allows no more threads
                if not started:
                    return {source: _source_session(source[1], source[0], budget) for source in sources}
                break
        waiting = len(sources)
        while waiting:
            try:
                source, session = done.get(timeout=.2)  # Windows ignores Ctrl-C in an endless wait
            except Empty:
                continue
            if isinstance(session, BaseException):
                raise session
            found[source] = session
            waiting -= 1
    finally:        # each thread ends after the log it is reading
        todo.clear()
    return found


def _save_session(store: Store, evidence: dict[str, Any]) -> str:
    # Keep full text out of snapshots consumed by judges, views, and draft adapters.
    content = {event["id"]: {"text": event.pop("raw_text"),
                             "attachment_omitted": event.pop("attachment_omitted", False)}
               for event in evidence["events"] if "raw_text" in event}
    retry_keys = {event["id"]: [event.pop("retry_target_sha256"), event.pop("retry_arguments_sha256")]
                  for event in evidence["events"] if "retry_target_sha256" in event}
    if retry_keys:
        evidence["retry_keys"] = retry_keys
    if content:
        evidence["full_content_id"] = store.put("session_content", content)
    return store.put("sessions", evidence)


_UUID_END = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)


def _native_id(name: str) -> str | None:
    """The session UUID that ends a log's file name. Tools print the id with different prefixes."""
    found = _UUID_END.search(name.removesuffix(".zst").removesuffix(".jsonl"))
    return found[0].lower() if found else None


def _all_codex_files(home: Path) -> list[str]:
    return [*codex.session_files(home), *codex.archive_files(home)]


def audit(store: Store, home: Path, *, days: int = 7, limit: int = 40,
          project: Path | None = None, idle_s: int = 120,
          since_epoch: float | None = None, max_bytes: int = BYTE_LIMIT,
          capture_full: bool = False, session_ids: Sequence[str] = ()) -> dict[str, Any]:
    """Freeze recent sessions, or only the main sessions named by their native ids, of any age."""
    if session_ids and project:
        raise AutError("evidence: choose sessions by id or by project, not both")
    session_ids = list({_native_id(asked) or asked: asked for asked in session_ids}.values())
    if len(session_ids) > 200:
        raise AutError("evidence: choose at most 200 sessions")
    if not session_ids and (not 1 <= days <= 90 or not 1 <= limit <= 200) or idle_s < 0:
        raise AutError("improve: days must be 1..90 and session limit 1..200")
    now = time.time()
    since = since_epoch if since_epoch is not None else 0. if session_ids else now - days * 86400
    # What the caller asked for, by native id, and why each one is not saved (yet).
    wanted = {_native_id(asked): asked for asked in session_ids}
    not_saved = {asked: "no log that AUT can read on this machine" if _native_id(asked) else
                 "not a main session id; sub-agent chats are not saved" for asked in session_ids}
    files: list[tuple[float, str, Path]] = []
    counts: Counter[str] = Counter()
    native_sources: tuple[tuple[str, Callable[[Path], list[str]]], ...] = (
        ("claude_code", claude_code.main_session_files),
        ("codex", _all_codex_files if session_ids else codex.session_files),
        ("pi", pi.session_files), ("cursor_cli", cursor_cli.chat_stores))

    def asked_for(agent: str, path: Path) -> str | None:
        return wanted.get(_native_id(path.parent.name if agent == "cursor_cli" else path.name) or "")

    def skip(count: str, reason: str, agent: str, source: Path | dict[str, Any]) -> None:
        counts[count] += 1
        if isinstance(source, Path) and (asked := asked_for(agent, source)) in not_saved:
            not_saved[asked] = reason

    for agent, discover in native_sources:
        try:
            discovered = discover(home)
        except (OSError, CollectorUnavailable):
            counts["unreadable_sources"] += 1
            continue
        for name in discovered:
            path = Path(name)
            if session_ids and not asked_for(agent, path):
                continue
            try:
                stamp = path.stat().st_mtime
                if agent == "cursor_cli":
                    stamp = max(stamp, cursor_cli._mtime(str(path)))
                if stamp >= since:
                    if stamp > now - idle_s:
                        skip("active_sources", "still active; try again later or lower --idle-s", agent, path)
                    else:
                        files.append((stamp, agent, path))
            except OSError:
                skip("unreadable_sources", "the log could not be read", agent, path)
    if session_ids:
        limit = max(1, len(files))
    sessions: list[str] = []
    imports = codex.imported_until(home)
    turn_revision = partial(lookup_turn_revision, store) if (store.root / RECORD_KIND).is_dir() else None
    seen: set[tuple[str, str]] = set()
    identities: dict[tuple[str, str], str] = {}
    copies: dict[tuple[str, str], list[str]] = {}
    project_identity = lru_cache(maxsize=256)(repository)
    project_repo = project_identity(project) if project else None
    if project and project_repo is None:
        raise AutError("improve: project must be a readable local Git repository")

    def matches_workspace(cwd: object) -> bool:
        if not isinstance(cwd, str) or "\x00" in cwd:
            return False
        path = Path(cwd)
        return path.is_absolute() and project_identity(path) == project_repo

    # T3 threads hold their own ids; a chosen id names the native log.
    t3_rows, t3_counts = ([], Counter()) if session_ids else t3.snapshots(home, since=since, limit=limit,
                                    idle_s=idle_s, max_bytes=max_bytes, capture_full=capture_full,
                                    workspace_allowed=matches_workspace if project else None)
    counts.update(t3_counts)
    claims = Counter(native_id for row in t3_rows for driver, native_id in row["native_sessions"]
                     if driver == "codex")
    shared_native = {native_id for native_id, count in claims.items() if count > 1}
    mirrors: dict[tuple[str, str], str] = {}
    supplemental_sessions: set[str] = set()
    linked_primaries: set[str] = set()
    supplement_reads = 0
    # App threads join provider handoffs; native mirrors remain referenced, not counted twice.
    candidates: list[tuple[float, str, Path | dict[str, Any]]] = [
        (0, "t3", row) for row in t3_rows]
    candidates.extend(sorted(files, reverse=True))
    linked_logs: set[tuple[str, Path]] | None = None
    for position, (_stamp, agent, candidate) in enumerate(candidates):
        if len(sessions) >= limit:
            if linked_logs is None:
                # Only T3 rows add links and they come first, so `mirrors` is complete here.
                linked_agents = {name for name, _ in mirrors}
                rest = [(name, log) for _, name, log in candidates[position:]
                        if isinstance(log, Path) and name in linked_agents]
                linked_logs = {source for source, session in _source_sessions(rest, max_bytes).items()
                               if (source[0], session) in mirrors}
            if not isinstance(candidate, Path) or (agent, candidate) not in linked_logs \
                    or supplement_reads >= 2 * limit:
                counts["unread_sources"] += 1
                continue
            supplement_reads += 1
        try:
            evidence: dict[str, Any] | None
            if isinstance(candidate, dict):
                evidence = candidate
            elif agent == "cursor_cli":
                evidence = cursor_evidence.read(candidate, since, max_bytes, capture_full=capture_full)
            else:
                evidence = read_session(candidate, agent, max_bytes=max_bytes, since_epoch=since,
                                        imports=imports, exclude_automated=not session_ids, recent=True,
                                        capture_full=capture_full,
                                        workspace_allowed=matches_workspace if project else None,
                                        track_native_items=agent == "codex" and bool(mirrors),
                                        turn_revision=turn_revision)
        except (OSError, ValueError, TypeError, OverflowError, sqlite3.DatabaseError, AutError):
            skip("unreadable_sources", "the log could not be read" + (
                "; a .zst log needs zstd" if str(candidate).endswith(".zst") else ""), agent, candidate)
            continue
        if evidence is None:
            skip("automated_sources", "a sub-agent or automated chat; those are not saved", agent, candidate)
            continue
        # A chosen session may have been started by an app; the recent-work sample leaves those out.
        if evidence["origin"] == "subagent" or evidence["origin"] == "automated" and not session_ids:
            skip("automated_sources", "a sub-agent chat; those are not saved", agent, candidate)
            continue
        workspaces = evidence.pop("observed_workspaces", []) or [evidence["cwd"]]
        if project and any(not matches_workspace(cwd) for cwd in workspaces):
            counts["other_projects"] += 1
            continue
        if agent == "t3" and (verified := t3.resolve_run_checkpoints(evidence)):
            counts["t3_workspace_checkpoints"] += verified
        if (agent, evidence["session_id"]) in mirrors:
            source = (agent, evidence["source"]["sha256"])
            if source in seen:
                counts["duplicates"] += 1
                continue
            seen.add(source)
            primary_key = mirrors[(agent, evidence["session_id"])]
            supplement = _save_session(store, evidence)
            supplemental_sessions.add(supplement)
            primary = store.get("sessions", primary_key)
            linked = set(primary.get("supplemental_sources", []))
            linked.add(supplement)
            primary["supplemental_sources"] = sorted(linked)
            primary["source_family_link"] = "Native linkage is not proof of equivalent coverage."
            updated_key = store.put("sessions", primary)
            sessions[sessions.index(primary_key)] = updated_key
            linked_primaries.discard(primary_key)
            linked_primaries.add(updated_key)
            mirrors = {pair: updated_key if key == primary_key else key
                       for pair, key in mirrors.items()}
            copies[("t3", primary["session_id"])] = [updated_key]
            counts["t3_native_mirrors"] += 1
            continue
        if not evidence["events"]:
            skip("no_recent_evidence", "imported from another agent; save the original session"
                 if evidence["coverage"].get("imported_records") else "AUT found no messages of this session in the log",
                 agent, candidate)
            continue
        evidence.pop("native_item_turns", None)
        source = (agent, evidence["source"]["sha256"])
        if source in seen:
            counts["duplicates"] += 1
            continue
        seen.add(source)
        identity = (agent, evidence["session_id"])
        if identity in identities:
            evidence["coverage"]["divergent_copy"] = True
            evidence["coverage"]["complete"] = False
            counts["divergent_copies"] += 1
        identities[identity] = source[1]
        key = _save_session(store, evidence)
        sessions.append(key)
        if isinstance(candidate, Path):
            not_saved.pop(asked_for(agent, candidate) or "", None)
        if agent == "t3":
            mirrors.update((tuple(pair), key) for pair in evidence.get("native_sessions", []))
        copies.setdefault(identity, []).append(key)
        coverage = evidence["coverage"]
        counts["complete_sessions"] += bool(coverage["complete"])
        for name in ("calls", "matched_results", "unmatched_calls", "orphan_results",
                     "truncated_events", "malformed_records", "byte_cap_reached"):
            counts[name] += coverage.get(name, 0)
        counts["error_results"] += sum(e["kind"] == "result" and e["status"] == "error"
                                       for e in evidence["events"])
    for index, key in enumerate(sessions):
        if key not in linked_primaries:
            continue
        row = store.get("sessions", key)
        if not row.get("native_runs"):
            continue
        supplements = {sid: store.get("sessions", sid) for sid in row["supplemental_sources"]}
        if corroborated := t3.link_native_context(row, supplements, shared_native):
            counts["t3_corroborated_turns"] += corroborated
            restored = row["coverage"].get("linked_web_search_results", 0)
            if restored:
                counts["t3_linked_web_search_results"] += restored
                counts["matched_results"] += restored
                counts["unmatched_calls"] -= restored
                counts["truncated_events"] += sum(
                    e["truncated"] for e in row["events"] if e.get("source_result"))
            updated = store.put("sessions", row)
            sessions[index] = updated
            copies["t3", row["session_id"]] = [updated]
    if session_ids and not sessions:
        raise AutError("evidence: saved nothing. " + "; ".join(
            f"{asked}: {reason}" for asked, reason in not_saved.items()))
    ambiguous = sorted(key for group in copies.values() if len(group) > 1 for key in group)
    counts["complete_sessions"] = sum(store.get("sessions", key)["coverage"]["complete"]
                                     and key not in ambiguous for key in sessions)
    manifest = {"version": 4, "session_ids": sorted(sessions),
                "ambiguous_session_ids": ambiguous, "coverage": dict(counts),
                "project": str(project.resolve()) if project else None,
                "source_policy": {**({"session_ids": sorted(session_ids)} if session_ids else
                                     {"days": days, "limit": limit}), "max_bytes": max_bytes,
                                  "idle_s": idle_s, "agents": ["t3", *(name for name, _ in native_sources)],
                                  "additional_native_reads": 2 * limit,
                                  "preference": "T3 app thread before native provider mirrors"}}
    if supplemental_sessions:
        manifest["supplemental_session_ids"] = sorted(supplemental_sessions)
    key = store.put("audits", manifest)
    store.append("audit", audit_id=key, sessions=len(sessions), coverage=dict(counts))
    return {"audit_id": key, "sessions": len(sessions), **counts,
            **({"not_saved": not_saved} if not_saved else {})}
