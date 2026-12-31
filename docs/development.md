# Development

From a checkout:

In restricted agent sessions, keep uv's cache inside the checkout before running these commands:

```bash
export UV_CACHE_DIR="$PWD/.agent-harness/uv-cache"
```

```bash
uv venv
uv pip install -e ".[test,postgres]" ruff==0.15.11 mypy==2.4.1
uv run --no-sync pytest -q
uv run --no-sync ruff check .
uv run --no-sync mypy
```

For feedback before committing, run the same Ruff and mypy commands as CI:

```bash
uv run --no-sync ruff check . && uv run --no-sync mypy
```

You can add that line to your existing pre-commit hook. It checks the working tree.
For a full test run with the same three workers as CI:

```bash
uv run --no-sync pytest -q -n 3 --dist worksteal --max-worker-restart=0 --durations=15
```

The [CI workflow](../.github/workflows/ci.yml) defines the hosted checks. The `CI required` check passes once all of them succeed.
macOS runs in the separate [Platforms workflow](../.github/workflows/platforms.yml), because GitHub often has no free macOS runner for minutes. It also runs Windows on Python 3.12 to 3.14 after each merge; a pull request tests Windows on 3.11 and 3.15 only. A pull request does not wait for a macOS runner. If its macOS tests already run when the other checks end, `CI required` waits for them. If they fail later, `CI required` runs again and turns red. A pull request that merges before its macOS result can still bring a macOS bug to `main`. From then on `CI required` lets a pull request through only when its own macOS tests passed, until `main` is green again. A release always waits, and publishes nothing until every platform passes.
In GitHub's branch protection for `main`, require a pull request and the `CI required` check from GitHub Actions.
Require branches to be up to date before merging, and apply the rule to administrators.
After a merge, [CI on main](../.github/workflows/main.yml) checks whether the pull request run already tested exactly the files that landed.
If it did, the matrix is skipped. In every other case, such as a squash merge or a GitHub API error, the full CI workflow runs on `main`.
To run the full matrix on a skipped commit, choose "Re-run all jobs" on that run.
SQL integration tests require a scratch database on a TimescaleDB server and `psql`, through `AUT_TEST_PG_DSN` with a literal IP address and port; otherwise those tests skip.

## Local preflight and packages

Run these commands on macOS or Linux with `uv`, Docker Compose, `psql`, and Perl with `shasum` available.

```bash
./scripts/local-ci.sh quick
./scripts/local-ci.sh check
./scripts/local-ci.sh package HEAD
```

`quick` runs Ruff. `check` runs Ruff, mypy, the two suite time zones, the MCP suite, and the SQL and Compose checks.
These checks run concurrently. The preflight reserves cores for other checks and uses up to eight pytest workers per time zone.
Set `AUT_CI_WORKERS` to lower the worker count per time zone if the machine is busy.
It uses a disposable TimescaleDB container on a random loopback port.
The preflight defaults to Python 3.11. Set `AUT_CI_PYTHON` to test another supported version.
For the Mac batch publisher, pass `./scripts/local-ci.sh quick` as `--light` and `./scripts/local-ci.sh check` as `--full`.
The full local preflight fails above 60 seconds, including dependency setup and cleanup.
Only one full check per user runs at a time. A second one waits for the first, and that wait does not count toward the limit.
To stay inside that limit on macOS, the preflight keeps its scratch under `aut.noindex/` (Spotlight skips it) and puts the real `git` binary ahead of the `/usr/bin/git` shim, which launches git twice per call.
The summary line prints the load before the run, so a slow result on a busy machine is explained; the limit does not change.
Successful unit-test scratch directories are removed as the tests finish.
The MCP and code-mode tests share one test environment.
It lets every check finish and reports the results before rejecting an over-budget run.
GitHub still runs the required platform matrix for the pull request. That run has its own runner queue and timing. When GitHub has no free runner for a job, it cancels that job after 15 minutes and the run goes red. `rerun-lost-runners.yml` then starts the lost jobs again, up to three times, unless another job really failed.

`package` builds a wheel from the source distribution of the named commit.
It checks both distributions, installs the wheel in isolation, and saves the artifacts under `dist/local-<short-commit>/`.
The directory contains `SOURCE_COMMIT` and `SHA256SUMS` for deployment verification.
Build from the merged commit when preparing a deployment candidate.
Check the bundle with `shasum -a 256 -c SHA256SUMS` from its output directory.
Use the verified wheel with the [standalone runtime installer](improvement.md#install-a-stable-runtime) to stage an upgrade before switching a timer.

To release, raise `__version__` in `src/agent_usage_tracker/__init__.py` to a new `X.Y.Z` version and merge the PR.
[Tag release](../.github/workflows/tag-release.yml) creates `v<version>` on the merged commit and starts
[Release](../.github/workflows/release.yml) on that tag. The build checks that the tag matches the package version.
Release publishes to PyPI through trusted publishing, then creates the GitHub Release for that tag.
For a failed run, rerun the failed jobs from GitHub Actions. Do this also when a release got no macOS runner: GitHub starts no follow-up workflow for a release that another workflow started, so `rerun-lost-runners.yml` cannot do it.
Use synthetic fixtures in public contributions. Keep session logs, personal labels, and private benchmarks out of commits.
