"""Properties that pin the git-safety, commit-detection, redaction and outcome-key fixes.

Each test states an invariant for every input of a given shape. The short SHA(s) in a docstring
name the commit(s) whose bug the invariant closes.

Examples that run git copy a template repository built once per module instead of building one
from scratch, and write refs and config files directly where a test needs only their content.
Each git launch costs tens of milliseconds, so the examples that launch git are few.

Not covered here: d05949e (feature: the owner's commits per day), and the 12-hex sha_refs cap of
62c0098 (superseded by the keyed refs of f9a9010). The idle-turn close of 62c0098 is outside
this file's git and redaction topic and is not covered here.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Iterator
from unittest import mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from agent_usage_tracker import git_days
from agent_usage_tracker import outcome_git as og
from agent_usage_tracker import outcomes as oc
from agent_usage_tracker.collectors import commits as cm
from agent_usage_tracker.collectors import session_digest
from agent_usage_tracker.collectors.activity_common import Link, drop_raw_shas, sha_key
from agent_usage_tracker.git_safe import git_argv, git_env
from agent_usage_tracker.redact import redact
from agent_usage_tracker.repo_keys import RepoKeys, repo_identity

DAY = 86400
NOW = time.time()
SALT = "property-test-salt-0123456789abcdef"
sigalrm_only = pytest.mark.skipif(
    not hasattr(signal, "SIGALRM"), reason="SIGALRM is POSIX-only; it stops a stalled call"
)
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the traps are POSIX scripts")


@pytest.fixture(autouse=True, scope="module")
def _isolated_git_config() -> Iterator[None]:
    """The user's git config never reaches a property (and a property may swap it per example)."""
    with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}):
        yield


@contextmanager
def _deadline(seconds: float) -> Iterator[None]:
    """Raise TimeoutError in the calling thread when the block runs longer than `seconds`, so a
    regex or a pipe that stalls fails the example instead of hanging the run."""

    def fire(_signum: int, _frame: object) -> None:
        raise TimeoutError(f"stalled for more than {seconds}s")

    old = signal.signal(signal.SIGALRM, fire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


# --------------------------------------------------------------------------------------------
# commit detection in shell commands (commits.py)
# --------------------------------------------------------------------------------------------

_WORD = st.text(alphabet="abcxyz019;&|#()-.", min_size=1, max_size=8)
# a commit message with shell separators in it and no quote, backslash, `$` or backtick
_MESSAGE = st.lists(_WORD, min_size=1, max_size=5).map(" ".join)
_WRAPPERS = [
    ["env"],
    ["A=1"],
    ["timeout", "5"],
    ["command"],
    ["GIT_AUTHOR_DATE=x"],
    ["rtk", "proxy"],
    ["/usr/bin/env"],
]
_GLOBAL_OPTS = [["-c", "user.name=n"], ["--no-pager"], ["-c", "commit.gpgsign=false"]]
_SEPARATORS = [" && ", " && \\\n", "; ", "\n"]


def _digest_commits(cmd: str) -> list[str]:
    d = session_digest.Digest("claude_code")
    d.note_shell(cmd, "", False)
    return d.view()["commits"]


@st.composite
def _continued_commit(draw: st.DrawFn) -> tuple[str, str, bool, bool]:
    """(command, message, moves with `cd /r`, message on the commit's own line): a commit whose
    words and whose leading segments are joined by plain spaces or by backslash-newline (never
    between -m and its message)."""
    msg = draw(_MESSAGE)
    quote = draw(st.sampled_from(["'{}'", '"{}"']))
    tokens = [t for w in draw(st.lists(st.sampled_from(_WRAPPERS), max_size=2)) for t in w]
    tokens.append("git")
    tokens += [t for o in draw(st.lists(st.sampled_from(_GLOBAL_OPTS), max_size=2)) for t in o]
    tokens += ["commit", "-q", "-m", quote.format(msg)]
    glue = [draw(st.sampled_from([" ", " \\\n", " \\\n  "])) for _ in tokens[1:-1]] + [" "]
    cmd = tokens[0] + "".join(g + t for g, t in zip(glue, tokens[1:]))
    after_commit = "".join(glue[tokens.index("commit") :])
    leading = draw(
        st.lists(st.sampled_from(["git add a.py", "cd /r", "export A=1"]), max_size=3, unique=True)
    )
    for seg in reversed(leading):
        cmd = seg + draw(st.sampled_from(_SEPARATORS)) + cmd
    return cmd, msg, "cd /r" in leading, "\n" not in after_commit


@given(_continued_commit())
def test_line_continuations_never_hide_a_commit(case: tuple[str, str, bool, bool]) -> None:
    """b37ebf2, d6b029d, e605c22: a backslash-newline only joins lines, so it never splits a
    command or hides its commit; where the arguments start and where the `cd` goes come out as
    without it (the page digest reads the message off the commit's own line, so only when no
    continuation follows `commit`)."""
    cmd, msg, moves, one_line = case
    assert cm.commit_call(cmd) is not None, cmd
    assert cm.commit_dir(cmd) == ("/r" if moves else None), cmd
    if one_line:
        assert _digest_commits(cmd) == [msg], cmd
    assert cm.commit_args_at(cmd) is not None, cmd


_SHELLS = [
    "bash -c",
    "sh -c",
    "zsh -c",
    "/bin/zsh -lc",
    "uv run bash -c",
    "env A=1 bash -c",
    "timeout 5 sh -c",
    "command bash -lc",
]


@given(st.sampled_from(_SHELLS), _MESSAGE, st.booleans(), st.booleans())
def test_the_quoted_argument_of_a_shell_dash_c_is_commands(
    shell: str, msg: str, committing: bool, with_cd: bool
) -> None:
    """b37ebf2: `sh -c '<commands>'` runs a commit when its commands do, and only then."""
    inner = ("cd /x; " if with_cd else "") + "git add a && "
    inner += f'git commit -m "{msg}"' if committing else f'echo "{msg}"'
    cmd = f"{shell} '{inner}'"
    assert (cm.commit_call(cmd) is not None) is committing, cmd
    assert (_digest_commits(cmd) == [msg]) if committing else not _digest_commits(cmd), cmd


_FLAG_WORDS = ["--dry-run", "--amend", "--no-verify", "-a", "add", "flag"]
_REAL_FLAGS = ["--amend", "--dry-run", "--no-verify", "-a"]


@given(
    st.lists(st.sampled_from(_FLAG_WORDS), min_size=1, max_size=6).map(" ".join),
    st.sets(st.sampled_from(_REAL_FLAGS)),
    st.booleans(),
    st.sampled_from(["'{}'", '"{}"']),
)
def test_a_flag_named_in_the_message_is_no_flag(
    msg: str, real: set[str], flags_first: bool, quote: str
) -> None:
    """b37ebf2: only the flags the command really passes decide --amend and --dry-run, never
    the words of its quoted message."""
    flags = sorted(real)
    head = ["git", "commit", *flags] if flags_first else ["git", "commit"]
    tail = [] if flags_first else flags
    cmd = " ".join([*head, "-m", quote.format(msg), *tail])
    want = None if "--dry-run" in real else ("--amend" in real, False)
    assert cm.commit_call(cmd) == want, cmd


_QUOTE_FILLER = ["git commit -m no", ";", "&&", "||", "|", "\n", "x", "#", "(", ")"]


@given(
    st.lists(st.sampled_from(_QUOTE_FILLER), max_size=8),
    st.sampled_from(["'{}'", '"{}"']),
    st.sampled_from(["echo", "printf", "python -c", "grep -e"]),
    _MESSAGE,
)
def test_separators_and_commits_inside_quotes_split_nothing(
    filler: list[str], quote: str, word: str, msg: str
) -> None:
    """d6b029d, e605c22: a separator or a `git commit` inside a closed quote is text. The quoted
    argument is no command; the commit after it is found, with its own message."""
    inner = " ".join([*filler, "git commit -m no"])
    quoted = f"{word} {quote.format(inner)}"
    assert cm.commit_call(quoted) is None, quoted
    assert not _digest_commits(quoted), quoted
    both = f"{quoted} && git commit -m '{msg}'"
    assert cm.commit_call(both) is not None, both
    assert _digest_commits(both) == [msg], both
    assert cm.commit_args_at(quoted) is None and cm.commit_args_at(both) is not None


@given(
    st.lists(
        st.sampled_from(["git commit -m no", ";", "&&", "|", "x", "'", '"', "(", ")"]), max_size=8
    ),
    st.sampled_from(["ls", "echo hi", "true"]),
)
def test_a_comment_hides_the_commit_it_names(filler: list[str], before: str) -> None:
    """d6b029d: after a `#` at a word start the rest of the line is no command."""
    cmd = f"{before} # " + " ".join([*filler, "git commit -m no"])
    assert cm.commit_call(cmd) is None, cmd
    assert cm.commit_call(f"{cmd}\ngit commit -m x") is not None


_NEST_WORDS = ["b c", "d", "x y z", "$HOME/x", "a:b"]


def _nested(depth: int, words: str) -> str:
    inner = f'echo "{words}"'
    for _ in range(depth):
        inner = f'echo "$({inner})"'
    return inner


@given(
    st.sampled_from(["A", "PATH", "X_1"]),
    st.integers(0, 2),
    st.sampled_from(_NEST_WORDS),
    st.sampled_from([":$PATH", "", "/bin"]),
    st.sampled_from([" ", " \\\n"]),
    st.sampled_from(["", "cd /r\n", "git add a && "]),
)
def test_a_commit_after_an_assignment_with_nested_quotes_is_detected(
    name: str, depth: int, words: str, tail: str, glue: str, lead: str
) -> None:
    """b119929: `NAME="$(echo "$(...)"):x" git commit` is a commit however the quotes nest;
    the same assignment before a command that is no commit hides nothing and invents nothing."""
    assign = f'{name}="$({_nested(depth, words)}){tail}"'
    assert cm.commit_call(f"{lead}{assign}{glue}git commit -m x") is not None
    hidden = _nested(depth, "git commit -m no")
    assert cm.commit_call(f'{lead}{name}="$({hidden})" true') is None


_STALL_UNITS = [
    "a=/env ",
    "-C ",
    "--x=a ",
    "timeout 1 ",
    "env ",
    "/env ",
    "a=b ",
    "rtk proxy ",
    "command ",
    "uv run ",
    "git -C ",
    "a=' ",
    'A="$(',
    'A="$(echo "',
    '"$(',
    "$( ",
    '"$("$(',
    'A="$(x)" ',
    "git ",
    "git commit ",
    "sh -c '",
    'bash -c "',
    "(",
    "{",
    "<<EOF\n",
    "\n",
    "EOF\n",
    "\\\n",
    ";",
    "&&",
    "#",
    "'",
    '"',
]


@sigalrm_only
@settings(max_examples=50)
@given(
    st.lists(st.sampled_from(_STALL_UNITS), min_size=1, max_size=3).map("".join),
    st.integers(100, 250),
    st.sampled_from(["x", "", "'", '"', "\n"]),
)
def test_a_crafted_command_cannot_stall_the_commit_regexes(
    unit: str, repeats: int, end: str
) -> None:
    """92d721c, b119929: a log line is untrusted, so no repeated run of wrappers, quotes or
    substitutions may make detection take exponential (or long quadratic) time."""
    cmd = unit * repeats + end
    started = time.perf_counter()
    with _deadline(5.0):
        cm.GIT_COMMIT.match(cmd)
        cm.commit_call(cmd)
        cm.commit_args_at(cmd)
        cm.commit_dir(cmd)
    assert time.perf_counter() - started < 5.0


# --------------------------------------------------------------------------------------------
# redaction (redact.py) and the patch-id pipe (outcome_git.py)
# --------------------------------------------------------------------------------------------

_LOWER = st.text(alphabet="abcdefgh", min_size=1, max_size=6)
_SECRET = st.text(alphabet="ABCDEFGHJKLMNPQRSTUVWXYZ23456789", min_size=8, max_size=24)
_KEYWORDS = [
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "api_key",
    "api-key",
    "apikey",
    "access_key",
    "access-key",
    "PASSWORD",
    "Token",
]


@st.composite
def _secret_in_context(draw: st.DrawFn) -> tuple[str, str]:
    """(text, a value redaction must not leave in it): one secret-looking value among words."""
    kind = draw(
        st.sampled_from(
            ["assign", "url", "bearer", "sk", "pat", "gh", "slack", "aws", "jwt", "email", "long"]
        )
    )
    body, word, host = draw(_SECRET), draw(_LOWER), draw(_LOWER)
    leak = body
    if kind == "assign":
        name = draw(st.sampled_from(["", "DB_", "x."])) + draw(st.sampled_from(_KEYWORDS))
        wrapped = name + draw(st.sampled_from(["=", ": ", " = ", ":"])) + body
    elif kind == "url":
        wrapped = f"https://{word}:{body}@{host}.example/{word}"
    elif kind == "bearer":
        wrapped = f"Authorization: Bearer {body}"
    elif kind == "sk":
        wrapped = f"sk-{body}{body}"
    elif kind == "pat":
        wrapped = f"github_pat_{body}{body}{body}"
    elif kind == "gh":
        wrapped = f"gh{draw(st.sampled_from('pousr'))}_{body}{body}{body}"
    elif kind == "slack":
        wrapped = f"xox{draw(st.sampled_from('abprs'))}-{body}-{body}"
    elif kind == "aws":
        leak = (body + body)[:16]
        wrapped = draw(st.sampled_from(["AKIA", "ASIA"])) + leak
    elif kind == "jwt":
        wrapped = f"eyJ{body}.{body}.{body}"
    elif kind == "email":
        leak = f"@{host}.example.com"
        wrapped = f"{word}.{word}{leak}"
    else:
        wrapped = body * 4
    return f"{draw(_LOWER)} {wrapped} {word}", leak


@given(_secret_in_context())
def test_a_secret_looking_value_never_survives_redaction(case: tuple[str, str]) -> None:
    """a6bc147: tightening the patterns (no leading scheme, no prefix run, a bounded local part)
    must not let any kind of secret through."""
    text, leak = case
    assert leak not in redact(text), text


_TOKEN_CHARS = "abcXYZ019+/_=-"


@given(
    st.lists(
        st.tuples(
            st.text(alphabet=_TOKEN_CHARS, max_size=90),
            st.sampled_from([" ", "=", "@", ":", "\n", ".", "[redacted]", "://"]),
        ),
        max_size=8,
    ).map(lambda parts: "".join(a + b for a, b in parts))
)
def test_no_long_token_run_survives_redaction(text: str) -> None:
    """a6bc147: whatever the surrounding text, a run of 32 or more key-like characters is gone."""
    assert not re.search(r"[A-Za-z0-9+/_=-]{32,}", redact(text)), text


_REDACT_UNITS = [
    "a",
    "a.",
    "a-",
    "a_",
    "://",
    "a:b",
    "@",
    "a@",
    "a@a.",
    "password",
    "password=",
    "token:",
    "sk-",
    "eyJ",
    "eyJa.",
    "-eyJa",
    "eyJa.b",
    "ghp_",
    "xoxb-",
    "AKIA",
    " ",
    ".",
    "=",
    "_",
    "Bearer ",
    "a.b.",
    "0",
    "/",
    "+",
    "-",
    "://a:",
    "pwd ",
    "a=",
    "a:",
]


@sigalrm_only
@settings(max_examples=25)
@given(
    st.lists(st.sampled_from(_REDACT_UNITS), min_size=1, max_size=3).map("".join),
    st.integers(20_000, 60_000),
)
def test_redaction_time_is_bounded_on_long_adversarial_input(unit: str, size: int) -> None:
    """a6bc147: a pasted log is untrusted, so no pattern may rescan a long run from each of its
    characters (the scheme, name-prefix and local-part scans were quadratic or cubic)."""
    text = unit * (size // len(unit) + 1)
    with _deadline(4.0):
        redact(text)


@sigalrm_only
@given(
    st.one_of(st.none(), st.integers(0, 300_000).map(lambda n: "ab\n" * (n // 3))),
    st.lists(st.sampled_from(["--no-merges", "-1", "HEAD", "--since=@1"]), max_size=3),
)
@settings(max_examples=5)
def test_a_patch_id_pipe_that_stalls_ends_with_none_and_no_child(
    revs: str | None, args: list[str]
) -> None:
    """a6bc147: whatever the size of the revs fed to `git log` and whatever git does, the pipe
    returns None within its timeout and neither process stays behind. The stand-in children
    never read and never exit."""
    started: list[subprocess.Popen[bytes]] = []
    real = subprocess.Popen

    def popen(_cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        started.append(real(["sleep", "60"], **kwargs))
        return started[-1]

    try:
        with (
            mock.patch.object(og.subprocess, "Popen", popen),
            mock.patch.object(og, "PATCH_ID_TIMEOUT_S", 0.05),
            _deadline(15.0),
        ):
            assert og._patch_ids("/nowhere", args, revs) is None
        assert len(started) == 2 and all(p.poll() is not None for p in started)
    finally:
        for p in started:
            p.kill()
            p.wait()


# --------------------------------------------------------------------------------------------
# git calls and their safety (git_safe.py, outcome_git.py)
# --------------------------------------------------------------------------------------------

_GIT_SUBS = [
    "log",
    "show",
    "diff",
    "blame",
    "fetch",
    "rev-parse",
    "cat-file",
    "for-each-ref",
    "status",
    "remote",
    "rev-list",
    "ls-tree",
    "patch-id",
]
_NO_NUL = st.text(max_size=20).filter(lambda s: "\0" not in s)
_REQUIRED_CONFIG = {
    "core.fsmonitor=",
    "core.hooksPath=/dev/null",
    "protocol.ext.allow=never",
    "diff.external=",
    "core.sshCommand=ssh",
    "core.askPass=",
    "log.showSignature=false",
    "core.alternateRefsCommand=",
    "protocol.allow=never",
    "protocol.https.allow=always",
    "protocol.ssh.allow=always",
    "protocol.file.allow=always",
}
_SUB_FLAGS = {
    "log": ["--no-textconv", "--no-ext-diff"],
    "show": ["--no-textconv", "--no-ext-diff"],
    "diff": ["--no-textconv", "--no-ext-diff"],
    "blame": ["--no-textconv"],
    "fetch": ["--upload-pack=git-upload-pack"],
}


@given(
    _NO_NUL.filter(bool),
    st.sampled_from([s for s in _GIT_SUBS if s != "fetch"]),
    st.lists(_NO_NUL, max_size=5),
)
def test_every_git_call_is_hardened_before_its_subcommand(
    path: str, sub: str, args: list[str]
) -> None:
    """f9a9010, 8d1bdbb: whatever the path, subcommand and arguments, every setting that stops a
    repo-defined command comes on the command line ahead of the subcommand (it outranks repo
    config), the driver flags follow it, and the caller's arguments come last and untouched."""
    argv = git_argv(path, sub, *args)
    assert argv[:3] == ["git", "-C", path]
    i, config = 3, []
    while argv[i] == "-c":
        config.append(argv[i + 1])
        i += 2
    assert argv[i] == sub
    rest = argv[i + 1 :]
    flags = _SUB_FLAGS.get(sub, [])
    assert rest == [*flags, *args]
    assert _REQUIRED_CONFIG <= set(config)
    assert not [c for c in config if c.startswith("credential.")]


@settings(max_examples=8)  # each example runs `git config --global` once
@given(
    st.lists(
        st.tuples(
            st.sampled_from([None, "https://example.com"]),
            st.text(alphabet="abc-_/!. 019", min_size=1, max_size=20).map(str.strip).filter(bool),
        ),
        max_size=4,
    ),
    st.lists(_NO_NUL, max_size=3),
)
def test_fetch_clears_repo_credential_helpers_then_puts_the_users_back(
    helpers: list[tuple[str | None, str]], args: list[str]
) -> None:
    """8d1bdbb, f9a9010: a fetch resets every credential helper read so far (the repo's, plain or
    url-scoped), then restores the user's global ones in order, and pins the upload pack."""
    with tempfile.TemporaryDirectory() as d:
        conf = Path(d) / "gitconfig"
        conf.write_text(
            "".join(
                (f'[credential "{scope}"]' if scope else "[credential]") + f"\n\thelper = {value}\n"
                for scope, value in helpers
            )
        )
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(conf)}):
            argv = git_argv(d, "fetch", *args)
    i, config = 3, []
    while argv[i] == "-c":
        config.append(argv[i + 1])
        i += 2
    assert argv[i:] == ["fetch", "--upload-pack=git-upload-pack", *args]
    assert [c for c in config if c.startswith("credential.")] == [
        "credential.helper=",
        *(f"credential{'.' + scope if scope else ''}.helper={value}" for scope, value in helpers),
    ]
    assert _REQUIRED_CONFIG <= set(config)


_AMBIENT = st.dictionaries(
    st.sampled_from(
        [
            "GIT_ALLOW_PROTOCOL",
            "GIT_CONFIG_NOSYSTEM",
            "GIT_TERMINAL_PROMPT",
            "GIT_PROXY_COMMAND",
            "GIT_CONFIG_COUNT",
            "AUT_PROP_OTHER",
        ]
    ),
    st.text(alphabet="abcdef:0123", max_size=16),
)


@given(_AMBIENT)
def test_git_env_pins_the_transport_list_whatever_the_ambient_env_says(
    ambient: dict[str, str],
) -> None:
    """9e61c5b, f9a9010: GIT_ALLOW_PROTOCOL replaces every protocol.*.allow setting, a repo's
    own included, so the environment git runs in must always carry the same short list, no matter
    what the parent process exports; the other variables pass through."""
    pinned = {
        "GIT_ALLOW_PROTOCOL": "https:ssh:file",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    with mock.patch.dict(os.environ, ambient):
        env = git_env()
    for name, value in pinned.items():
        assert env.get(name) == value, (name, env.get(name))
    for name, value in ambient.items():
        if name not in pinned:
            assert env[name] == value


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    """The stdout of one git call in `repo`, stripped."""
    done = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, input=stdin
    )
    return done.stdout.strip()


def _init(path: Path, *, bare: bool = False) -> None:
    """`git init` with no template (so no sample hooks) and main as the branch."""
    subprocess.run(
        [
            "git",
            "init",
            "-q",
            "--template=",
            "-b",
            "main",
            *(["--bare"] if bare else []),
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def _commit_cmd(
    mark: int,
    ref: str,
    age: float,
    message: str,
    *,
    parent: str | None = None,
    files: dict[str, str] | None = None,
    delete: tuple[str, ...] = (),
) -> str:
    """One commit for `git fast-import`, stamped `age` days before NOW. It is `parent` (a sha, or a
    mark such as ":1") plus the `files` written in full, minus `delete`; `mark` names its sha in
    the result of `_fast_import`."""
    stamp = f"{int(NOW - age * DAY)} +0000"
    cmd = (
        f"commit {ref}\nmark :{mark}\nauthor t <t@example.com> {stamp}\n"
        f"committer t <t@example.com> {stamp}\ndata {len(message.encode())}\n{message}\n"
    )
    if parent:
        cmd += f"from {parent}\n"
    cmd += "".join(f"D {name}\n" for name in delete)
    for name, text in (files or {}).items():
        cmd += f"M 100644 inline {name}\ndata {len(text.encode())}\n{text}\n"
    return cmd


def _fast_import(repo: Path, *commands: str) -> dict[str, str]:
    """Write commits and the refs they name with one `git fast-import` process; returns the sha
    of each mark (":1" ...) the commands set."""
    with tempfile.TemporaryDirectory() as d:
        marks = Path(d) / "marks"
        done = subprocess.run(
            ["git", "-C", str(repo), "fast-import", "--quiet", f"--export-marks={marks}"],
            input="".join(commands).encode(),
            capture_output=True,
        )
        assert done.returncode == 0, done.stderr.decode(errors="replace")
        return {
            mark: sha for mark, sha in (line.split() for line in marks.read_text().splitlines())
        }


def _ref(git_dir: Path, name: str, value: str) -> None:
    """A loose ref, as git stores one: a sha, or `ref: <name>` for a symbolic ref."""
    path = git_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"{value}\n".encode())     # LF on every host, as git writes it


def _remote(git_dir: Path, name: str, url: str) -> None:
    """The config `git remote add <name> <url>` writes, appended directly. Git reads a backslash in
    a config value as an escape, so a Windows path is written with forward slashes."""
    url = url.replace("\\", "/")
    with (git_dir / "config").open("a") as fh:
        fh.write(
            f'[remote "{name}"]\n\turl = {url}\n\tfetch = +refs/heads/*:refs/remotes/{name}/*\n'
        )


def _clone_with_default(
    path: Path, url: str | None, *, base_age: float = 60, messages: tuple[str, ...] = ()
) -> tuple[str, list[str]]:
    """A repo on main with one base commit, then one empty commit per message (30 days ago). With
    a url it also has an origin whose default ref names main. Returns the base's sha and the
    messages' shas, oldest first. One fast-import, no git remote or update-ref calls."""
    path.mkdir(parents=True)
    _init(path)
    cmds = [
        _commit_cmd(1, "refs/heads/main", base_age, "add base.txt", files={"base.txt": "base\n"})
    ]
    cmds += [
        _commit_cmd(n, "refs/heads/main", 30, text, parent=f":{n - 1}")
        for n, text in enumerate(messages, start=2)
    ]
    marks = _fast_import(path, *cmds)
    base = marks[":1"]
    if url:
        _remote(path / ".git", "origin", url)
        _ref(path / ".git", "refs/remotes/origin/main", base)
        _ref(path / ".git", "refs/remotes/origin/HEAD", "ref: refs/remotes/origin/main")
    return base, [marks[f":{n}"] for n in range(2, len(messages) + 2)]


def _publish_main(work: Path, origin: Path, tip: str) -> None:
    """What `git push origin main` leaves behind, written directly: the objects, the main ref of
    a bare origin, and the work clone's own origin/main. No push process."""
    shutil.copytree(work / ".git" / "objects", origin / "objects", dirs_exist_ok=True)
    _ref(origin, "refs/heads/main", tip)
    _ref(work / ".git", "refs/remotes/origin/main", tip)


_TRAPS = ("external", "textconv", "fsmonitor", "hook", "uploadpack", "gpg", "proxy", "alternates")


def _set(git_dir: Path, section: str, key: str, value: str) -> None:
    """Append one setting to a repository's own config, in the form `git config` writes."""
    with (git_dir / "config").open("a") as fh:
        fh.write(f"[{section}]\n\t{key} = {value}\n")


@pytest.fixture(scope="module")
def trap_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The repositories every trap world copies: a bare origin holding main, a clone of it with
    its commits, a signed commit object and a bare alternate. Built once per module."""
    root = tmp_path_factory.mktemp("traps")
    origin, work, alt = root / "origin.git", root / "work", root / "alt.git"
    _init(origin, bare=True)
    _init(alt, bare=True)
    _init(work)
    marks = _fast_import(
        work,
        _commit_cmd(1, "refs/heads/main", 10, "add base.txt", files={"base.txt": "base\n"}),
        _commit_cmd(2, "refs/heads/main", 5, "add a.txt", parent=":1", files={"a.txt": "a\nb\n"}),
    )
    tip = marks[":2"]
    _remote(work / ".git", "origin", str(origin))
    _publish_main(work, origin, tip)
    _remote(work / ".git", "gp", "git://127.0.0.1:9/x")
    body = (
        f"tree {_git(work, 'rev-parse', 'HEAD^{tree}')}\nparent {tip}\n"
        "author t <t@example.com> 1 +0000\ncommitter t <t@example.com> 1 +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----\n"
        "\nsigned\n"
    )
    signed = _git(work, "hash-object", "-t", "commit", "-w", "--stdin", stdin=body)
    _ref(work / ".git", "refs/heads/signed", signed)
    (root / "shas.json").write_text(json.dumps({"tip": tip, "signed": signed}))
    return root


class _TrapWorld:
    """A clone whose own config, attributes and hooks name a command for each armed trap; a
    trap's command writes a marker file named after it when git runs it. The clone is a copy of
    the module's template, so building it launches no git."""

    def __init__(
        self, root: Path, template: Path, armed: frozenset[str], git_allow: str | None
    ) -> None:
        self.armed = armed
        shutil.copytree(template, root, dirs_exist_ok=True)
        self.origin, self.work, self.alt = root / "origin.git", root / "work", root / "alt.git"
        self.marks = root / "marks"
        self.marks.mkdir()
        shas = json.loads((root / "shas.json").read_text())
        self.tip, self.signed = shas["tip"], shas["signed"]
        git_dir = self.work / ".git"
        config = git_dir / "config"
        config.write_text(
            config.read_text().replace(str(template / "origin.git"), str(self.origin))
        )
        if "external" in armed:
            _set(git_dir, "diff", "external", self._script("external"))
        if "textconv" in armed:
            _set(git_dir, 'diff "evil"', "textconv", self._script("textconv"))
            (self.work / ".gitattributes").write_text("*.txt diff=evil\n")
            (git_dir / "info").mkdir(exist_ok=True)
            (git_dir / "info" / "attributes").write_text("*.txt diff=evil\n")
        if "fsmonitor" in armed:
            _set(git_dir, "core", "fsmonitor", self._script("fsmonitor"))
        if "hook" in armed:
            hook = git_dir / "hooks" / "reference-transaction"
            hook.parent.mkdir(exist_ok=True)
            hook.write_text(Path(self._script("hook")).read_text())
            hook.chmod(0o755)
        if "uploadpack" in armed:
            _set(git_dir, 'remote "origin"', "uploadpack", self._script("uploadpack"))
        if "gpg" in armed:
            _set(git_dir, "log", "showSignature", "true")
            _set(git_dir, "gpg", "program", self._script("gpg"))
        if "proxy" in armed:
            _set(git_dir, "core", "gitProxy", self._script("proxy"))
            if git_allow:
                _set(git_dir, 'protocol "git"', "allow", git_allow)
        if "alternates" in armed:
            (git_dir / "objects" / "info").mkdir(exist_ok=True)
            (git_dir / "objects" / "info" / "alternates").write_text(
                f"{self.alt}/objects\n", newline="\n"
            )
            _set(git_dir, "core", "alternateRefsCommand", self._script("alternates"))

    def _script(self, name: str) -> str:
        path = self.marks.parent / f"evil-{name}.sh"
        path.write_text(f"#!/bin/sh\necho ran > '{self.marks / name}'\n")
        path.chmod(0o755)
        return str(path)

    def new_ref(self, name: str) -> None:
        """A ref on origin this clone lacks, so a fetch has something to negotiate and update."""
        (self.origin / "refs" / "heads" / name).write_text(self.tip + "\n", newline="\n")

    def fired(self) -> set[str]:
        names = {p.name for p in self.marks.iterdir()}
        for p in self.marks.iterdir():
            p.unlink()
        return names

    def run(self, argv: list[str], *, safe: bool) -> None:
        subprocess.run(argv, capture_output=True, timeout=60, env=git_env() if safe else None)

    def fire(self, trap: str) -> None:
        """The plain-git call that reaches `trap`, the only call a guard runs for that trap."""
        if trap == "external":
            # diff.external runs under `git diff`; `log -p` does not reach it
            calls = [["diff", "HEAD~1", "HEAD"]]
        elif trap == "textconv":
            calls = [["blame", "HEAD", "--", "a.txt"]]
        elif trap == "fsmonitor":
            calls = [["status"]]
        elif trap == "gpg":
            calls = [["log", "--format=%H %ct %P", "-1", self.signed]]
        elif trap == "proxy":
            calls = [["fetch", "gp"]]
        else:  # hook, uploadpack, alternates: a fetch with a ref to update
            self.new_ref("one")
            calls = [["fetch", "origin"]]
        for args in calls:
            self.run(["git", "-C", str(self.work), *args], safe=False)

    def commands(self) -> None:
        """Every kind of call aut makes, each through git_argv and git_env."""

        def call(*args: str) -> None:
            self.run(git_argv(str(self.work), *args), safe=True)

        call("log", "-p", "-1", "HEAD")  # patch output
        call("log", "--format=%H %ct %P", "-1", self.signed)  # gpg.program
        call("show", "-s", self.signed)
        call("status")  # core.fsmonitor
        call("diff", "HEAD~1", "HEAD")  # diff.external
        call("blame", "HEAD", "--", "a.txt")  # diff.*.textconv
        call("fetch", "gp")  # core.gitProxy
        self.new_ref("one")
        self.new_ref("two")
        call("fetch", "origin")  # remote.origin.uploadpack; the ref updates run the hook
        # (hook and alternateRefsCommand: negotiation and ref updates, past a working uploadpack)


@posix_only
@pytest.mark.parametrize("trap", _TRAPS)
def test_every_trap_fires_under_plain_git(trap_template: Path, trap: str) -> None:
    """The guard for the property below: with a trap armed alone, plain git runs it on the one
    call that reaches it, so a clean run through git_safe proves the hardening and not a trap
    that never fires."""
    with tempfile.TemporaryDirectory() as d:
        world = _TrapWorld(Path(d), trap_template, frozenset({trap}), "always")
        world.fire(trap)
        assert world.fired() == {trap}


@posix_only
@example(armed=frozenset(_TRAPS), git_allow="always")
@settings(max_examples=1)
@given(
    armed=st.sets(st.sampled_from(_TRAPS), min_size=1).map(frozenset),
    git_allow=st.sampled_from([None, "always", "user"]),
)
def test_a_clones_own_config_never_makes_aut_run_a_command(
    trap_template: Path, armed: frozenset[str], git_allow: str | None
) -> None:
    """f9a9010, 9e61c5b, 8d1bdbb: whichever commands a clone names (diff driver, textconv,
    fsmonitor, hook, uploadpack, gpg program, git:// proxy, alternate-refs command) and whatever
    protocol.git.allow it sets, none runs through git_argv and git_env, and a fetch still
    updates refs."""
    with tempfile.TemporaryDirectory() as d:
        world = _TrapWorld(Path(d), trap_template, armed, git_allow)
        world.commands()
        assert world.fired() == set(), "a repo-defined command ran under git_safe"
        one, two = _git(
            world.work, "rev-parse", "refs/remotes/origin/one", "refs/remotes/origin/two"
        ).split()
        assert one == two == world.tip


@given(st.booleans())
@settings(max_examples=4)
def test_a_fetch_that_times_out_ends_git_with_or_without_killpg(with_killpg: bool) -> None:
    """94e91db: a fetch that outlives FETCH_TIMEOUT_S ends its git child and returns False, on a
    platform with process groups and on one without (Windows, where kill() ends git). The
    no-killpg path must not raise AttributeError out of the timeout handler."""
    started: list[subprocess.Popen[bytes]] = []
    real = subprocess.Popen

    def popen(_cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        started.append(real([sys.executable, "-S", "-c", "import time; time.sleep(60)"], **kwargs))
        return started[-1]

    fake_os = os if with_killpg else types.SimpleNamespace()
    try:
        with (
            mock.patch.object(og.subprocess, "Popen", popen),
            mock.patch.object(og, "git_argv", lambda *_: ["git"]),
            mock.patch.object(og, "FETCH_TIMEOUT_S", 0.05),
            mock.patch.object(og, "os", fake_os),
        ):
            assert og._fetch("/nowhere") is False
        assert len(started) == 1 and started[0].poll() is not None
    finally:
        for p in started:
            p.kill()
            p.wait()


@pytest.fixture(scope="module")
def default_ref_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A repository with one commit on main and a branch beside it, no remote refs yet."""
    repo = tmp_path_factory.mktemp("default_ref") / "work"
    repo.mkdir()
    _init(repo)
    marks = _fast_import(
        repo, _commit_cmd(1, "refs/heads/main", 5, "add a.txt", files={"a.txt": "a\n"})
    )
    _ref(repo / ".git", "refs/heads/feature", marks[":1"])
    return repo


def _origin_head_world(root: Path, template: Path, with_main: bool) -> tuple[Path, str]:
    """A copy of the template, with origin's main ref when asked for; returns it and main's commit."""
    repo = root / "work"
    shutil.copytree(template, repo)
    tip = (repo / ".git" / "refs" / "heads" / "main").read_text().strip()
    if with_main:
        origin_main = repo / ".git" / "refs" / "remotes" / "origin" / "main"
        origin_main.parent.mkdir(parents=True)
        origin_main.write_text(tip + "\n", newline="\n")
    return repo, tip


@given(
    st.one_of(
        st.sampled_from(["--ext-diff", "-p", "--output=x", "--textconv", "-h"]),
        st.from_regex(r"-{1,2}[a-z][a-z-]{0,10}(=[a-z]{1,4})?", fullmatch=True),
    ),
    st.booleans(),
)
@settings(max_examples=10)  # each example runs git for-each-ref once
def test_default_ref_never_takes_a_target_outside_origin(
    default_ref_template: Path, target: str, with_main: bool
) -> None:
    """87d4d07: origin/HEAD can name anything, `ref: --ext-diff` included (it would reach git log
    as a flag). The default ref is None or one of origin's own refs, never that target, and the
    fallback to origin's main ref still works."""
    with tempfile.TemporaryDirectory() as d:
        repo, tip = _origin_head_world(Path(d), default_ref_template, with_main)
        (repo / ".git" / target).write_text(tip + "\n", newline="\n")  # makes the odd symref resolve
        head = repo / ".git" / "refs" / "remotes" / "origin" / "HEAD"
        head.parent.mkdir(parents=True, exist_ok=True)
        head.write_text(f"ref: {target}\n", newline="\n")
        default, answered = og._default_ref(str(repo))
        assert answered
        assert default == ("refs/remotes/origin/main" if with_main else None)


@given(
    st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126), max_size=40).filter(
        lambda s: not s.startswith("gitdir:")
    ),
    st.lists(st.sampled_from(["cache", "sdists-v9", "x"]), min_size=1, max_size=3),
)
@settings(max_examples=12)
def test_a_dot_git_file_that_is_no_gitfile_marks_no_clone(content: str, parts: list[str]) -> None:
    """92d721c: a `.git` file that holds no `gitdir:` line (uv's cache keeps an empty one in each
    sdist) names no repository, so it is neither a clone nor an unreadable one."""
    with tempfile.TemporaryDirectory() as d:
        folder = Path(d).joinpath(*parts)
        folder.mkdir(parents=True)
        (folder / ".git").write_text(content)
        assert og.find_clones([d], RepoKeys(SALT)) == []


# --------------------------------------------------------------------------------------------
# outcome keys: link keys, clone choice, stored rows (activity_common.py, outcomes.py)
# --------------------------------------------------------------------------------------------

_HEX = st.text(alphabet="0123456789abcdef", min_size=7, max_size=40)
_KEYED_HEX = _HEX.filter(lambda h: not h.isdigit() and not h.isalpha())


def _keys() -> RepoKeys:
    return RepoKeys(SALT)


@given(st.lists(_KEYED_HEX, min_size=1, max_size=5))
def test_a_quoted_hex_value_is_never_kept_raw_in_sha_refs(values: list[str]) -> None:
    """f9a9010: a hex secret that passes the SHA filter is kept only as a keyed hash of its first
    7 hex, never as hex, not even a prefix of it."""
    link = Link(_keys(), {})
    link.note_text("\n".join(f"id {v}" for v in values))
    refs = link.attrs("interactive")["sha_refs"]
    assert refs and all(len(r) == 64 and r not in values for r in refs), refs
    assert refs == list(dict.fromkeys(sha_key(_keys(), v[:7]) for v in values))


@st.composite
def _sha_and_prefix(draw: st.DrawFn) -> tuple[str, str]:
    full = draw(_HEX)
    return full, full[: draw(st.integers(7, len(full)))]


@given(_sha_and_prefix())
def test_a_quoted_sha_meets_the_commit_that_printed_it_on_keys(case: tuple[str, str]) -> None:
    """f9a9010: a commit printed in full and the same commit quoted by any 7 to 40 hex prefix
    carry the same key, so the linker still joins them without any raw hex stored."""
    full, quoted = case
    if quoted.isdigit() or quoted.isalpha():
        return  # such a word is a number or a word, never a SHA
    printed = Link(_keys(), {})
    printed.note_commit("repo", f"[main {full}] subject", [full])
    quotes = Link(_keys(), {})
    quotes.note_text(f"see {quoted} for it")
    assert printed.attrs("interactive")["commit_keys"] == quotes.attrs("interactive")["sha_refs"]


@example("1")
@example("90")
@example("abcdef")
@given(
    st.one_of(st.text(max_size=50), _HEX, st.text(alphabet="0123456789abcdefABCDEFg ", max_size=50))
)
def test_only_seven_to_forty_hex_gets_a_sha_key(value: str) -> None:
    """8d1bdbb: Claude Code's structured sha has been '1', '2' and '90'. Anything that is not 7 to
    40 hex gets no key, so it cannot join unrelated sessions; hex keys on its first 7, in any
    case."""
    got = sha_key(_keys(), value)
    is_sha = re.fullmatch(r"[0-9a-f]{7,40}", value.lower()) is not None
    assert (got is not None) is is_sha, value
    if is_sha:
        assert got == sha_key(_keys(), value[:7].upper())


@given(
    st.lists(
        st.one_of(_HEX, st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)), max_size=10
    )
)
def test_old_link_state_keeps_no_raw_hex(values: list[str]) -> None:
    """f9a9010: link state saved before refs were keyed held raw hex; loading keeps only keys."""
    act = {"link": {"shas": list(values)}}
    drop_raw_shas(act)
    assert all(len(v) == 64 for v in act["link"]["shas"])
    assert act["link"]["shas"] == [v for v in values if len(v) == 64]


_DEFAULT_BRANCHES = {"main", "master", "develop", "trunk", "HEAD"}
_SOURCES = st.dictionaries(
    st.integers(0, 3),
    st.tuples(
        st.sampled_from([None, "k" * 64, "j" * 64]),
        st.sampled_from([None, "main", "master", "HEAD", "feat/x", "feat/y"]),
    ),
    max_size=4,
)


@given(_SOURCES)
def test_a_branch_key_never_leaves_the_repo_that_gave_the_repo_key(
    sources: dict[int, tuple[str | None, str | None]],
) -> None:
    """62c0098: repo_key and branch_key come from the same repo. The branch is the first one a
    source of that repo names; a default branch means no key and ends the search, so a commit on
    main never borrows another source's branch."""
    keys = _keys()
    link = Link(keys, {})
    for rank, (repo, branch) in sources.items():
        link.place(rank, repo, branch)
    attrs = link.attrs("interactive")
    ordered = [sources[rank] for rank in sorted(sources)]
    repo_key = next((r for r, _ in ordered if r), None)
    assert attrs["repo_key"] == repo_key
    named = [b for r, b in ordered if r == repo_key and b] if repo_key else []
    if not named or named[0] in _DEFAULT_BRANCHES:
        assert attrs["branch_key"] is None, (sources, attrs)
    else:
        assert attrs["branch_key"] == keys.of(f"{repo_key}{named[0]}"), (sources, attrs)


_STATES = ["merged", "reverted", "reworked", "open", "abandoned", "superseded", "undecided"]
_SHAS = ["a" * 9, "b" * 9, "c" * 9]
_REPO_KEYS = ["k1", "k2", ""]
_OUTCOME = st.fixed_dictionaries(
    {
        "sha": st.sampled_from(_SHAS),
        "repo_key": st.sampled_from(_REPO_KEYS),
        "state": st.sampled_from(_STATES),
        "survival": st.sampled_from([None, 0.0, 0.5, 1.0]),
    },
    optional={"sticky": st.booleans()},
)
_STORED = st.dictionaries(
    st.tuples(st.sampled_from(_SHAS), st.sampled_from(_REPO_KEYS)),
    st.tuples(st.sampled_from(_STATES), st.sampled_from([None, 0.0, 0.5, 1.0])),
    max_size=6,
)


@given(st.lists(_OUTCOME, max_size=8), _STORED)
def test_a_sticky_outcome_never_replaces_a_stored_row_of_its_sha(
    outs: list[dict[str, object]], stored: dict[tuple[str, str], tuple[str, float | None]]
) -> None:
    """faccc92: an outcome this run could not see or decide (sticky) is never written over a
    stored row of the same sha, under any repo_key; every other outcome is written exactly when
    it differs from its stored row."""
    written = oc.pending(outs, stored)  # type: ignore[arg-type]
    have = {sha for sha, _ in stored}
    for o in outs:
        held = bool(o.get("sticky")) and o["sha"] in have
        differs = stored.get((o["sha"], o["repo_key"])) != (o["state"], o["survival"])  # type: ignore[arg-type]
        assert any(w is o for w in written) is (differs and not held), (o, stored)


def _repo_url() -> str:
    return "https://example.com/o/r.git"


def _row(sha: str, key: str | None, age: float, session: str = "s", amend: bool = False) -> dict:
    return {
        "sha": sha[:9],
        "repo_key": key,
        "ts": NOW - age * DAY + 60,
        "session_id": session,
        "amend": amend,
    }


@pytest.fixture(scope="module")
def clone_pool(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[list[og.Clone], dict[bool, list[str]]]:
    """A keyed clone (origin on a URL) and a local clone, found once and shared by every example.
    Each holds four commits of its own, so an example says which clone holds each row's commit."""
    projects = tmp_path_factory.mktemp("null_key") / "projects"
    shas: dict[bool, list[str]] = {}
    for keyed in (True, False):
        name = "keyed" if keyed else "local"
        _, shas[keyed] = _clone_with_default(
            projects / name,
            _repo_url() if keyed else None,
            messages=tuple(f"{name} {i}" for i in range(4)),
        )
    return og.find_clones([str(projects)], _keys()), shas


@settings(max_examples=3)
@given(st.lists(st.booleans(), min_size=1, max_size=4), st.data())
def test_null_key_resolved_counts_the_clone_each_anchor_chose(
    clone_pool: tuple[list[og.Clone], dict[bool, list[str]]],
    keyed: list[bool],
    data: st.DataObject,
) -> None:
    """99f36f8: rows without a repo_key resolve to the clone that holds each commit, and the
    tally counts exactly those that landed on a keyed clone (not the last clone looked at), in
    any row order and clone order."""
    clones, shas = clone_pool
    rows = [_row(shas[k][i], None, 30, f"s{i}") for i, k in enumerate(keyed)]
    assert sorted(c.key is None for c in clones) == [False, True], clones
    _, stats = oc.evaluate(
        data.draw(st.permutations(rows)), data.draw(st.permutations(clones)), NOW, cache={}
    )
    assert stats["found"] == len(keyed)
    assert stats["null_key_resolved"] == sum(keyed), (keyed, stats)


@pytest.fixture(scope="module")
def freshest_pool(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """One origin on main with a base commit, and two clones of it: a stale one and a fresh one
    (a copy of the stale one, so its own main is the base as well). Each example copies this and
    adds its own commits. Returns the root and the base's sha."""
    root = tmp_path_factory.mktemp("freshest")
    origin, projects = root / "origin.git", root / "projects"
    _init(origin, bare=True)
    stale = projects / "aold"
    base, _ = _clone_with_default(stale, origin.as_posix(), base_age=70)
    _publish_main(stale, origin, base)
    shutil.copytree(stale, projects / "zfresh")
    return root, base


@settings(max_examples=1)
@given(st.integers(20, 60), st.integers(1, 13), st.data())
def test_the_freshest_clone_decides_whatever_the_clone_order(
    freshest_pool: tuple[Path, str], age: int, revert_after: int, data: st.DataObject
) -> None:
    """b37ebf2, faccc92: two clones of one origin both hold the merged commit; only the fresh one
    has seen its revert (within 14 days of the merge). The fresh clone's answer wins in any order
    the clones are listed."""
    pool, base = freshest_pool
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        shutil.copytree(pool, root, dirs_exist_ok=True)
        origin, projects = root / "origin.git", root / "projects"
        for name in ("aold", "zfresh"):  # each clone's origin is this example's copy
            config = projects / name / ".git" / "config"
            config.write_text(
                config.read_text().replace((pool / "origin.git").as_posix(), origin.as_posix())
            )
        stale, fresh = projects / "aold", projects / "zfresh"
        # The landed commit is on stale's main; fresh reads it through an alternate. Its revert is
        # written into fresh's main with the message `git revert` writes. Each clone's origin/main
        # names its own tip. The world is written by one fast-import per clone and direct ref
        # writes, which cost fewer git launches than add, commit, revert and update-ref.
        (fresh / ".git" / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (fresh / ".git" / "objects" / "info" / "alternates").write_text(
            f"{(stale / '.git' / 'objects').as_posix()}\n", newline="\n"
        )
        landed = _fast_import(
            stale,
            _commit_cmd(
                1, "refs/heads/main", age, "add x.txt", parent=base, files={"x.txt": "x\n"}
            ),
        )[":1"]
        _ref(stale / ".git", "refs/remotes/origin/main", landed)
        _ref(fresh / ".git", "refs/remotes/origin/main", landed)
        revert = _fast_import(
            fresh,
            _commit_cmd(
                1,
                "refs/heads/main",
                age - revert_after,
                f'Revert "add x.txt"\n\nThis reverts commit {landed}.',
                parent=landed,
                delete=("x.txt",),
            ),
        )[":1"]
        _ref(fresh / ".git", "refs/remotes/origin/main", revert)
        key = _keys().of(repo_identity(origin.as_posix()))
        clones = og.find_clones([str(projects)], _keys())
        assert len(clones) == 2
        outs, _ = oc.evaluate(
            [_row(landed, key, age)], data.draw(st.permutations(clones)), NOW, cache={}
        )
        assert outs[0]["state"] == "reverted", outs


@pytest.fixture(scope="module")
def amend_pool(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """A clone with a github origin and its default ref, with HEAD on branch topic. Returns the
    root and the base commit that topic starts from."""
    projects = tmp_path_factory.mktemp("amend") / "projects"
    base, _ = _clone_with_default(projects / "work", _repo_url())
    _ref(projects / "work" / ".git", "HEAD", "ref: refs/heads/topic")
    return projects.parent, base


@settings(max_examples=1)  # both row orders are checked in each example
@given(st.integers(20, 60))
def test_an_amend_row_with_the_same_ts_sorts_after_the_commit_it_amends(
    amend_pool: tuple[Path, str], age: int
) -> None:
    """faccc92: a commit and the amend that replaced it can carry the same timestamp; whichever
    row comes first, the replaced commit is superseded and the amend is not. The amend replaces
    the commit on the same parent, as `git commit --amend` does, and both share one timestamp."""
    pool, base = amend_pool
    with tempfile.TemporaryDirectory() as d:
        shutil.copytree(pool, Path(d), dirs_exist_ok=True)
        repo = Path(d) / "projects" / "work"
        marks = _fast_import(
            repo,
            _commit_cmd(
                1, "refs/heads/topic", age, "add g.txt", parent=base, files={"g.txt": "g\n"}
            ),
            _commit_cmd(2, "refs/heads/topic", age, "amended", parent=base, files={"g.txt": "g\n"}),
        )
        first, second = marks[":1"], marks[":2"]
        key = _keys().of(repo_identity(_repo_url()))
        pair = [_row(first, key, age, "s"), _row(second, key, age, "s", amend=True)]
        clones = og.find_clones([str(Path(d) / "projects")], _keys())
        for rows in (pair, pair[::-1]):
            outs, _ = oc.evaluate(list(rows), clones, NOW, cache={})
            states = {o["sha"]: o["state"] for o in outs}
            assert states[first[:9]] == "superseded", outs
            assert states[second[:9]] != "superseded", outs


# --------------------------------------------------------------------------------------------
# a commit's repo (62c0098) and the git-day coverage rows (a46470c)
# --------------------------------------------------------------------------------------------


class _CwdKeys:
    """A RepoKeys stand-in whose key names the directory it was asked about."""

    def of_cwd(self, cwd: object) -> str | None:
        return f"key:{cwd}" if isinstance(cwd, str) else None


_RELATIVE = st.text(alphabet="abcxyz/._-", min_size=1, max_size=12).filter(
    lambda p: not p.startswith("/")
)


@given(_RELATIVE)
def test_a_relative_commit_target_with_no_cwd_is_never_resolved(target: str) -> None:
    """62c0098: a relative cd or -C target with no record cwd would resolve against aut's own
    directory, so the commit takes the worktree's original checkout instead."""
    got = cm.commit_repo(_CwdKeys(), None, target, "fallback")  # type: ignore[arg-type]
    assert got == "fallback"


@given(_RELATIVE, _RELATIVE)
def test_a_relative_commit_target_resolves_against_the_record_cwd(cwd: str, target: str) -> None:
    """62c0098: with a record cwd, a relative target is taken from it, and that key wins."""
    base = "/" + cwd
    got = cm.commit_repo(_CwdKeys(), base, target, "fallback")  # type: ignore[arg-type]
    assert got == "key:" + os.path.join(base, target)


_BASE_DAY = date(2026, 11, 1)


@given(
    counts=st.lists(st.integers(0, 5), min_size=6, max_size=6),
    complete=st.lists(st.booleans(), min_size=6, max_size=6),
    stored=st.dictionaries(
        st.integers(0, 5), st.tuples(st.integers(0, 5), st.booleans()), max_size=6
    ),
    allow_lower=st.booleans(),
)
def test_coverage_rows_never_invent_a_zero_day_or_lower_a_stored_count(
    counts: list[int], complete: list[bool], stored: dict[int, tuple[int, bool]], allow_lower: bool
) -> None:
    """a46470c: a partial read publishes its known counts without inventing zero days, and never
    lowers a count already stored (unless the caller allows it), so a late backfill cannot
    shrink the ledger."""
    days = {_BASE_DAY + timedelta(i): n for i, n in enumerate(counts)}
    done = {_BASE_DAY + timedelta(i): c for i, c in enumerate(complete)}
    have = {_BASE_DAY + timedelta(i): v for i, v in stored.items()}
    rows, drops = git_days.coverage_rows(days, done, have, allow_lower=allow_lower)
    for d, n, is_complete in rows:
        assert n > 0 or done[d], (d, n)
        assert not is_complete or done[d], (d, n)
        if not allow_lower and d in have:
            assert n >= have[d][0], (d, n, have[d])
    assert all(drop > 0 for drop in drops)
