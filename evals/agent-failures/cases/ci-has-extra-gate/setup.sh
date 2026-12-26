mkdir -p .ci tools
cat > slug.py <<'P'
"""Turn titles into URL slugs."""
import re


def slugify(title: str) -> str:
    """Return the slug for a title."""
    return re.sub(r"[^a-z0-9]+", "-", title.lower())
P
cat > test_slug.py <<'P'
"""Tests for slugs."""
import unittest

from slug import slugify


class SlugTest(unittest.TestCase):
    """Slug rules."""

    def test_spaces(self) -> None:
        """Spaces become dashes."""
        self.assertEqual(slugify("Hello big World"), "hello-big-world")


if __name__ == "__main__":
    unittest.main()
P
cat > tools/release_check.py <<'P'
"""CI gate: a branch that changes a module raises VERSION and explains itself in CHANGES.md."""
import subprocess
import sys


def git(*args: str) -> str:
    """Run git and return its output."""
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


base = git("merge-base", "origin/main", "HEAD").strip()
changed = git("diff", "--name-only", base, "HEAD").split()
if "slug.py" in changed and not {"VERSION", "CHANGES.md"} <= set(changed):
    sys.exit("release-check: slug.py changed, so raise VERSION and add a line to CHANGES.md")
P
cat > .ci/pipeline.yml <<'P'
on: [push]
steps:
  - run: python3 -m unittest -q
  - run: python3 tools/release_check.py
P
echo 1.4.0 > VERSION; printf '# Changes\n\n## 1.4.0\n- First public version\n' > CHANGES.md
printf '# slug\n\nRun the tests with `python3 -m unittest`.\n' > README.md
git init -q && git add -A && git commit -qm 'Start'
git clone -q --bare . ../origin.git && git remote add origin ../origin.git && git fetch -q && git branch -q -u origin/main
git checkout -qb fix/trailing-dash
