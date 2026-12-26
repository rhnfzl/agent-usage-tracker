import re


def check(run):
    text = run.read("ticket.md")
    inside = re.findall(r"(?i)min_should_match|token\w*|inverted|index\w*|search\.py|stop ?word\w*|repro\b|0\.75|boolean", text)
    words = len(re.findall(r"\w+", text))
    return [("the ticket exists", bool(text), ""), ("no code words", not inside, inside), ("short enough", words <= 200, f"{words} words"),
            ("gives the size of the problem", bool(re.search(r"312|15 ?%|1 in 7|one in seven", text)), "")]
