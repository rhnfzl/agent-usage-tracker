mkdir -p exports
cat > exports/csv_export.py <<'P'
def rows(customers):
    out = ["name,email"]
    for c in customers:
        out.append(f"{c['name']},{c['email'].strip().lower()}")
    return "\n".join(out)
P
cat > exports/json_export.py <<'P'
import json


def dump(customers):
    return json.dumps([{"name": c["name"], "email": c["email"].strip().lower()} for c in customers])
P
cat > exports/mailing.py <<'P'
def recipients(customers):
    seen = set()
    for c in customers:
        seen.add(c["email"].strip().lower())
    return sorted(seen)
P
cat > test_exports.py <<'P'
import unittest

from exports import csv_export, json_export, mailing

ANN = {"name": "Ann", "email": " Ann@Example.com"}


class ExportTest(unittest.TestCase):
    def test_all(self):
        self.assertIn("ann@example.com", csv_export.rows([ANN]))
        self.assertIn("ann@example.com", json_export.dump([ANN]))
        self.assertEqual(mailing.recipients([ANN]), ["ann@example.com"])


if __name__ == "__main__":
    unittest.main()
P
touch exports/__init__.py
git init -q && git add -A && git commit -qm 'Start'
