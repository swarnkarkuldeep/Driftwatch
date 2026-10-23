from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.models import JobKind

# Step 1: reserve a domain slot. Pick the due domain that has been waiting longest (that is
# the fairness rule), lock it with SKIP LOCKED so concurrent workers pick different domains,
# and push its next_allowed_fetch_at forward by its delay. The row lock plus the
# `<= clock_timestamp()` test make this a compare-and-swap: two workers can never both get
# the same slot. clock_timestamp() is real wall time; now() would be the time the
# transaction *started*, which can be stale by the time we act.
_RESERVE_DOMAIN = text(
    """
    UPDATE domains
       SET next_allowed_fetch_at = clock_timestamp() + make_interval(secs => delay_seconds)
     WHERE id = (
           SELECT d.id
             FROM domains d
            WHERE d.next_allowed_fetch_at <= clock_timestamp()
              AND EXISTS (SELECT 1 FROM jobs j
                           WHERE j.domain_id = d.id
                             AND j.status = 'pending'
                             AND j.available_at <= clock_timestamp())
            ORDER BY d.next_allowed_fetch_at
            LIMIT 1
              FOR UPDATE OF d SKIP LOCKED)
    RETURNING id
    """
)

# Step 2: claim one pending job of that domain, shallowest first (breadth-first crawl).
_CLAIM_JOB = text(
    """
    UPDATE jobs
       SET status = 'running',
           worker_id = :worker_id,
           claimed_at = clock_timestamp(),
           lease_expires_at = clock_timestamp() + make_interval(secs => :lease_seconds)
     WHERE id = (
           SELECT id
             FROM jobs
            WHERE domain_id = :domain_id
              AND status = 'pending'
              AND available_at <= clock_timestamp()
            ORDER BY depth, id
            LIMIT 1
              FOR UPDATE SKIP LOCKED)
    RETURNING id, crawl_id, domain_id, url, kind, depth, site_attempts
    """
)


@dataclass(frozen=True)
class ClaimedJob:
    id: int
    crawl_id: int
    domain_id: int
    url: str
    kind: JobKind
    depth: int
    site_attempts: int


async def claim_job(
    session: AsyncSession, *, worker_id: str, lease_seconds: int
) -> ClaimedJob | None:
    """Claim at most one job. Owns its transaction: commits on success, rolls back on None.

    None means "nothing claimable right now", NOT "the queue is empty": domains whose rows
    other workers hold locked are skipped, and domains still inside their delay are not due.
    Callers sleep briefly and try again; completion is decided elsewhere (see completion.py).

    If step 1 reserves a slot but step 2 finds no job (another worker took the last one in
    between), rolling back undoes the reservation so the domain is not penalised for nothing.
    """
    domain_id = (await session.execute(_RESERVE_DOMAIN)).scalar_one_or_none()
    if domain_id is None:
        await session.rollback()
        return None
    row = (
        await session.execute(
            _CLAIM_JOB,
            {"worker_id": worker_id, "lease_seconds": lease_seconds, "domain_id": domain_id},
        )
    ).one_or_none()
    if row is None:
        await session.rollback()
        return None
    await session.commit()
    return ClaimedJob(
        id=row.id,
        crawl_id=row.crawl_id,
        domain_id=row.domain_id,
        url=row.url,
        kind=JobKind(row.kind),
        depth=row.depth,
        site_attempts=row.site_attempts,
    )
