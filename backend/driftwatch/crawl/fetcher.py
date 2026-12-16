"""Fetch one URL: manual redirects, a capped body, and every failure mapped to a FetchError.

`fetch` never raises for anything the *site* does (an unreachable host, a broken
TLS certificate, a reply that never comes); it returns a FetchResult saying what
happened, and classify.py decides what that means. It only raises for our own
bugs (an invalid URL) and for cancellation.
"""

import asyncio
import enum
import socket
import ssl
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx

from driftwatch.crawl.normalize import normalize_url

HTML_TYPES = {"text/html", "application/xhtml+xml"}


class FetchError(enum.StrEnum):
    dns = "dns"
    refused = "refused"  # no connection could be made (refused, unreachable)
    ssl = "ssl"
    timeout = "timeout"
    network = "network"  # connected, then the connection broke (reset, bad HTTP)
    too_many_redirects = "too_many_redirects"
    redirect_loop = "redirect_loop"
    too_large = "too_large"


@dataclass(frozen=True)
class Hop:
    """One redirect response: the URL requested and the 3xx status it answered with."""

    url: str
    status: int


@dataclass
class FetchResult:
    final_url: str  # the last URL requested
    status_code: int | None  # None when no HTTP response arrived
    chain: list[Hop] = field(default_factory=list)  # redirects followed, in order
    error: FetchError | None = None
    elapsed_ms: float = 0.0  # whole fetch, all hops
    size_bytes: int = 0  # body bytes read, else Content-Length if given, else 0
    body: bytes | None = None  # only for HTML (or read_any_body), and only if complete
    content_type: str | None = None


async def fetch(
    client: httpx.AsyncClient,
    url: str,
    *,
    method: str = "GET",
    max_hops: int = 10,
    max_body_bytes: int = 5_000_000,
    deadline_seconds: float | None = None,
    read_any_body: bool = False,
    skip_body: bool = False,
    pace: Callable[[], Awaitable[object]] | None = None,
) -> FetchResult:
    """Fetch `url`, following up to `max_hops` redirects by hand.

    Redirects are followed manually (`follow_redirects=False`) so every hop is
    recorded: chains longer than 2 hops and loops are findings (spec 6), and a
    loop is a URL repeated within one chain. Each hop is a new request, usually
    to the same host, so we await `pace()` before each one; the worker passes
    "wait for this domain's next slot": following a redirect is not an excuse to
    break the rate limit. Time spent in `pace` is politeness, not the site being
    slow, so it is left out of `elapsed_ms` and added to the deadline.

    Timeouts come in two layers. The client's httpx timeout bounds each socket
    operation (connect, each read). `deadline_seconds` bounds the whole attempt,
    hops and body included: without it, a server trickling one byte every few
    seconds never trips a per-read timeout, and the lease rule (D5), which
    assumes an attempt takes bounded time, would not hold.

    The body is read only for HTML (or anything, with `read_any_body`), never
    with `skip_body` (an external link check needs the status, not the page).
    """
    started = time.perf_counter()  # perf_counter: monotonic() ticks every 15.6 ms on Windows
    result = FetchResult(final_url=url, status_code=None)
    opts = _Options(method, max_hops, max_body_bytes, read_any_body, skip_body, pace)
    slept = [0.0]  # politeness waits, kept outside `result` so a timeout cannot lose it
    try:
        async with asyncio.timeout(deadline_seconds) as deadline:
            await _follow(client, result, opts, slept, deadline)
    except (TimeoutError, httpx.TimeoutException):
        _fail(result, FetchError.timeout)
    except httpx.ConnectError as exc:
        _fail(result, _connect_error(exc))
    except httpx.TransportError:  # ReadError, RemoteProtocolError, ...
        _fail(result, FetchError.network)
    result.elapsed_ms = (time.perf_counter() - started - slept[0]) * 1000
    return result


@dataclass(frozen=True)
class _Options:
    method: str
    max_hops: int
    max_body_bytes: int
    read_any_body: bool
    skip_body: bool
    pace: Callable[[], Awaitable[object]] | None


async def _follow(
    client: httpx.AsyncClient, result: FetchResult, opts: _Options, slept: list[float], deadline: asyncio.Timeout
) -> None:
    seen = {result.final_url}
    while True:
        async with client.stream(opts.method, result.final_url, follow_redirects=False) as response:
            result.status_code = response.status_code
            result.content_type = response.headers.get("content-type")
            target = _redirect_target(result.final_url, response)
            if target is None:
                if opts.method != "HEAD" and not opts.skip_body and (
                    opts.read_any_body or _is_html(result.content_type)
                ):
                    await _read_body(response, result, opts.max_body_bytes)
                else:
                    # Not read: exiting the block closes the stream without downloading it.
                    length = response.headers.get("content-length", "")
                    result.size_bytes = int(length) if length.isdigit() else 0
                return

            result.chain.append(Hop(result.final_url, response.status_code))
            if target in seen:
                result.error = FetchError.redirect_loop
                return
            if len(result.chain) > opts.max_hops:
                result.error = FetchError.too_many_redirects
                return
            seen.add(target)
            result.final_url = target
        # The response is closed here, before we wait and send the next request.
        if opts.pace is not None:
            started = time.perf_counter()
            await opts.pace()
            waited = time.perf_counter() - started
            slept[0] += waited
            if deadline.when() is not None:
                deadline.reschedule(deadline.when() + waited)  # waiting on ourselves is not a timeout


async def _read_body(response: httpx.Response, result: FetchResult, max_body_bytes: int) -> None:
    """Read the body chunk by chunk, giving up once it passes the cap.

    Counting as we go is the only way to cap a body sent without Content-Length
    (chunked), and it counts decoded bytes, so a small gzip bomb is capped too.
    """
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        buffer += chunk
        if len(buffer) > max_body_bytes:
            result.error = FetchError.too_large
            result.size_bytes = len(buffer)
            return  # body stays None: a truncated page is not parsed
    result.body = bytes(buffer)
    result.size_bytes = len(buffer)


def _redirect_target(current: str, response: httpx.Response) -> str | None:
    """The normalized next URL, or None if this response is final.

    A 3xx without Location, or pointing at something we cannot fetch (mailto:,
    a malformed URL), is treated as the final response.
    """
    if not response.is_redirect:
        return None
    return normalize_url(urljoin(current, response.headers["location"]))


def _is_html(content_type: str | None) -> bool:
    return content_type is not None and content_type.split(";")[0].strip().lower() in HTML_TYPES


def _fail(result: FetchResult, error: FetchError) -> None:
    result.error = error
    result.status_code = None
    result.body = None


def _connect_error(exc: BaseException) -> FetchError:
    """httpx wraps the OS error (sometimes twice); look down the chain for the real one."""
    for cause in _causes(exc):
        if isinstance(cause, ssl.SSLError):
            return FetchError.ssl
        if isinstance(cause, socket.gaierror):
            return FetchError.dns
    return FetchError.refused


def _causes(exc: BaseException | None) -> Iterator[BaseException]:
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__
