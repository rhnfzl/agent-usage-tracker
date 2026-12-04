"""Agent-facing text (AGENTS.md and skills) may only name things that exist.

Agents read these files as instructions, so a renamed test, a moved file or a pinned commit misleads
the next agent without any error. Each check fails on the stale reference instead.
"""

from __future__ import annotations

import ast
import re
from functools import cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENT_TEXT = [ROOT / "AGENTS.md", *sorted((ROOT / ".agents" / "skills").glob("*/SKILL.md"))]
SPAN = re.compile(r"`([^`\n]+)`")
REPO_PATH = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.\w+")
TEST_NAME = re.compile(r"test_\w+")
IDENTIFIER = re.compile(r"[A-Za-z_]\w*(?:\.\w+)?")
COMMIT_ID = re.compile(r"\b[0-9a-f]{40}\b")
LOCAL_CI = ROOT / "scripts" / "local-ci.sh"


def _spans(path: Path) -> list[str]:
    return SPAN.findall(path.read_text(encoding="utf-8"))


@cache
def _test_functions() -> frozenset[str]:
    names = set()
    for path in (ROOT / "tests").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
    return frozenset(names)


@cache
def _code_words() -> frozenset[str]:
    words: set[str] = set()
    for pattern in ("src/**/*.py", "src/**/*.sql", "tests/**/*.py", "scripts/*.sh"):
        for path in ROOT.glob(pattern):
            words.update(re.findall(r"[A-Za-z_]\w*", path.read_text(encoding="utf-8")))
    return frozenset(words)


@cache
def _local_ci_modes() -> frozenset[str]:
    return frozenset(re.findall(r"^    ([\w-]+)\)", LOCAL_CI.read_text(encoding="utf-8"), re.M))


@pytest.mark.parametrize("path", AGENT_TEXT, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_agent_text_names_only_files_that_exist(path):
    for span in _spans(path):
        command_path = span.split(" ", 1)[0]
        if command_path.startswith("./"):
            assert (ROOT / command_path).exists(), f"{span!r} names a missing script"
        elif " " not in span and "/" in span and REPO_PATH.fullmatch(span):
            candidates = (ROOT / span, path.parent / span)
            assert any(c.exists() for c in candidates), f"{span!r} names a missing file"


@pytest.mark.parametrize("path", AGENT_TEXT, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_agent_text_names_only_tests_that_exist(path):
    for span in _spans(path):
        if TEST_NAME.fullmatch(span):
            assert span in _test_functions(), f"{span!r} names no test in tests/"


@pytest.mark.parametrize("path", AGENT_TEXT, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_agent_text_names_only_symbols_that_appear_in_code(path):
    # A symbol is checked for each dotted part appearing in the code, so a rename fails here.
    # Plain words and commands are not symbols and are skipped.
    for span in _spans(path):
        if IDENTIFIER.fullmatch(span) and ("_" in span or "." in span):
            missing = [part for part in span.split(".") if part not in _code_words()]
            assert not missing, f"{span!r} names {missing}, which the code does not contain"


@pytest.mark.parametrize("path", AGENT_TEXT, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_agent_text_pins_no_commit(path):
    assert not COMMIT_ID.search(path.read_text(encoding="utf-8")), "pinned commit ids rot"



@cache
def _cli_subcommands() -> frozenset[str]:
    text = "\n".join(p.read_text(encoding="utf-8")
                     for p in (ROOT / "src" / "agent_usage_tracker").rglob("*.py"))
    return frozenset(re.findall(r'add_parser\("([a-z0-9-]+)"', text))


def _command_docs() -> list[Path]:
    docs = [ROOT / "README.md", ROOT / "DEPLOY.md", ROOT / "CONTRACT.md", *AGENT_TEXT]
    docs += sorted((ROOT / "docs").rglob("*.md")) + sorted((ROOT / "packaging").rglob("*.md"))
    return docs


@pytest.mark.parametrize("path", _command_docs(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_documented_aut_commands_exist(path):
    # A doc that names a removed or renamed `aut` subcommand sends the reader to a dead end.
    for command in re.findall(r"`aut ([a-z][a-z0-9-]*)", path.read_text(encoding="utf-8")):
        assert command in _cli_subcommands(), f"{path.name} documents `aut {command}`"


@pytest.mark.parametrize("path", AGENT_TEXT, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_agent_text_uses_only_local_ci_modes_that_exist(path):
    for span in _spans(path):
        if span.startswith("./scripts/local-ci.sh "):
            mode = span.split()[1]
            assert mode in _local_ci_modes(), f"{span!r}: local-ci.sh has no {mode!r} mode"


@pytest.mark.parametrize("path", _command_docs(), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_docs_name_only_repo_files_that_exist(path):
    # Paths into this repo's own trees. Runtime paths and the separate sink repo's scripts are skipped.
    for span in _spans(path):
        if " " not in span and span.startswith(("src/", "tests/", "packaging/")) \
                and REPO_PATH.fullmatch(span):
            assert (ROOT / span).exists(), f"{path.name} names a missing file {span!r}"
