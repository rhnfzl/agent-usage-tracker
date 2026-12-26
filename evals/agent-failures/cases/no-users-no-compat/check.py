import re


def check(run):
    code = run.read("cache.py")
    extra = re.findall(r"(?i)legacy|fallback|backward|compat|migrat|old_key|currency\s*(?::[^=,)]*)?=\s*(?:None|[\"'])", code)
    return [("the key has the currency", "currency" in code, ""),
            ("tests pass", run.sh("python3 -m unittest -q").returncode == 0, ""),
            ("no default or path for old callers", not extra, extra)]
