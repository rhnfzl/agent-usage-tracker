"""Worker processes that end with the process that started them."""

from __future__ import annotations

import os
import threading
from multiprocessing import parent_process
from typing import Callable


def end_with_parent(finish: Callable[[], object] = lambda: None) -> None:
    """Run in a process pool's initializer: once the parent is gone, call `finish` and end this
    process. A killed parent cannot shut its pool down, so its workers would complete the work
    that nobody reads and then wait for more, for ever."""
    parent = parent_process()
    if parent is None:
        return

    def watch() -> None:
        parent.join()
        try:
            finish()
        finally:
            os._exit(1)         # the main thread may be busy or waiting, so it cannot be asked

    threading.Thread(target=watch, daemon=True).start()
