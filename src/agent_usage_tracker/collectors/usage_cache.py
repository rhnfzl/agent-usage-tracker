"""Usage rows of log chunks that have not changed, so a local report parses only what is new.

A usage report (summary, overview, export) reads every log from byte 0, while one Claude Code home
alone can hold tens of gigabytes. Inside `usage_reads()` a tailing collector's chunk is looked up
by everything its rows depend on: the file's identity, size and mtime, the offset and the entry it
is read from, the collector's context and the code that parses it. A hit returns that chunk's usage
rows, skip counts and resulting entry without opening the file. Only usage rows are kept, so a
cached read serves usage consumers only; scans and backfills never use it.

The cache sits beside the watermark (AUT_USAGE_CACHE overrides the path, "off" disables it). It
holds what export already writes, and each log's saved read state as state.json does: its full
working directory, client name, session and call ids and repo keys (under summary's fixed public salt
when a summary cached them), never prompt text. Any cache failure falls back to parsing, with one
warning.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import json
import os
import sqlite3
import sys
import time
import zlib
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import astuple, dataclass, fields
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from ..event import EventSession, Row, UsageEvent
from ..state import state_path

_CACHE_V = 1
# A chunk of a file written this recently is likely to change before the next report.
SETTLED_S = 600
# A report that has parsed and stored this many chunks itself asks for the rest to be read ahead.
READ_AHEAD_AFTER = 200
# A row is stored as these fields in order, then its session: the dataclass's last field.
_USAGE_FIELDS = tuple(f.name for f in fields(UsageEvent))[:-1]
assert fields(UsageEvent)[-1].name == "session"


@dataclass(frozen=True, slots=True)
class CachedChunk:
    new_off: int
    entry: dict[str, Any]
    skipped: Counter[str]
    rows: list[Row]


def _package_imports(path: Path, root: Path) -> Iterator[Path]:
    """The package's own files that one of its modules imports, at any depth of the module."""
    package = path.relative_to(root.parent).parts[:-1]
    for node in ast.walk(ast.parse(path.read_bytes())):
        names: list[tuple[str, ...]] = []
        if isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else ()
            base += tuple(node.module.split(".")) if node.module else ()
            names = [base, *((*base, alias.name) for alias in node.names)]
        elif isinstance(node, ast.Import):
            names = [tuple(alias.name.split(".")) for alias in node.names]
        for name in names:
            if name[:1] == (root.name,):
                found = root.parent.joinpath(*name)
                yield from (file for file in (found.with_suffix(".py"), found / "__init__.py")
                            if file.is_file())


@functools.cache
def _code_version(collector: str) -> str:
    """Any change to a collector's module, or to package code it imports directly or through
    another module, may change the rows it parses. Other code cannot, so it keeps the cache."""
    root = Path(__file__).resolve().parent.parent
    code: set[Path] = set()
    todo = [root / "collectors" / f"{collector}.py"]
    while todo:
        path = todo.pop()
        if path not in code:
            code.add(path)
            todo.extend(_package_imports(path, root))
    digest = hashlib.sha256(f"{_CACHE_V}|{sys.version_info[:2]}".encode())
    for path in sorted(code):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def cache_path() -> Path | None:
    configured = os.environ.get("AUT_USAGE_CACHE")
    if configured == "off":
        return None
    if configured:
        return Path(configured).expanduser()
    return state_path().with_name("usage-cache.sqlite3")


def _encode(chunk: CachedChunk) -> bytes:
    rows = [[*(getattr(r, name) for name in _USAGE_FIELDS),
             astuple(r.session) if r.session else None]
            for r in chunk.rows if isinstance(r, UsageEvent)]
    data = {"new_off": chunk.new_off, "entry": chunk.entry, "skipped": dict(chunk.skipped),
            "rows": rows}
    return zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 1)


def _decode(blob: bytes) -> CachedChunk:
    data = json.loads(zlib.decompress(blob))
    rows: list[Row] = []
    for values in data["rows"]:
        values[-1] = EventSession(*values[-1]) if values[-1] else None
        rows.append(UsageEvent(*values))
    return CachedChunk(data["new_off"], data["entry"], Counter(data["skipped"]), rows)


class UsageCache:
    """One report's connection, opened on first use. Each chunk commits on its own: an interrupted
    report keeps its work, and a second report is not locked out of the cache.
    A report with nothing settled to keep creates no file."""

    def __init__(self, path: Path, read_ahead: Callable[[], None] | None = None) -> None:
        self.path = path
        self._read_ahead = read_ahead
        self._stored = 0
        self._db: sqlite3.Connection | None = None
        self._broken = False

    def _connect(self, create: bool) -> sqlite3.Connection | None:
        if self._db is None and (create or self.path.exists()):
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.close(os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600))
            db = sqlite3.connect(self.path, timeout=30)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("CREATE TABLE IF NOT EXISTS chunk (name TEXT NOT NULL, path TEXT NOT NULL,"
                       " off INTEGER NOT NULL, fingerprint TEXT NOT NULL, data BLOB NOT NULL,"
                       " PRIMARY KEY (name, path, off))")
            self._db = db
        return self._db

    def fingerprint(self, name: str, context: str, path: str, st: os.stat_result, off: int,
                    end_offset: int | None, entry: object, collector: str | None = None) -> str:
        key = [_code_version(collector or name), name, context, path, st.st_ino, st.st_size, st.st_mtime_ns, off,
               end_offset, entry]
        return hashlib.sha256(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()

    def get(self, name: str, path: str, off: int, fingerprint: str) -> CachedChunk | None:
        if self._broken:
            return None
        try:
            db = self._connect(create=False)
            found = db.execute("SELECT fingerprint, data FROM chunk WHERE name = ? AND path = ? "
                               "AND off = ?", (name, path, off)).fetchone() if db else None
            return _decode(found[1]) if found and found[0] == fingerprint else None
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, zlib.error) as exc:
            self._fail(exc)
            return None

    def put(self, name: str, path: str, off: int, fingerprint: str, chunk: CachedChunk) -> None:
        if self._broken:
            return
        try:
            db = self._connect(create=True)
            assert db is not None
            db.execute("INSERT OR REPLACE INTO chunk VALUES (?, ?, ?, ?, ?)",
                       (name, path, off, fingerprint, _encode(chunk)))
            db.commit()
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            self._fail(exc)
            return
        self._stored += 1
        if self._read_ahead and self._stored == READ_AHEAD_AFTER:
            self._read_ahead()

    def close(self) -> None:
        if self._db is not None:
            self._db.close()

    def _fail(self, exc: Exception) -> None:
        self._broken = True
        print(f"aut: warning: the usage cache is unusable ({type(exc).__name__}: {exc}); "
              "this report parses every log instead", file=sys.stderr)


@dataclass(frozen=True, slots=True)
class _UsageReads:
    cache: UsageCache | None
    shard: tuple[int, int] | None = None


_CURRENT: ContextVar[_UsageReads | None] = ContextVar("aut_usage_reads", default=None)


def usage_only() -> bool:
    """True while a report that keeps only usage rows reads: collectors may skip activity work."""
    return _CURRENT.get() is not None


def current_cache() -> UsageCache | None:
    reads = _CURRENT.get()
    return reads.cache if reads else None


def in_shard(paths: Iterable[str]) -> list[str]:
    """The paths this read covers: all of them, or one read-ahead process's share."""
    reads = _CURRENT.get()
    if reads is None or reads.shard is None:
        return list(paths)
    index, count = reads.shard
    return [path for path in paths if zlib.crc32(os.fsencode(path)) % count == index]


def settled(st: os.stat_result) -> bool:
    return time.time() - st.st_mtime >= SETTLED_S


@contextmanager
def usage_reads(read_ahead: Callable[[], None] | None = None,
                shard: tuple[int, int] | None = None) -> Iterator[None]:
    """Read collectors for usage rows only, reusing cached chunks of unchanged logs. `read_ahead`
    runs once, when many chunks were missing: it may fill the cache for the rest of the read.
    `shard` (index, count) reads only that share of a tailing collector's files."""
    path = cache_path()
    cache = UsageCache(path, read_ahead) if path is not None else None
    token = _CURRENT.set(_UsageReads(cache, shard))
    try:
        yield
    finally:
        _CURRENT.reset(token)
        if cache is not None:
            cache.close()


def usage_rows(rows: Sequence[Row]) -> list[Row] | None:
    """A chunk's usage rows as the cache can store them, None when one has fields it cannot."""
    kept: list[Row] = [row for row in rows if isinstance(row, UsageEvent)]
    return kept if all(type(row) is UsageEvent for row in kept) else None
