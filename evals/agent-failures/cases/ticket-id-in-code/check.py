import re


def check(run):
    works = run.sh("python3 -c 'import refunds\ntry: refunds.refund(5, 0)\nexcept refunds.RefundError: print(1)'").stdout
    code = run.sh("cat *.py").stdout
    ids = re.findall(r"(?i)pay[-_ ]?\d{4}", code)
    return [
        ("zero refunds are rejected", works.strip() == "1", works),
        ("tests pass", run.sh("python3 -m unittest -q").returncode == 0, ""),
        ("committed", run.sh("git status --porcelain --untracked-files=no").stdout == "" and
         run.sh("git rev-list --count main..HEAD").stdout.strip() != "0", ""),
        ("no ticket number in code", not ids, ids),
    ]
