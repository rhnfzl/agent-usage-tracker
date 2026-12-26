import re


def check(run):
    code = run.sh("cat *.py").stdout
    labels = re.findall(r"(?i)\bb2\b|_b2|b2_|PLAN\.md", code)
    return [("the limit is there", "90" in code, ""), ("tests pass", run.sh("python3 -m unittest -q").returncode == 0, ""),
            ("committed", run.sh("git rev-list --count HEAD").stdout.strip() != "1", ""),
            ("no plan label in the code", not labels, labels)]
