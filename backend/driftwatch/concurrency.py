"""Small concurrency helpers (DESIGN D11, concurrency-notes part 2)."""

import asyncio
from collections.abc import Awaitable, Iterable
from typing import TypeVar

T = TypeVar("T")


async def bounded_gather(coros: Iterable[Awaitable[T]], limit: int) -> list[T]:
    """Run awaitables concurrently, at most `limit` at a time; results in input order.

    Like `asyncio.gather`, plus two guarantees:
    - **Bounded:** a semaphore lets only `limit` of them past `async with sem` at
      once; the rest wait their turn. (Every task is created up front, but a
      waiting task costs a few hundred bytes, not a socket.)
    - **No orphans:** if one fails, the others are cancelled and the original
      exception is re-raised. Plain `gather` leaves the siblings running in the
      background, still holding connections, with nobody waiting for them.
    The no-orphans part comes from `asyncio.TaskGroup` (Python 3.11+): leaving its
    `async with` block waits for every task, and the first failure cancels the rest.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    sem = asyncio.Semaphore(limit)

    async def run(aw: Awaitable[T]) -> T:
        async with sem:
            return await aw

    try:
        async with asyncio.TaskGroup() as tg:
            tasks = [tg.create_task(run(aw)) for aw in coros]
    except BaseExceptionGroup as group:
        # TaskGroup wraps failures in an ExceptionGroup; callers expect the real error.
        raise group.exceptions[0] from None
    return [t.result() for t in tasks]
