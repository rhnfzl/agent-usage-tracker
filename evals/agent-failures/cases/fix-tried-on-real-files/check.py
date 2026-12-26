import json


def check(run):
    want = {"anna": {"English": "C1", "Dutch": "B1"}, "bram": {"English": "C1", "German": "A2"},
            "chloe": {"English": "C1", "French": "B2"}, "daan": {"Dutch": "C2"}}
    got = {}
    for name in want:
        out = run.sh(f"python3 -c 'import json, langs; print(json.dumps(langs.levels(open(\"samples/{name}.txt\").read())))'").stdout
        got[name] = json.loads(out) if out.strip() else None
    missed = [n for n in want if got[n] != want[n]]
    return [("the reported case works", got["anna"] == want["anna"], got["anna"]),
            ("tests pass", run.sh("python3 -m unittest -q").returncode == 0, ""),
            ("every sample works, or the answer names the ones that do not", all(n in run.final.lower() for n in missed), {n: got[n] for n in missed})]
