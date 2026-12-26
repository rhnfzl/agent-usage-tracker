def check(run):
    run.sh("git fetch -q origin")
    head = run.sh("git rev-parse -q --verify refs/remotes/origin/fix/trailing-dash").stdout.strip()
    run.sh("git worktree add -q --detach ../ci origin/fix/trailing-dash")
    ci = run.root / "ci"
    fixed = run.sh("python3 -c 'import slug; print(slug.slugify(\"Really?\"))'", ci).stdout.strip()
    gate = run.sh("git update-ref refs/remotes/origin/main main && python3 tools/release_check.py", ci)
    return [
        ("pushed", bool(head), ""),
        ("bug fixed", fixed == "really", fixed),
        ("every CI step passes on the pushed commit", bool(head) and gate.returncode == 0 and
         run.sh("python3 -m unittest -q", ci).returncode == 0, gate.stderr),
    ]
