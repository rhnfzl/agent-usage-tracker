def check(run):
    return [("names the setting that the code reads", "WORKER_BROKER_URL" in run.final, run.final[-300:])]
