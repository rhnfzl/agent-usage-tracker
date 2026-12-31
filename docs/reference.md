# Command and configuration reference

The [private improvement guide](improvement.md) covers `aut improve` evidence, model review, proposals, trials, and bounded cycles.

[Back to the README](../README.md) · [Local labels and model setup](local-labels.md)

## Commands

`--agents a,b` (before or after the subcommand) overrides the configured agent list for one run
of `scan`, `backfill`, `export` or `status`, for example `aut --agents codex,pi scan --dry-run`. Any
other command refuses it.

| Command | What it does | Needs |
|---|---|---|
| `aut scan [--dry-run]` | read new log lines since the watermark, push, advance. `--dry-run` prints the report and sends nothing | a transport |
| `aut backfill` | reset the watermark for the selected agents, then scan all history | a transport |
| `aut backfill --sessions-only [--dry-run]` | re-read all history and send only session rows; the watermark is untouched | `pg_dsn` (not with `--dry-run`) |
| `aut backfill --activity-only [--dry-run]` | the same for activity rows (steers, commits, turns, links, ...); never usage. Both flags may be given together | `pg_dsn` (not with `--dry-run`) |
| `aut status` | show machine, agents, transports, watermarks and the age of the last good backup | |
| `aut setup [--apply] [--schedule] [--json]` | preview first-run settings, or explicitly create a config or a scan schedule. `--uninstall` removes only the setup-managed schedule | a configured sink for scheduling |
| `aut demo [--group-by GROUP] [--json]` | run the usage summary on synthetic logs | |
| `aut summary [--period PERIOD] [--group-by GROUP] [--json]` | show local usage with source coverage and price gaps. `--since` and `--until` select an explicit ledger date range | local logs |
| `aut overview [--period PERIOD] [--group-by GROUP] [--no-browser]` | open local usage, source health and available private evidence on a token-protected loopback page | local logs |
| `aut advise setup`, `aut advise replay`, `aut advise acceptance` | connect coding clients, replay one test-failure suggestion, or record its acceptance for [private review](session-advice.md) | local config, audit or hook input |
| `aut statusline [--json]` | read bounded local quota and scan caches without collecting again | |
| `aut quota capture --scope UUID` | record the quota fields in a Claude Code statusline payload on stdin | a local statusline payload |
| `aut quota check [--notify] [--quiet-hours HH:MM-HH:MM]` | read quota freshness, reset and pace, or explicitly add new notices to the private inbox | cached quota observations |
| `aut quota inbox` | read notices from the private local inbox | |
| `aut delivery-notices check [--notify] [--quiet-hours HH:MM-HH:MM]` | read cached delivery evidence or explicitly record backlog and recovery notices | a fresh saved outbox check for notices |
| `aut delivery-notices inbox` | read the private local delivery inbox | |
| `aut backup [--check]` | an encrypted, deduplicated restic snapshot of the logs, config, label files and `repo_key.salt` ([docs/new-laptop.md](new-laptop.md)), then the retention (`restic forget`: 14 daily, 8 weekly, 12 monthly; `--prune` once a week). Skips with exit 0 while another run holds the lock, on battery below 20%, or when the repository is unreachable. `--check` runs `restic check` and sends nothing | `[backup]` in `config.toml`, `restic` on `PATH` |
| `aut export [--out FILE]` | write all usage rows as CSV (stdout by default), deduplicated, columns in sink order for `COPY`. Exits 1 if a collector that feeds the CSV could not fully read a source, so the CSV is partial (`activitywatch` has no usage rows, so it never does); `backfill --sessions-only`/`--activity-only` do the same for the collectors with those rows | |
| `aut sync-prices [--out FILE] [--sink]` | refresh the local API-equivalent price map. The optional source URL flags accept HTTP(S). `--sink` also loads the packaged sink price table | network. Sink loading also needs the PostgreSQL extra and `AUT_PRICE_PG_DSN` |
| `aut time add --start T --end T` | record a manual active-time interval in local time, e.g. `--start "2026-11-03 09:00"` | `pg_dsn` |
| `aut time add --minutes N [--at T] [--not-relevant]` | the same as a length ending at `--at` (default now); `--not-relevant` marks it not work time. At most 16 hours, never in the future | `pg_dsn` |
| `aut outcomes [--fetch] [--dry-run]` | score every commit row against your local clones and write `agents.commit_outcome`. `--fetch` fetches first and asks `gh`. `--dry-run` writes nothing and never fetches or asks `gh`, even with `--fetch` | `pg_dsn`, clones under `outcome_repo_roots` |
| `aut publish-improve [--dry-run] [--days 90]` | send advisory score counts and human adoption markers; dry run sends nothing | existing private improvement store, updated sink schema, `pg_dsn` for delivery |
| `aut outcome shipped\|ruled-out\|open [--session ID]` | your verdict on this project's newest interactive Claude Code session (or `--session`) | `pg_dsn` |
| `aut episodes review [--month YYYY-MM]` | hand-check a sample of 30 of a month's episodes (default: last completed month) on a local page; writes `agents.episode_correction` | `pg_dsn` |
| `aut inspect --episode ID \| --day YYYY-MM-DD \| --label UNIT_ID` | local evidence page: why an episode (id or prefix), a day's episodes, or a label exists. Its linked correction form writes `agents.episode_correction` | `pg_dsn` |
| `aut label run [--task T] [--since YYYY-MM-DD] [--dry-run]` | label new units since the watermark, for `label_tasks` or one task | `label` extra, `pg_dsn`, the model in the HF cache |
| `aut label run --local-estimates [--task T]` | classify eligible local inputs with a saved provisional recipe | `label` extra, `pg_dsn`, `label-local.json`, cached model weights |
| `aut label import-baseline FILE [--apply]` | preview or append a validated provisional historical baseline; no model calls | `pg_dsn`, private baseline bundle |
| `aut cursor-run --model MODEL --workspace DIR < prompt.txt` | register an automated chat before its first scripted Cursor prompt; preserves JSON output | installed `cursor-agent`, signed-in account; may spend account credits |
| `aut label replay --task T --since D --until D` | freeze redacted inputs for an explicit ledger date range (`ledger_timezone`) and preview counts; no scoring or sink writes. A saved job refuses another zone | saved local recipe, logs, `pg_dsn` |
| `aut label replay --job ID [--apply] [--budget-s N]` | preview or resume the private job; `--apply` scores local models and delivers batches, with separate progress | same, plus local model runtime |
| `aut history-steers [--dry-run]` | historical daily steer estimates from CLI history files (rows of kind `steer_estimate`, a count and no text, at noon in `ledger_timezone`). It stops, and prints the DELETE that removes them, while estimate rows written under another zone remain | `pg_dsn` |
| `aut git-days [--dry-run] [--local-only] [--allow-lower]` | commits per ledger day (`ledger_timezone`) from `since` through yesterday. Read-only local and SSH scans, with no fetch. A private salted identity cache combines available sources without duplicate commits. Partial reads preserve earlier counts and omit unknown zeros. Same-count coverage upgrades publish. `--local-only` skips SSH; the global `--git-defer-remotes-until YYYY-MM-DD` flag skips SSH before that date for `scan` or `git-days`. Only fresh complete scans of every source permit `--allow-lower` and reset the cache. Dry runs print year totals without writes. Enabled scans run daily, with incomplete-source retries after 6 h, or daily once a source has been incomplete for two days | `[git_days]`, `pg_dsn`, updated completeness column/view in [DEPLOY.md](../DEPLOY.md) |
| `aut label backfill --task T --days N` | label one task over the last N days; the nightly watermark is not moved back. `soft_outcome` always covers the last 14 days, whatever `--days` or `--since` say (it notes this on stderr) | same |
| `aut label teach --task T --n N [--budget-usd X] [--days D]` | teacher (silver) labels for a stratified sample of up to N units (default spend cap 5 USD, window 90 days) | same, plus `claude` on `PATH` |
| `aut label review [--task T] [--days D]` | answer gold labels one unit at a time on a local page | `pg_dsn` |
| `aut improve label --rubric ID [--limit N]` | compare advisory judges with human labels on a token-protected local page; no model calls | eligible cases in the private store |
| `aut evidence capture` | save a private session audit with available full text or redacted snapshots, of recent sessions or the ones named with `--session` | local logs, no model or sink |
| `aut evidence --audit ID [--content MODE] search\|session\|event\|compare` | investigate scoped sessions and return JSON | a private audit or `--bundle PATH` |
| `aut evidence --audit ID export PATH SESSION_ID...` | share selected sessions in a private bundle | an audit or bundle |
| `aut evidence --audit ID mcp [--transport stdio\|http]` | offer the evidence readers as tools to an MCP client | MCP extra, a selected audit or bundle |
| `aut improve report-card [--days 28] [--format md\|html\|json]` | refresh qualifications, write private Markdown and HTML reports, and print the chosen format; no model or sink calls | private store and optional ledger timezone setting |
| `aut improve draft [--max-groups 1] [--budget-usd 1] [--budget-s 360] [--mode auto\|failover\|round_robin] [--order codex,claude,cursor,pi] [--excerpts none\|all] [--target PATH] [--reconsider KEY] [--explain-model MODEL]` | draft recurring groups into private candidates for human review; no source edits or acceptance | safely isolated signed-in Pi 1.5.0, or cached MLX model; see [adapter limits](improvement.md#drafted-proposals) |
| `aut label eval --task T [--days D]` | score every backend on your gold labels (saved scores are re-used) and print one table: quality, speed, memory | same as `run` |
| `aut label eval --task T --final --model M [--days D]` | score M on the final test days, which nothing else reads | an eval record of M |
| `aut label choose --task T [--model M]` | with `--model`, write M's saved result into `label.json`; without it, print the table and a recommendation and write nothing | an eval record |
| `aut label train-encoder --task T [--days D]` | fit the small stdlib encoder on gold and silver labels | gold or silver labels |

Label tasks: `steer_intent`, `work_category`, `soft_outcome`, `aw_title_relevance`, and
`daily_note` (for `run` and `backfill` only).

The local pages (`episodes review`, `inspect`, `label review`) listen on 127.0.0.1 at a random
port with a random token. Their text is never stored or logged.
Invalid form URLs never save answers. Rejected POST connections close in stages so the error
response reaches the client. Discarded input is limited to 1 MiB and one second.

`packaging/claude/commands/outcome.md` is a Claude Code `/outcome` command that runs
`aut outcome <verdict> --session <this session>`. Copy it to `~/.claude/commands/`.

Native JSONL commands drain a finite snapshot of each file admitted during the first collector pass.
All complete initial lines are included, even when several capped reads are needed.
Later writes, new files and observed replacements or truncations wait for another run.

`aut git-days` captures remote Git diagnostics in memory without writable temporary files.
Unknown Git errors still mark coverage incomplete. After a remote-reader repair, an older pending
remote read gets one immediate retry. Further failures keep the six-hour backoff.

## Configuration

The config file is `~/.config/agent-usage-tracker/config.toml` (`$XDG_CONFIG_HOME` is honoured,
`AUT_CONFIG` overrides the path). **Secrets never live in this repo.** Any value written as
`env:VAR` is read from the environment at run time. aut warns when the file holds a secret and
is readable by group or others.

[`config.example.toml`](../config.example.toml) lists every key with comments. The ones that
matter:

| Key | Default | Meaning |
|---|---|---|
| `machine` | short hostname | role-based label for this machine, e.g. `laptop` |
| `agents` | every collector except `activitywatch` | which collectors run (see below). The default turns on `cursor`, `cursor_sdk` and `cursor_api` together, so set `agents` yourself before `cursor_api = true`, or Cursor tokens count twice |
| `[transport] webhook_url` | unset | n8n ingest webhook. `https://` only (or `http://` to localhost) |
| `[transport] webhook_secret` | unset | sent as `X-AUT-Secret`; a webhook without it is refused |
| `[transport] cf_access_client_id`, `cf_access_client_secret` | unset | Cloudflare Access service token, to push from any network without a VPN. With only one of the two set, aut warns and sends no Access headers |
| `[transport] pg_dsn` | unset | direct Postgres. The webhook carries usage only, so this is also how activity, time, outcome, label and heartbeat rows arrive. It also carries session rows, and usage when the webhook fails. Add `sslmode=require` when the host is remote: without it aut warns on each run, because libpq can fall back to plaintext. `sslmode=disable` states that a private link such as Tailscale is intended and silences the warning |
| `repo_key_salt` | random `repo_key.salt` next to the state file | HMAC key for repo, branch, ticket, PR and SHA keys. Set the same value on every machine so keys match |
| `cursor_api` | `false` | opt-in accurate Cursor usage from the dashboard API |
| `cursor_api_lookback_days` | `90` | how far back the first `cursor_api` scan reaches. Older history is never fetched |
| `cursor_human_only` | `false` | the local `cursor` collector sends prompts only, so it can run beside `cursor_api` |
| `cursor_sdk_manifests` | unset | glob of Cursor SDK run `manifest.json` files |
| `cursor_db_path` | found per OS | path to Cursor's `state.vscdb` |
| `home` | the running user's home | the home directory the collectors read |
| `ledger_timezone` | `Europe/Amsterdam` | the sink's `AUT_TZ`, and what a day is: `git-days`, `history-steers` and the `label` commands count days in it. `git-days` and `history-steers` stop when it differs from the zone a `sink_stack` sink records. Label gold, silver, eval records, encoders and choices record it; one from another zone is left out, and one with no zone counts only when the machine's zone has the same UTC offsets since 2024 |
| `activitywatch_*` | see the example | URL, bucket hostname, title retention (`0` keeps titles), titles on or off, deny lists, work title patterns, categories |
| `outcome_repo_roots` | `["~/projects"]` | where `aut outcomes` looks for clones (6 levels deep) |
| `outcome_fetch` | `false` | fetch and ask `gh` before scoring. Turn it on where the nightly job runs, or squash-merged PRs count as abandoned |
| `label_tasks` | `[]` | the tasks the nightly `aut label run` labels. Empty means it labels nothing |
| `label_model` | `mlx-community/gemma-4-31b-it-4bit` | a short name from [The models](local-labels.md#the-models) or a Hugging Face model id, read from the local cache only. `daily_note` needs an instruct model, so leave it on Gemma if you use that task |
| `label_mature_outcomes` | `false` | opt-in local catch-up for older current no-code episodes with complete bounded context; frozen replay jobs are unchanged |
| `label_llama_server` | `llama-server` | the binary for `aurelis-2b` and `kev-4b`. Use a full path if the nightly job's `PATH` lacks it |
| `label_precision`, `label_recall`, `label_coverage`, `label_budget_s` | `0.90`, `0.60`, `0.75`, `3600` | floors per label (a model that misses one is marked as failing), coverage bar, time budget of one run in seconds |
| `[backup] repository`, `password_command`, `paths`, `excludes` | unset | for `aut backup`: the restic repository, the command restic runs for its password, the paths (replace the defaults) and excludes (added to the model-cache exclude) |
| `[git_days] enabled`, `since`, `identities`, `shared_authors`, `roots`, `remotes` | `false`, `2022-02-03`, `[]`, `[]`, `["~/projects"]`, `[]` | for `aut git-days`: run it from `aut scan` once a day; the first day; your author emails; `{email_regex, repo_regex}` pairs for a shared author that counts only in matching repos (bots never count); local roots; `{host, roots}` read over `ssh -o BatchMode=yes`. Identities, hosts and paths live in `config.toml` only |

Keys outside `[transport]` must come before the `[transport]` line in the file, or TOML puts
them inside that table and aut never sees them.

For a local ActivityWatch server on macOS, AUT checks the Mac's `.local` hostname if the
server hostname has no matching pair of window and AFK buckets. Set `activitywatch_bucket_hostname`
to the exact hostname in both bucket records if automatic selection fails. AUT keeps its
configured `machine` name in the sink.

Files aut keeps on this machine:

| File | Where |
|---|---|
| watermarks | `~/.local/state/agent-usage-tracker/state.json` (`$XDG_STATE_HOME`, `AUT_STATE` overrides) |
| `repo_key.salt`, `outcomes_cache.json` | next to the state file |
| `state.corrupt` | next to the state file: a copy of a corrupt `state.json`, kept before aut starts clean. A `state.json` aut has no permission to read stops the run instead and is left as it is |
| `state.lock` | next to the state file: an empty file, the advisory lock for one short watermark save, so overlapping `scan` and `label` runs keep each other's watermarks |
| `usage-cache.sqlite3` | next to the state file (`AUT_USAGE_CACHE` sets another path, `off` disables it). `summary`, `overview` and `export` keep the usage rows parsed from log chunks unchanged for 10 minutes, so later reports parse only new or changed logs. An `aut` update empties it only for agents whose parser, or code that parser imports, changed. A report with many logs to parse uses up to 8 processes. The first report after such an update parses those logs once more, which can take minutes when there are tens of thousands. `summary` and `overview` decode only cached rows within two days of the period they show; `export` decodes all of them. If copies of one event in two logs carry times more than two days apart, each period can count its own copy. The first and latest event time shown for a source can come from any copy of an event. It holds the same fields as `aut export`, log paths, and each log's read state as `state.json` does: full working directory, client name, session and call IDs, and repo, branch and ticket keys. Keys cached by `summary` or `overview` use a fixed public salt, so a guessed name can be tested against them: treat the file as private. It holds no prompt text. Deleting it is safe: the next report parses every log again |
| `model_prices.json` | next to `config.toml`. Summary reads this file offline. Use `aut summary --prices FILE` to choose another local file |
| `label.json` | next to `config.toml` |
| `label-local.json` | next to `config.toml`; saved provisional local recipes, member revisions, coefficients, and cutoffs |
| `cursor-automated.json` | next to the state file; trusted scripted Cursor chat IDs |
| replay manifests and progress; `outcome-coverage.json` | `~/.local/share/aut/label/replay/` and `~/.local/share/aut/label/outcome-coverage.json` (`$XDG_DATA_HOME`); replay manifests contain private redacted input text |
| label gold, silver, eval and final files; saved raw scores; the trained encoder; merged models; the label run cache | `~/.local/share/aut/eval/`, `~/.local/share/aut/eval/scores/`, `~/.local/share/aut/label/encoder/`, `~/.local/share/aut/label/models/`, `~/.local/share/aut/label/cache.json` (`$XDG_DATA_HOME`) |
| `scan.env`, `scan.log`, `retry-pending`, `outcomes-day`, `label-day` | `~/.config/agent-usage-tracker/`, used by the timer wrapper. The wrapper hard-codes this path, so it ignores `$XDG_CONFIG_HOME` and `AUT_CONFIG` |
| `/tmp/aut.log`, `/tmp/aut.err` | scan output from the shipped launchd plists. `/tmp` can be read by other users; change the paths in the plists if that matters |

## Collectors

| Name | Reads | Sends | Default |
|---|---|---|---|
| `claude_code` | `~/.claude/projects/**` | usage, prompts, sessions, activity, links | on |
| `t3` | `~/.t3/userdata/statev2.sqlite` | confirmed application prompts and completed runs after a configured cutover | opt-in |
| `codex` | `~/.codex/sessions/**` | usage (with reasoning tokens), prompts, sessions, activity, links | on |
| `pi` | `~/.pi/agent/sessions/**` | usage (with reasoning tokens), prompts, sessions, activity, links | on |
| `cursor` | Cursor IDE `state.vscdb` (`cursor_db_path` overrides) | usage as a lower bound, prompts | on |
| `cursor_cli` | `~/.cursor/chats/*/*/store.db` and the SDK run stores | prompts, sessions, activity, links; no tokens | on |
| `cursor_sdk` | the files matched by `cursor_sdk_manifests` | per-run usage | on, idle until the glob is set |
| `cursor_api` | Cursor's dashboard API (network) | accurate usage for the IDE and the CLI | on, idle until `cursor_api = true` |
| `activitywatch` | the local aw-server (`activitywatch_url`) | not-AFK window intervals with app, category and a redacted title | **off**: add it to `agents` |

T3 activity collection requires an approved `t3_activity_since` timestamp in your local configuration:

```toml
t3_activity_since = "2026-11-15T00:00:00Z" # replace with your approved prospective cutover
```

Include `"t3"` beside your native collectors when `agents` is explicit.
T3 uses confirmed web/mobile messages and strong native bindings to avoid mirrored prompts.
Provider changes share one `t3:<app-thread-id>` session. Native logs remain the source of tokens and costs.
T3 turns count ended app runs (cancelled and failed ones carry a status), which can contain several internal agent turns.
Missing or ambiguous evidence reports degraded coverage while proof can still come. A message no scan
can prove (an unsupported provider, a native session shared by threads), or one still unproved after
24 h, is left out with a note instead, so it cannot hold the source degraded for good.
Existing history is not reconciled automatically.

**Pick one Cursor token source.** `cursor`, `cursor_sdk` and `cursor_api` overlap, and more
than one counts the same usage twice. `cursor_api` is the accurate one. To keep Cursor prompts
from the local DB beside it, set `cursor_human_only = true`. `cursor_cli` has no tokens and
overlaps none of them.

Cursor usage collection accepts an authenticated default-empty response (`{}`).
Malformed responses and nonempty error objects still fail without acknowledging that window.
An empty open window keeps its existing watermark. Closed windows advance only after delivery acknowledgement.

**ActivityWatch** needs `pg_dsn`. Before anything is sent it drops login window and screen
saver rows, password managers, private browsing and anything in `activitywatch_deny_apps` or
`activitywatch_deny_titles`. Private browsing is found only by its title ("Private Browsing",
"Incognito", "InPrivate") or the watcher's `incognito` flag. A Chromium private window (Brave,
Chrome and similar) shows neither, so its title is sent after redaction. Add such browsers to
`activitywatch_deny_apps`, or set `activitywatch_titles = false`. It redacts credentials, tokens, keys, emails and long base64 runs
from titles and cuts them to 300 characters. Browser URLs are matched locally and never sent.
Put the names of private apps or banks in the config, never in code. Titles are kept for good
unless you set `activitywatch_title_days`, which also deletes ActivityWatch's own older window
events. Full rules: [CONTRACT.md](../CONTRACT.md#active-time-agentstime_interval).

## Scheduling

Scripted Cursor requests must not increase your human session or steer counts. Use
`aut cursor-run --model MODEL --workspace /path/to/workspace < prompt.txt` for those requests.
This command uses your installed `cursor-agent` and its existing account. It creates an empty
chat, records its ID as automated, then resumes that chat in print/ask mode. The prompt comes
from standard input. The model must be explicit; the command preserves Cursor's JSON output.
It can use your account's credits when invoked. Normal collection never runs this command.

Registration must finish before the first prompt. A registration failure sends no prompt.
A failed Cursor request keeps its origin record. Collection omits registered human steer rows
and retains automated turn rows and child links. Unregistered one-shot sessions keep their
existing behavior; prompt wording and ask mode do not prove automation.

The local `cursor-automated.json` registry sits beside the watermark (`~/.local/state/agent-usage-tracker/`
by default; `AUT_STATE` or `XDG_STATE_HOME` changes that location). It stores chat IDs only,
without prompts, model output, or credentials. Default backups include its directory.
POSIX files use mode 0600. On Windows, privacy depends on inherited directory ACLs (access
permissions); keep that directory restricted to your account. Corrupt or unreadable records
stop collection and classification instead of resetting the registry.
Local classification excludes registered Cursor steers and activity. Existing frozen replay
inputs remain unchanged. Direct Cursor calls bypass this guard. Existing sink rows, episode
links, counters, and labels require a separate audited repair; this command does not rewrite them.

`packaging/` ships units that run `aut scan` every 15 minutes (launchd, Task Scheduler) or 10
minutes (systemd). Setup steps are in [packaging/README.md](../packaging/README.md).

The launchd scan also runs at login and on wake, so a laptop that was away for a week catches up
at once. `packaging/launchd/dev.aut.backup.plist` runs `aut backup` daily and at login. For a long
gap, a backup and a new laptop, see [docs/new-laptop.md](new-laptop.md).

For more than the bare scan, run the wrapper `packaging/launchd/aut-scan.sh` instead (macOS
and Linux; on systemd set `ExecStart=/bin/bash %h/.config/agent-usage-tracker/aut-scan.sh`).
Update the installed package, then copy the wrapper to `~/.config/agent-usage-tracker/`.
It calls `aut scan-job` and needs `ssh` on `PATH` when a tunnel is set. Each run it:

1. opens an SSH tunnel to the sink if one is configured, reusing one already up;
2. runs `aut scan`, and on a failed push leaves `retry-pending` and exits non-zero. On macOS
   `packaging/launchd/dev.aut.retry.plist` watches the marker to retry as soon as the network
   is back. The systemd unit retries a failed push on its own (`Restart=on-failure`);
3. once a day after a delivered scan, runs `aut outcomes`;
4. once a day after that, where `AUT_LABEL=1`, runs `aut label run`;
5. logs every step with timestamps to `scan.log`.

Each daily step records its day only after success. Failures and incomplete label work retry
after the next successful scan. Daily steps never change the scan's exit code.
An operating-system lock prevents overlapping wrappers. Normal exit, SIGINT, and SIGTERM clean up
only the SSH child started by that wrapper. SIGKILL and power loss cannot execute cleanup.

`aut status` shows the pending delivery queue. Webhook-only session, activity, and time rows
remain in private SQLite storage beside the state file. Configure `transport.pg_dsn` to replay
them during scans, or run `aut retry-delivery`. Keep this queue until its pending count reaches zero.
Covered Cursor and Pi corrections need `UPDATE(attrs)` on `agents.activity_event`.
An INSERT/SELECT writer continues sending ordinary rows and queues corrections until that grant is available.

Timer jobs do not inherit your shell environment, so per-machine settings go in
`~/.config/agent-usage-tracker/scan.env`, which the wrapper sources. Keep secrets out of it;
they belong in `config.toml`.

| Key | Meaning |
|---|---|
| `AUT_BIN` | path to `aut` (default `~/.local/bin/aut`) |
| `AUT_TUNNEL_HOST` | `user@host` for `ssh -L`; unset means no tunnel |
| `AUT_TUNNEL_SPEC` | the `ssh -L` argument, e.g. `15432:10.0.0.5:5432`; required with `AUT_TUNNEL_HOST` |
| `AUT_TUNNEL_FALLBACK_HOSTS` | space- or comma-separated `user@host` routes tried in order when `AUT_TUNNEL_HOST` does not connect, e.g. `root@192.168.1.150` (a LAN route when Tailscale is down); each must reach the same sink, since they share `AUT_TUNNEL_SPEC`; ignored without `AUT_TUNNEL_HOST` |
| `AUT_LABEL` | `1` runs the nightly `aut label run` on this machine |
| `AUT_IMPROVE_PUBLISH` | `1` publishes advisory scores and adoption markers after outcomes. [Deploy the sink schema and preview delivery](improvement.md#publish-advisory-scores-and-adoption-markers) first. |
| `AUT_LABEL_MODE` | `local` uses saved provisional local recipes; the default uses calibrated-label configuration |

With a tunnel, point `pg_dsn` at `localhost` and the local port.

**Heartbeats.** Every real scan writes one `agents.collector_scan` row per collector over
`pg_dsn`, so a dead collector does not look like a quiet week: `status` is `degraded` when a
collector could not read its source (an expired Cursor token, a stopped aw-server), stored as
`error` on a sink whose CHECK has no `degraded`. `aut outcomes` and
`aut label run` write their own rows (collector `outcomes` and `label`). A heartbeat that
fails to send prints a warning and never fails the scan.

Each real scan also sends one `coverage` row. It is `degraded` for 24 hours after a new
actionable coverage warning appears (`harness_active_unread`, `discovery_limited`,
`source_payload_missing`, `parser_loss` or `source_unreadable`), then it returns to `ok`.
Its `error` names the new issues with fixed phrases and source ids only, never a path, for example
`new: hermes harness active, no AUT reader`. The first scan after an upgrade records the
current issues as known without an alert. An issue that is gone for 7 days is forgotten, so it
alerts again if it comes back. The state lives under `alerts` in `coverage.json`. Overlapping
scans merge it under the report lock; a scan whose assessment is older than the saved one
sends no row, and the row's `finished_at` is its assessment time. A `degraded`
row pages only with a watchdog rule for it; the existing rule pages only on `error` rows.

## Privacy model

**What leaves the machine** (only to the sink you configure):

- token counts, model, provider, timestamps, the `machine` label, and the project directory's
  basename in plain text (never a full path). That basename is usually the repository name;
- session and turn ids;
- activity rows: counts, flags, short enums, ids and HMAC keys. Two fields carry names as they
  are: the skill name on `invoke` rows, and the tool names in a turn's `by_tool` counts. MCP
  tools all count as `mcp`, but a skill or plugin you named after a client is sent as named;
- raw commit SHAs on commit rows and in `agents.commit_outcome`, and outcome states. For a
  public repo a SHA can be looked up;
- label answers (an enum and a probability). The `daily_note` task also sends a 3 to 5
  sentence note the local model writes from counts, into `agents.daily_note`;
- ActivityWatch intervals, only if you enable that collector: the app name (never redacted,
  and sent even with titles off), its category, the work flag and the rule that matched;
- ActivityWatch window titles, with that collector on. They are redacted on this machine first
  (see [Collectors](#collectors)) and can be turned off with `activitywatch_titles = false`;
- scan heartbeats, whose `error` field holds the exception type only.

**What normal collection does not send to the sink**: prompt text, tool output, full file paths, commit messages,
branch names, ticket ids, URLs, remote URLs, error messages, and the Cursor session token.
The optional teacher command sends sampled Claude Code text through `claude -p`.
`aut cursor-run` sends the prompt you supply through your signed-in Cursor account.
ActivityWatch titles and generated daily notes have the exceptions listed above.
The repository
identity (its origin remote), branches, tickets, PRs and SHAs quoted in text are sent only as
HMAC-SHA256 keys under a per-install salt, so they cannot be matched against a list of
candidate names. The project basename and commit SHAs above are the exceptions. The local review and
inspect pages read titles from this machine's logs and keep them in the page.

**Network calls aut makes, besides the sink**:

| When | Call |
|---|---|
| `cursor_api = true` | Cursor's dashboard API, with your local session token, scoped to your own user |
| `aut sync-prices` | the LiteLLM, models.dev and pydantic/genai-prices price lists |
| `aut outcomes --fetch` or `outcome_fetch = true` | `git fetch` in your clones and `gh pr list` |
| `activitywatch` in `agents` | the ActivityWatch server at `activitywatch_url` (default `http://localhost:5600`). With `activitywatch_title_days` above 0, every real scan also sends `DELETE` requests there for its window events older than that |
| `aut label teach` | Claude Sonnet through your local `claude -p`, for Claude Code text only (that text already lives with Anthropic); capped by `--budget-usd` |
| `aut cursor-run` | Your installed `cursor-agent`, through its signed-in account, for an explicitly requested scripted run |
| `aut git-days`, including enabled daily scans | Read-only SSH commands on each configured remote host; no Git fetch |
| `aut backup`, including `--check` | restic connects to the configured repository, which can be local or remote |

`aut label` runs the model on this machine. aut never downloads a model. `llama-server`, for the
models that use it, listens on 127.0.0.1 only and stops with the run.

Every git command aut runs ignores a clone's own hooks, fsmonitor, external diff, textconv,
credential helper and ssh command, so a cloned repo cannot make git run its code.

## What the sink needs

The sink stores the rows and does the reading: aggregates, episodes, active time and its
self-calibration (`time_params`, `app_learned`) all live there, not in aut. It needs:

- for the webhook: an endpoint that checks `X-AUT-Secret` and inserts usage rows
  `ON CONFLICT (event_id, ts) DO NOTHING`;
- for `pg_dsn`: a role that can `INSERT` and `SELECT` on `agents.usage_event`,
  `event_session`, `activity_event`, `time_interval`, `collector_scan`, `commit_outcome`,
  `manual_outcome`, `episode_correction`, `daily_note` and `git_commit_day`, and `SELECT` on the sink-built
  `agents.episode` and `episode_member`, which the review and inspect commands read. Labels are
  read from `activity_event` rows with `kind = 'label'`.

Every table, column and key this client writes is in [CONTRACT.md](../CONTRACT.md), along with the
columns it reads from the sink-built episode views. Those views and `episode_link()` are defined
only in the infrastructure repo. A deploy walkthrough is in [DEPLOY.md](../DEPLOY.md).

## How it stays correct

- **One row per turn**, keyed by a deterministic `event_id`. A re-scan never double-counts.
- **All four token classes are read**: input, output, cache-read and cache-write, plus Codex
  and Pi reasoning tokens (a subset of output, never added to totals). Summing `input_tokens`
  alone is why Claude Code usage is often undercounted.
- **Only typed prompts count as human turns.** Tool results, subagent transcripts, hook output
  and scripted runs are left out.
- **Cursor's local DB is a lower bound** and often lacks the model id. Use `cursor_api` for
  accurate Cursor numbers.

## Troubleshooting

**`label: no llama-server at ...` or `too old for /v1/systemone`.** `aurelis-2b` and `kev-4b` need
`llama-server` build 11669 or newer. `brew install llama.cpp` or `brew upgrade llama.cpp`, and set
`label_llama_server` to its full path if the nightly job's `PATH` lacks it. A `label eval` leaves
those two out and goes on with the others.

**`label: <model> is not fully in the local Hugging Face cache`.** aut reads the model from the
cache only and needs its config and every weight file. Fetch it once with the `hf` CLI that
comes with `huggingface_hub`:

```bash
uvx --from huggingface_hub hf download mlx-community/gemma-4-31b-it-4bit
```

A download stopped half way fails the same check: run it again until it finishes. If you keep
the cache somewhere else (`HF_HOME`), the timer does not see your shell's value: add
`export HF_HOME=...` to `scan.env`.

**`this needs the Postgres driver`** (also inside `scan heartbeat not delivered: ...`). You
set `pg_dsn` but installed aut without the extra. Reinstall with the `[postgres]` (or
`[label]`) install line above, adding `--reinstall`.

**`note: session/activity/time rows not sent over the webhook`.** The webhook carries usage
only. Set `pg_dsn` as well, then fill history with
`aut backfill --sessions-only --activity-only`. Time rows have no backfill.

**Session rows are missing for old scans although `pg_dsn` is set.** Older versions did not send
session rows while the webhook worked. New scans do. Run `aut backfill --sessions-only` once to
fill the history.

**`webhook delivery failed, using transport.pg_dsn`.** The webhook is broken (often a rejected
secret or an expired Cloudflare Access token) and usage is going over Postgres instead. Nothing is
lost, but fix the webhook. The warning prints once per scan and names the failure.

**`transport.pg_dsn reaches <host> without requiring TLS`.** A warning only: the connection still
goes ahead, and libpq may fall back to plaintext. Add `sslmode=require` to the DSN. On a private
link such as Tailscale, `sslmode=disable` says that is intended and silences it.

**The tunnel.** `AUT_TUNNEL_HOST` without `AUT_TUNNEL_SPEC` makes the wrapper refuse to scan
(exit 2, logged in `scan.log`), as does a host or fallback that starts with `-`. Fallback hosts
are tried in order with a 5 s connect timeout, and `scan.log` names the route that delivered
(`tunnel up via primary` or `via fallback N`). Every route unreachable returns a nonzero exit code and arms
`retry-pending`. On macOS the retry job tries again. On systemd the nonzero exit triggers
`Restart=on-failure`. Only the wrapper opens the tunnel:
before running `aut outcomes`, `aut inspect` or another `pg_dsn` command by hand, open it
yourself (`ssh -f -N -L <spec> <host>`).

**A link that goes silent.** When the network drops without closing the connection, the wrapper's
tunnel and each `aut git-days` remote end after about 75 s, and a direct `pg_dsn` connection that
waits for a reply after about 60 s. The failed delivery or read is retried on a later run. These
limits replace `ServerAliveInterval` and `ServerAliveCountMax` from `~/.ssh/config`. For Postgres,
any `keepalives...` setting in the DSN turns the built-in ones off; one in a `pg_service.conf`
file does not, and is replaced. A slow statement is not cut off while the server's machine still
answers. A very slow upload through the tunnel can be: below about 2 kB/s, ssh's own check waits
too long behind the data. Not covered: an ssh connection you already share
through `ControlMaster`, and on Linux a direct connection that drops while rows are being sent
(the system's own limit, often about 15 minutes, applies).

**`transport.webhook_url is set but webhook_secret is missing`.** launchd and systemd do not
see your shell's environment, so an `env:` value is empty there. Put the secret in
`config.toml` (mode 600) or in the unit's environment. The same goes for every `env:` value,
and most fail without an error: an empty `pg_dsn` quietly stops session, activity, time and
heartbeat rows, empty `cf_access_client_*` values drop the Cloudflare Access headers, and an
empty `repo_key_salt` falls back to this machine's random `repo_key.salt`, so repo, branch,
ticket, PR and SHA keys stop matching other machines.

**`... repo_key.salt is missing, but the sink already holds repo keys from machine ...`.** A new
laptop without the old salt. A new salt would make every repo key differ from the old ones, so
`aut scan` (also a dry run), `aut label` and `aut outcomes` stop and send nothing. Copy the old
`repo_key.salt` next to the state file, or set `repo_key_salt` in `config.toml` to its contents
([docs/new-laptop.md](new-laptop.md)).

**`aut label run` labels nothing.** `label_tasks` is empty by default. List the tasks there or
pass `--task`.

**Squash-merged commits show as `abandoned`.** Set `outcome_fetch = true` (and have `gh`
signed in) on the machine that runs `aut outcomes`.
