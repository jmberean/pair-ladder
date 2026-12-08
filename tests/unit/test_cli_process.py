"""Process setup in cli.main (audit W6-10, W12): files are created owner-only, and the async
commands run on uvloop when it is installed. An unknown command stops in argparse after the setup,
so nothing else runs; the umask and the event loop policy are restored afterwards."""

from __future__ import annotations

import asyncio
import os

import pytest

import cli

uvloop = pytest.importorskip("uvloop")


def test_main_sets_an_owner_only_umask_and_the_uvloop_policy(capsys):
    old_umask = os.umask(0o022)
    old_policy = asyncio.get_event_loop_policy()
    try:
        with pytest.raises(SystemExit):
            cli.main(["no-such-command"])
        assert os.umask(0o022) == 0o077
        assert isinstance(asyncio.get_event_loop_policy(), uvloop.EventLoopPolicy)
    finally:
        os.umask(old_umask)
        asyncio.set_event_loop_policy(old_policy)
