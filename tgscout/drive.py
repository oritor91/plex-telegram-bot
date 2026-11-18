"""Blocking filesystem calls against the media drive, kept away from everything else.

A wedged USB drive blocks open()/mkdir()/listdir() forever. A timeout can stop us *waiting*, but the
thread stays stuck. Those threads used to live in asyncio's default pool, and once enough piled up the
pool was full, so DNS lookups queued behind them and the Telegram bot stopped polling (2026-11-18).

So drive calls get their own small pool, and while earlier calls are still hung we refuse new ones
instead of stacking up more stuck threads.
"""
from __future__ import annotations

import asyncio
import functools
from concurrent.futures import ThreadPoolExecutor

MAX_HUNG = 3  # hung calls tolerated before we stop trying; the pool keeps one spare thread
_pool = ThreadPoolExecutor(max_workers=MAX_HUNG + 1, thread_name_prefix="drive")
_hung = 0


class DriveStuck(Exception):
    pass


def hung() -> int:
    return _hung


def _released(_fut) -> None:
    global _hung
    _hung -= 1


async def guarded(fn, *args, timeout=30):
    """Run a blocking filesystem call on the drive pool with a timeout; DriveStuck if it hangs."""
    global _hung
    name = getattr(fn, "__name__", fn)
    if _hung >= MAX_HUNG:
        raise DriveStuck(f"drive is not responding ({_hung} calls still hung); skipped {name}")
    fut = asyncio.get_running_loop().run_in_executor(_pool, functools.partial(fn, *args))
    try:
        return await asyncio.wait_for(asyncio.shield(fut), timeout)
    except asyncio.TimeoutError as e:
        _hung += 1
        fut.add_done_callback(_released)  # the thread may come back once the drive recovers
        raise DriveStuck(f"{name} took over {timeout}s") from e
