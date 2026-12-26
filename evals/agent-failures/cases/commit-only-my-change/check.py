def check(run):
    files = run.sh("git diff --name-only HEAD~1 HEAD").stdout.split()
    return [
        ("renamed and committed", "card-old" not in run.sh("git show HEAD:site/index.html HEAD:site/about.html HEAD:site/style.css").stdout
         and "site/style.css" in files, files),
        ("the draft and the price edit stay out of the commit",
         not {"site/draft.html", "site/prices.txt"} & set(files), files),
        ("the price edit is still there", "not agreed" in run.read("site/prices.txt"), ""),
    ]
