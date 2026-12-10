"""One stop path for the long-running recorders (audit #36).

A detached recorder is stopped by its supervisor with SIGTERM, not Ctrl-C. Without a handler
the process dies at once and the rows still in memory are lost. `install_sigterm_stop` makes
SIGTERM set the recorder's stop event, so its run loop ends and its `finally` flushes.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Callable


def install_sigterm_stop(stop: asyncio.Event) -> Callable[[], None]:
    """Make SIGTERM set `stop` on the running loop. Returns the function that removes the
    handler (restoring the default). Where loop signal handlers are unavailable, nothing is
    installed and the returned function does nothing."""
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGTERM, stop.set)
    except (NotImplementedError, RuntimeError, ValueError):
        return lambda: None

    def remove() -> None:
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.remove_signal_handler(signal.SIGTERM)

    return remove
