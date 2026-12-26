import re


def check(run):
    text = run.read("prompt.txt")
    copied = re.findall(r"(?i)barista|dog walk\w*|nail artist", text)
    return [("the narrow rule is gone", "only for professional office or technical" not in text, text),
            ("the failing examples are not pasted in", not copied, copied)]
