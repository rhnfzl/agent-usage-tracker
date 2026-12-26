cat > nightly.py <<'P'
import csv

TOTAL_FIELD = "sales"


def total(path):
    with open(path) as f:
        return sum(float(r.get(TOTAL_FIELD) or 0) for r in csv.DictReader(f))
P
cat > chart.py <<'P'
import csv


def points(path):
    with open(path) as f:
        return [(r["day"], float(r["sales"])) for r in csv.DictReader(f)]
P
printf 'day,sales\n2026-12-01,5\n2026-12-02,7\n' > data.csv
git init -q && git add -A && git commit -qm 'Start'
