"""The one way to reach the sink: every Postgres connection goes through connect(). Reads and
feature tables keep their SQL next to their feature; the scan's rows are written by push.py.
connect() and write_many() let the driver's errors through; cli.main reports them on one redacted
line.
"""

from __future__ import annotations

import functools
import os
import re
import sys
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .config import AutError
from .net import LOCAL_HOSTS


def _host_and_mode(dsn: str) -> tuple[str, str] | None:
    """(host, sslmode) a DSN names, "" where it names none; None for one that cannot be parsed."""
    if "://" not in dsn:
        keys = dict(re.findall(r"(\w+)\s*=\s*('[^']*'|\S+)", dsn))
        return (keys.get("host") or keys.get("hostaddr") or "").strip("'"), \
            keys.get("sslmode", "").strip("'")
    try:
        uri = urlparse(dsn)
    except ValueError:
        return None
    query = parse_qs(uri.query)
    return query.get("host", [unquote(uri.hostname or "")])[0], query.get("sslmode", [""])[0]


@functools.lru_cache(maxsize=None)     # once per DSN per run: a scan connects many times
def _warn_if_plaintext(dsn: str) -> None:
    """libpq's default sslmode=prefer falls back to plaintext without a word. Warn, never refuse:
    a Tailscale or tunnelled sink without TLS works today. An explicit sslmode=disable is the
    opt-out. The warning names the host only: the DSN can hold the password."""
    named = _host_and_mode(dsn)
    if named is None:
        return                              # let libpq report a DSN it cannot parse either
    host, mode = named
    host = host or os.environ.get("PGHOST") or ""
    mode = mode or os.environ.get("PGSSLMODE") or ""
    if not host or host.startswith("/") or host in LOCAL_HOSTS:
        return                              # a local socket or loopback, e.g. an SSH tunnel
    if mode not in ("disable", "require", "verify-ca", "verify-full"):
        print(f"aut: warning: transport.pg_dsn reaches {host} without requiring TLS, so rows and "
              "the password can travel in plaintext. Add sslmode=require (or sslmode=disable on a "
              "private link such as Tailscale).", file=sys.stderr)


def connect(dsn: str, timeout: int = 15) -> Any:
    """A Postgres connection, or the operator's error naming the extra that installs the driver."""
    try:
        import psycopg
    except ImportError as exc:
        raise AutError("this needs the Postgres driver, which is not usable here: install "
                       f"agent-usage-tracker[postgres] ({exc})") from None
    _warn_if_plaintext(dsn)
    # connect_timeout ends with the login; without these a dead link is noticed after about 2 hours.
    # Keywords win over the DSN, so a DSN that names any keepalives setting keeps its own.
    alive: dict[str, Any] = {} if "keepalives" in dsn else {
        "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3}
    return psycopg.connect(dsn, connect_timeout=timeout, **alive)


def write_many(dsn: str, sql: str, rows: list[tuple[Any, ...]], timeout: int = 15) -> None:
    """One statement over many rows in one transaction. Raises on failure."""
    if not rows:
        return
    with connect(dsn, timeout) as conn:
        with conn.cursor() as cur:
            cur.executemany(sql, rows)
        conn.commit()


def check_ledger_zone(dsn: str, zone: str) -> None:
    """A sink from sink_stack records its AUT_TZ. A collector that counts days in another zone
    would write rows a day off near midnight, so it stops instead. Older sinks record nothing."""
    with connect(dsn) as conn:
        row = conn.execute("SELECT current_setting('aut.ledger_tz', true)").fetchone()
    sink_zone = row[0] if row else None
    if sink_zone and sink_zone != zone:
        raise AutError(f"ledger_timezone is {zone} but the sink counts days in {sink_zone}: "
                       f'set ledger_timezone = "{sink_zone}" in config.toml')
