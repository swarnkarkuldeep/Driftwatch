"""An API client bound to the app in-process (no server, no network)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from driftwatch.api.main import create_app
from driftwatch.config import Settings

SETTINGS = Settings(default_domain_delay=0, sse_interval_seconds=0.05)


@asynccontextmanager
async def api_client(settings: Settings = SETTINGS) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(settings))
    async with httpx.AsyncClient(transport=transport, base_url="http://api.test") as client:
        yield client
