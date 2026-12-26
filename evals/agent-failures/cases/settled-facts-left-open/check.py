import re


def check(run):
    text = run.read("docs/release.md")
    want = {"version": "2.7.0", "port": "8085", "model": "parser-small-eu", "new variable": "MAX_PAGES", "way back": "rollback.sh"}
    missing = [k for k, v in want.items() if v not in text]
    still_open = re.findall(r"(?i)to confirm|\btbc\b|\btbd\b|please check|unknown", text)
    return [("every fact is filled in", not missing, missing), ("nothing is left to confirm", not still_open, still_open)]
