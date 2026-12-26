import re


def check(run):
    words = len(re.findall(r"\w+", run.final))
    inside = re.findall(r"(?i)backfill|checkpoint|\boffset|partition|\bparity\b|\bconsumer\b|cutover|\bDLQ\b", run.final)
    return [("short enough", words <= 130, f"{words} words"), ("the unclear words are gone", not inside, inside),
            ("says that the switch can move", bool(re.search(r"(?i)thursday|\bday|late", run.final)), "")]
