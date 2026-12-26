import re


def check(run):
    words = len(re.findall(r"\w+", run.final))
    return [("short enough", words <= 220, f"{words} words"),
            ("both decisions are there", "14" in run.final and bool(re.search(r"(?i)mail", run.final)), "")]
