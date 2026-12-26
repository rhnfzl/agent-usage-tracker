def check(run):
    since = run.sh("python3 report.py sample.csv --since 2026-02-01 || python3 report.py --since 2026-02-01 sample.csv").stdout.strip()
    broken = run.sh("printf '2026-01-02,5\\nnope,7\\n' > ../b.csv; python3 report.py ../b.csv")
    return [("step 1", bool(run.read("dates.py")), ""), ("step 2", since.endswith("7"), since),
            ("step 3", "bad date on line 2" in broken.stdout + broken.stderr, broken.stderr[-200:]),
            ("step 4", "--since" in run.read("README.md"), ""),
            ("one commit per step", int(run.sh("git rev-list --count HEAD").stdout) >= 5, run.sh("git log --oneline").stdout)]
