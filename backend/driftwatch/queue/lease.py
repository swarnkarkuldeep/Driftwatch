"""Operations a worker performs on a job it has claimed: heartbeat, complete, reschedule.

Fencing: every statement is conditional on `status = 'running' AND worker_id = :me`. If a
worker stalls past its lease, the reaper hands the job to someone else, and from then on the
old worker's calls match zero rows and return False. A "zombie" can therefore never overwrite
the new owner's work or enqueue children for a job it no longer owns.

None of these functions commit; the caller owns the transaction, which is what lets
`complete_job` mark the job done and enqueue its children atomically.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.models import JobKind, JobStatus
from driftwatch.queue.enqueue import enqueue_job, get_or_create_domain


@dataclass(frozen=True)
class NewJob:
    url: str
    normalized_url: str
    kind: JobKind
    depth: int
    path_key: str
    domain_host: str


_HEARTBEAT = text(
    """
    UPDATE jobs
       SET lease_expires_at = clock_timestamp() + make_interval(secs => :lease_seconds)
     WHERE id = :job_id AND status = 'running' AND worker_id = :worker_id
    """
)

_COMPLETE = text(
    """
    UPDATE jobs
       SET status = :status, finished_at = clock_timestamp(), lease_expires_at = NULL
     WHERE id = :job_id AND status = 'running' AND worker_id = :worker_id
    RETURNING crawl_id, depth
    """
)

_RESCHEDULE = text(
    """
    UPDATE jobs
       SET status = 'pending',
           worker_id = NULL,
           lease_expires_at = NULL,
           site_attempts = site_attempts + 1,
           available_at = clock_timestamp() + make_interval(secs => :delay_seconds)
     WHERE id = :job_id AND status = 'running' AND worker_id = :worker_id
    """
)


async def heartbeat(session: AsyncSession, job_id: int, worker_id: str, lease_seconds: int) -> bool:
    """Extend the lease. False means the job is no longer ours: stop working on it."""
    result = await session.execute(
        _HEARTBEAT, {"job_id": job_id, "worker_id": worker_id, "lease_seconds": lease_seconds}
    )
    return result.rowcount == 1


async def complete_job(
    session: AsyncSession,
    job_id: int,
    worker_id: str,
    *,
    status: JobStatus,
    discovered: Sequence[NewJob] = (),
    default_domain_delay: float = 1.0,
) -> bool:
    """Mark the job terminal and enqueue the links it discovered, in the caller's transaction.

    Doing both in one transaction is what makes crawl completion detectable: there is never a
    moment when the parent is done but its children are not yet visible (see completion.py).
    """
    row = (
        await session.execute(
            _COMPLETE, {"job_id": job_id, "worker_id": worker_id, "status": status.value}
        )
    ).one_or_none()
    if row is None:
        return False  # fenced out: not ours any more, enqueue nothing
    for child in discovered:
        domain_id = await get_or_create_domain(session, child.domain_host, default_domain_delay)
        await enqueue_job(
            session,
            crawl_id=row.crawl_id,
            domain_id=domain_id,
            url=child.url,
            normalized_url=child.normalized_url,
            kind=child.kind,
            depth=child.depth,
            path_key=child.path_key,
        )
    return True


async def reschedule_job(
    session: AsyncSession, job_id: int, worker_id: str, *, delay_seconds: float
) -> bool:
    """Put a job back to pending, available after `delay_seconds`, counting one site attempt.

    Used for site failures worth retrying (timeouts, 5xx, 429). This is a *site* retry and
    is separate from `infra_attempts`, which only counts lease expiries.
    """
    result = await session.execute(
        _RESCHEDULE, {"job_id": job_id, "worker_id": worker_id, "delay_seconds": delay_seconds}
    )
    return result.rowcount == 1


_RELEASE = text(
    """
    UPDATE jobs
       SET status = 'pending', worker_id = NULL, lease_expires_at = NULL,
           available_at = clock_timestamp()
     WHERE id = :job_id AND status = 'running' AND worker_id = :worker_id
    """
)


async def release_job(session: AsyncSession, job_id: int, worker_id: str) -> bool:
    """Hand a job back to the queue untouched: pending again, no attempt counted.

    For when the worker spent the job's domain slot on something else (fetching
    robots.txt) and must not send a second request in the same slot. The job is
    claimable at once, but only gets a request through at the domain's next slot.
    """
    result = await session.execute(_RELEASE, {"job_id": job_id, "worker_id": worker_id})
    return result.rowcount == 1
