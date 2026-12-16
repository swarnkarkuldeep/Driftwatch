"""The fetcher, against the fixture site (real sockets) and, for failures a local
server cannot produce (DNS, TLS), httpx.MockTransport."""

import asyncio
import socket
import ssl

import httpx
import pytest

from driftwatch.crawl.fetcher import FetchError, Hop, fetch


@pytest.fixture
async def client():
    async with httpx.AsyncClient(timeout=5) as c:
        yield c


def raising(exc: Exception) -> httpx.AsyncClient:
    """A client whose every request fails with `exc`, as httpx would raise it."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_ok_page(client, fixture_server):
    r = await fetch(client, f"{fixture_server}/ok")
    assert (r.status_code, r.error, r.chain) == (200, None, [])
    assert r.content_type.startswith("text/html")
    assert b"<title>OK page</title>" in r.body
    assert r.size_bytes == len(r.body)
    assert r.elapsed_ms > 0


async def test_response_time_has_sub_millisecond_resolution(client, fixture_server):
    # time.monotonic() ticks every 15.6 ms on Windows, so fast local pages measured
    # 0 or 15.6 ms. Response times feed slowness detection: they must be real.
    times = [(await fetch(client, f"{fixture_server}/ok")).elapsed_ms for _ in range(20)]
    assert min(times) > 0
    assert len({round(t, 3) for t in times}) > 3  # not stuck on a few clock ticks


async def test_chain_of_three_hops_recorded(client, fixture_server):
    r = await fetch(client, f"{fixture_server}/redirect/chain/1")
    assert r.chain == [
        Hop(f"{fixture_server}/redirect/chain/1", 301),
        Hop(f"{fixture_server}/redirect/chain/2", 301),
        Hop(f"{fixture_server}/redirect/chain/3", 301),
    ]
    assert r.final_url == f"{fixture_server}/ok"
    assert (r.status_code, r.error) == (200, None)


async def test_redirect_loop_detected(client, fixture_server):
    r = await fetch(client, f"{fixture_server}/redirect/loop/a")
    assert r.error is FetchError.redirect_loop
    assert [h.url for h in r.chain] == [f"{fixture_server}/redirect/loop/a", f"{fixture_server}/redirect/loop/b"]


async def test_too_many_redirects(client, fixture_server):
    r = await fetch(client, f"{fixture_server}/redirect/chain/1", max_hops=2)
    assert r.error is FetchError.too_many_redirects
    assert len(r.chain) == 3  # the third redirect is the one over the limit


async def test_404_status(client, fixture_server):
    r = await fetch(client, f"{fixture_server}/missing-page")
    assert (r.status_code, r.error) == (404, None)


async def test_timeout_maps_to_timeout_error(fixture_server):
    async with httpx.AsyncClient(timeout=0.5) as c:
        r = await fetch(c, f"{fixture_server}/slow?ms=3000")
    assert r.error is FetchError.timeout
    assert r.status_code is None


async def test_deadline_bounds_the_whole_attempt(client, fixture_server):
    # httpx's own timeout (5 s here) is per socket operation; the deadline bounds
    # the attempt as a whole, which is what the lease rule relies on.
    r = await fetch(client, f"{fixture_server}/slow?ms=3000", deadline_seconds=0.5)
    assert r.error is FetchError.timeout
    assert r.elapsed_ms < 1500


async def test_connection_refused(client):
    with socket.socket() as s:  # find a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    r = await fetch(client, f"http://127.0.0.1:{port}/")
    assert r.error is FetchError.refused
    assert r.status_code is None


@pytest.mark.parametrize(
    ("cause", "expected"),
    [
        (ssl.SSLCertVerificationError("certificate has expired"), FetchError.ssl),
        (socket.gaierror(11001, "getaddrinfo failed"), FetchError.dns),
        (ConnectionRefusedError(), FetchError.refused),
    ],
)
async def test_connect_error_causes_mapped(cause, expected):
    def chained() -> httpx.ConnectError:
        try:
            raise cause
        except Exception as e:  # noqa: BLE001
            try:
                raise httpx.ConnectError("connect failed") from e
            except httpx.ConnectError as wrapped:
                return wrapped

    async with raising(chained()) as c:
        r = await fetch(c, "https://e.test/")
    assert r.error is expected


async def test_connection_dropped_mid_response_is_network_error():
    async with raising(httpx.RemoteProtocolError("peer closed connection")) as c:
        r = await fetch(c, "http://e.test/")
    assert r.error is FetchError.network


async def test_pdf_body_not_read(client, fixture_server):
    r = await fetch(client, f"{fixture_server}/file.pdf")
    assert (r.status_code, r.error, r.body) == (200, None, None)
    assert r.content_type == "application/pdf"


async def test_read_any_body_reads_non_html(client, fixture_server):
    r = await fetch(client, f"{fixture_server}/robots.txt", read_any_body=True)
    assert b"Disallow: /private/" in r.body


async def test_big_body_capped(client, fixture_server):
    cap = 1_000_000
    r = await fetch(client, f"{fixture_server}/big", max_body_bytes=cap)
    assert (r.status_code, r.error, r.body) == (200, FetchError.too_large, None)
    assert cap < r.size_bytes <= cap + 128 * 1024  # stopped within one chunk of the cap


async def test_head_request(client, fixture_server):
    r = await fetch(client, f"{fixture_server}/ok", method="HEAD")
    assert (r.status_code, r.body) == (200, None)


async def test_client_closed_no_leak(fixture_server):
    async with httpx.AsyncClient() as c:
        await fetch(c, f"{fixture_server}/ok")
        pool = c._transport._pool  # private, but it is the thing we want to observe
        assert len(pool.connections) == 1  # kept alive for reuse
    assert len(pool.connections) == 0  # closed with the client


async def test_pace_runs_before_each_hop_and_is_not_counted(client, fixture_server):
    async def pace():  # the worker passes "wait for this domain's next slot"
        await asyncio.sleep(0.2)

    r = await fetch(client, f"{fixture_server}/redirect/chain/1", pace=pace)
    async with httpx.AsyncClient() as c:
        arrivals = (await c.get(f"{fixture_server}/__stats")).json()["requests"]
    times = [a["t"] for a in arrivals[httpx.URL(fixture_server).netloc.decode()]]
    assert len(times) == 4  # 3 redirects + /ok
    assert min(b - a for a, b in zip(times, times[1:])) >= 0.19
    assert r.elapsed_ms < 400  # the 0.6 s of politeness waits are not the site's slowness


async def test_pace_extends_the_deadline(client, fixture_server):
    async def pace():
        await asyncio.sleep(0.3)

    # 3 hops x 0.3 s of waiting is longer than the 0.5 s deadline, but waiting for
    # our own politeness is not the site timing out.
    r = await fetch(client, f"{fixture_server}/redirect/chain/1", pace=pace, deadline_seconds=0.5)
    assert (r.error, r.status_code) == (None, 200)


async def test_skip_body_never_reads_html(client, fixture_server):
    r = await fetch(client, f"{fixture_server}/ok", skip_body=True)
    assert (r.status_code, r.body) == (200, None)
