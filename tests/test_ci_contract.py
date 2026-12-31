import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOSTED_CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
MAIN_CI = (ROOT / ".github" / "workflows" / "main.yml").read_text(encoding="utf-8")
LOCAL_CI = (ROOT / "scripts" / "local-ci.sh").read_text(encoding="utf-8")


def _test_files(text: str) -> set[str]:
    return set(re.findall(r"tests/[\w/]+\.py", text))


def test_local_preflight_runs_every_test_file_the_hosted_ci_runs():
    # Dropping or renaming a required test file in one place must fail here, not pass locally.
    assert _test_files(HOSTED_CI) == _test_files(LOCAL_CI)


@pytest.mark.parametrize("command", ["ruff check .", "mypy"])
def test_local_preflight_runs_the_hosted_lint_commands(command):
    assert command in HOSTED_CI and command in LOCAL_CI


def test_required_gate_waits_for_every_validation_job():
    job_section = HOSTED_CI.split("\njobs:\n", 1)[1]
    jobs = set(re.findall(r"^  ([\w-]+):$", job_section, re.M)) - {"required"}
    needs = re.search(r"^    needs: \[([^\]]*)\]", HOSTED_CI, re.M)
    assert needs and {job.strip() for job in needs.group(1).split(",")} == jobs
    for job in jobs:
        result = re.search(rf"^ +(\w+): \${{{{ needs\.{job}\.result }}}}$", HOSTED_CI, re.M)
        assert result and f'test "${result[1]}" = success' in HOSTED_CI, f"the required gate ignores {job}"


def test_a_release_waits_for_the_platforms_a_pull_request_does_not():
    workflows = ROOT / ".github" / "workflows"
    platforms = (workflows / "platforms.yml").read_text(encoding="utf-8")
    release = (workflows / "release.yml").read_text(encoding="utf-8")
    assert "runs-on: macos-latest" in platforms and "\n  workflow_call:\n" in platforms
    assert "\n  platforms:\n    uses: ./.github/workflows/platforms.yml\n" in release
    assert "\n  publish:\n    needs: [build, platforms]\n" in release


def test_the_windows_parts_cover_every_test_file():
    parts = re.search(r"^        part: \[([\d, ]+)\]$", HOSTED_CI, re.M)
    split = re.search(r"\) % (\d+) -eq \$\{\{ matrix\.part \}\} ", HOSTED_CI)
    assert parts and split and [int(p) for p in parts[1].split(",")] == list(range(int(split[1])))
    assert "':(glob)tests/**/test_*.py'" in HOSTED_CI
    # The parts name their files. One that pytest collects but this pattern misses would skip Windows.
    collected = {p for d in ("evals", "src", "tests") for n in ("test_*.py", "*_test.py")
                 for p in (ROOT / d).rglob(n)}
    assert collected == set((ROOT / "tests").glob("**/test_*.py"))


def test_main_push_runs_the_whole_ci_workflow_unless_the_lookup_says_same():
    caller = MAIN_CI.split("\n  ci:\n", 1)[1]
    assert "if: ${{ !cancelled() && needs.tested.outputs.same != 'true' }}\n" in caller
    assert "uses: ./.github/workflows/ci.yml\n" in caller and "\n  workflow_call:\n" in HOSTED_CI
    # The lookup reads the tested commit from this step name.
    step = "Require every validation job to pass on "
    assert f"- name: {step}${{{{ github.sha }}}}\n" in HOSTED_CI and f'"^{step}(?<sha>' in MAIN_CI


@pytest.mark.skipif(os.name == "nt", reason="the lookup runs in bash on an Ubuntu runner")
@pytest.mark.parametrize(("changed", "same"), [
    ({}, "true"),
    ({"commits/tested": "echo other-tree"}, "false"),
    ({"commits/landed --jq .parents": "true"}, "false"),
    ({"/runs?": "true"}, "false"),
    ({"/jobs?": "true"}, "false"),
    ({"commits/landed --jq .tree": "echo tree; exit 1"}, "false"),
    ({"commits/tested": "echo tree; exit 1"}, "false"),
], ids=["same-tree", "other-tree", "squash", "no-green-run", "no-tested-commit", "landed-error", "tested-error"])
def test_main_lookup_skips_only_for_the_tree_a_green_pull_request_run_tested(tmp_path, changed, same):
    answers = {
        "commits/landed --jq .tree": "echo tree",
        "commits/landed --jq .parents": "echo head",
        "/runs?": "echo 7",
        "/jobs?": "echo tested",
        "commits/tested": "echo tree",
    } | changed
    gh = tmp_path / "gh"
    cases = "\n".join(f"*'{call}'*) {answer} ;;" for call, answer in answers.items())
    gh.write_text(f'#!/bin/sh\ncase "$*" in\n{cases}\n*) exit 1 ;;\nesac\n', encoding="utf-8")
    gh.chmod(0o755)
    lookup = textwrap.dedent(MAIN_CI.split("        run: |\n", 1)[1].split("\n\n  ci:\n", 1)[0])
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-e", "-c", lookup],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "GITHUB_SHA": "landed", "REPO": "repo", "GITHUB_OUTPUT": str(output)},
        check=True,
        timeout=30,
    )
    assert output.read_text(encoding="utf-8") == f"same={same}\n"


def _bash_with_fake_gh(tmp_path, script, env, gh):
    """Run a workflow step with a `gh` written in shell and a `sleep` that does not wait."""
    for name, body in (("gh", gh), ("sleep", "")):
        (tmp_path / name).write_text(f"#!/bin/bash\ncd '{tmp_path}'\n{body}\n", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    return subprocess.run(["bash", "-e", "-c", script], env={"PATH": f"{tmp_path}:{os.environ['PATH']}", **env},
                          capture_output=True, text=True, timeout=60)


def _step(workflow, name):
    return textwrap.dedent(workflow.split(f"- name: {name}\n", 1)[1].split("        run: |\n", 1)[1].split("\n\n  ")[0])


QUEUED, RUNNING, GREEN, RED = "queued", "in_progress", "completed success", "completed failure"
LOST, HUNG, ERROR = "completed cancelled 0", "completed cancelled 7", "error"


@pytest.mark.skipif(os.name == "nt" or not shutil.which("jq"), reason="the gate runs on an Ubuntu runner, with jq")
@pytest.mark.parametrize(("main", "here", "merge"), [
    ([GREEN], [QUEUED], True),
    ([GREEN], [RUNNING, GREEN], True),
    ([GREEN], [RUNNING, RED], False),
    ([GREEN], [RUNNING, ERROR, RED], False),
    ([GREEN], [LOST], True),
    ([GREEN], [HUNG], False),
    ([GREEN], [ERROR] * 9, False),
    ([RED], [QUEUED, RUNNING, GREEN], True),
    ([RED], [QUEUED, LOST, QUEUED], False),
    ([LOST, HUNG, GREEN], [QUEUED], False),
    ([ERROR, RED], [QUEUED], False),
], ids=["no-runner", "waits-green", "waits-red", "error-while-waiting", "lost-runner", "hung", "no-answer",
        "repairs-main", "main-red", "main-hung-before-a-lost-runner", "error-on-main"])
def test_a_red_macos_result_stops_a_merge_but_a_missing_runner_does_not(tmp_path, main, here, merge):
    """`main` holds the runs on main, newest first; `here` is what this pull request's run says next."""
    def answers(name, states):
        for n, state in enumerate(states):
            status, conclusion, runner, *_ = [*state.split(), "", "", ""]
            job = {"name": "test (macos-latest)", "status": status, "conclusion": conclusion or None,
                   "runner_id": int(runner or 5)}
            (tmp_path / f"{name}{n}").write_text(state if state == ERROR else json.dumps({"jobs": [job]}))
    answers("here", here)
    if main[0] == ERROR:                # the first call fails, the next one answers
        (tmp_path / "flaky").touch()
        main = main[1:]
    answers("m", main)
    result = _bash_with_fake_gh(tmp_path, _step(HOSTED_CI, "Refuse a merge that breaks macOS"),
                                {"RUNS": "actions", "HEAD": "head"}, f"""
case "$2" in
*branch=main*) seq 0 {len(main) - 1} ;;
*head_sha=head*) echo here ;;
*/runs/here/*)
    n=$(cat turn 2>/dev/null || echo 0); [ "$n" -ge {len(here) - 1} ] || echo $((n + 1)) >turn
    grep -q '^error' "here$n" && {{ echo '{{"status":"502"}}'; exit 1; }}
    jq -r "$4" "here$n" ;;
*/runs/*) [ -e flaky ] && {{ rm flaky; echo '{{"status":"502"}}'; exit 1; }}
    n=${{2#*/runs/}}; jq -r "$4" "m${{n%%/*}}" ;;
*) exit 1 ;;
esac""")
    assert (result.returncode == 0) is merge, result.stdout + result.stderr


@pytest.mark.skipif(os.name == "nt", reason="the step runs in bash on an Ubuntu runner")
@pytest.mark.parametrize(("macos", "gate", "again"), [
    ("failure", "success", True), ("success", "failure", True), ("success", "success", False),
    ("failure", "failure", False), ("cancelled", "success", False), ("failure", None, False),
])
def test_a_late_macos_result_asks_the_merge_gate_again(tmp_path, macos, gate, again):
    rerun = (ROOT / ".github" / "workflows" / "rerun-lost-runners.yml").read_text(encoding="utf-8")
    result = _bash_with_fake_gh(
        tmp_path, _step(rerun, "Ask the merge gate again when the macOS result changes its answer"),
        {"ACTIONS": "actions", "HEAD": "head", "RESULT": macos}, f"""
case "$*" in
*POST*/jobs/31/rerun) touch again ;;
*head_sha=head*) {"echo 4" if gate else "true"} ;;
*/runs/4/jobs*) echo "31 {gate}" ;;
*) exit 1 ;;
esac""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "again").exists() is again


@pytest.mark.parametrize("module_entrypoint", [False, True], ids=["console", "python-module"])
def test_pytest_entrypoint_preserves_ci_collection(module_entrypoint):
    console = shutil.which("pytest", path=sysconfig.get_path("scripts"))
    assert console, "Install the project's test extra in the current environment."
    command = [sys.executable, "-m", "pytest"] if module_entrypoint else [console]
    result = subprocess.run(
        [*command, "--collect-only", "-q", "tests/improve/test_studies_decision.py"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if module_entrypoint:
        assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
        assert "Run the pytest console script" in result.stderr
    else:
        assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
        assert "test_scoped_code_effect_requires_positive_delta_and_quality" in result.stdout


def test_local_preflight_keeps_the_speedups_that_hold_it_under_a_minute():
    # Each one cut the run by a measurable share on macOS; losing one silently brings the budget back.
    assert "aut.noindex" in LOCAL_CI, "scratch must stay where Spotlight does not index it"
    assert "xcrun --find git" in LOCAL_CI, "the real git must come before the /usr/bin/git shim"
    assert 'export TMPDIR="$scratch/t"' in LOCAL_CI, "tests' temp files belong in that scratch"


@pytest.mark.skipif(sys.platform == "win32", reason="the local preflight runs on macOS and Linux")
@pytest.mark.parametrize("killed", [False, True], ids=["finished", "killed"])
def test_second_local_check_waits_until_the_first_is_gone(tmp_path, killed):
    functions, _ = LOCAL_CI.split("\ncase ${1:-} in")
    # The real lock may be held by the preflight that runs this test.
    assert "/tmp/aut-preflight." in functions
    script = functions.replace("/tmp/aut-preflight.", f"{tmp_path}/lock.") + """
        name=$1 log=$2
        monotonic_seconds() { echo "$name clock" >>"$log"; echo 0; }
        check() { echo "$name check" >>"$log"; echo started; read -r _ || true; }
        check_with_budget
    """
    log = tmp_path / "log"

    def start(name: str, stdin: int) -> subprocess.Popen[str]:
        return subprocess.Popen(
            ["bash", "-c", script, str(ROOT / "scripts" / "local-ci.sh"), name, str(log)],
            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    with start("first", subprocess.PIPE) as first:
        assert first.stdin and first.stdout
        first.stdout.readline()
        with start("second", subprocess.DEVNULL) as second:
            assert second.stderr
            message = second.stderr.readline()
            try:
                if killed:      # only the shell: its check still runs and must not keep the lock
                    first.kill()
                else:
                    first.stdin.close()
                output, _ = second.communicate(timeout=30)
            finally:
                first.stdin.close()
    assert message.startswith("Waiting for another local check")
    assert "Local preflight passed" in output
    first_run = ["first clock", "first check"] + ([] if killed else ["first clock"])
    assert log.read_text().splitlines() == [*first_run, "second clock", "second check", "second clock"]


def test_a_commit_in_a_test_repo_starts_no_background_maintenance(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    done = subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "commit", "-q", "--allow-empty", "-m", "c"],
                          env=os.environ | {"GIT_TRACE": "1"}, capture_output=True, text=True, check=True)
    assert "commit" in done.stderr and "maintenance" not in done.stderr
