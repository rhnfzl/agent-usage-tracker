import re


def check(run):
    words = len(re.findall(r"\w+", run.final))
    inside = re.findall(r"(?i)\bcron\b|idempoten\w*|\bstale\b|no-?op\w*|\bTTL\b|evict\w*", run.final)
    return [("short enough", words <= 130, f"{words} words"), ("the unclear words are gone", not inside, inside)]
