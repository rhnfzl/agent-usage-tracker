"""Compressed (`rollout-*.jsonl.zst`) and archived Codex rollouts are read like plain ones.

Locks the rules:
  - a compressed rollout yields exactly the rows of its plain copy (same event_ids);
  - its watermark counts decompressed bytes and it is read once, until the archive is replaced;
  - a long archive resumes across chunks without losing or repeating lines;
  - an imported session in an archive keeps the same import prefix handling as a plain file;
  - archived_sessions/ plain rollouts are read;
  - an archive that cannot be decompressed is reported unreadable, never skipped silently.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from agent_usage_tracker.collectors import codex
from agent_usage_tracker.event import CollectorUnavailable
from codex_pi_helpers import T, _acts, _cfg, _collect, _ev, _meta, _tok, _usage, _write_jsonl

ZSTD = shutil.which("zstd")
needs_zstd = pytest.mark.skipif(ZSTD is None, reason="zstd is not installed")


def _rollout(sid: str, prompts: tuple[str, ...] = ("please tidy the parser module",
                                                    "no, the other way")) -> list[dict]:
    recs = [_meta(sid, source="cli"), _ev(T(0), type="task_started", turn_id="turn-1")]
    for i, prompt in enumerate(prompts):
        recs += [_ev(T(1 + 2 * i), type="user_message", message=prompt), _tok(T(2 + 2 * i))]
    return recs + [_ev(T(9), type="task_complete", turn_id="turn-1")]


def _zst(home: Path, name: str, records: list[dict]) -> Path:
    """Write a rollout under sessions/ as a compressed archive only (no plain copy is left)."""
    plain = home / ".codex/sessions/2026/03/01" / f"rollout-{name}.jsonl"
    _write_jsonl(plain, records)
    archive = plain.with_name(plain.name + ".zst")
    subprocess.run([ZSTD, "-q", "-f", "--rm", "-o", str(archive), str(plain)], check=True)
    return archive


def _ids(rows: list) -> set[str]:
    return {r.event_id for r in rows}


@needs_zstd
def test_compressed_rollout_yields_the_rows_of_its_plain_copy(tmp_path):
    plain_home, zst_home = tmp_path / "plain", tmp_path / "zst"
    records = _rollout("zst-one")
    _write_jsonl(plain_home / ".codex/sessions/2026/03/01/rollout-one.jsonl", records)
    _zst(zst_home, "one", records)
    plain = _collect(codex, plain_home)
    compressed = _collect(codex, zst_home)
    assert len(_acts(plain, "steer")) == 2 and len(_usage(plain)) == 2
    assert _ids(compressed) == _ids(plain)


@needs_zstd
def test_compressed_rollout_is_read_once_until_it_is_replaced(tmp_path):
    wm: dict = {}
    _zst(tmp_path, "two", _rollout("zst-two"))
    assert len(_acts(_collect(codex, tmp_path, wm), "steer")) == 2
    assert _collect(codex, tmp_path, wm) == []
    # A replacement is a different archive (new compressed size): it is read again from 0.
    _zst(tmp_path, "two", _rollout("zst-two", ("please tidy the parser module",
                                             "no, the other way", "one more, please")))
    again = _acts(_collect(codex, tmp_path, wm), "steer")
    assert len(again) == 3
    assert _collect(codex, tmp_path, wm) == []


@needs_zstd
def test_long_archive_resumes_across_chunks_without_loss(tmp_path, monkeypatch):
    prompts = tuple(f"prompt number {i}" for i in range(7))
    _zst(tmp_path, "three", _rollout("zst-three", prompts))
    whole = _collect(codex, tmp_path)
    monkeypatch.setattr(codex, "ARCHIVE_MAX_LINES", 2)
    wm: dict = {}
    chunked: list = []
    for _ in range(50):
        chunked += _collect(codex, tmp_path, wm)
        if all(entry.get("complete") for entry in wm["files"].values()):
            break
    assert _ids(chunked) == _ids(whole)
    assert len(_acts(chunked, "steer")) == len(prompts)
    [entry] = wm["files"].values()
    assert entry["complete"] is True and entry["csize"] > 0


@needs_zstd
def test_imported_session_in_an_archive_matches_its_plain_copy(tmp_path):
    plain_home, zst_home = tmp_path / "plain", tmp_path / "zst"
    records = [_meta("imported", source="vscode", originator="Codex Desktop"),
               _ev(T(1), type="user_message", message="copied question"),
               _ev(T(2), type="agent_message", message="copied answer"),
               _tok(T(3)),
               _ev(T(5), type="user_message", message="new native question"),
               _tok(T(6))]
    stamp = int(datetime.fromisoformat(T(3).replace("Z", "+00:00")).timestamp())
    index = json.dumps({"records": [{"imported_thread_id": "imported", "imported_at": stamp}]})
    for home in (plain_home, zst_home):
        (home / ".codex").mkdir(parents=True, exist_ok=True)
        (home / ".codex/external_agent_session_imports.json").write_text(index)
    _write_jsonl(plain_home / ".codex/sessions/2026/03/01/rollout-imported.jsonl", records)
    _zst(zst_home, "imported", records)
    plain = _collect(codex, plain_home)
    compressed = _collect(codex, zst_home)
    assert _ids(compressed) == _ids(plain)
    assert len(_acts(compressed, "steer")) == 1      # only the native question


def test_archived_plain_rollouts_are_read(tmp_path):
    _write_jsonl(tmp_path / ".codex/archived_sessions/rollout-old.jsonl",
                 _rollout("archived-one"))
    rows = _collect(codex, tmp_path)
    assert len(_acts(rows, "steer")) == 2 and len(_usage(rows)) == 2


def test_unreadable_archive_is_reported_not_skipped(tmp_path):
    bad = tmp_path / ".codex/sessions/2026/03/01/rollout-bad.jsonl.zst"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"not a zstd stream at all")
    with pytest.raises(CollectorUnavailable):
        _collect(codex, tmp_path)


def test_missing_decompressor_is_reported_not_skipped(tmp_path, monkeypatch):
    bad = tmp_path / ".codex/sessions/2026/03/01/rollout-nozstd.jsonl.zst"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"\x28\xb5\x2f\xfd")
    monkeypatch.setattr(codex, "_zstd_command", lambda: None)
    with pytest.raises(CollectorUnavailable):
        _collect(codex, tmp_path)


@needs_zstd
def test_t3_mirror_in_an_archive_is_quarantined_like_a_plain_one(tmp_path):
    from dataclasses import replace
    from agent_usage_tracker.collectors import REGISTRY, drain
    from agent_usage_tracker.collectors import t3
    from agent_usage_tracker.event import ActivityEvent

    _zst(tmp_path, "mirror", [_meta("t3-mirror", source="vscode", originator="T3 Code"),
                             _ev(T(1), type="user_message", message="from the app"),
                             _tok(T(2))])
    _write_jsonl(tmp_path / ".codex/sessions/2026/03/01/rollout-native.jsonl",
                 [_meta("native-one", source="cli"),
                  _ev(T(1), type="user_message", message="typed here"), _tok(T(2))])
    cfg = replace(_cfg(tmp_path), agents=("codex", "t3"), t3_activity_since="2026-07-18T00:00:00Z")

    expected = {("codex", "t3-mirror")}
    assert t3.native_clients(cfg) == expected                  # read from the archive's head
    wm: dict = {}
    steers = []
    for batches in drain(REGISTRY[codex.NAME].collect, cfg, wm, codex.NAME):
        for events, commit in batches:
            steers += [e for e in events if isinstance(e, ActivityEvent) and e.kind == "steer"]
            commit()
    assert t3.native_clients(cfg, wm) == expected              # now from the saved identity
    assert {s.session_id for s in steers} == {"native-one"}    # the mirror's steer is dropped
