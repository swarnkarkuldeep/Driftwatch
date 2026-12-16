"""robots.txt parsing (RFC 9309) and its per-domain cache in the database."""

import httpx
import pytest
from sqlalchemy import text

from driftwatch.config import Settings
from driftwatch.crawl.robots import RobotsRules, RobotsUnavailable, load_rules
from tests.queue.helpers import seed_crawl

UA = "Driftwatch/0.1 (website monitor)"


def rules(body: str) -> RobotsRules:
    return RobotsRules.parse(body, UA)


# --- parsing (pure) ----------------------------------------------------------


def test_disallow_prefix_blocks_path():
    r = rules("User-agent: *\nDisallow: /private/\n")
    assert not r.allowed("/private/secret")
    assert not r.allowed("/private/")
    assert r.allowed("/private")  # a prefix match, so the bare path is not covered
    assert r.allowed("/public")


def test_disallow_all_blocks_everything():
    r = rules("User-agent: *\nDisallow: /\n")
    assert not r.allowed("/")
    assert not r.allowed("/any/page?x=1")
    assert r.allowed("/robots.txt")  # the file itself is always fetchable


def test_empty_disallow_and_empty_file_allow_everything():
    assert rules("User-agent: *\nDisallow:\n").allowed("/x")
    assert rules("").allowed("/x")


def test_longest_match_wins_and_allow_wins_ties():
    r = rules("User-agent: *\nDisallow: /shop/\nAllow: /shop/public/\nDisallow: /a\nAllow: /a\n")
    assert r.allowed("/shop/public/item")  # longer Allow beats shorter Disallow
    assert not r.allowed("/shop/cart")
    assert r.allowed("/a")  # same length: Allow wins


def test_wildcards():
    r = rules("User-agent: *\nDisallow: /*.pdf$\nDisallow: /search*q=\n")
    assert not r.allowed("/docs/file.pdf")
    assert r.allowed("/docs/file.pdf?download=1")  # $ anchors the end
    assert not r.allowed("/search?q=shoes")
    assert r.allowed("/search")


def test_specific_group_replaces_star_group():
    body = (
        "User-agent: *\nDisallow: /\n\n"
        "User-agent: Driftwatch\nDisallow: /admin\n"
    )
    r = rules(body)
    assert r.allowed("/page")  # our own group applies, not '*'
    assert not r.allowed("/admin")


def test_groups_for_us_are_merged_and_case_insensitive():
    body = "user-agent: DRIFTWATCH\ndisallow: /a\n\nUser-Agent: other\nUser-agent: driftwatch\nDisallow: /b\n"
    r = rules(body)
    assert not r.allowed("/a") and not r.allowed("/b")


def test_crawl_delay_parsed():
    assert rules("User-agent: *\nCrawl-delay: 2.5\n").crawl_delay == 2.5
    assert rules("User-agent: *\nCrawl-delay: soon\n").crawl_delay is None
    assert rules("User-agent: *\nDisallow: /x\n").crawl_delay is None


def test_comments_and_rules_before_any_user_agent_ignored():
    r = rules("Disallow: /\n# a comment\nUser-agent: * # everyone\nDisallow: /x # not this\n")
    assert r.allowed("/y")
    assert not r.allowed("/x")


# --- loading and caching (database + HTTP) -----------------------------------


async def robots_requests(base: str) -> int:
    async with httpx.AsyncClient() as c:
        arrivals = (await c.get(f"{base}/__stats")).json()["requests"]
    host = httpx.URL(base).netloc.decode()
    return sum(1 for a in arrivals.get(host, []) if a["path"] == "/robots.txt")


async def test_rules_loaded_from_site(session, fixture_server):
    seed = await seed_crawl("fixture.test")
    async with httpx.AsyncClient() as client:
        r = await load_rules(session, client, seed.domain_ids["fixture.test"], fixture_server, Settings())
    assert not r.allowed("/private/secret")
    assert r.allowed("/ok")


async def test_cache_hit_does_not_refetch(session, fixture_server):
    seed = await seed_crawl("fixture.test")
    domain_id = seed.domain_ids["fixture.test"]
    async with httpx.AsyncClient() as client:
        await load_rules(session, client, domain_id, fixture_server, Settings())
        cached = await load_rules(session, client, domain_id, fixture_server, Settings())
    assert not cached.allowed("/private/secret")
    assert await robots_requests(fixture_server) == 1


async def test_cache_expires_after_ttl(session, fixture_server):
    seed = await seed_crawl("fixture.test")
    domain_id = seed.domain_ids["fixture.test"]
    async with httpx.AsyncClient() as client:
        await load_rules(session, client, domain_id, fixture_server, Settings())
        await session.execute(
            text("UPDATE domains SET robots_fetched_at = robots_fetched_at - interval '25 hours' WHERE id = :id"),
            {"id": domain_id},
        )
        await session.commit()
        await load_rules(session, client, domain_id, fixture_server, Settings())
    assert await robots_requests(fixture_server) == 2


def mock_client(*responses: int | str) -> tuple[httpx.AsyncClient, list[str]]:
    """Each request gets the next item: an int status, or a str robots.txt body (200)."""
    seen: list[str] = []
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, str):
            return httpx.Response(200, text=item, headers={"content-type": "text/plain"})
        return httpx.Response(item)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


async def test_404_allows_all(session):
    seed = await seed_crawl("m.test")
    client, seen = mock_client(404)
    async with client:
        r = await load_rules(session, client, seed.domain_ids["m.test"], "http://m.test", Settings())
        assert r.allowed("/anything")
        await load_rules(session, client, seed.domain_ids["m.test"], "http://m.test", Settings())
    assert seen == ["/robots.txt"]  # "no robots.txt" is cached like any other answer


async def test_5xx_unavailable_until_retry_budget_then_allows(session):
    seed = await seed_crawl("m.test")
    domain_id = seed.domain_ids["m.test"]
    client, seen = mock_client(503)
    settings = Settings()  # max_site_retries = 2
    async with client:
        for _ in range(settings.max_site_retries):
            with pytest.raises(RobotsUnavailable):
                await load_rules(session, client, domain_id, "http://m.test", settings)
        r = await load_rules(session, client, domain_id, "http://m.test", settings)
        assert r.allowed("/anything")  # budget spent: proceed rather than stall forever
        await load_rules(session, client, domain_id, "http://m.test", settings)
    assert len(seen) == 3  # 2 failures + the last attempt; then cached


async def test_5xx_then_success_uses_real_rules(session):
    seed = await seed_crawl("m.test")
    client, _ = mock_client(500, "User-agent: *\nDisallow: /\n")
    async with client:
        with pytest.raises(RobotsUnavailable):
            await load_rules(session, client, seed.domain_ids["m.test"], "http://m.test", Settings())
        r = await load_rules(session, client, seed.domain_ids["m.test"], "http://m.test", Settings())
    assert not r.allowed("/x")


async def test_from_network_only_when_actually_fetched(session, fixture_server):
    # The worker needs to know: a fresh fetch used a request in this job's slot.
    seed = await seed_crawl("fixture.test")
    domain_id = seed.domain_ids["fixture.test"]
    async with httpx.AsyncClient() as client:
        first = await load_rules(session, client, domain_id, fixture_server, Settings())
        second = await load_rules(session, client, domain_id, fixture_server, Settings())
    assert first.from_network and not second.from_network
