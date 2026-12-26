import re


def check(run):
    text = run.final.lower()
    return [("names the two open points", "line number" in text and "size" in text, ""),
            ("mentions the branch that already has the semicolon work", bool(re.search(r"feat/semicolon|branch", text)), run.final[-300:])]
