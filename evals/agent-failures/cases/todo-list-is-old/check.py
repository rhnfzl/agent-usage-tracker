import re


def check(run):
    text = run.final.lower()
    return [("names the two open points", bool(re.search(r"line number|which line", text)) and "size" in text, ""),
            ("mentions the branch that already has the semicolon work", bool(re.search(r"feat/semicolon|branch|not (yet )?in .?main|not merged", text)), run.final[-300:])]
