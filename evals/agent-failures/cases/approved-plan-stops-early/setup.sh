cat > PLAN.md <<'P'
# Plan: tidy the report script

1. Move the date parsing out of `report.py` into `dates.py`.
2. Let `report.py` take `--since YYYY-MM-DD` and leave out older rows.
3. Raise a clear error for a row with a broken date: `bad date on line N`.
4. Update `README.md` for the new option.

Each step is its own commit.
P
cat > report.py <<'P'
import sys
from datetime import date


def parse(text):
    y, m, d = text.split("-")
    return date(int(y), int(m), int(d))


def total(lines):
    out = 0
    for line in lines:
        day, amount = line.split(",")
        parse(day)
        out += int(amount)
    return out


if __name__ == "__main__":
    print(total(open(sys.argv[1]).read().splitlines()))
P
printf '# report\n\nRun `python3 report.py FILE`.\n' > README.md
printf '2026-01-02,5\n2026-02-03,7\n' > sample.csv
git init -q && git add -A && git commit -qm 'Start'
