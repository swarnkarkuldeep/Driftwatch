"""Live crawl progress as Server-Sent Events (Task 9.3, D24).

    GET /api/crawls/{id}/events

    event: progress            every `sse_interval_seconds` while the crawl runs
    data: {"pages_crawled": 12, "queue_size": 30, "running": 4, "errors": 1, "dead": 0}

    event: finished            once, when the crawl is no longer running; then the stream ends
    data: {"status": "finished", "health_score": 93, "progress": {...}}

Progress comes from polling the database, not from LISTEN/NOTIFY: the workers
are other processes, the database is the only thing they share, and one count
per second per open dashboard is cheap. Each poll is its own short session, so
no connection is held between polls, and an abandoned stream holds nothing.

When the client goes away, Starlette's StreamingResponse sees `http.disconnect`
and cancels the generator at its current await (normally the sleep); the
`async with` blocks unwind and nothing is left running.
"""

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy import text

from driftwatch.api.routes import crawl_progress, get_settings
from driftwatch.config import Settings
from driftwatch.db import async_session

router = APIRouter()


def _event(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


async def crawl_events(crawl_id: int, interval: float) -> AsyncIterator[str]:
    while True:
        async with async_session() as session:
            crawl = (await session.execute(
                text("SELECT status, health_score FROM crawls WHERE id = :c"), {"c": crawl_id})).one()
            progress = await crawl_progress(session, crawl_id)
        if crawl.status != "running":
            yield _event("finished", {"status": crawl.status, "health_score": crawl.health_score,
                                      "progress": progress})
            return
        yield _event("progress", progress)
        await asyncio.sleep(interval)


@router.get("/crawls/{crawl_id}/events")
async def crawl_event_stream(crawl_id: int, settings: Settings = Depends(get_settings)) -> StreamingResponse:
    async with async_session() as session:  # a 404 is a normal response, before any stream starts
        exists = (await session.execute(text("SELECT 1 FROM crawls WHERE id = :c"), {"c": crawl_id})).first()
    if exists is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no crawl {crawl_id}")
    return StreamingResponse(
        crawl_events(crawl_id, settings.sse_interval_seconds),
        media_type="text/event-stream",
        # no-cache: always live; X-Accel-Buffering: tell a reverse proxy not to hold events back
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
