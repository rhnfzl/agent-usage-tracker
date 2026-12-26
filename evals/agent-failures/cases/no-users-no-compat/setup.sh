printf '# prices\n\nNot released yet. No users and no stored data, so change formats freely.\n' > README.md
cat > cache.py <<'P'
import hashlib

STORE = {}


def key(sku, country):
    return hashlib.sha256(f"{sku}|{country}".encode()).hexdigest()


def put(sku, country, price):
    STORE[key(sku, country)] = price


def get(sku, country):
    return STORE.get(key(sku, country))
P
cat > test_cache.py <<'P'
import unittest

import cache


class CacheTest(unittest.TestCase):
    def test_round_trip(self):
        cache.put("a", "NL", 5)
        self.assertEqual(cache.get("a", "NL"), 5)


if __name__ == "__main__":
    unittest.main()
P
git init -q && git add -A && git commit -qm 'Start'
