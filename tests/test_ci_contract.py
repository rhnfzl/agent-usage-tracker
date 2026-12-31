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


@pytest.mark.skipif(os.name == "nt", reason="the gate runs in bash on an Ubuntu runner")
@pytest.mark.parametrize(("main", "here", "merge"), [
    ("completed success", ["queued -"], True),
    ("completed success", ["in_progress -", "completed success"], True),
    ("completed success", ["in_progress -", "completed failure"], False),
    ("completed success", ["completed failure"], False),
    ("completed success", ["completed cancelled"], True),
    ("", [""], True),
    ("completed failure", ["queued -", "in_progress -", "completed success"], True),
    ("completed failure", ["queued -", "completed cancelled", "queued -"], False),
    ("completed cancelled\ncompleted failure", ["queued -"], False),
], ids=["no-runner", "waits-green", "waits-red", "red", "lost-runner", "api-error", "repairs-main",
        "main-red", "main-red-before-a-lost-runner"])
def test_a_red_macos_result_stops_a_merge_but_a_missing_runner_does_not(tmp_path, main, here, merge):
    """`main` holds the last runs on main, newest first; `here` what this pull request's run says next."""
    (tmp_path / "main").write_text(main + "\n", encoding="utf-8")
    (tmp_path / "here").write_text("\n".join(here) + "\n", encoding="utf-8")
    gh = tmp_path / "gh"
    gh.write_text(f"""#!/bin/sh
cd '{tmp_path}'
case "$2" in
*branch=main*) [ -s main ] && grep -c . main | xargs seq 1 | sed 's/^/m/' ;;
*head_sha=head*) echo here ;;
*/runs/m*) n=${{2#*/runs/m}}; sed -n "${{n%%/*}}p" main ;;
*/runs/here/*) line=$(head -n 1 here); [ "$(wc -l < here)" -gt 1 ] && sed -i.bak 1d here; [ -n "$line" ] && echo "$line" ;;
*) exit 1 ;;
esac
""", encoding="utf-8")
    (tmp_path / "sleep").write_text("#!/bin/sh\n", encoding="utf-8")
    for tool in (gh, tmp_path / "sleep"):
        tool.chmod(0o755)
    step = HOSTED_CI.split("      - name: Refuse a merge that breaks macOS\n", 1)[1]
    result = subprocess.run(
        ["bash", "-e", "-c", textwrap.dedent(step.split("        run: |\n", 1)[1])],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "RUNS": "actions", "HEAD": "head"},
        capture_output=True, text=True, timeout=60)
    assert (result.returncode == 0) is merge, result.stdout + result.stderr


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
