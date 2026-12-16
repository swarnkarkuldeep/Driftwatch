"""The fixture site is the oracle for every crawler test: a small web app whose
problems are known exactly and listed in fixture_site/expected.py. These tests
check the site behaves the way the manifest claims, so later phases can trust it.
"""

import re

import httpx
import pytest

from fixture_site.app import create_app, problem_routes
from fixture_site.expected import EXPECTED, routes_by_category


@pytest.fixture
async def client(fixture_server):
    async with httpx.AsyncClient(base_url=fixture_server, follow_redirects=False) as c:
        yield c


async def follow(client: httpx.AsyncClient, path: str, max_hops: int) -> list[httpx.Response]:
    """Follow redirects by hand, as the crawler will, returning every response."""
    responses = []
    for _ in range(max_hops + 1):
        r = await client.get(path)
        responses.append(r)
        if not r.is_redirect:
            break
        path = r.headers["location"]
    return responses


# --- redirects -------------------------------------------------------------


async def test_chain_has_three_hops(client):
    responses = await follow(client, "/redirect/chain/1", max_hops=10)
    hops = [r for r in responses if r.is_redirect]
    assert len(hops) == 3
    assert responses[-1].status_code == 200
    assert responses[-1].url.path == "/ok"
    (entry,) = EXPECTED["redirect_chains"]
    assert entry["hops"] == 3 and entry["final"] == "/ok"


async def test_loop_never_terminates_on_its_own(client):
    responses = await follow(client, "/redirect/loop/a", max_hops=10)
    assert all(r.is_redirect for r in responses)
    assert {r.url.path for r in responses} == {"/redirect/loop/a", "/redirect/loop/b"}


# --- traps -----------------------------------------------------------------


async def test_calendar_links_to_next_month(client):
    r = await client.get("/calendar/2026/12")
    assert r.status_code == 200
    assert 'href="/calendar/2027/01"' in r.text
    assert 'href="/calendar/2026/11"' in r.text


# --- retries and politeness ------------------------------------------------


async def test_flaky_fails_twice_then_succeeds_and_resets(client):
    statuses = [(await client.get("/flaky")).status_code for _ in range(4)]
    assert statuses == [500, 500, 200, 200]

    await client.post("/__reset")
    assert (await client.get("/flaky")).status_code == 500


async def test_ratelimited_returns_429_once_with_retry_after(client):
    first = await client.get("/ratelimited")
    assert first.status_code == 429
    assert first.headers["retry-after"] == "1"
    assert (await client.get("/ratelimited")).status_code == 200


async def test_robots_txt_disallows_private_and_sets_crawl_delay():
    transport = httpx.ASGITransport(app=create_app(crawl_delay=2))
    async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as c:
        body = (await c.get("/robots.txt")).text
    assert "Disallow: /private/" in body
    assert "Crawl-delay: 2" in body


async def test_robots_txt_has_no_crawl_delay_by_default(client):
    body = (await client.get("/robots.txt")).text
    assert "Disallow: /private/" in body
    assert "Crawl-delay" not in body


async def test_stats_records_request_arrivals_per_host(client, fixture_server):
    await client.get("/ok")
    await client.get("/about")
    stats = (await client.get("/__stats")).json()
    host = httpx.URL(fixture_server).netloc.decode()
    arrivals = stats["requests"][host]
    assert [a["path"] for a in arrivals] == ["/ok", "/about"]
    assert arrivals[0]["t"] <= arrivals[1]["t"]


# --- content change --------------------------------------------------------

TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?")
SCRIPT = re.compile(r"<script\b.*?</script>", re.S)


def without_noise(html: str) -> str:
    return TIMESTAMP.sub("", SCRIPT.sub("", html))


async def test_noise_page_differs_only_by_timestamp(client):
    a = (await client.get("/noise")).text
    b = (await client.get("/noise")).text
    assert a != b
    assert without_noise(a) == without_noise(b)


async def test_changing_page_is_stable_until_mutated(client):
    a = (await client.get("/changing")).text
    assert (await client.get("/changing")).text == a

    r = await client.post("/__mutate", params={"fix": "changing"})
    assert r.status_code == 200
    assert (await client.get("/changing")).text != a


# --- mutations and the manifest --------------------------------------------


async def test_mutate_fixes_broken_link_until_reset(client):
    assert 'href="/missing-page"' in (await client.get("/broken-links")).text

    await client.post("/__mutate", params={"fix": "broken-link"})
    assert 'href="/missing-page"' not in (await client.get("/broken-links")).text

    await client.post("/__reset")
    assert 'href="/missing-page"' in (await client.get("/broken-links")).text


async def test_mutate_rejects_unknown_key_and_get(client):
    assert (await client.post("/__mutate", params={"fix": "nope"})).status_code == 400
    # GET must never change state: a crawler that stumbled on the URL would mutate the site.
    assert (await client.get("/__mutate", params={"fix": "changing"})).status_code == 405


async def test_expected_manifest_lists_every_route_with_a_known_problem():
    # Each problem route is tagged where it is registered; the manifest must
    # name exactly those routes under exactly those categories, both ways.
    assert problem_routes(create_app()) == routes_by_category(EXPECTED)


async def test_expected_endpoint_serves_manifest_with_external_base(client, external_server):
    manifest = (await client.get("/__expected")).json()
    assert manifest.keys() == EXPECTED.keys()
    links = [e["link"] for e in manifest["broken_external_links"]]
    assert links and all(link.startswith(external_server) for link in links)


# --- bodies the parser must survive ----------------------------------------


async def test_non_html_and_oversized_bodies(client):
    pdf = await client.get("/file.pdf")
    assert pdf.headers["content-type"] == "application/pdf"
    big = await client.get("/big")
    assert len(big.content) > 5 * 1024 * 1024


async def test_latin1_page_is_not_utf8(client):
    r = await client.get("/latin1")
    assert "iso-8859-1" in r.headers["content-type"].lower()
    with pytest.raises(UnicodeDecodeError):
        r.content.decode("utf-8")


# --- extras for the worker tests (Phase 5) -----------------------------------


async def test_moved_redirects_to_the_external_site(client, external_server):
    r = await client.get("/moved")
    assert r.status_code == 301
    assert r.headers["location"] == f"{external_server}/"


async def test_disallow_all_variant():
    transport = httpx.ASGITransport(app=create_app(disallow_all=True))
    async with httpx.AsyncClient(transport=transport, base_url="http://fixture") as c:
        body = (await c.get("/robots.txt")).text
    assert "Disallow: /\n" in body


async def test_slow_links_page_links_distinct_slow_pages(client):
    html = (await client.get("/slow-links")).text
    hrefs = re.findall(r'href="(/slow[^"]*)"', html)
    assert len(hrefs) == len(set(hrefs)) == 6
    assert all("ms=1500" in h for h in hrefs)


async def test_ratelimited_links_lists_ratelimited_first(fixture_server):
    async with httpx.AsyncClient() as c:
        html = (await c.get(f"{fixture_server}/ratelimited-links")).text
    hrefs = re.findall(r'href="([^"]+)"', html)
    assert hrefs == ["/ratelimited", *(f"/ok?n={n}" for n in range(1, 9))]
