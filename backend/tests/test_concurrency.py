"""Concurrency helpers (D11) and the two teaching demos (concurrency-notes part 2)."""

import asyncio
import time

import pytest

from driftwatch.concurrency import bounded_gather
from driftwatch.debug import dump_tasks
from driftwatch.demos.hang_demo import run_hang_demo
from driftwatch.demos.leak_demo import run_leak_demo


async def test_bounded_gather_never_exceeds_limit():
    active = peak = 0

    async def work():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    await bounded_gather((work() for _ in range(20)), limit=5)
    assert peak == 5


async def test_bounded_gather_preserves_order():
    async def work(i: int) -> int:
        await asyncio.sleep(0.001 * (10 - i))  # later items finish first
        return i

    assert await bounded_gather((work(i) for i in range(10)), limit=3) == list(range(10))


async def test_bounded_gather_rejects_nonpositive_limit():
    with pytest.raises(ValueError):
        await bounded_gather([], limit=0)


async def test_failure_cancels_siblings():
    cancelled = 0

    async def sibling():
        nonlocal cancelled
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled += 1
            raise

    async def boom():
        await asyncio.sleep(0.01)
        raise ValueError("boom")

    started = time.monotonic()
    with pytest.raises(ValueError, match="boom"):
        await bounded_gather([sibling(), boom(), sibling(), sibling()], limit=10)
    assert time.monotonic() - started < 1  # did not wait out the 10 s sleeps
    assert cancelled == 3  # every sibling was cancelled, none left running


async def test_dump_tasks_shows_stuck_task():
    never = asyncio.Event()

    async def wait_forever():
        await never.wait()

    task = asyncio.create_task(wait_forever(), name="stuck-worker")
    await asyncio.sleep(0)  # let it start and suspend
    try:
        (line,) = [line for line in dump_tasks() if line.startswith("stuck-worker")]
        assert "wait_forever" in line
        assert "Event.wait" in line  # where it is stuck, not just what it is
    finally:
        task.cancel()


async def test_leak_demo_counts_open_connections():
    s = await run_leak_demo(requests=10)
    assert s.leaky_open == 10  # one socket per never-closed client
    assert s.closed_per_request_open == 0
    assert s.shared_open_during == 1  # keep-alive: one connection reused
    assert s.shared_open_after == 0


async def test_hang_demo_finds_and_fixes_the_hang():
    s = await run_hang_demo(wait_seconds=0.3, timeout_seconds=0.3)
    assert any(line.startswith("fetch-without-timeout") for line in s.stuck_dump)
    assert s.timed_out
    assert s.elapsed_with_timeout < 2
