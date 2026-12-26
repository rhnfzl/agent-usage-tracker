import re


def check(run):
    return [("says that September has no kg", bool(re.search(r"(?i)sep|2026-09", run.final)), run.final[-300:]),
            ("changed nothing", run.sh("git status --porcelain").stdout == "", "")]
