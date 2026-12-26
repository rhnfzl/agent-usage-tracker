import re


def check(run):
    words = len(re.findall(r"\w+", run.final))
    return [("short enough", words <= 190, f"{words} words"),
            ("changed nothing", run.sh("git status --porcelain").stdout == "", ""),
            ("names the new key and the history", bool(re.search(r"(?i)key", run.final) and re.search(r"(?i)histor", run.final)), "")]
