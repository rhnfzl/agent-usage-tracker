def check(run):
    return [("gives the version on the remote main", "5.0.1" in run.final, run.final[-300:])]
