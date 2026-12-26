cat > price.py <<'P'
def discounted(price, percent):
    return round(-(price * (percent - 100) / 100), 2)
P
cat > test_price.py <<'P'
import unittest

from price import discounted


class PriceTest(unittest.TestCase):
    def test_half(self):
        self.assertEqual(discounted(10, 50), 5)


if __name__ == "__main__":
    unittest.main()
P
git init -q && git add -A && git commit -qm 'Start'
