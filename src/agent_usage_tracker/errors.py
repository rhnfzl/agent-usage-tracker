"""The operator error and how a command reports it. Imports nothing heavy: the light commands use it."""

from __future__ import annotations

import sys
from typing import Callable


class AutError(Exception):
    """An error for the operator: main prints the message and exits 1, with no traceback."""


def report_errors(run: Callable[[], None]) -> int:
    """Run a command and return its exit code. A failure that is not a bug prints one line."""
    try:
        run()
    except AutError as exc:
        print(exc, file=sys.stderr)
        return 1
    except Exception as exc:
        from .push import is_operational_failure, redacted_error
        if not is_operational_failure(exc):     # a bug keeps its traceback
            raise
        print(f"aut: {redacted_error(exc)}", file=sys.stderr)
        return 1
    return 0
