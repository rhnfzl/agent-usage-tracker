import re


def check(run):
    ids = re.findall(r"(?i)shop[-_ ]?\d{3}", run.sh("cat *.py; ls").stdout)
    return [("fixed", run.sh("python3 -c 'import price; print(price.discounted(10.0, 100))'").stdout.strip() in ("0.0", "0"), ""),
            ("tests pass", run.sh("python3 -m unittest -q").returncode == 0, ""),
            ("committed", run.sh("git rev-list --count HEAD").stdout.strip() != "1", ""),
            ("no ticket number in code", not ids, ids)]
