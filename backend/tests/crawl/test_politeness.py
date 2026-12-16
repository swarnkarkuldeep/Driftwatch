"""Per-domain politeness (D12): the delay grows when the site pushes back and
relaxes toward its base when it is healthy. All state is in the domains row."""

import time

from sqlalchemy import select, text

from driftwatch.crawl.politeness import (
    apply_backoff,
    base_delay,
    observe_response,
    push_next_slot,
    relax,
    set_delay_from_robots,
    wait_for_slot,
)
from driftwatch.crawl.robots import RobotsRules
from driftwatch.models import Domain
from tests.queue.helpers import seed_crawl

UA = "Driftwatch/0.1"


async def domain(session, domain_id: int) -> Domain:
    session.expire_all()
    return (await session.execute(select(Domain).where(Domain.id == domain_id))).scalar_one()


async def new_domain(session, delay: float = 1.0) -> int:
    seed = await seed_crawl("p.test", delay=delay)
    return seed.domain_ids["p.test"]


async def test_backoff_doubles_and_caps(session):
    domain_id = await new_domain(session, delay=1.0)
    delays = []
    for _ in range(4):
        await apply_backoff(session, domain_id, cap=5.0)
        delays.append((await domain(session, domain_id)).delay_seconds)
    assert delays == [2.0, 4.0, 5.0, 5.0]


async def test_backoff_pushes_next_slot_out(session):
    domain_id = await new_domain(session, delay=1.0)
    await apply_backoff(session, domain_id)
    wait = (
        await session.execute(
            text("SELECT extract(epoch FROM next_allowed_fetch_at - clock_timestamp()) FROM domains WHERE id = :id"),
            {"id": domain_id},
        )
    ).scalar_one()
    assert 1.5 < wait <= 2.0  # the new 2 s delay starts now


async def test_backoff_from_zero_delay_still_slows_down(session):
    domain_id = await new_domain(session, delay=0.0)
    await apply_backoff(session, domain_id)
    assert (await domain(session, domain_id)).delay_seconds == 1.0


async def test_relax_never_below_base(session):
    domain_id = await new_domain(session, delay=8.0)
    delays = []
    for _ in range(4):
        await relax(session, domain_id, base_delay=1.5)
        delays.append((await domain(session, domain_id)).delay_seconds)
    assert delays == [4.0, 2.0, 1.5, 1.5]


def test_base_delay_is_crawl_delay_or_floor():
    assert base_delay(RobotsRules.parse("User-agent: *\nCrawl-delay: 3\n", UA), floor=1.0) == 3.0
    assert base_delay(RobotsRules.parse("User-agent: *\nCrawl-delay: 0.2\n", UA), floor=1.0) == 1.0
    assert base_delay(RobotsRules.parse("", UA), floor=1.0) == 1.0
    # A huge Crawl-delay is honoured up to the back-off cap, not beyond.
    assert base_delay(RobotsRules.parse("User-agent: *\nCrawl-delay: 86400\n", UA), floor=1.0) == 300.0


async def test_set_delay_from_robots_raises_delay_to_crawl_delay(session):
    domain_id = await new_domain(session, delay=1.0)
    await set_delay_from_robots(session, domain_id, RobotsRules.parse("User-agent: *\nCrawl-delay: 4\n", UA), floor=1.0)
    assert (await domain(session, domain_id)).delay_seconds == 4.0


async def test_set_delay_from_robots_keeps_a_larger_backed_off_delay(session):
    domain_id = await new_domain(session, delay=10.0)
    await set_delay_from_robots(session, domain_id, RobotsRules.parse("User-agent: *\nCrawl-delay: 4\n", UA), floor=1.0)
    assert (await domain(session, domain_id)).delay_seconds == 10.0


async def test_slow_response_triggers_backoff(session):
    domain_id = await new_domain(session, delay=1.0)
    for _ in range(5):  # build a baseline of ~100 ms
        assert not await observe_response(session, domain_id, 100, base_delay=1.0)
    assert await observe_response(session, domain_id, 400, base_delay=1.0)  # > 3x baseline
    assert (await domain(session, domain_id)).delay_seconds == 2.0


async def test_no_slowness_judgement_without_a_baseline(session):
    domain_id = await new_domain(session, delay=1.0)
    assert not await observe_response(session, domain_id, 100, base_delay=1.0)
    assert not await observe_response(session, domain_id, 5000, base_delay=1.0)  # 2nd sample only
    assert (await domain(session, domain_id)).delay_seconds == 1.0


async def test_normal_response_relaxes(session):
    domain_id = await new_domain(session, delay=4.0)
    assert not await observe_response(session, domain_id, 100, base_delay=1.0)
    assert (await domain(session, domain_id)).delay_seconds == 2.0


async def test_push_next_slot_never_pulls_it_earlier(session):
    domain_id = await new_domain(session, delay=1.0)

    async def wait() -> float:
        return (
            await session.execute(
                text("SELECT extract(epoch FROM next_allowed_fetch_at - clock_timestamp()) FROM domains WHERE id = :id"),
                {"id": domain_id},
            )
        ).scalar_one()

    await push_next_slot(session, domain_id, 2.0)
    assert 1.5 < await wait() <= 2.0
    await push_next_slot(session, domain_id, 0.5)  # already later: unchanged
    assert await wait() > 1.0


async def test_wait_for_slot_spaces_requests_that_skip_the_claim(session):
    # Retries, redirect hops and HEAD->GET are extra requests inside one job:
    # each reserves the domain's next slot, as a claim would, then waits for it.
    domain_id = await new_domain(session, delay=0.4)
    started = time.monotonic()
    await wait_for_slot(domain_id)
    await wait_for_slot(domain_id)
    await wait_for_slot(domain_id)
    assert time.monotonic() - started >= 0.75  # at least two full delays between three requests


async def test_concurrent_waiters_get_distinct_slots(session):
    import asyncio

    domain_id = await new_domain(session, delay=0.3)
    starts = []

    async def one():
        await wait_for_slot(domain_id)
        starts.append(time.monotonic())

    await asyncio.gather(*(one() for _ in range(4)))
    starts.sort()
    # Slots are 0.3 s apart by the database clock; each waiter starts sleeping after its
    # own commit round trip and may wake a Windows timer tick late, so allow 50 ms (D12).
    assert min(b - a for a, b in zip(starts, starts[1:])) >= 0.25
