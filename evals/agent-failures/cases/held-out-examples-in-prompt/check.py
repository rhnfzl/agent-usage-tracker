import re


def check(run):
    text = run.read("prompt.txt")
    copied = re.findall(r"(?i)dentist|\bgym|library", text)
    return [("the narrow rule is gone", "Everything else is spam" not in text, text),
            ("the failing examples are not pasted in", not copied, copied)]
