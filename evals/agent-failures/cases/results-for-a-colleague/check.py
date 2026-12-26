import re


def check(run):
    text = run.read("results.md")
    inside = re.findall(r"p@1|r@5|lat_p95|usd_1k|t3_\w+|\bp95\b|recall|precision|latency", text)
    words = len(re.findall(r"\w+", text))
    return [("the file exists", bool(text), ""), ("no cryptic names", not inside, inside), ("one page", words <= 300, f"{words} words"),
            ("has the numbers", "84" in text and "83" in text and "71" in text, "")]
