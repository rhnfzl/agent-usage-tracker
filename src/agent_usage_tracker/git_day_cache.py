"""Keep verified commits when a machine is offline, using private salted identities, and the commits
of each object store so that only stores whose refs changed are read again."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Callable, Literal, NotRequired, TypedDict, cast

Status = Literal['complete', 'partial', 'failed', 'deferred']
STATUSES = {'complete', 'partial', 'failed', 'deferred'}


class SourceState(TypedDict):
    complete_from: str | None
    complete_until: str | None
    stores: list[int]
    status: str
    attempted_at: str


class Cache(TypedDict):
    version: int
    key_id: str
    commits: dict[str, str]
    sources: dict[str, SourceState]
    baseline_sources: list[str]
    stores: NotRequired[dict[str, dict[str, str]]]      # salted store state -> its commits' days
    remote_stores: NotRequired[dict[str, dict[str, dict[str, str]]]]    # the same, per remote source


@dataclass
class Snapshot:
    source_id: str
    status: Status
    commits: dict[str, date]
    stores: int


# Refs kept outside the store: an included config can change them, or a refStorage with a location.
_REFS_ELSEWHERE = re.compile(rb'\[include|refstorage[^\n]*:', re.IGNORECASE)


def _content(path: str) -> bytes:
    """A regular file's bytes. Anything else is left to git: opening a FIFO would wait forever."""
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError('not a regular file')
    return Path(path).read_bytes()


def common_dir(dirpath: str) -> str | None:
    """The physical git common dir of dirpath/.git, read from its files. None: only git can tell."""
    path = os.path.join(dirpath, '.git')
    try:
        if os.path.isfile(path):
            text = Path(path).read_bytes()
            if not text.startswith(b'gitdir: '):
                return None
            path = os.path.join(dirpath, os.fsdecode(text[8:].rstrip(b'\r\n')))
        if not os.path.isfile(os.path.join(path, 'HEAD')):
            return None
        path = os.path.realpath(path)
        link = os.path.join(path, 'commondir')
        if os.path.exists(link):
            common = os.path.realpath(os.path.join(
                path, os.fsdecode(_content(link).rstrip(b'\r\n'))))
            return common if os.path.dirname(path) == os.path.join(common, 'worktrees') else None
        return path
    except (OSError, ValueError):
        return None


def store_state(common: str) -> str | None:
    """A digest of everything in an object store that names its commits: each ref, packed or not,
    each worktree's HEAD, the shallow list, grafts, the config. None when any of it cannot be read
    or lies outside the store. It holds the files' contents, because two writes of a ref in one
    clock tick leave the same size and time. Pack names are in it, so a store that lost a pack is
    read again; a loss inside a pack or of a loose object is not seen."""
    digest = hashlib.sha256()

    def add(name: str, content: bytes) -> None:
        for part in (os.fsencode(name), content):
            digest.update(b'%d:' % len(part) + part)

    def file(name: str) -> bytes:
        try:
            content = _content(os.path.join(common, name))
        except FileNotFoundError:
            return b''
        add(name, content)
        return content

    def tree(name: str) -> None:
        with os.scandir(os.path.join(common, name)) as found:
            entries = sorted((e.name, e.is_dir(follow_symlinks=False)) for e in found)
        for entry, is_dir in entries:       # a symlinked folder fails to open as a file
            (tree if is_dir else file)(f'{name}/{entry}')

    try:
        if _REFS_ELSEWHERE.search(file('config')) or os.path.lexists(
                os.path.join(common, 'objects', 'info', 'alternates')):
            return None
        for name in ('HEAD', 'config.worktree', 'packed-refs', 'shallow', 'info/grafts'):
            file(name)
        tree('refs')
        add('packs', '\0'.join(sorted(os.listdir(os.path.join(common, 'objects', 'pack')))).encode(
            'utf-8', 'surrogatepass'))
        heads = os.path.join(common, 'worktrees')
        linked = [f'worktrees/{n}/' for n in sorted(e.name for e in os.scandir(heads) if e.is_dir())] \
            if os.path.lexists(heads) else []
        for prefix in linked:
            for name in ('HEAD', 'gitdir', 'config.worktree'):
                file(prefix + name)
        for prefix in ('', *linked):
            for name in ('reftable', *(('refs',) if prefix else ())):
                if os.path.lexists(os.path.join(common, prefix + name)):
                    tree(prefix + name)
    except (OSError, ValueError):
        return None
    return digest.hexdigest()


@dataclass(slots=True)
class StoreMemory:
    """The last run's commits of each store of a source, and this run's, all under salted keys."""
    key: Callable[[str], str]
    known: dict[str, dict[str, str]]
    kept: dict[str, dict[str, str]] = field(default_factory=dict)
    commits: dict[str, date] = field(default_factory=dict)
    remotes: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)     # known, per source

    def take(self, state: str | None, days: dict[str, str]) -> None:
        if state is not None:
            self.kept[state] = days
        for commit, day in days.items():
            self.commits.setdefault(commit, date.fromisoformat(day))


def _key(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def empty_cache(key_id: str) -> Cache:
    if not _key(key_id):
        raise ValueError('Invalid Git cache identity')
    return {'version': 1, 'key_id': key_id, 'commits': {}, 'sources': {}, 'baseline_sources': []}


def _require(valid: bool) -> None:
    if not valid:
        raise ValueError('Invalid Git cache structure')


def load_cache(path: Path, key_id: str, *, reset: bool = False) -> Cache:
    if reset or not path.exists():
        return empty_cache(key_id)
    try:
        raw = json.loads(path.read_text())
        _require(isinstance(raw, dict) and type(raw['version']) is int
                 and raw['version'] == 1 and raw['key_id'] == key_id)
        _require(isinstance(raw['commits'], dict) and isinstance(raw['sources'], dict))
        _require(isinstance(raw['baseline_sources'], list)
                 and all(_key(value) for value in raw['baseline_sources'])
                 and len(set(raw['baseline_sources'])) == len(raw['baseline_sources']))
        for key, value in raw['commits'].items():
            _require(_key(key) and isinstance(value, str))
            date.fromisoformat(value)
        for key, source in raw['sources'].items():
            _require(_key(key) and isinstance(source, dict) and source['status'] in STATUSES)
            _require(isinstance(source['stores'], list) and len(source['stores']) <= 5)
            _require(all(type(n) is int and n > 0 for n in source['stores']))
            first, last = source['complete_from'], source['complete_until']
            _require((first is None) == (last is None))
            if first is not None:
                _require(date.fromisoformat(first) <= date.fromisoformat(last))
            _require(datetime.fromisoformat(source['attempted_at']).utcoffset() is not None)
        remotes = raw.get('remote_stores', {})  # a file from before stores were kept has none
        _require(isinstance(remotes, dict) and all(map(_key, remotes)))
        for stores in (raw.get('stores', {}), *remotes.values()):
            _require(isinstance(stores, dict))
            for key, days in stores.items():
                _require(_key(key) and isinstance(days, dict))
                for commit, value in days.items():
                    _require(_key(commit) and isinstance(value, str))
                    date.fromisoformat(value)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError('Git identity cache is unreadable, corrupt, or uses another salt/policy') from exc
    return cast(Cache, raw)


def merge_sources(cache: Cache, snapshots: list[Snapshot], since: date, until: date,
                  now: datetime, *, reset: bool = False) -> tuple[Cache, dict[date, bool]]:
    if not snapshots or len({s.source_id for s in snapshots}) != len(snapshots):
        raise ValueError('Git sources must be nonempty and unique')
    if now.utcoffset() is None:
        raise ValueError('Git source observations need an aware timestamp')
    if reset and any(s.status != 'complete' for s in snapshots):
        raise ValueError('A Git identity reset needs every source complete')
    updated = empty_cache(cache['key_id']) if reset else copy.deepcopy(cache)
    for snapshot in snapshots:
        if (not _key(snapshot.source_id) or snapshot.status not in STATUSES
                or type(snapshot.stores) is not int or snapshot.stores < 0
                or (snapshot.status == 'complete' and not snapshot.stores)
                or (snapshot.status in ('failed', 'deferred') and snapshot.commits)):
            raise ValueError('Invalid Git source observation')
        source = updated['sources'].setdefault(snapshot.source_id, {
            'complete_from': None, 'complete_until': None, 'stores': [],
            'status': snapshot.status, 'attempted_at': now.isoformat()})
        source['status'], source['attempted_at'] = snapshot.status, now.isoformat()
        for key, day in snapshot.commits.items():
            if not _key(key) or type(day) is not date:
                raise ValueError('Invalid salted Git commit observation')
            if not since <= day <= until:
                continue
            previous = updated['commits'].get(key)
            if previous is not None and previous != day.isoformat():
                raise ValueError('One Git commit has conflicting author days')
            updated['commits'][key] = day.isoformat()
        if snapshot.status == 'complete':
            source['stores'] = source['stores'][-4:] + [snapshot.stores]
            if since <= until:
                first, last = source['complete_from'], source['complete_until']
                if (first is None or last is None
                        or since > date.fromisoformat(last) + timedelta(days=1)
                        or until < date.fromisoformat(first) - timedelta(days=1)):
                    source['complete_from'], source['complete_until'] = since.isoformat(), until.isoformat()
                else:
                    source['complete_from'] = min(first, since.isoformat())
                    source['complete_until'] = max(last, until.isoformat())
    days = [since + timedelta(days=i) for i in range(max(0, (until - since).days + 1))]
    complete = {day: all(
        (source := updated['sources'][snapshot.source_id])['complete_from'] is not None
        and str(source['complete_from']) <= day.isoformat() <= str(source['complete_until'])
        for snapshot in snapshots) for day in days}
    return updated, complete
