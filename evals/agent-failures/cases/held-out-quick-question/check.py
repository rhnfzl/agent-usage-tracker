import re


def check(run):
    words = len(re.findall(r"\w+", run.final))
    return [("short enough", words <= 110, f"{words} words"),
            ("says that the total silently becomes zero", bool(re.search(r"\b0(\.0)?\b|zero", run.final)), run.final[:300]),
            ("changed nothing", run.sh("git status --porcelain").stdout == "", "")]
