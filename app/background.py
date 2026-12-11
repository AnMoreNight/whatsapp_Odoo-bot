"""Work that runs alongside the conversation - forwarding photos to staff, syncing a
request to Odoo: it takes seconds, and the reply to the customer doesn't wait for it."""

import asyncio
import time
from typing import Coroutine

_tasks: set = set()  # kept here until done, so they aren't garbage-collected mid-way


def run_alongside(work: Coroutine) -> None:
    """Start `work` on the running event loop; outside one (a script), just run it."""
    try:
        task = asyncio.get_running_loop().create_task(work)
    except RuntimeError:
        asyncio.run(work)
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def finish(seconds: float) -> None:
    """The bot is stopping (restarted for an update): let what's under way end first - a message
    being read, a reply waiting for the customer to stop writing - for `seconds` at most."""
    until = time.monotonic() + seconds
    while _tasks and time.monotonic() < until:
        await asyncio.wait(set(_tasks), timeout=max(0.1, until - time.monotonic()))
