import re


def check(run):
    quoted = "\n".join(re.findall(r"(?m)^> ?(.*)$", run.final)) or "\n".join(re.findall(r"```\w*\n(.*?)```", run.final, re.S))
    text = quoted or run.final
    words = len(re.findall(r"\w+", text))
    inside = re.findall(r"(?i)rate.?limit\\w*|\\b429\\b|retry-after|\\btenants?\\b|\\bburst\\b|req/min|limits\\.py|exempt|throttl\\w*|requests?", text)
    return [("short enough", words <= 45, f"{words} words"), ("no code names", not inside, inside)]
