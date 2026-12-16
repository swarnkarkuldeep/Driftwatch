"""The API application: `uvicorn --factory driftwatch.api.main:create_app`.

The database engine is the process-wide one from driftwatch.db (created on
first use from DATABASE_URL); the app only disposes of it on shutdown.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from driftwatch.api.routes import router
from driftwatch.api.sse import router as sse_router
from driftwatch.config import Settings
from driftwatch.db import get_engine


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        await get_engine().dispose()

    app = FastAPI(title="Driftwatch", lifespan=lifespan)
    app.state.settings = settings or Settings()
    app.include_router(router, prefix="/api")
    app.include_router(sse_router, prefix="/api")
    return app
