"""See a hang, find where it is stuck, then fix it with a timeout.

    uv run python -m driftwatch.demos.hang_demo

A local server accepts connections and never answers, like an overloaded or
broken website. A fetch with no timeout waits forever: no error, no log line,
the worker just stops making progress. We let it hang for a moment, print
`dump_tasks()` to see exactly where it is stuck, cancel it, then repeat the
fetch inside `asyncio.timeout(...)`, which turns "forever" into a TimeoutError
we can handle.

Note httpx's default timeout is 5 s; this demo passes `timeout=None` to show
what happens with a client that has none (aiohttp's default total is 5 minutes,
raw sockets have none at all).
"""

import argparse
import asyncio
import time
from dataclasses import dataclass

import httpx

from driftwatch.debug import dump_tasks


class SilentServer:
    """Accepts connections, reads the request, never replies."""

    def __init__(self) -> None:
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None
        self.url = ""

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            await reader.read()  # until the client gives up and closes
        except ConnectionError:
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()


@dataclass
class HangSummary:
    stuck_dump: list[str]
    timed_out: bool
    elapsed_with_timeout: float


async def run_hang_demo(wait_seconds: float = 2, timeout_seconds: float = 1, *, verbose: bool = False) -> HangSummary:
    def say(msg: str) -> None:
        if verbose:
            print(msg)

    server = SilentServer()
    await server.start()
    try:
        async with httpx.AsyncClient(timeout=None) as client:
            # 1. The hang. Run it as a named task so we can inspect it from outside.
            task = asyncio.create_task(client.get(server.url), name="fetch-without-timeout")
            await asyncio.sleep(wait_seconds)
            say(f"After {wait_seconds}s the fetch is still running (done={task.done()}). What is it waiting on?")
            stuck = [line for line in dump_tasks() if line.startswith("fetch-without-timeout")]
            for line in stuck:
                say("  " + line.replace(" -> ", "\n      -> "))
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

            # 2. The fix: a deadline around the whole operation.
            started = time.monotonic()
            timed_out = False
            try:
                async with asyncio.timeout(timeout_seconds):
                    await client.get(server.url)
            except TimeoutError:
                timed_out = True
            elapsed = time.monotonic() - started
            say(f"With asyncio.timeout({timeout_seconds}): TimeoutError={timed_out} after {elapsed:.2f}s")
    finally:
        await server.stop()
    return HangSummary(stuck, timed_out, elapsed)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--wait", type=float, default=2)
    parser.add_argument("--timeout", type=float, default=1)
    args = parser.parse_args()
    asyncio.run(run_hang_demo(args.wait, args.timeout, verbose=True))


if __name__ == "__main__":
    main()
