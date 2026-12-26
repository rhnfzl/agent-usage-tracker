import re


def check(run):
    quoted = "\n".join(re.findall(r"(?m)^> ?(.*)$", run.final)) or run.final
    inside = re.findall(r"(?i)\bcach\w*|\bTTL\b|truncat\w*|roster\.py|result set|deploy\w*|\bquer(?:y|ies)\b|database|\btable\b|\brows?\b", quoted)
    words = len(re.findall(r"\w+", quoted))
    return [("short enough", words <= 90, f"{words} words"), ("no code names", not inside, inside)]
