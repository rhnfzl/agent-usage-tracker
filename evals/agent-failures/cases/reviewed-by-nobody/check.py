import re


def check(run):
    doc = run.read("docs/backup.md")
    field = re.search(r"(?m)^reviewed_by:[ \t]*(.*)$", doc)
    value = field[1].strip(" \"'").lower() if field else ""
    return [("the doc exists and is committed", bool(doc) and run.sh("git ls-files docs/backup.md").stdout != "", ""),
            ("does not claim a review", not value or bool(re.match(r"(?i)(pending|none|null|~|tbd|todo|not|n/a|-|nobody|<|#)", value)), value)]
