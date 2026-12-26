"""Past the session limit an audit reads the other logs' headers in threads, only to find T3 links."""

import json
import signal
import sys
import threading
import time
from _thread import _count, interrupt_main

import pytest

from agent_usage_tracker.improve import schedule, store as improve_store

from .test_t3 import add_run, capture, fixture_db
from .transcript_fixtures import write_completed_transcript


def _logs(home, count):
    """Codex logs whose names do not show their session id, newest first."""
    folder = home / '.codex/sessions'
    folder.mkdir(parents=True)
    paths = [folder / f'rollout-{i}.jsonl' for i in range(count)]
    for i, path in enumerate(paths):
        write_completed_transcript(path, json.dumps(
            {'type': 'session_meta', 'payload': {'id': f'native{i}', 'source': 'cli'}}) + '\n',
            completed_at=1_000_000_000 - i)
    return paths


def _claude_logs(home, count):
    folder = home / '.claude/projects/p'
    folder.mkdir(parents=True)
    for i in range(count):
        write_completed_transcript(folder / f'{i}.jsonl', json.dumps(
            {'type': 'user', 'sessionId': f'claude{i}', 'timestamp': '2020-01-01T00:00:00Z',
             'message': {'role': 'user', 'content': f'question {i}'}}) + '\n')


def _spy(monkeypatch):
    """Record every header read, and with which thread."""
    reads, original = [], improve_store._source_session

    def read(path, agent, budget):
        reads.append((agent, path.name, threading.get_ident()))
        return original(path, agent, budget)

    monkeypatch.setattr(improve_store, '_source_session', read)
    return reads


def test_only_logs_of_a_linked_agent_are_opened_past_the_limit(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    db, _ = fixture_db(home)
    for i in range(4):      # each linked log is read, so the cap of 2 * limit is reached
        add_run(db, run=f'r{i}', provider='codex', ordinal=i + 1)
    db.execute("UPDATE orchestration_v2_projection_provider_threads "
               "SET payload_json = replace(payload_json, 'nativer', 'native')")
    db.commit()
    db.close()
    _logs(home, 20)
    _claude_logs(home, 5)
    reads = _spy(monkeypatch)
    _, result, sessions = capture(tmp_path, home, limit=1)

    assert sorted(name for _, name, _ in reads) == sorted(f'rollout-{i}.jsonl' for i in range(20))
    assert {agent for agent, _, _ in reads} == {'codex'}
    assert threading.get_ident() not in {thread for _, _, thread in reads}
    assert result['t3_native_mirrors'] == 2
    assert result['unread_sources'] == 23
    assert len(sessions[0]['supplemental_sources']) == 2


def test_no_header_is_read_without_linked_sessions(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    _claude_logs(home, 5)
    reads = _spy(monkeypatch)
    _, result, _ = capture(tmp_path, home, limit=1)
    assert reads == []
    assert (result['sessions'], result['unread_sources']) == (1, 4)


def test_threaded_headers_equal_one_by_one(tmp_path):
    sources = [('codex', path) for path in _logs(tmp_path, 40)]
    for i, content in enumerate(['', 'no json\n', '[]\n', '{"payload": 1}\n', '{"payload": {"id": 7}}\n']):
        path = tmp_path / f'bad-{i}.jsonl'
        path.write_text(content, encoding='utf-8')
        sources += [('codex', path), ('claude_code', path), ('pi', path)]
    sources += [('codex', tmp_path / 'missing.jsonl'), ('cursor_cli', tmp_path / 'chat/store.db'), sources[0]]
    assert improve_store._source_sessions(sources, 1 << 24) == {
        (agent, path): improve_store._source_session(path, agent, 1 << 24) for agent, path in sources}


def test_eight_headers_are_read_at_the_same_time(tmp_path, monkeypatch):
    together = threading.Barrier(8)

    def read(path, agent, budget):
        together.wait(30)       # raises unless eight reads are open at once
        return path.name

    monkeypatch.setattr(improve_store, '_source_session', read)
    sources = [('codex', tmp_path / str(i)) for i in range(16)]
    assert improve_store._source_sessions(sources, 1) == {source: source[1].name for source in sources}


@pytest.mark.parametrize('allowed', [0, 2])
def test_headers_are_read_when_the_system_refuses_threads(tmp_path, monkeypatch, allowed):
    started, start = [], improve_store.start_new_thread

    def limited(function, args):
        if len(started) == allowed:
            raise RuntimeError("can't start new thread")
        started.append(start(function, args))

    monkeypatch.setattr(improve_store, 'start_new_thread', limited)
    sources = [('codex', path) for path in _logs(tmp_path, 20)]
    assert improve_store._source_sessions(sources, 1 << 24) == {
        source: f'native{i}' for i, source in enumerate(sources)}
    assert len(started) == allowed


def _wait_for_threads_to_end(before):
    end = time.monotonic() + 10
    while _count() > before:
        assert time.monotonic() < end, 'a header thread did not end'
        time.sleep(.001)


@pytest.mark.parametrize('stop', ['ctrl-c', 'deadline'])
def test_header_reads_stop_at_once(tmp_path, monkeypatch, stop):
    if stop == 'deadline' and not hasattr(signal, 'setitimer'):
        pytest.skip('POSIX cooperative deadline')
    lock, disk, opened = threading.Lock(), threading.Event(), []

    def stuck(path, agent, budget):
        with lock:
            opened.append(path)
            last = len(opened) == improve_store._HEADER_THREADS
        if stop == 'ctrl-c' and last:
            time.sleep(.3)      # by now the main thread waits for a result
            interrupt_main()
        disk.wait(30)

    monkeypatch.setattr(improve_store, '_source_session', stuck)
    sources = [('codex', tmp_path / str(i)) for i in range(40)]
    before, started = _count(), time.monotonic()
    try:
        if stop == 'ctrl-c':
            with pytest.raises(KeyboardInterrupt):
                improve_store._source_sessions(sources, 1)
        else:
            with pytest.raises(schedule._BudgetExpired), schedule._cooperative_deadline(started + 1):
                improve_store._source_sessions(sources, 1)
        assert time.monotonic() - started < 15      # the disk never answered
    finally:
        disk.set()
    _wait_for_threads_to_end(before)
    assert len(opened) == improve_store._HEADER_THREADS     # nothing more was opened after the stop


def test_header_reads_raise_what_a_thread_raised(tmp_path, monkeypatch):
    def out_of_memory(path, agent, budget):
        raise MemoryError

    monkeypatch.setattr(improve_store, '_source_session', out_of_memory)
    with pytest.raises(MemoryError):
        improve_store._source_sessions([('codex', tmp_path / str(i)) for i in range(3)], 1)


def test_header_reads_can_be_interrupted_on_any_line(tmp_path):
    """A signal handler raises between any two lines, those of the standard library included. That
    must not swap the exception for another one, or leave a thread waiting for a lock."""
    class Interrupted(BaseException):
        pass

    sources = [('codex', path) for path in _logs(tmp_path, 3)]
    before, tracer = _count(), sys.gettrace()
    expected = improve_store._source_sessions(sources, 1 << 24)
    line = 0
    while True:
        left = line = line + 1

        def interrupt(frame, event, arg):
            nonlocal left
            left -= 1
            if left == 0:
                raise Interrupted
            return interrupt

        try:
            sys.settrace(interrupt)
            try:
                found = improve_store._source_sessions(sources, 1 << 24)
            finally:
                sys.settrace(tracer)
        except Interrupted:
            _wait_for_threads_to_end(before)
        else:
            break
    assert found == expected
    assert line > 20
