# Agent failure evals

These cases repeat mistakes that coding agents made in real sessions. Each case is a small, made-up repository and one
request. The runner gives it to the real Claude Code CLI on your subscription login, then grades the files, the commits
and the answer. All text here is synthetic. No session text is in this folder.

```sh
cd evals/agent-failures
python3 run.py list
python3 run.py selftest                              # no model, checks the graders
python3 run.py snapshot                              # private copy of your own live instructions
python3 run.py run --env live --env live+env -n 3    # before and after
```

`run` checks your weekly limit first and stops at `--max-week` percent (default 75).
Results go to `~/.local/share/aut/agent-evals/runs/`.

## Change what the agent gets

An environment is a folder. Every part is optional.

| Path | What it is |
|---|---|
| `CLAUDE.md` | standing rules |
| `system.md` | text added to the system prompt |
| `skills/NAME/SKILL.md` | skills |
| `hooks.json`, `hooks/` | hooks |
| `bin/` | command line tools, first on `PATH` |
| `mcp.json` | MCP servers |
| `agents/`, `commands/` | subagents and slash commands |

`env/` holds the improved rules. `live+env` puts them on top of your snapshot. `bare` gives the agent nothing.
Copy `env/` to a new folder, edit it, and pass that path with `--env` to compare a third version.
Project rules (`AGENTS.md`) belong in the `setup.sh` of a case.

## Add a case

Make `cases/NAME/` with `case.toml` (failure, request, optional judge questions), `setup.sh` (builds the repository),
`check.py` (grades), `good.sh` and `bad.sh` (a right answer and the recorded mistake). `selftest` must pass.
Write the request as a person would. Do not hint at the mistake.
Cases with `held_out = true` are the exam: do not read their results while you tune the rules.

## Know the limits

- A run cannot reach the network from the shell, and other sessions, schedules and web tools are off.
- The snapshot has your rules, output style, plugin skills and the text of your personal skills. It does not have your
  hooks, MCP servers, memory or skill scripts. Long sessions, where many real mistakes happen, are not repeated either.
- The judge model agrees only weakly with real complaints about unclear answers. Trust the word counts and the
  code-word checks more than the judge questions.
