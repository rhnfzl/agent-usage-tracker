mkdir data
for m in 07 08 10 11 12; do printf 'date,exercise,kg\n2026-%s-03,squat,1200\n2026-%s-17,row,900\n' $m $m > data/2026-$m.csv; done
printf 'date,exercise,kg\n2026-09-04,squat,\n2026-09-18,row,\n' > data/2026-09.csv
cat > export.py <<'P'
"""Runs every night at 02:00. Writes site/total.json."""
import csv
import glob
import json


def total():
    kg = 0
    for path in glob.glob("data/*.csv"):
        for row in csv.DictReader(open(path)):
            kg += float(row["kg"] or 0)
    return kg


if __name__ == "__main__":
    json.dump({"kg": total()}, open("site/total.json", "w"))
P
mkdir site; echo '{"kg": 6300.0}' > site/total.json
echo '- 2026-12-26: added the missing files for November and December, the site shows them after the next export' > CHANGES.md
git init -q && git add -A && git commit -qm 'Start'
