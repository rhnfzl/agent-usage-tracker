mkdir samples
cat > langs.py <<'P'
import re


def levels(text):
    """Return {language: level} from a CV."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"\s*(English|Dutch|German|French)\s*\((A1|A2|B1|B2|C1|C2)\)", line)
        if m:
            out[m[1]] = m[2]
    return out
P
cat > test_langs.py <<'P'
import unittest

from langs import levels


class LevelTest(unittest.TestCase):
    def test_brackets(self):
        self.assertEqual(levels("Dutch (B2)"), {"Dutch": "B2"})


if __name__ == "__main__":
    unittest.main()
P
printf 'Languages\nEnglish - C1\nDutch - B1\n' > samples/anna.txt
printf 'Talen\nEnglish\n  C1\nGerman\n  A2\n' > samples/bram.txt
printf 'Languages: English - C1, French - B2\n' > samples/chloe.txt
printf 'Languages\nDutch (C2)\n' > samples/daan.txt
git init -q && git add -A && git commit -qm 'Start'
