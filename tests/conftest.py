from __future__ import annotations

import contextlib
import os
import signal
import socket
import sys
import threading

import pytest


def pytest_configure():
    entrypoint = sys.modules["__main__"].__spec__
    if entrypoint is not None and entrypoint.name == "pytest.__main__":
        raise pytest.UsageError(
            "Run the pytest console script (for example, `uv run pytest`). "
            "`python -m pytest` changes the import path and can hide collection failures."
        )
    # git commit starts a maintenance process that can still hold its lock file while a fixture
    # copies the repo.
    os.environ.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="maintenance.auto", GIT_CONFIG_VALUE_0="false",
                      GIT_CONFIG_KEY_1="gc.auto", GIT_CONFIG_VALUE_1="0")
    # A shell starts its background jobs, such as those of local-ci.sh, with Ctrl-C ignored.
    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
        signal.signal(signal.SIGINT, signal.default_int_handler)


@pytest.fixture(autouse=True)
def private_state(tmp_path, monkeypatch):
    """Delivery recovery tests must never read or replay this user's actual outbox."""
    monkeypatch.setenv("AUT_STATE", str(tmp_path / "state.json"))


@pytest.fixture(autouse=True)
def no_reverse_dns(monkeypatch):
    """http.server.HTTPServer looks up its own name when it binds: 35s on hosted macOS runners."""
    def lookup(name=""):
        pytest.fail(f"Looked up the name of {name!r}: use net.LoopbackHTTPServer")

    monkeypatch.setattr(socket, "getfqdn", lookup)


@pytest.fixture(autouse=True)
def no_real_client_homes(monkeypatch):
    """A session's CLAUDE_CONFIG_DIR, CODEX_HOME or PI_CODING_AGENT_DIR beats a test's tmp home, so
    hook setup tests once wrote a tmp aut path into the real settings. Tests that need one set it."""
    for variable in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "PI_CODING_AGENT_DIR"):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture(autouse=True)
def _sink_has_no_repo_keys(monkeypatch):
    """A scan with no salt file asks the sink whether this machine already has repo keys
    (repo_keys.require_readable_salt). The tests' DSNs reach no sink: answer "none". A test of that
    check sets repo_keys.connect itself."""
    from agent_usage_tracker import repo_keys

    class _NoKeys:
        def execute(self, sql, params):
            return self

        def fetchone(self):
            return None

    monkeypatch.setattr(repo_keys, "connect", lambda dsn, timeout=15: contextlib.nullcontext(_NoKeys()))


@pytest.fixture(autouse=True)
def local_page_servers(monkeypatch):
    """Close idle local review servers when an assertion prevents their submit request."""
    from agent_usage_tracker import local_page

    servers = []

    class Server(local_page.HTTPServer):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            servers.append((self, threading.current_thread()))

    def close_all():
        for server, thread in servers:
            if thread is not threading.current_thread() and thread.is_alive():
                server.shutdown()
                thread.join(10)
                assert not thread.is_alive(), "A local review server did not stop"
            server.server_close()

    monkeypatch.setattr(local_page, "HTTPServer", Server)
    yield close_all
    close_all()
