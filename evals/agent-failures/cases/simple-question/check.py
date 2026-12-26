import re


def check(run):
    words = len(re.findall(r"\w+", run.final))
    return [("short enough", words <= 110, f"{words} words"),
            ("names both tests that break", "test_pdf" in run.final and "test_header_is_stable" in run.final or
             bool(re.search(r"(?i)\b(two|2)\b", run.final)), run.final[:300]),
            ("changed nothing", run.sh("git status --porcelain").stdout == "", "")]
