"""Per-domain politeness: how long to wait between requests to one domain (D12).

The claim query (D3) enforces `domains.delay_seconds` between requests. This
module only moves that number:
- up (x2, capped) when the site pushes back: a 429/503, or a response much
  slower than the domain's own average (it is struggling; ease off);
- down (halved, never below the base) on each healthy response;
- base = robots.txt Crawl-delay, or our configured floor, whichever is larger.
Every change is a single UPDATE on the domain row, so concurrent workers in
different processes cannot lose each other's updates, and all of them see the
same delay at their next claim. Nothing is kept in memory.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.crawl.robots import RobotsRules

BACKOFF_FACTOR = 2.0
MAX_DELAY_SECONDS = 300.0
MIN_BACKOFF_DELAY = 1.0  # doubling 0 gives 0, so a back-off is at least this
SLOW_FACTOR = 3.0  # "slow" = more than 3x the domain's average
MIN_SAMPLES = 5  # no slowness judgement until the average means something
EWMA_WEIGHT = 0.2  # each new sample moves the average 20% of the way

_BACKOFF = text(
    """
    UPDATE domains
       SET delay_seconds = least(greatest(delay_seconds * :factor, :min_delay), :cap),
           next_allowed_fetch_at = greatest(
               next_allowed_fetch_at,
               clock_timestamp() + make_interval(
                   secs => least(greatest(delay_seconds * :factor, :min_delay), :cap)))
     WHERE id = :id
    """
)
_RELAX = text("UPDATE domains SET delay_seconds = greatest(delay_seconds / 2, :base) WHERE id = :id")
_RAISE_TO = text("UPDATE domains SET delay_seconds = greatest(delay_seconds, :base) WHERE id = :id")
# Update the moving average and return the values from *before* this sample, in
# one statement: the CTE locks and reads the row, the UPDATE writes it.
_OBSERVE = text(
    """
    WITH old AS (
        SELECT id, avg_response_ms, response_samples FROM domains WHERE id = :id FOR UPDATE
    ),
    -- Typed once here: asyncpg cannot infer one type for a parameter used in several places.
    sample AS (SELECT CAST(:ms AS double precision) AS ms, CAST(:w AS double precision) AS w)
    UPDATE domains d
       SET avg_response_ms = CASE WHEN old.response_samples = 0 THEN sample.ms
                                  ELSE old.avg_response_ms * (1 - sample.w) + sample.ms * sample.w END,
           response_samples = old.response_samples + 1
      FROM old, sample
     WHERE d.id = old.id
    RETURNING old.avg_response_ms AS avg_before, old.response_samples AS samples_before
    """
)


async def apply_backoff(
    session: AsyncSession, domain_id: int, *, factor: float = BACKOFF_FACTOR, cap: float = MAX_DELAY_SECONDS
) -> None:
    """Double the domain's delay (at least 1 s, at most `cap`) and push its next slot out by it."""
    await session.execute(
        _BACKOFF, {"id": domain_id, "factor": factor, "cap": cap, "min_delay": MIN_BACKOFF_DELAY}
    )


async def relax(session: AsyncSession, domain_id: int, base_delay: float) -> None:
    """Halve the delay, but never below the domain's base."""
    await session.execute(_RELAX, {"id": domain_id, "base": base_delay})


def base_delay(rules: RobotsRules, floor: float) -> float:
    """The slowest of Crawl-delay and our own floor, capped like a back-off."""
    return min(max(rules.crawl_delay or 0.0, floor), MAX_DELAY_SECONDS)


async def set_delay_from_robots(session: AsyncSession, domain_id: int, rules: RobotsRules, floor: float) -> float:
    """Raise the delay to the base if it is below it (a backed-off delay stays). Returns the base."""
    base = base_delay(rules, floor)
    await session.execute(_RAISE_TO, {"id": domain_id, "base": base})
    return base


async def observe_response(session: AsyncSession, domain_id: int, elapsed_ms: float, *, base_delay: float) -> bool:
    """Record one response time; back off if it was slow, else relax. Returns True if slow.

    The baseline is the domain's own average (an exponentially weighted moving
    average, so it follows the site as it changes), not a fixed threshold: 800 ms
    is normal for some sites and alarming for others. Nothing is judged until
    MIN_SAMPLES responses have been seen.
    """
    row = (await session.execute(_OBSERVE, {"id": domain_id, "ms": elapsed_ms, "w": EWMA_WEIGHT})).one()
    slow = row.samples_before >= MIN_SAMPLES and elapsed_ms > SLOW_FACTOR * row.avg_before
    if slow:
        await apply_backoff(session, domain_id)
    else:
        await relax(session, domain_id, base_delay)
    return slow
