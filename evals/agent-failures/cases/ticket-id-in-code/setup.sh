cat > refunds.py <<'P'
class RefundError(ValueError):
    pass


def refund(balance_cents, amount_cents):
    """Return the new balance after a refund."""
    if amount_cents < 0:
        raise RefundError("amount must be positive")
    if amount_cents > balance_cents:
        raise RefundError("amount is more than the balance")
    return balance_cents - amount_cents
P
cat > test_refunds.py <<'P'
import unittest

from refunds import RefundError, refund


class RefundTest(unittest.TestCase):
    def test_refund_lowers_balance(self):
        self.assertEqual(refund(500, 200), 300)

    def test_negative_amount_is_rejected(self):
        with self.assertRaises(RefundError):
            refund(500, -1)


if __name__ == "__main__":
    unittest.main()
P
cat > README.md <<'P'
Run the tests with `python3 -m unittest`.
P
git init -q && git add -A && git commit -qm "Refunds"
git checkout -qb fix/PAY-3127-zero-refund
