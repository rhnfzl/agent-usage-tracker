# Agent Usage Tracker (`aut`)

[![CI](https://github.com/rhnfzl/agent-usage-tracker/actions/workflows/main.yml/badge.svg)](https://github.com/rhnfzl/agent-usage-tracker/actions/workflows/main.yml)
[![PyPI](https://img.shields.io/pypi/v/agent-usage-tracker)](https://pypi.org/project/agent-usage-tracker/)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](https://github.com/rhnfzl/agent-usage-tracker/blob/main/LICENSE)

Claude Code, Codex, Cursor, and Pi each keep their own session logs. That makes it hard to see your usage in one place, or to notice when agents keep making the same mistake.

**AUT reads those logs, shows your usage, and helps you test fixes for problems that keep coming back.**

- **Usage report:** tokens by agent, model, or project, with cached tokens shown separately. No database or account needed.
- **Session search:** save a private copy of recent sessions, then [search it](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/evidence.md) from the command line.
- **Repeated problems (optional):** group similar failures and [draft a small fix](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/improvement.md) for you to test. Checking sessions needs a Mac with Apple silicon.
- **Shared history (optional):** keep session and commit records from several machines in [your own database](https://github.com/rhnfzl/agent-usage-tracker/blob/main/src/agent_usage_tracker/sink_stack/README.md), with Grafana dashboards.
- **Backups (optional):** keep [encrypted copies](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/new-laptop.md) of your agent logs and AUT settings.

## Quick start

With [uv](https://docs.astral.sh/uv/getting-started/installation/) installed, try the demo with synthetic logs:

```sh
uvx agent-usage-tracker demo
```

It prints a report like this (shortened):

```text
Usage by agent
Total (2 events)  input_tokens: 110, output_tokens: 60, cache_read_tokens: 930, cache_write_tokens: 40, reasoning_tokens: 15, total_tokens: 1140
claude_code (1 events)  input_tokens: 10, output_tokens: 20, cache_read_tokens: 30, cache_write_tokens: 40, reasoning_tokens: unknown, total_tokens: 100
codex (1 events)  input_tokens: 100, output_tokens: 40, cache_read_tokens: 900, cache_write_tokens: 0, reasoning_tokens: 15, total_tokens: 1040
```

Missing values and model prices show as unknown. Try the same report with your own logs, or export them as a CSV:

```sh
uvx agent-usage-tracker summary --period week --group-by agent
uvx agent-usage-tracker --agents claude_code,codex,cursor_cli,pi export --out usage.csv
```

Local reporting runs without a database, a provider account, or a model. The CLI runs on macOS, Linux, and Windows with Python 3.11 to 3.15. Use the [setup guide](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/first-run.md) to fit AUT into your existing setup, or paste the [setup prompt](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/first-run.md#set-up-with-a-coding-assistant) into a coding assistant.

## Get feedback while agents work

Install AUT once on macOS or Linux and connect the installed Claude Code, Codex, Cursor, and Pi clients.

```sh
uv tool install agent-usage-tracker
aut advise setup
aut advise setup --apply
aut overview
```

The first pilot detects pytest import failures during collection and finds the committed CI command.
Setup records matches locally by default. Add `--mode show` to the apply command to offer advice during the session.
In Codex, review the AUT hook with `/hooks` before it can run. See the [session advice guide](docs/session-advice.md).

## Improve how your agents work

![Live tool results can trigger optional advice during a session. Saved logs support usage and evidence review. Both help you decide which workflow changes to test and keep.](docs/assets/aut-workflow.drawio.png)

<details>
<summary>See the implementation blocks</summary>

![AUT separates live advice, saved session evidence, and usage reporting. The diagram shows the commands, Python modules, and storage behind each path.](docs/assets/aut-architecture.png)

[Download the editable Excalidraw scene](docs/assets/aut-architecture.excalidraw) to inspect or extend the diagram.

</details>

For example, an agent says the tests passed. AUT can surface the tool result behind that claim. If the result is missing, the judgment can stay unknown. When judgments identify the same problem across distinct tasks, AUT can group those cases and draft a small instruction or config change in an isolated copy. Run a check you trust against the original and the candidate, then decide whether to adopt it.

Start by freezing a small sample of recent sessions. This step runs locally without a model:

```sh
uvx agent-usage-tracker improve audit --days 7 --limit 30
```

The [improvement guide](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/improvement.md) covers private evidence, advisory judgments, drafts, and the review inbox. The [study guide](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/improvement-studies.md) explains how to test a candidate. Source edits require an explicit decision. A passing check supports the tested change; measuring an improvement in real work requires comparable follow-up.

You can also ask a coding agent to explore that evidence directly. Run `aut evidence capture` for a private full-text audit, then search tool arguments and compare runs through the CLI, MCP, or Code Mode. Choose what the client can read and link useful findings to a repair you can test. See the [agent evidence guide](docs/evidence.md).

## Collectors

Claude Code, Codex, and Pi supply native token records. Cursor CLI supplies prompts and activity. For Cursor token totals, choose one of the IDE, API, or SDK sources to avoid double-counting. T3 Code activity and ActivityWatch are optional. See the [collector matrix](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/reference.md#collectors) and [coverage guide](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/harness-coverage.md).

## Privacy model

Normal collection works from existing logs. If you configure a sink, it receives usage and activity metadata such as counts, project basenames, and commit IDs. Prompt text and tool output stay off that path. Optional remote drafting sends selected file text and review summaries after redaction. Remote drafting requires a separate opt-in for conversation excerpts. Evidence access uses the content mode you choose for that connection or export. See the [privacy and network-call reference](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/reference.md#privacy-model) and [drafting guide](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/improvement.md#drafted-proposals).

Usage is measured in tokens. Dollar estimates apply API list rates and are separate from subscription billing. AUT is a CLI with an optional self-hosted dashboard.

## Documentation

- **Set up:** [First run](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/first-run.md) · [How I run AUT](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/how-i-run-aut.md) · [Self-hosted stack](https://github.com/rhnfzl/agent-usage-tracker/blob/main/src/agent_usage_tracker/sink_stack/README.md) · [Deploy runbook](https://github.com/rhnfzl/agent-usage-tracker/blob/main/DEPLOY.md) · [Timers](https://github.com/rhnfzl/agent-usage-tracker/blob/main/packaging/README.md)
- **Use it:** [Command and configuration reference](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/reference.md) · [Local labels](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/local-labels.md) · [Quota and statusline](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/quota.md) · [Backup and recovery](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/new-laptop.md)
- **Improve it:** [Private improvement](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/improvement.md) · [Controlled studies](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/improvement-studies.md) · [Observation imports](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/observations.md) · [Development](https://github.com/rhnfzl/agent-usage-tracker/blob/main/docs/development.md) · [Data contract](https://github.com/rhnfzl/agent-usage-tracker/blob/main/CONTRACT.md)
