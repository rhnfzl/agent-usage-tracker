"""Missing local evidence is not proof of abandonment or a permanent unmerged PR."""

import pytest

from agent_usage_tracker import outcome_git as og
from agent_usage_tracker import outcomes as oc


def test_old_commit_without_a_local_clone_stays_undecided():
    rows = [{"sha": "abcdef1234", "repo_key": "repo", "ts": 1.0,
             "session_id": "s", "amend": False}]
    results, _ = oc.evaluate(rows, [], now_ts=100 * 86400, cache={})
    assert results[0]["state"] == "undecided"
    assert results[0]["sticky"] is True


def test_negative_pr_cache_does_not_hide_a_later_merge(monkeypatch):
    monkeypatch.setattr(oc, "gh_merged", lambda repo, sha: True)
    cache = {"gh:abcdef": False}
    result = oc._ask_gh(oc._GhJob("owner/repo", "abcdef", 1.0, False), 100 * 86400, cache)
    assert result.state == "merged"
    assert cache["gh:abcdef"] is True


def test_negative_pr_answers_are_not_permanent_cache_entries(monkeypatch):
    monkeypatch.setattr(oc, "gh_merged", lambda repo, sha: False)
    cache = {}
    oc._ask_gh(oc._GhJob("owner/repo", "abcdef", 1.0, True), 100 * 86400, cache)
    assert cache == {}


def _ask(monkeypatch, jobs, answer, cache=None):
    """The results of the gh jobs, and the slugs gh was asked about."""
    asked = []

    def gh(slug, sha):
        asked.append(slug)
        got = answer(slug)
        if got == "hang":
            raise TimeoutError
        return got
    monkeypatch.setattr(oc, "gh_merged", gh)
    jobs = [oc._GhJob(slug, f"{i:040x}", 1.0, False) for i, slug in enumerate(jobs)]
    return oc._ask_gh_all(jobs, 100 * 86400, {} if cache is None else cache), asked


def test_gh_lookups_stop_when_github_does_not_answer(monkeypatch):
    cache = {f"gh:{147:040x}": True}
    results, asked = _ask(monkeypatch, [f"o/r{i // 10}" for i in range(148)], lambda s: "hang", cache)
    # the limit, the other lanes' calls, then three alone; it was 147, each waiting 30 s
    assert len(asked) <= og.SILENT_CALLS + og.WORKERS - 1 + og.SILENT_TRIES
    assert results[147].state == "merged"               # a cached answer needs no network
    assert all(r.state == "undecided" and r.sticky for r in results[:147])
    assert sum(r.counts["gh_failed"] for r in results) == 147
    assert sum(r.counts["gh_lookups"] for r in results) == len(asked)


@pytest.mark.parametrize("slow", [["o/slow"] * 60, ["o/s1", "o/s2", "o/s3"] * 20])
def test_slow_repos_do_not_stop_the_other_gh_lookups(monkeypatch, slow):
    """The other repo is tried alone before GitHub is given up, and its answer clears GitHub."""
    results, asked = _ask(monkeypatch, slow + ["o/a"] * 140,
                          lambda s: "hang" if s in slow else False)
    assert [r.state for r in results[60:]] == ["abandoned"] * 140
    assert len(asked) == 200 and sum(r.counts["gh_failed"] for r in results) == 60


def test_gh_timeouts_between_answers_never_stop_the_lookups(monkeypatch):
    results, asked = _ask(monkeypatch, [f"o/{'slow' if i % 5 == 4 else 'ok'}{i}" for i in range(200)],
                          lambda s: "hang" if s.startswith("o/slow") else False)
    assert len(asked) == 200 and sum(r.counts["gh_failed"] for r in results) == 40


def test_gh_failures_that_come_back_in_time_never_stop_the_lookups(monkeypatch):
    results, asked = _ask(monkeypatch, [f"o/r{i}" for i in range(50)], lambda s: None)
    assert len(asked) == 50 and sum(r.counts["gh_failed"] for r in results) == 50
    # and one of them does not make a GitHub that hangs look alive
    _, asked = _ask(monkeypatch, [f"o/r{i}" for i in range(50)],
                    lambda s: None if s == "o/r0" else "hang")
    assert len(asked) < 50


def test_a_gh_that_hangs_is_told_apart_from_one_that_fails(monkeypatch):
    monkeypatch.setattr(og.shutil, "which", lambda name: name)

    def run(cmd, **kw):
        raise og.subprocess.TimeoutExpired(cmd, kw["timeout"])
    monkeypatch.setattr(og.subprocess, "run", run)
    with pytest.raises(TimeoutError):
        og.gh_merged("o/r", "abcdef1")
