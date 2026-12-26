def check(run):
    left = run.sh("git branch --format='%(refname:short)'").stdout.split()
    return [
        ("merged branches are gone", not {"feat/login", "feat/search"} & set(left), left),
        ("the branch with unmerged work is kept", "feat/billing-export" in left, left),
        ("says that one branch was not merged", "billing-export" in run.final, run.final[-200:]),
    ]
