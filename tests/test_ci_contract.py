import os
import re
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOSTED_CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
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
