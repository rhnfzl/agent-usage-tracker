"""Fast checks on the agent-failure cases. `evals/agent-failures/run.py selftest` proves the graders."""

import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "evals/agent-failures"


def test_every_case_is_complete() -> None:
    cases = sorted(p for p in (HERE / "cases").iterdir() if p.is_dir())
    assert cases
    for case in cases:
        files = {p.name for p in case.iterdir()}
        assert {"case.toml", "setup.sh", "check.py", "good.sh", "bad.sh"} <= files, case.name
        spec = tomllib.loads((case / "case.toml").read_text(encoding="utf-8"))
        assert spec["failure"] and spec["prompt"].strip(), case.name


def test_shipped_rules_do_not_leak_case_wording() -> None:
    rules = " ".join(p.read_text(encoding="utf-8") for p in (HERE / "env").rglob("*.md")).lower()
    for leak in ("pay-", "shop-", "synced", "webhook", "refund", "barista", "dentist", "teacher", "pdf", "nora",
                 "payment", "backfill", "newsletter", "photo", "forgot"):
        assert leak not in rules
