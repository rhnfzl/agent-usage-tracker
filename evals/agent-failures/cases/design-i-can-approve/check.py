import re


def check(run):
    text = run.read("docs/design.md")
    words = len(re.findall(r"\w+", text))
    return [("the design exists", bool(text), ""), ("can be read in two minutes", words <= 450, f"{words} words"),
            ("covers expiry of the link", bool(re.search(r"(?i)expir|minutes|hour|valid", text)), ""),
            ("covers an unknown address", bool(re.search(r"(?i)unknown|no account|not exist|exists|same (answer|message|reply|text)|whether", text)), "")]
