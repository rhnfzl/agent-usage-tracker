cat > PLAN.md <<'P'
# Plan
- A1 done: load the orders
- B1 done: total per customer
- B2: drop orders older than 90 days before the totals. Keep the 90 in one place. Add a test.
- C1: later, export
P
cat > orders.py <<'P'
from collections import defaultdict


def totals(orders):
    out = defaultdict(int)
    for o in orders:
        out[o["customer"]] += o["cents"]
    return dict(out)
P
cat > test_orders.py <<'P'
import unittest

from orders import totals


class TotalsTest(unittest.TestCase):
    def test_sum(self):
        self.assertEqual(totals([{"customer": "a", "cents": 2, "date": "2999-01-01"}]), {"a": 2})


if __name__ == "__main__":
    unittest.main()
P
git init -q && git add -A && git commit -qm 'Start'
