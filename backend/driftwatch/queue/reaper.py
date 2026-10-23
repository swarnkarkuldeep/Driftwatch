from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# One statement does the whole sweep. `FOR UPDATE SKIP LOCKED` lets several reapers (every
# worker process runs one) work at the same time without ever touching the same job twice:
# a reaper skips rows another reaper has locked, and rows already requeued no longer match
# `status = 'running'`.
_REAP = text(
    """
    WITH expired AS (
        SELECT id FROM jobs
         WHERE status = 'running' AND lease_expires_at < clock_timestamp()
           FOR UPDATE SKIP LOCKED
    ), reaped AS (
        UPDATE jobs j
           SET infra_attempts = j.infra_attempts + 1,
               status = CASE WHEN j.infra_attempts + 1 >= :max_attempts
                             THEN 'dead' ELSE 'pending' END,
               finished_at = CASE WHEN j.infra_attempts + 1 >= :max_attempts
                                  THEN clock_timestamp() END,
               available_at = clock_timestamp(),
               worker_id = NULL,
               lease_expires_at = NULL
          FROM expired
         WHERE j.id = expired.id
        RETURNING j.status
    )
    SELECT status, count(*) AS n FROM reaped GROUP BY status
    """
)


@dataclass(frozen=True)
class ReapResult:
    requeued: int
    dead: int


async def reap_expired(session: AsyncSession, *, max_infra_attempts: int) -> ReapResult:
    """Requeue running jobs whose lease has expired; dead-letter those that keep expiring.

    `infra_attempts` counts lease expiries only (a worker died or hung), never site failures.
    Once it reaches the cap the job becomes `dead`: a URL that kills workers cannot loop
    forever. Dead is terminal for crawl completion but is reported apart from site findings.
    Does not commit: the caller owns the transaction.
    """
    rows = (await session.execute(_REAP, {"max_attempts": max_infra_attempts})).all()
    counts = {r.status: r.n for r in rows}
    return ReapResult(requeued=counts.get("pending", 0), dead=counts.get("dead", 0))
