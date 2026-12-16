"""SSE crawl progress (Task 9.3, D24).

httpx's ASGITransport buffers the whole response, so these tests drive the ASGI
app directly: `receive` and `send` are ours, which lets a test read events as
they are produced and disconnect at a moment of its choosing, all in this
event loop (so dump_tasks() sees anything the stream leaves behind)."""

import asyncio
import json

import pytest
from sqlalchemy import text

from driftwatch.api.main import create_app
from driftwatch.db import async_session, get_engine
from driftwatch.debug import dump_tasks
from tests.analysis.helpers import add_result, seed_crawl
from tests.api.helpers import SETTINGS

pytestmark = pytest.mark.usefixtures("clean_db")


class Stream:
    """One GET against the app, recording status and parsed SSE events."""

    def __init__(self, path: str, *, disconnect_after: int | None = None):
        self.path, self.disconnect_after = path, disconnect_after
        self.status: int | None = None
        self.events: list[tuple[str, dict]] = []
        self.new_event = asyncio.Event()
        self._buffer = ""
        self._disconnect = asyncio.Event()
        self._requested = False

    async def receive(self) -> dict:
        if not self._requested:
            self._requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await self._disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
        elif message["type"] == "http.response.body":
            self._buffer += message.get("body", b"").decode()
            while "\n\n" in self._buffer:
                block, self._buffer = self._buffer.split("\n\n", 1)
                fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
                if "event" in fields:
                    self.events.append((fields["event"], json.loads(fields["data"])))
                    self.new_event.set()
            if self.disconnect_after is not None and len(self.events) >= self.disconnect_after:
                self._disconnect.set()
            if not message.get("more_body", False):
                self.new_event.set()  # the response is over: wake anyone waiting for events

    async def run(self, timeout: float = 10) -> None:
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
                 "scheme": "http", "path": self.path, "raw_path": self.path.encode(), "root_path": "",
                 "query_string": b"", "headers": [], "server": ("api.test", 80), "client": ("test", 1)}
        await asyncio.wait_for(create_app(SETTINGS)(scope, self.receive, self.send), timeout)

    def names(self) -> list[str]:
        return [name for name, _ in self.events]


async def test_stream_emits_progress_then_finished():
    seed = await seed_crawl()
    await add_result(seed, "/a")
    stream = Stream(f"/api/crawls/{seed.crawl_id}/events")
    running = asyncio.create_task(stream.run())
    async with asyncio.timeout(5):
        while len(stream.events) < 2:
            assert not running.done(), f"stream ended early with status {stream.status}"
            await stream.new_event.wait()
            stream.new_event.clear()
    await add_result(seed, "/b", outcome="broken", status_code=404, parsed=False)
    async with async_session() as s:
        await s.execute(text("UPDATE crawls SET status = 'finished', health_score = 90 WHERE id = :c"),
                        {"c": seed.crawl_id})
        await s.commit()
    await running  # the server ends the stream by itself after `finished`
    names = stream.names()
    assert stream.status == 200
    assert names[-1] == "finished" and set(names[:-1]) == {"progress"} and len(names) >= 3
    assert stream.events[0][1] == {"pages_crawled": 1, "queue_size": 0, "running": 0, "errors": 0, "dead": 0}
    final = stream.events[-1][1]
    assert final["status"] == "finished" and final["health_score"] == 90
    assert final["progress"]["pages_crawled"] == 2 and final["progress"]["errors"] == 1


async def test_finished_crawl_emits_finished_immediately():
    seed = await seed_crawl()
    async with async_session() as s:
        await s.execute(text("UPDATE crawls SET status = 'finished' WHERE id = :c"), {"c": seed.crawl_id})
        await s.commit()
    stream = Stream(f"/api/crawls/{seed.crawl_id}/events")
    await stream.run(timeout=2)
    assert stream.names() == ["finished"]


async def test_stream_stops_on_disconnect():
    seed = await seed_crawl()  # stays running: only the client leaving can end this stream
    stream = Stream(f"/api/crawls/{seed.crawl_id}/events", disconnect_after=2)
    await stream.run(timeout=5)
    assert stream.names() == ["progress", "progress"]
    await asyncio.sleep(0)  # let cancelled tasks finish unwinding
    ours = ("(sse.py:", "crawl_events", "streaming")
    leftovers = [line for line in dump_tasks() if any(mark in line.lower() for mark in ours)]
    assert leftovers == []
    assert get_engine().pool.checkedout() == 0  # no session held open by an abandoned stream


async def test_unknown_crawl_is_404_not_a_stream():
    stream = Stream("/api/crawls/999/events")
    await stream.run(timeout=2)
    assert stream.status == 404 and stream.events == []
