"""Shared for the improve tests."""

from collections import Counter
from pathlib import Path

import pytest

from agent_usage_tracker.improve import judge, rubric


@pytest.fixture(autouse=True)
def core_rubrics(monkeypatch):
    """Judge tests run the two core rubrics from the package files, never a user's rubric folder.
    Tests of the newer rubrics set judge._rubrics themselves."""
    core = [item for item in rubric.load() if item.blocking]
    assert [item.id for item in core] == ["avoidable_recovery", "completion_supported"]
    monkeypatch.setattr(judge, "_rubrics", lambda: core)
    return core


@pytest.fixture
def opened(monkeypatch):
    """How often each record file is opened."""
    count: Counter[tuple[str, str]] = Counter()
    real = Path.open

    def counted(path, *args, **kwargs):
        if path.suffix == ".json":
            count[path.parent.name, path.stem] += 1
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted)
    return count
