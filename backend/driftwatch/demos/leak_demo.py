"""See a connection leak, then fix it.

    uv run python -m driftwatch.demos.leak_demo

A tiny local HTTP server counts how many TCP connections are open *from its
side*. Three ways of making N requests:

1. Leaky: a new `httpx.AsyncClient` per request, never closed. Each client owns
   a connection pool, and each pool keeps its connection open (keep-alive),
   waiting for a next request that never comes. N requests -> N open sockets.
   In a crawler running for hours this runs the process out of file descriptors.
2. Closed per request: `async with httpx.AsyncClient()`. Exiting the block
   closes the pool and its sockets. Correct, but every request pays for a new
   TCP (and TLS) handshake.
3. Shared: one client for the whole program. Requests reuse one keep-alive
   connection; closing the client at shutdown closes it. This is what the
   worker does (D11).
"""

import argparse
import asyncio
from dataclasses import dataclass

import httpx

RESPONSE = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok"


class CountingServer:
    """A minimal keep-alive HTTP server that tracks its open connections."""

    def __init__(self) -> None:
        self.open = 0
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None
        self.url = ""

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.open += 1
        self._writers.add(writer)
        try:
            while True:  # one connection, many requests (keep-alive)
                request = await reader.readuntil(b"\r\n\r\n")
                if not request:
                    break
                writer.write(RESPONSE)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # the client closed the connection
        finally:
            self.open -= 1
            self._writers.discard(writer)
            writer.close()

    async def settle(self) -> int:
        """Wait until the open count stops changing (closes reach us asynchronously)."""
        last, stable_since = self.open, asyncio.get_running_loop().time()
        deadline = stable_since + 2
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
            if self.open != last:
                last, stable_since = self.open, asyncio.get_running_loop().time()
            elif asyncio.get_running_loop().time() - stable_since >= 0.1:
                break
        return self.open

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for writer in list(self._writers):
            writer.close()
        await self._server.wait_closed()


@dataclass
class LeakSummary:
    leaky_open: int
    closed_per_request_open: int
    shared_open_during: int
    shared_open_after: int


async def run_leak_demo(requests: int = 20, *, verbose: bool = False) -> LeakSummary:
    def say(msg: str) -> None:
        if verbose:
            print(msg)

    server = CountingServer()
    await server.start()
    try:
        # 1. Leaky.
        leaked = []
        for _ in range(requests):
            client = httpx.AsyncClient()
            await client.get(server.url)
            leaked.append(client)  # kept only so we can clean up at the end
        leaky_open = await server.settle()
        say(f"1. new client per request, never closed : {leaky_open:3d} open connections")
        for client in leaked:
            await client.aclose()
        await server.settle()

        # 2. Closed per request.
        for _ in range(requests):
            async with httpx.AsyncClient() as client:
                await client.get(server.url)
        per_request_open = await server.settle()
        say(f"2. new client per request, async with   : {per_request_open:3d} open connections")

        # 3. Shared.
        async with httpx.AsyncClient() as client:
            for _ in range(requests):
                await client.get(server.url)
            shared_during = await server.settle()
            say(f"3. one shared client, while in use       : {shared_during:3d} open connection(s)")
        shared_after = await server.settle()
        say(f"   ... and after closing it               : {shared_after:3d} open connections")
    finally:
        await server.stop()
    return LeakSummary(leaky_open, per_request_open, shared_during, shared_after)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--requests", type=int, default=20)
    args = parser.parse_args()
    asyncio.run(run_leak_demo(args.requests, verbose=True))


if __name__ == "__main__":
    main()
