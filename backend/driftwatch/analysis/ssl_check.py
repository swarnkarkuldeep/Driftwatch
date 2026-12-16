"""SSL certificate expiry: checked once per HTTPS host per crawl (D20).

Not a queue job type (spec 10a item 6): one extra TLS handshake per host, done
by whichever worker first fetches a page there. The worker claims the check by
inserting the (crawl_id, host) row; the unique key means exactly one worker
goes to the network, however many ask. It runs before that worker completes
its page job, so the crawl cannot finish (and record its findings) before the
result is stored.

The certificate is read WITHOUT verification. We want its expiry date even
when it is expired, self-signed or for the wrong name: whether it is valid is
the fetcher's business (an `ssl` fetch error). Python's ssl module returns
no fields for an unverified certificate, so we take the raw DER bytes and
parse them with `cryptography`.
"""

import asyncio
import datetime as dt
import logging
import ssl
from collections.abc import Awaitable, Callable

from cryptography import x509
from sqlalchemy import text

from driftwatch.db import async_session

log = logging.getLogger(__name__)

WARNING_DAYS = 14  # an ssl_expiring finding below this many days left
CHECK_TIMEOUT_SECONDS = 10

Checker = Callable[..., Awaitable[dt.datetime | None]]


def days_left(not_after: dt.datetime, now: dt.datetime) -> int:
    """Whole days until expiry, rounded down: expired an hour ago is -1, not 0."""
    return (not_after - now).days


async def certificate_not_after(host: str, port: int = 443, *, timeout: float = CHECK_TIMEOUT_SECONDS) -> dt.datetime | None:
    """The server certificate's expiry time, or None if no TLS handshake was possible."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # read the date even of a bad certificate (see module docstring)
    writer = None
    try:
        async with asyncio.timeout(timeout):
            _, writer = await asyncio.open_connection(host, port, ssl=ctx, server_hostname=host)
            der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        return x509.load_der_x509_certificate(der).not_valid_after_utc
    except (OSError, ssl.SSLError, TimeoutError, ValueError) as exc:
        log.info("TLS check of %s:%s failed: %r", host, port, exc)
        return None
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, ssl.SSLError):
                pass  # the peer may drop the connection first; we have what we came for


async def days_until_expiry(host: str, port: int = 443, *, timeout: float = CHECK_TIMEOUT_SECONDS) -> int | None:
    not_after = await certificate_not_after(host, port, timeout=timeout)
    return None if not_after is None else days_left(not_after, dt.datetime.now(dt.timezone.utc))


def split_netloc(netloc: str) -> tuple[str, int]:
    """"a.test" -> ("a.test", 443); "a.test:8443" -> ("a.test", 8443); "[::1]:8443" -> ("::1", 8443)."""
    host, sep, port = netloc.rpartition(":")
    if not sep or not port.isdigit() or host.endswith(":"):  # no port (or a bare IPv6 address)
        host, port = netloc, "443"
    return host.strip("[]"), int(port)


_CLAIM = text(
    "INSERT INTO ssl_checks (crawl_id, host) VALUES (:c, :h) ON CONFLICT (crawl_id, host) DO NOTHING RETURNING id"
)
_STORE = text("UPDATE ssl_checks SET not_after = :na, checked_at = clock_timestamp() WHERE id = :id")


async def ensure_ssl_checked(
    crawl_id: int, netloc: str, *, timeout: float = CHECK_TIMEOUT_SECONDS, check: Checker = certificate_not_after
) -> None:
    """Check `netloc`'s certificate for this crawl, unless another worker already has.
    Owns its transactions: none is held during the handshake. The worker passes its
    fetch timeout, so a handshake never takes longer than one fetch attempt."""
    async with async_session() as session:
        claim = (await session.execute(_CLAIM, {"c": crawl_id, "h": netloc})).scalar_one_or_none()
        await session.commit()
    if claim is None:
        return
    host, port = split_netloc(netloc)
    not_after = await check(host, port, timeout=timeout)
    async with async_session() as session:
        await session.execute(_STORE, {"na": not_after, "id": claim})
        await session.commit()
