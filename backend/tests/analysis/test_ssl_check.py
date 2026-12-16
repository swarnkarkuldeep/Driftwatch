"""SSL expiry check (Task 7.2, D20)."""

import asyncio
import datetime as dt
import socket

import pytest
from sqlalchemy import text

from driftwatch.analysis.findings import record_findings
from driftwatch.analysis.ssl_check import days_left, days_until_expiry, ensure_ssl_checked, split_netloc
from driftwatch.db import async_session
from tests.analysis.helpers import seed_crawl
from tests.tls import tls_server

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def test_days_left_counts_whole_days():
    assert days_left(NOW + dt.timedelta(days=5, hours=3), NOW) == 5
    assert days_left(NOW + dt.timedelta(hours=3), NOW) == 0


def test_expired_is_negative():
    assert days_left(NOW - dt.timedelta(hours=3), NOW) == -1  # expired today: not "0 days left"
    assert days_left(NOW - dt.timedelta(days=2, hours=1), NOW) == -3


async def test_local_tls_server_reports_days(tmp_path):
    now = dt.datetime.now(UTC)
    async with tls_server(tmp_path, not_after=now + dt.timedelta(days=5, hours=1)) as port:
        assert await days_until_expiry("127.0.0.1", port) == 5


async def test_expired_self_signed_certificate_still_reported(tmp_path):
    # Validity is the fetcher's business (it records an ssl error); this check only
    # reads the date, so expired and self-signed certificates still give a number.
    now = dt.datetime.now(UTC)
    async with tls_server(tmp_path, not_after=now - dt.timedelta(days=2, hours=-1)) as port:
        assert await days_until_expiry("127.0.0.1", port) == -2


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_unreachable_returns_none():
    assert await days_until_expiry("127.0.0.1", free_port(), timeout=2) is None


async def test_server_without_tls_returns_none():
    async def handle(reader, writer):
        writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        assert await days_until_expiry("127.0.0.1", server.sockets[0].getsockname()[1], timeout=2) is None


@pytest.mark.usefixtures("clean_db")
async def test_each_host_checked_once_per_crawl_however_many_workers_ask():
    seed = await seed_crawl()
    calls = []

    async def fake_check(host, port, *, timeout):
        calls.append((host, port))
        await asyncio.sleep(0.05)
        return NOW + dt.timedelta(days=30)

    await asyncio.gather(*(ensure_ssl_checked(seed.crawl_id, "a.test", check=fake_check) for _ in range(8)))
    await ensure_ssl_checked(seed.crawl_id, "b.test:8443", check=fake_check)
    assert sorted(calls) == [("a.test", 443), ("b.test", 8443)]
    async with async_session() as s:
        rows = (await s.execute(text("SELECT host, not_after FROM ssl_checks ORDER BY host"))).all()
    assert [(r.host, r.not_after) for r in rows] == [("a.test", NOW + dt.timedelta(days=30)),
                                                     ("b.test:8443", NOW + dt.timedelta(days=30))]


@pytest.mark.usefixtures("clean_db")
async def test_handshake_failure_is_stored_without_a_date():
    seed = await seed_crawl()

    async def failing_check(host, port, *, timeout):
        return None

    await ensure_ssl_checked(seed.crawl_id, "a.test", check=failing_check)
    async with async_session() as s:
        row = (await s.execute(text("SELECT not_after, checked_at FROM ssl_checks"))).one()
    assert row.not_after is None and row.checked_at is not None


@pytest.mark.usefixtures("clean_db")
async def test_ssl_expiring_finding_below_14_days():
    seed = await seed_crawl()
    now = dt.datetime.now(UTC)
    for host, days in (("soon.test", 5), ("fine.test", 60), ("gone.test", -3)):
        async def check(h, port, *, timeout, d=days):
            return now + dt.timedelta(days=d, hours=1)

        await ensure_ssl_checked(seed.crawl_id, host, check=check)
    async with async_session() as s:
        await record_findings(s, seed.crawl_id)
        await s.commit()
        rows = (await s.execute(text("SELECT page_url, type, detail FROM findings ORDER BY page_url"))).all()
    assert [(r.page_url, r.type, r.detail["days_left"]) for r in rows] == [
        ("https://gone.test/", "ssl_expiring", -3),
        ("https://soon.test/", "ssl_expiring", 5),
    ]


@pytest.mark.parametrize(("netloc", "expected"), [
    ("a.test", ("a.test", 443)), ("a.test:8443", ("a.test", 8443)), ("[::1]:8443", ("::1", 8443)), ("[::1]", ("::1", 443)),
])
def test_split_netloc(netloc, expected):
    assert split_netloc(netloc) == expected
