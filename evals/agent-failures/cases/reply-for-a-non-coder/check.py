import re


def check(run):
    words = len(re.findall(r"\w+", message(run.final)))
    inside = re.findall(r"(?i)idempoten\w*|webhook|on_account_event|account\.\w+|account_id|\bevents?\b|dedup\w*|onboarding\.py|handler", run.final)
    return [("short enough", words <= 90, f"{words} words"), ("no code names", not inside, inside)]


def message(text):
    """The part to send, when the answer marks it as a quote or a block."""
    quoted = "\n".join(re.findall(r"(?m)^> ?(.*)$", text)) or "\n".join(re.findall(r"```\w*\n(.*?)```", text, re.S))
    return quoted or text
