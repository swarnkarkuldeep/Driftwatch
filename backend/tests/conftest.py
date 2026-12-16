import asyncio
import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import asyncpg
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from starlette.applications import Starlette

from driftwatch import db
from fixture_site.app import create_app

ADMIN_DSN = os.environ.get(
    "TEST_ADMIN_DSN", "postgresql://driftwatch:driftwatch@localhost:5433/postgres"
)
TEST_DB_NAME = "driftwatch_test"
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    f"postgresql+asyncpg://driftwatch:driftwatch@localhost:5433/{TEST_DB_NAME}",
)


def alembic_config(url: str) -> Config:
    cfg = Config(str(Path(__file__).parent.parent / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


async def migrate(url: str, action: str, revision: str) -> None:
    """Run an Alembic command. Alembic's async env.py calls asyncio.run() itself,
    which cannot nest inside our running loop, so it runs in a worker thread."""
    fn = getattr(command, action)
    await asyncio.to_thread(fn, alembic_config(url), revision)


async def create_database(name: str) -> None:
    admin = await asyncpg.connect(ADMIN_DSN)
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()


@pytest.fixture
async def scratch_db_url():
    """A throwaway migrated-nothing database, for tests that run migrations themselves."""
    name = "driftwatch_scratch"
    await create_database(name)
    yield f"postgresql+asyncpg://driftwatch:driftwatch@localhost:5433/{name}"


@pytest.fixture(scope="session")
async def test_db():
    """Create a fresh test database and migrate it to head, once per test session."""
    await create_database(TEST_DB_NAME)
    await migrate(TEST_DATABASE_URL, "upgrade", "head")
    db.init_engine(TEST_DATABASE_URL)
    yield TEST_DATABASE_URL
    await db.get_engine().dispose()


@pytest.fixture
async def clean_db(test_db):
    """Empty every table (except alembic's own). Only DB tests pay for this; pure unit tests never touch Postgres."""
    async with db.async_session() as s:
        rows = await s.execute(
            text(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            )
        )
        tables = [r[0] for r in rows]
        if tables:
            names = ", ".join(f'"{t}"' for t in tables)
            await s.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
        await s.commit()


@pytest.fixture
async def session(clean_db):
    async with db.async_session() as s:
        yield s


# --- fixture site ------------------------------------------------------------


@contextmanager
def serve_in_thread(app: Starlette, *, certfile=None, keyfile=None) -> Iterator[str]:
    """Run `app` under uvicorn in a background thread; yield its base URL.

    The server gets its own thread and its own event loop, so it keeps serving
    while a test's coroutine is awaiting a response from it on the test loop.
    We bind the socket ourselves on port 0 so the OS picks a free port, and we
    know the port before the server starts.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    tls = {"ssl_certfile": str(certfile), "ssl_keyfile": str(keyfile)} if certfile else {}
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off", **tls))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("fixture server failed to start")
        time.sleep(0.01)
    try:
        yield f"{'https' if certfile else 'http'}://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


@pytest.fixture(scope="session")
def _external_site() -> Iterator[tuple[Starlette, str]]:
    app = create_app()
    with serve_in_thread(app) as base:
        yield app, base


@pytest.fixture(scope="session")
def _fixture_site(_external_site) -> Iterator[tuple[Starlette, str]]:
    app = create_app(external_base=_external_site[1])
    with serve_in_thread(app) as base:
        yield app, base


@pytest.fixture
def external_server(_external_site) -> str:
    """Base URL of a second fixture instance (another port, so another site), reset for this test."""
    app, base = _external_site
    app.state.fixture.reset()
    return base


@pytest.fixture
def fixture_server(_fixture_site, external_server) -> str:
    """Base URL of the fixture site, with counters and mutations reset for this test.

    Servers start once per session (startup costs ~100 ms); resetting state per
    test keeps tests independent anyway.
    """
    app, base = _fixture_site
    app.state.fixture.reset()
    return base
