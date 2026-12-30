# Investigate coding-agent sessions with AUT

Search across agent sessions, cite captured events, and compare a failed attempt with a clean one.
Use the CLI from a shell or give an agent the same operations through MCP. Both read a selected
audit or a portable evidence bundle.

## Capture a project

```sh
aut evidence capture --project /path/to/repo --days 7 --limit 20
aut evidence --audit AUDIT_ID describe --text-coverage
aut evidence --audit AUDIT_ID search --status error
aut evidence --audit AUDIT_ID search --mode exact --query "Operation not permitted"
aut evidence --audit AUDIT_ID search --mode ranked --query "permissions cache"
aut evidence --audit AUDIT_ID session SESSION_ID
aut evidence --audit AUDIT_ID context SESSION_ID EVENT_ID
aut evidence --audit AUDIT_ID event SESSION_ID EVENT_ID
aut evidence --audit AUDIT_ID commits COMMIT_SHA
aut evidence --audit AUDIT_ID compare FAILED_SESSION_ID CLEAN_SESSION_ID
```

Auto is the default. It combines word and semantic ranking when a local model is configured and
can index the selected events. It gives phrase hits priority. Without a usable model it uses
SQLite FTS5 BM25. The response reports the actual `search_mode` and any fallback reason.
A search without text lists events using the supplied filters.

To repeat a search across the CLI, MCP, and a Python recipe, use the same audit, content
mode, filters, and explicit search mode. Pass the cursor back with the same arguments.

Exact mode matches literal substrings. Ranked mode uses BM25 to match words
in any order and puts exact phrases first. A running MCP server reuses an in-memory index for
queries and pages that use the same filters. It rebuilds the index when the filters or source
files change. Each CLI invocation builds a fresh index. Narrow the filters if the index would
exceed 50,000 events or 64 MiB. Metadata-only scope supports filters without text search.

Use exact search for URLs, command fragments, and error strings. Use ranked search for words.
Use sessions mode to find more than one attempt. Each item cites the best ranked event for its
session. The page limit counts sessions, and `matching_events` counts word matches under the filters.
Narrow to one session with `--session-id` and skip inspected sessions with repeatable
`--exclude-session`. Apply `--kind`, `--status` or date filters when you know what to look for.

```sh
aut evidence --audit AUDIT_ID search --mode sessions --query "cache permissions"
aut evidence --audit AUDIT_ID search --session-id SESSION_ID --kind result --mode exact --query "Permission denied"
aut evidence --audit AUDIT_ID context SESSION_ID EVENT_ID --radius 2 --limit 2000
```

Context returns the anchor, its recorded tool counterpart, and nearby events. It keeps the linked
event even when it falls outside the radius. `link_status` distinguishes a missing call or result
from an event type that has no tool link. The limit is characters per event. Read longer text
with `event` and the returned `next_offset`. Context also works on metadata-only bundles.

Pair inspection gives an agent evidence of what ran and what happened. Compare independent
attempts before treating a match count as evidence of a recurring pattern.

## Save the sessions you choose

A capture takes recent sessions: up to 200, from the last 90 days at most. To save older ones,
name them by their session ID. Their age does not matter while the log is on this machine.

```sh
aut evidence capture --session SESSION_UUID --session OTHER_SESSION_UUID
```

Any tool that searches your agent history can supply the IDs. For example,
[Funes](https://github.com/huggingface/funes) prints one after `get` in each result. AUT does not
need or call it.

```sh
funes recall "database migration failed halfway" --oneline
aut evidence capture --session ID_FROM_THE_RESULT
```

The report lists each session it did not save under `not_saved`, with the reason. If it saved
none, the command fails and prints the reasons. Sub-agent sessions and Cursor chats started by
`aut cursor-run` are not saved. A session that is still active needs a later try or a lower `--idle-s`.
`--session` ignores `--days` and `--limit`, and cannot be combined with `--project`. It also reads
compressed Codex logs, which needs the `zstd` command. A session can have two logs that differ, such as a copy in another
profile. AUT saves both and marks them as ambiguous. For a log over 16 MiB, AUT keeps the most
recent part; raise the budget with `--max-mib`. Named sessions stay on this machine: run
`aut evidence --audit AUDIT_ID observe` to send them to a configured receiver.

## List, grep, and read captured evidence

Use these commands the way you use a directory listing, a literal grep, and a file read.
Session and event IDs address records inside the selected audit or bundle.

```sh
aut evidence --audit AUDIT_ID list-sessions --agent codex
aut evidence --audit AUDIT_ID session SESSION_ID --limit 30
aut evidence --audit AUDIT_ID search --mode exact --kind call --query 'rg --files'
aut evidence --audit AUDIT_ID search --mode exact --tool file_change \
  --argument-path /file --query docs/evidence.md
aut evidence --audit AUDIT_ID context SESSION_ID EVENT_ID --radius 1
```

`list-sessions` pages summaries, including sessions with no matching events. Use the summary
`id` for subsequent reads. Exact search matches case-insensitive substrings in authorized event
text. A JSON pointer such as `/path` or `/edits/0/file` restricts search to that recorded tool
argument. Field search examines call events. For a plain shell input, use literal call search or
the empty pointer `--argument-path ''` to search the recorded input as a whole.

A pointer selects recorded data. AUT skips missing fields, clipped input, and text it cannot read
as JSON. An exact page reports resolved and unavailable fields among the calls it visited. Ranked
search counts indexed fields. Follow cursors before concluding that no available call matches.
Field search works with full or redacted access. In redacted mode, redaction can obscure fields.

## Search by meaning on this machine

Install the optional `semantic` extra in a Python environment supported by its dependencies.
Supply a local MiniLM-compatible sentence model directory with Hugging Face configuration, a
fast tokenizer and safetensors weights. AUT uses mean pooling and cosine similarity. It uses
MPS on supported Apple hardware and CPU elsewhere. The model loads from local files and the
index stays in memory. With the pinned-wheel installer, pass `--semantic` to include its dependencies.
The base install needs only SQLite for word ranking.

```sh
pip install 'agent-usage-tracker[semantic]'
aut evidence --audit AUDIT_ID --embedding-model /path/to/model \
  search --mode hybrid --kind reply --query "Where did the temporary database go?"
```

Semantic mode ranks by the best scoring passage from each event. Hybrid mode adds reciprocal
ranks from word and semantic search, and each hit exposes its two ranks. Both modes can return
a candidate even when the audit contains no answer. Check the cited text and report when it
gives insufficient evidence. Use `--group-by-session` to keep the best event per session.
For these modes, `matching_events` counts all ranked candidates for the session, including
semantic candidates. It does not measure confirmed occurrences.

Modes share the same event filters and content grant. Narrow the scope if it exceeds 8,192
embedding passages. A running MCP server reuses the last scope in memory. Changing filters
can rebuild it. Each CLI process starts without an index. For MCP, put `--embedding-model`
before `mcp` in the server arguments. Set `AUT_EVIDENCE_EMBEDDING_MODEL` to make a local model
available to default searches. The explicit flag takes precedence over the environment variable.
With automatic search, a scope that exceeds the passage limit falls back to BM25.
Explicit semantic and hybrid searches report the limit so the caller can narrow the filters.

## Measure retrieval against known evidence

Save a local evaluation set for a frozen audit. Give each question one or more acceptable
`[session_id, event_id]` labels. Use an empty label list for a known no-answer question.
Collect questions before reading the logs when possible. Include literal identifiers, paraphrases,
tool results, and cases that require an answer from multiple sessions.

```json
{
  "version": 1,
  "audit_id": "AUDIT_ID",
  "content": "full",
  "cases": [
    {
      "id": "setup",
      "category": "paraphrase",
      "query": "Why did setup stop before installing dependencies?",
      "filters": {"kind": "result"},
      "relevant": [["SESSION_ID", "EVENT_ID"]]
    }
  ]
}
```

```sh
aut evidence --audit AUDIT_ID evaluate questions.json --limit 5
aut evidence --audit AUDIT_ID --embedding-model /path/to/model \
  evaluate questions.json --mode ranked --mode semantic --mode hybrid
```

The report gives per-question event and session rank, recall, serialized result size, and search
time. No-answer controls report how often search returned empty. Evaluate answer correctness
separately using the cited events. Keep the input labels with the private audit they refer to.

## Read and verify a citation

Copy the full audit, session, and event IDs from the JSON results. Follow search's `next_cursor`
with the same filters. An empty search page can still have a cursor when the scan budget runs out.
Session results list event references. Supported native Codex turns link the completed turn to its
recorded model and workspace. Metadata-only clients can see the status and source location.
Read a referenced event and follow `next_offset` to read its
remaining text. Commit lookup cites a matched Git call and result. A short recorded prefix can
match more than one commit. AUT reports the prefix as captured. Redacted and metadata scopes omit
command-derived IDs that match a redaction rule. Comparison shows event counts and the first difference in the observed tool
sequence. A missing result stays unknown. The comparison does not infer why two runs differed.

For a completed T3 run with a ready workspace checkpoint, AUT resolves its local Git ref
when it captures the audit. Open the boundary event to see the checkpoint time and, with
full or redacted access, the ref and commit. This is the workspace state saved by T3 after a run.
Ordinary-work studies still verify turn-start setup from the evidence recorded for that turn.
If you already have a checkpoint SHA, use
`aut evidence --audit AUDIT_ID commits CHECKPOINT_SHA --source checkpoint` to find its run.
MCP accepts the same `source` option.

The project filter includes its Git worktrees and excludes sessions with recorded directories in
other repositories. T3 applies the thread limit within that project.
The filter cannot infer where unrecorded tool activity took place. Select explicit
sessions before sharing externally. Use `--workspace` or `--tool` to filter on recorded labels. Capture uses AUT's existing Claude Code, Codex, Pi,
Cursor CLI, and T3 Code sources and preserves their coverage limits. It skips recently active
sources by default. Session and event IDs refer to frozen evidence. A fresh capture can include
new events and produce a new ID.

If a session reports a byte cap, capture the project again with a larger per-source budget.
For example, use `aut evidence --content redacted capture --project /path/to/repo --max-mib 64`.
The default is 16 MiB. The audit records the budget and reports any remaining capture gaps.

## Choose what the client can read

Put `--content` before the operation, for example
`aut evidence --audit AUDIT_ID --content redacted event SESSION_ID EVENT_ID`.

| Mode | Result |
| --- | --- |
| `full` (default) | Unredacted text available from the selected capture. |
| `redacted` | Text with recognized secrets and identifiers masked. Review it before sharing. |
| `metadata` | Event references, kinds, counts, and coverage. Text search is unavailable. |

Running `aut evidence capture` authorizes a new private copy of available text in the AUT improvement
store. It retains normalized text, subject to each source's capture budget and exclusions.
Existing audits may contain only clipped, redacted text. Such events report `snapshot_redacted`
when the client requests their text. This includes a restored snapshot without its full-text record.
Capture the source again if it is still available.

Full text lives in separate private records. Existing judges, drafts, and the usage sink still
receive their existing inputs. Default restic backups exclude these records in the standard store
and the store named by `AUT_IMPROVE_ROOT`. Add the full-content directory to `backup_excludes`
when a different `--root` sits inside a backed-up path. Use `aut evidence --content redacted capture` to save only the
standard redacted snapshots. Bundles and MCP clients can narrow their content mode; they cannot
recover text omitted at capture or export. A local process can still pass a response to a hosted
model through its client. Choose the content mode and client together.

## Connect a local MCP client

Install the optional MCP extra in the environment that supplies `aut`.

```sh
pip install 'agent-usage-tracker[mcp]'
```

Set the client's MCP command to the absolute path to `aut`. Pass these arguments:

```json
["evidence", "--audit", "AUDIT_ID", "mcp"]
```

Use the same `--root` as capture if you use a custom store. Add `--content redacted` before
`mcp` to mask text. The server exposes `describe`, `list_sessions`, `search`, `session`, `event`, `context`,
`compare`, `commits`, `case`, `ordinary_work`, and `retries` with the same scope and results as the CLI.
It provides read operations only.

An example prompt for the connected agent:

> Find recent setup failures and a comparable successful attempt. Cite the failed call and its
> result, list the differences you can observe, and propose one change we can test. State any
> missing context that affects the diagnosis.

## Read the evidence from another machine

Export the exact sessions you want to share:

```sh
aut evidence --audit AUDIT_ID --content redacted export investigation.json SESSION_ID OTHER_SESSION_ID
aut evidence --bundle investigation.json search --status error
```

Transfer the file through a channel you choose. A bundle is private plain JSON with an integrity
checksum. It can be opened without the original logs or store. AUT refuses to overwrite an existing
bundle. Treat a bundle as saved data. Revoke client access by stopping the server or replacing its
token. Copies recipients already have remain readable.

On a private host, load a bundle or use an audit already on that host. Supply a unique random
URL-safe token of 32 to 128 characters through `AUT_EVIDENCE_TOKEN`. For example, generate it with
`python -c 'import secrets; print(secrets.token_urlsafe(32))'` and store it with the service's secrets.

```sh
aut evidence --bundle investigation.json mcp --transport http --port 8765
ssh -N -L 8765:127.0.0.1:8765 user@host
```

Run the first command on the evidence host and the second on the client machine. Configure a client
that supports custom bearer headers to use `http://127.0.0.1:8765/mcp` with that token. The service
binds to loopback and scopes one token to the selected evidence. It supports explicit bearer
credentials over the tunnel. It does not run an OAuth authorization server or a multi-tenant
service. The host's normal AUT usage sink does not provide transcript access.

## Follow linked tool results

Codex native logs can contain web-search results that the T3 projection omits.
AUT uses a native result only when its recorded item ID matches one result in the corroborated
native turn. The result has a `source_result` reference to its native event. Select both
snapshots when exporting a bundle that needs the reference. The T3 case keeps the redacted text.
Read the native event with full content access if you need the captured original.

Claude Code web-search result blocks are captured directly when present. Pi and Cursor records
with a missing result payload leave a tool gap. An unlinked or ambiguous search result leaves a gap. A clipped result keeps its reference
and still leaves the T3 run incomplete. Other gaps still apply when a result is recovered.

## Find retries across sessions

```sh
aut evidence --audit AUDIT_ID retries
aut evidence --audit AUDIT_ID retries --tool Edit --minimum-sessions 1
```

The query groups retries by agent and tool. It counts occurrences and distinct source sessions.
The default requires two distinct source sessions. Duplicate incidents in snapshots count once. An observed result takes precedence over a missing
one. If snapshots show conflicting observed outcomes, the query excludes that incident and
increments `conflicting_incidents`.
Divergent snapshots and linked supplemental sources do not contribute to the counts.
The result shows identical and changed-argument match counts and the observed result statuses.
A group can contain several causes. Use its example event IDs to inspect the original failure
and intervening actions before choosing a case.

The query returns up to ten examples per group from distinct sources. Capture gaps can hide
other retries. Metadata mode omits tool names. This query requires a local audit because evidence
bundles omit the private request fingerprints.

Freeze a discovery case with the example's `session_id` and `error_result`.
Find a comparable successful attempt and freeze its result as a control.
Use one acceptance criterion across both in a [private study](improvement-studies.md).

## Turn an observation into a repair

Freeze selected attempts in the private store. This creates the same type of case AUT uses for
proposals and studies. It does not run a judge.

```sh
aut evidence --audit AUDIT_ID freeze-case FAILED_SESSION_ID FAILED_EVENT_ID
aut evidence --audit AUDIT_ID freeze-case CLEAN_SESSION_ID CLEAN_EVENT_ID
aut evidence --audit AUDIT_ID compare FAILED_CASE_ID CLEAN_CASE_ID --cases
```

A case from a successful run can preserve a workflow worth reusing. Case results list commit IDs
observed in matched Git tool results when the capture contains them. Use the failing case when
drafting a repair. Set an explicit scope and target for the proposed change.

```sh
aut improve propose --case FAILED_CASE_ID --scope /path/to/repo \
  --target /path/to/repo/AGENTS.md --before-file before.txt --after-file after.txt
```

Use the same improvement root for both commands. The
[study workflow](improvement-studies.md) links the candidate to the original evidence. Test an
isolated baseline and candidate with the same acceptance check. Record the result and compare
fresh eligible work before claiming a lasting benefit. The source configuration changes only
through the existing review and adoption process.

For a rule you can check mechanically, add the smallest test or lint check that rejects the
observed mistake. Run it against a known bad example and an allowed example. For example,
AUT rejects `python -m pytest` before collection because it can hide import errors.
The check runs both entry points against the same test file.

## Propose a project skill from successful work

Open the successful attempts and freeze their case IDs. Ask the reviewing agent to write a draft
`SKILL.md` with a matching `name`, a `description`, and the instructions. Cite at least two independent
sessions from the same project. Each citation identifies a successful result matched to a captured
call. AUT records the supporting cases and any observed commit IDs.

```sh
aut evidence --audit AUDIT_ID propose-skill --scope /path/to/repo \
  --target .agents/skills/check-setup/SKILL.md --draft-file draft.md \
  --proof CASE_ID:EVENT_ID --proof OTHER_CASE_ID:OTHER_EVENT_ID \
  --candidate /path/outside/the/repo
```

Review the proposal with `aut improve inbox list` and the existing review workflow. AUT can prepare
an addition or update, and stage it in the independent candidate. A new file has a null baseline
hash. To trial the addition, explicitly list the file with a null value in `files.baseline`. List its
SHA-256 hash in `files.candidate`. This binds the trial to the absence of the skill before the change.
A successful tool result is evidence for the cited step. Review whether the proposed instructions
apply to the whole workflow before you adopt the skill.

## Run a programmable investigation

A recipe can use evidence from one session to decide what to search for in another.
Give it explicit audits or bundles, then return citations, a timeline, a hypothesis,
or a statistic with its counting rule.

```sh
pip install 'agent-usage-tracker[code]'
aut evidence code-catalog
aut evidence --audit FIRST --content redacted run-code follow.py --include-audit SECOND --save
```

For example, put this program in `follow.py`. It takes a lead from a match in the
first audit and searches the second. The last expression becomes the JSON result.

```python
seed = read("search", query="setup failed", limit=1)
found = []
if seed["data"]["items"]:
    query = seed["data"]["items"][0]["preview"].split()[-1]
    cursor = ""
    while cursor is not None:
        page = read("search", scope="2", lead=seed["receipt"], query=query, cursor=cursor)
        for hit in page["data"]["items"]:
            found.append({"session_id": hit["session_id"], "event_id": hit["event_id"]})
        cursor = page["data"]["next_cursor"]
found
```

Use `-` in place of the path to read source from stdin. Pass a JSON object with
`--params` to populate the program's `params` variable. The `scopes` variable lists
the actual coverage and content grant per source. Scope `1` is the main audit or
bundle. Additional audits come next, followed by additional bundles. Each type
retains command-line order. Bundles can narrow the content grant. Code mode
defaults to redacted access. Pass `--content full` for a private local investigation.
Existing recipes keep exact search when they omit `mode`. Request `mode="auto"` to use the
operator's configured ranking, or select a mode for each step. Model-enabled workers have
a 30-second wall limit for model startup and evidence reads. Other recipes have 12 seconds.
Both have the same sandbox compute, call, and output limits.

Use a single recipe to find a structured edit and read its paired result:

```python
hits = read("search", mode="exact", tool="file_change",
            argument_path="/file", query=params["path"], limit=1)
found = []
for hit in hits["data"]["items"]:
    pair = read("context", lead=hits["receipt"], session_id=hit["session_id"],
                event_id=hit["event_id"], radius=0, limit=500)
    found.append({"session": hit["session_id"], "call": hit["event_id"],
                  "result": pair["data"]["counterpart"]})
found
```

The catalog lists the read operations, their parameters, and defaults. Set `lead`
to an earlier read's receipt to record which observation motivated a later read.
Each successful read records available event references, a result digest, and
whether a further page was offered. Continue an empty page if it has a cursor.
Check scope and session coverage before drawing conclusions. A returned citation
identifies an observed record. A person or a reviewed rule must check what it
supports. Snapshot IDs may repeat across audits or change after a recapture.
When comparing distinct source sessions, use an available source identity and
report cases where it is unknown. The readers expose recorded Git outcomes and
study evidence. They require independently verified links for joins with usage
or records outside the selected evidence.

Recipes run in fresh local Monty sessions. The runner limits source size, host
calls, evidence bytes, output, and wall time. Failed execution reports an error.
Recipes use the Python subset supported by Monty. They get no general host
filesystem, network, or shell operations. Plan a stopping rule for recursive
searches, and report which leads you left open if you stop early.

Save a run with `--save` to keep its program, parameters, scopes, and read receipts
in the private AUT store. Saving can retain sensitive text in a program or its
parameters. The default AUT backup exclusions cover this directory under the
standard store and `AUT_IMPROVE_ROOT`. Add a backup exclusion when using a different
`--root` inside a backed-up directory.

```sh
aut evidence --audit FIRST replay-code RUN_ID --include-audit SECOND
aut evidence --audit NEW_FIRST run-code --recipe RUN_ID --include-audit NEW_SECOND
```

Replay checks the original scope and compares the result and read record with the
saved digest. Deleted inputs can prevent replay. Changes in AUT or Monty versions
can change the digest. Use `--recipe` to run the same program on new inputs and
optionally pass new parameters.

Install `agent-usage-tracker[mcp,code]` to use a recipe through MCP. If you use
the pinned-wheel runtime installer, pass `--code` to include both optional dependencies. Add `--code`
to the server arguments after `mcp` and include any additional scopes there.
The server adds `code_catalog` and `run_code(source, params)`. The client receives
the result under the connection's grant. Restart the MCP server to select a
changed bundle. A client connected to a hosted model can
forward that result. Session observability settings govern a separate delivery
path.

## Send session evidence to a configured receiver

Set `AUT_SESSION_OBSERVABILITY_URL` to an HTTPS endpoint that accepts AUT evidence
bundle JSON by POST. Loopback HTTP is available for local development. Set
`AUT_SESSION_OBSERVABILITY_TOKEN` if your receiver requires bearer authentication.
AUT uses a dedicated endpoint for session evidence. The existing usage sink
continues to receive usage data.

With a destination configured, `aut evidence capture` sends the new audit with
redacted content by default. Set `AUT_SESSION_OBSERVABILITY=metadata` for event
references and coverage, `full` for available raw session text, or `off` to stop
delivery. Use `capture --no-observe` to keep a single capture local. A capture or
bundle can further restrict what is sent. A capture with `--session` is never sent on its own. Redaction masks recognized patterns.
Review the content policy and the receiver's retention before sharing private work.

A delivery failure appears in the capture's JSON as `observability.status=failed`.
The private audit remains available. Retry with
`aut evidence --audit AUDIT_ID observe`, or select a bundle to deliver a smaller
set of sessions. The request carries an `Idempotency-Key` that matches the bundle
digest. A receiver can use it to deduplicate identical deliveries.

## Discover patterns in your work

Use discovery to follow questions that arise from the evidence. It can compare decisions across
projects, find a counterexample, or keep an unanswered question for another run.

```sh
aut evidence discover
aut evidence --audit RECENT discover --include-audit OLDER \
  --question "Where did an explanation change the next instruction?"
aut evidence --audit AUDIT --content redacted context SESSION EVENT
```

`discover` runs a local cached MLX instruct model and bounded Code Mode searches over saved
redacted audits. Install the `label` and `code` extras, or use the stable runtime installer with
`--code`. The default model is `mlx-community/Qwen3-4B-Instruct-2507-4bit`.
Pass `--model` for another model already in your cache. Discovery uses the newest three saved audits
by default. Select up to four distinct audits explicitly and use `--rounds` to limit follow-up.

Code Mode records which source prompted each search and saves replayable receipts.
`context --focus "matching phrase"` keeps the matching part of a long event in view. AUT uses the
local Git workspace to identify projects. Missing workspace or source identity stays visible.
Two records of the same native session cannot support a comparison. Separate sessions may still
belong to one task, so review the cited context before counting recurrence.

The private HTML digest shows model-proposed findings, open leads and coverage. It includes only
captured excerpts. Candidate counts describe the searches that ran. They do not measure how often
a pattern occurs. The same question, model revision and audit selection reuse the latest report.
With new audits, the investigator sees the previous run's open questions and identifies evidence
pairs it has already reported.

For recurring local review, use the pinned Python from the runtime installer in
`packaging/launchd/dev.aut.discover.plist`. Replace its placeholders with absolute paths to the
runtime and existing private store, then load it as a user LaunchAgent. The sample runs on Sunday
at 09:15 local time. AUT saves the digest under `discoveries/` in that store.
Default backups exclude its reports, pointers, and Code Mode run records for the standard store
and the store set by `AUT_IMPROVE_ROOT`. For another `--root`, exclude those directories from backups
explicitly. The command never applies a proposed practice.
