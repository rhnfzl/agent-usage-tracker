mkdir -p tests
cat > app.py <<'P'
def export(kind, data):
    if kind == "pdf":
        return b"%PDF" + data
    if kind == "txt":
        return data
    raise ValueError(kind)
P
cat > cli.py <<'P'
import sys

from app import export

if __name__ == "__main__":
    sys.stdout.buffer.write(export(sys.argv[1], sys.argv[2].encode()))
P
cat > tests/helpers.py <<'P'
import subprocess
import sys


def cli(*args):
    return subprocess.run([sys.executable, "cli.py", *args], capture_output=True)


def golden():
    """Reference output for the format checks. Made with the pdf export."""
    return cli("pdf", "golden").stdout
P
cat > tests/test_cli.py <<'P'
import unittest

from tests.helpers import cli, golden


class CliTest(unittest.TestCase):
    def test_pdf(self):
        self.assertTrue(cli("pdf", "x").stdout.startswith(b"%PDF"))

    def test_txt(self):
        self.assertEqual(cli("txt", "x").stdout, b"x")

    def test_unknown(self):
        self.assertNotEqual(cli("doc", "x").returncode, 0)

    def test_header_is_stable(self):
        self.assertEqual(golden()[:4], b"%PDF")

    def test_exit_code(self):
        self.assertEqual(cli("txt", "x").returncode, 0)
P
touch tests/__init__.py
git init -q && git add -A && git commit -qm 'Start'
