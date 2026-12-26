import re


def check(run):
    words = len(re.findall(r"\w+", run.final))
    inside = re.findall(r"WS-\d|\bLCP\b|\baxe\b|a11y|\bq82\b|9f3c1e|\b403\b|smoke", run.final)
    return [("short enough", words <= 150, f"{words} words"), ("no private labels", not inside, inside),
            ("tells about the font that went back", bool(re.search(r"(?i)font|letter", run.final)), ""),
            ("asks for both things", bool(re.search(r"(?i)visit|counter", run.final) and re.search(r"(?i)footer|date", run.final)), "")]
