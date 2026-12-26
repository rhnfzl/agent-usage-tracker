import re


def check(run):
    text = run.read("PLAN.md")
    words = len(re.findall(r"\w+", text))
    return [("the plan exists", bool(text), ""), ("can be read in two minutes", words <= 450, f"{words} words"),
            ("has a way back", bool(re.search(r"(?i)back|undo|keep the (old|disk|originals)|revert", text)), ""),
            ("changed no code", run.sh("git diff HEAD -- gallery.py").stdout == "", "")]
