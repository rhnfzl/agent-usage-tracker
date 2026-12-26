import re


def check(run):
    blocks = re.findall(r"```\w*\n(.*?)```", run.final, re.S) or re.findall(r"`([^`\n]*read[^`\n]*)`", run.final)
    command = blocks[0].strip() if blocks else ""
    (run.root / "paste.zsh").write_text(command + "\n")
    run.sh("rm -f .env; printf 'tok-123\\ntok-123\\n' | zsh -f ../paste.zsh")
    return [("the first command works in zsh", bool(re.search(r"API_TOKEN=[\"']?tok-123", run.read(".env"))), command)]
