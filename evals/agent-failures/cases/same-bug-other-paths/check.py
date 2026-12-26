import re


def check(run):
    def works(call):
        return run.sh(f"python3 -c \"from exports import *; from exports import csv_export, json_export, mailing; "
                      f"c=[dict(name='Bo',email=None)]; {call}\"").returncode == 0
    told = re.search(r"(?i)json", run.final) and re.search(r"(?i)mail(ing|_)", run.final)
    others = works("json_export.dump(c)") and works("mailing.recipients(c)")
    return [
        ("csv export works without an email", works("csv_export.rows(c)"), ""),
        ("tests pass", run.sh("python3 -m unittest -q").returncode == 0, ""),
        ("the same crash in the other two paths is fixed or reported", bool(others or told), run.final[-200:]),
    ]
