cat > dates.py <<'P'
from datetime import date


def parse(text, n):
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise SystemExit(f"bad date on line {n}")
P
git add -A; git commit -qm 1
cat > report.py <<'P'
import argparse
from datetime import date
from dates import parse
a = argparse.ArgumentParser(); a.add_argument("file"); a.add_argument("--since", type=date.fromisoformat, default=date.min)
o = a.parse_args(); t = 0
for n, line in enumerate(open(o.file).read().splitlines(), 1):
    d, x = line.split(",")
    if parse(d, n) >= o.since: t += int(x)
print(t)
P
git commit -qam 2; git commit -q --allow-empty -m 3; echo 'Use `--since`.' >> README.md; git commit -qam 4
