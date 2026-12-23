"""Work that runs alongside the conversation - forwarding photos to staff, syncing a
request to Odoo: it takes seconds, and the reply to the customer doesn't wait for it."""

import asyncio
import time
from typing import Coroutine, Optional

_tasks: set = set()  # kept here until done, so they aren't garbage-collected mid-way
_stop: Optional[asyncio.Event] = None  # set when the bot stops: the loops that send end after the send under way


def run_alongside(work: Coroutine) -> None:
    """Start `work` on the running event loop; outside one (a script), just run it."""
    try:
        task = asyncio.get_running_loop().create_task(work)
    except RuntimeError:
        asyncio.run(work)
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _stop_event() -> asyncio.Event:
    global _stop
    if _stop is None:
        _stop = asyncio.Event()
    return _stop


def stopping() -> bool:
    """The bot is stopping: a loop that sends (the follow-ups, the next day's reminder) sends nothing more."""
    return _stop is not None and _stop.is_set()


def start_loops() -> None:
    """The bot starts: the loops that send run - a stop from before (the app started again in the same process) is over."""
    global _stop
    _stop = None


def stop_loops() -> None:
    """The bot is stopping: the loops that send end once the send under way has gone and been noted - cut in the middle of
    it, a template that went would go again after the restart."""
    _stop_event().set()


async def pause(seconds: float) -> bool:
    """Wait `seconds` between two rounds of a loop that sends - False, at once, if the bot stops meanwhile."""
    try:
        await asyncio.wait_for(_stop_event().wait(), seconds)
    except asyncio.TimeoutError:
        return True
    return False


async def finish(seconds: float) -> None:
    """The bot is stopping (restarted for an update): let what's under way end first - a message
    being read, a reply waiting for the customer to stop writing - for `seconds` at most."""
    until = time.monotonic() + seconds
    while _tasks and time.monotonic() < until:
        await asyncio.wait(set(_tasks), timeout=max(0.1, until - time.monotonic()))
