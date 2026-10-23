import asyncio
import os
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from driftwatch import db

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
