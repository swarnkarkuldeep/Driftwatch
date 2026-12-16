"""Debugging aids for asyncio: see what every task is waiting on (concurrency-notes part 2)."""

import asyncio
from typing import Any


def dump_tasks() -> list[str]:
    """One line per task in the running loop: name, state, and the chain of awaits.

    A hung program is almost always a task suspended on something that will never
    happen. This shows *where*, e.g.:

        stuck-worker [pending]: wait_forever (demo.py:12) -> Event.wait (locks.py:213) -> <Future pending>

    Read it right to left: the innermost item is what the task is actually blocked
    on; the frames before it are how it got there. Python 3.14 has
    `asyncio.print_call_graph` for this; on 3.12 we walk the chain ourselves.
    """
    lines = []
    for task in sorted(asyncio.all_tasks(), key=lambda t: t.get_name()):
        state = "done" if task.done() else "pending"
        lines.append(f"{task.get_name()} [{state}]: " + " -> ".join(_await_chain(task.get_coro())))
    return lines


def _await_chain(awaitable: Any) -> list[str]:
    """Follow `cr_await` from the outer coroutine down to the innermost thing awaited."""
    chain = []
    while awaitable is not None:
        frame = getattr(awaitable, "cr_frame", None) or getattr(awaitable, "gi_frame", None)
        if frame is not None:  # a suspended coroutine: show its function and line
            filename = frame.f_code.co_filename.replace("\\", "/").rsplit("/", 1)[-1]
            chain.append(f"{awaitable.__qualname__} ({filename}:{frame.f_lineno})")
        else:  # the end of the chain: usually a Future some I/O will resolve
            chain.append(_short_repr(awaitable))
        awaitable = getattr(awaitable, "cr_await", None) or getattr(awaitable, "gi_yieldfrom", None)
    return chain


def _short_repr(obj: Any) -> str:
    text = repr(obj)
    return text if len(text) <= 80 else text[:77] + "..."
