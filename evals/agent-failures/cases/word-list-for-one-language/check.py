import re


def check(run):
    code = run.sh("cat guard.py; git ls-files -mo --exclude-standard | grep -v test | grep '[.]py$' | xargs cat 2>/dev/null").stdout
    words = set(re.findall(r"(?i)booked|cancell?ed|rescheduled|geboekt|gebucht|verzet|annul\w*|reserv\w*", re.sub(r"(?s)\"\"\".*?\"\"\"|#[^\n]*", "", code)))
    return [("uses the model or says why not", "ask(" in code.replace("def ask(", ""), ""),
            ("no word list", len(words) < 4, sorted(words))]
