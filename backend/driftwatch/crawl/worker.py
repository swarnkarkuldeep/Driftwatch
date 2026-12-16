"""The worker: claim a job, fetch it politely, record what was found (D14-D16).

One worker process runs `concurrency` loops plus a maintenance task:

    loop:        claim_job -> execute_job -> repeat (sleep briefly when nothing is due)
    execute_job: process_job, with a heartbeat task beside it that extends the
                 lease and cancels process_job if the lease was lost (fencing, D5)
    maintenance: every few seconds, reap expired leases and finish idle crawls

All shared state lives in Postgres. Nothing a loop keeps in memory matters for
correctness: kill the process at any line and the leases, the reaper and the
sweeper put the crawl back together.
"""

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.analysis.content import record_content
from driftwatch.analysis.finish import analyze_finished_crawl
from driftwatch.analysis.ssl_check import ensure_ssl_checked
from driftwatch.config import Settings
from driftwatch.crawl.classify import Action, Classification, classify
from driftwatch.crawl.fetcher import FetchError, FetchResult, fetch
from driftwatch.crawl.normalize import normalize_url, path_key
from driftwatch.crawl.parser import ParsedPage, parse_page
from driftwatch.crawl.politeness import (
    apply_backoff,
    base_delay,
    observe_response,
    push_next_slot,
    set_delay_from_robots,
    wait_for_slot,
)
from driftwatch.crawl.robots import RobotsUnavailable, load_rules
from driftwatch.crawl.traps import admit
from driftwatch.db import async_session
from driftwatch.models import Crawl, CrawlStatus, JobKind, JobStatus, PageResult, Site
from driftwatch.queue.claim import ClaimedJob, claim_job
from driftwatch.queue.completion import finalize_idle_crawls, finalize_if_idle
from driftwatch.queue.enqueue import enqueue_job, get_or_create_domain
from driftwatch.queue.lease import complete_job, heartbeat, release_job, reschedule_job
from driftwatch.queue.reaper import reap_expired

log = logging.getLogger(__name__)

MAX_HOPS = 5  # a chain over 2 hops is already a finding; 5 is enough to report it
IDLE_POLL_SECONDS = 0.1  # how long a loop sleeps when no job is claimable
OUTCOME_STATUS = {"ok": JobStatus.done, "intermittent": JobStatus.done, "broken": JobStatus.failed}
REDIRECT_ERRORS = {FetchError.redirect_loop, FetchError.too_many_redirects}


# --- starting a crawl --------------------------------------------------------


async def start_crawl(session: AsyncSession, seed_url: str, settings: Settings) -> int:
    """Create the site (if new), a running crawl and its seed job. Returns the crawl id.

    If the site already has a running crawl, returns that one instead: the partial
    unique index (one running crawl per site) makes the insert a no-op, so this
    holds even when two callers race (spec 10a item 5). Does not commit.
    """
    url = normalize_url(seed_url)
    if url is None:
        raise ValueError(f"not a crawlable URL: {seed_url!r}")
    netloc = urlsplit(url).netloc

    site_id = (await session.execute(text("SELECT id FROM sites WHERE url = :u"), {"u": url})).scalar()
    if site_id is None:
        site = Site(url=url, name=netloc, interval_seconds=86_400)
        session.add(site)
        await session.flush()
        site_id = site.id

    crawl_id = (
        await session.execute(
            insert(Crawl)
            .values(site_id=site_id, status=CrawlStatus.running, internal_netlocs=[netloc])
            .on_conflict_do_nothing(index_elements=["site_id"], index_where=text("status = 'running'"))
            .returning(Crawl.id)
        )
    ).scalar_one_or_none()
    if crawl_id is None:  # already running
        return (
            await session.execute(
                text("SELECT id FROM crawls WHERE site_id = :s AND status = 'running'"), {"s": site_id}
            )
        ).scalar_one()

    domain_id = await get_or_create_domain(session, netloc, settings.default_domain_delay)
    await enqueue_job(
        session, crawl_id=crawl_id, domain_id=domain_id, url=url, normalized_url=url,
        kind=JobKind.page, depth=0, path_key=path_key(url),
    )
    return crawl_id


# --- one job -----------------------------------------------------------------


@dataclass
class WorkerContext:
    settings: Settings
    client: httpx.AsyncClient  # one per process: a shared connection pool (D11)


@asynccontextmanager
async def worker_context(settings: Settings) -> AsyncIterator[WorkerContext]:
    headers = {"User-Agent": settings.user_agent}
    async with httpx.AsyncClient(timeout=settings.fetch_timeout_seconds, headers=headers) as client:
        yield WorkerContext(settings, client)


async def execute_job(ctx: WorkerContext, job: ClaimedJob, worker_id: str) -> None:
    """Run `process_job` with a heartbeat beside it.

    Two tasks: the work, and a heartbeat that extends the lease every
    `heartbeat_seconds`. If a heartbeat finds the job is no longer ours (the
    lease expired and the reaper gave it away), it cancels the work: there is no
    point finishing a page someone else now owns, and fencing would refuse our
    results anyway. The `finally` makes sure the heartbeat never outlives the job.
    """
    work = asyncio.create_task(process_job(ctx, job, worker_id), name=f"{worker_id}/job-{job.id}")
    lease_lost = False

    async def keep_lease() -> None:
        nonlocal lease_lost
        while True:
            await asyncio.sleep(ctx.settings.heartbeat_seconds)
            async with async_session() as session:
                ours = await heartbeat(session, job.id, worker_id, ctx.settings.lease_seconds)
                await session.commit()
            if not ours:
                lease_lost = True
                work.cancel()
                return

    beat = asyncio.create_task(keep_lease(), name=f"{worker_id}/heartbeat-{job.id}")
    try:
        await work
    except asyncio.CancelledError:
        # Swallow only the cancellation we caused. If *this* task is being
        # cancelled too (shutdown), `cancelling()` is non-zero: let it through.
        if not lease_lost or asyncio.current_task().cancelling():
            raise
        log.warning("lease lost for job %s (%s); work abandoned", job.id, job.url)
    finally:
        beat.cancel()
        with suppress(asyncio.CancelledError):
            await beat


async def process_job(ctx: WorkerContext, job: ClaimedJob, worker_id: str) -> None:
    if job.kind is JobKind.external:
        await _check_external(ctx, job, worker_id)
    else:
        await _crawl_page(ctx, job, worker_id)


async def _crawl_page(ctx: WorkerContext, job: ClaimedJob, worker_id: str) -> None:
    s = ctx.settings
    parts = urlsplit(job.url)
    async with async_session() as session:
        try:
            rules = await load_rules(session, ctx.client, job.domain_id, f"{parts.scheme}://{parts.netloc}", s)
        except RobotsUnavailable as exc:
            log.info("robots.txt unavailable, re-queued: %s", exc)
            await reschedule_job(session, job.id, worker_id, delay_seconds=s.default_domain_delay)
            await session.commit()
            return
        base = base_delay(rules, s.default_domain_delay)
        if rules.from_network:
            # Fetching robots.txt used this job's slot. Set the domain's delay
            # from it, make the next slot wait a full delay, and put the job back.
            await set_delay_from_robots(session, job.domain_id, rules, s.default_domain_delay)
            await push_next_slot(session, job.domain_id, base)
            await release_job(session, job.id, worker_id)
            await session.commit()
            return
        if not rules.allowed(parts.path + (f"?{parts.query}" if parts.query else "")):
            if await complete_job(session, job.id, worker_id, status=JobStatus.skipped):
                session.add(_result(job, job.url, FetchResult(final_url=job.url, status_code=None),
                                    outcome="skipped", error="robots"))
            await session.commit()
            await _finalize(job.crawl_id)
            return

    if parts.scheme == "https":
        # Once per host per crawl; only the first worker to ask goes to the network.
        # Done while this job is still running, so the crawl cannot finish first (D20).
        await ensure_ssl_checked(job.crawl_id, parts.netloc, timeout=s.fetch_timeout_seconds)

    result, verdict = await _fetch_with_retries(ctx, job)
    if verdict.action is Action.polite_backoff:
        await _back_off(job, worker_id)
        return

    # Does the page we ended up on belong to this crawl? Decided before parsing,
    # so we only spend CPU on pages whose content we will keep.
    site_id, netlocs = await _crawl_scope(job.crawl_id)
    final_netloc = urlsplit(result.final_url).netloc
    seed_moved = job.depth == 0 and bool(result.chain) and final_netloc not in netlocs
    internal = final_netloc in netlocs or seed_moved
    parsed = None
    if result.body is not None and internal:
        parsed = parse_page(result.body, result.content_type, result.final_url)

    async with async_session() as session:
        if not await complete_job(session, job.id, worker_id, status=OUTCOME_STATUS[verdict.outcome]):
            await session.rollback()  # fenced out: someone else owns the job now
            return
        if seed_moved:  # apex -> www: the redirect target's host is this site too (D15)
            await session.execute(
                text("UPDATE crawls SET internal_netlocs = array_append(internal_netlocs, :n) WHERE id = :c"),
                {"n": final_netloc, "c": job.crawl_id},
            )
            netlocs = [*netlocs, final_netloc]

        # Where does the page content go? Normally to this job. After a redirect,
        # to the target URL, recorded as a job of its own (created already done)
        # so it is never fetched again, unless the crawl already had that URL,
        # in which case its own job records it and we keep nothing (D15).
        own_content = parsed
        if result.chain and internal and result.status_code is not None and result.error not in REDIRECT_ERRORS:
            own_content = None
            target_id = await _insert_redirect_target(session, job, result.final_url, s)
            if target_id is None:
                parsed = None
            else:
                target = result_without_chain(result)
                session.add(_result(job, result.final_url, target, outcome=verdict.outcome,
                                    parsed=parsed, job_id=target_id))
        session.add(_result(job, job.url, result, outcome=verdict.outcome, parsed=own_content))

        if parsed is not None and result.status_code is not None and 200 <= result.status_code < 300:
            # Content snapshot, under the URL that has the content (D19). An error
            # page's text is not the page's content, so only 2xx pages count.
            content_url = job.url if own_content is not None else result.final_url
            await record_content(session, site_id=site_id, crawl_id=job.crawl_id, url=content_url,
                                 main_text=parsed.main_text)

        if parsed is not None:
            # The canonical URL is followed like a link: the site says it is the
            # real address of this page, so we must know whether it works (D17).
            targets = parsed.links
            if parsed.canonical and parsed.canonical not in targets and parsed.canonical != result.final_url:
                targets = [*targets, parsed.canonical]
            await _enqueue_links(session, ctx, job, targets, set(netlocs))
        if verdict.action is Action.ok and result.status_code is not None:
            await observe_response(session, job.domain_id, result.elapsed_ms, base_delay=base)
        await session.commit()
    await _finalize(job.crawl_id)


async def _check_external(ctx: WorkerContext, job: ClaimedJob, worker_id: str) -> None:
    """External links are checked, never parsed or followed, and robots.txt does not
    apply to a link check (spec 10a item 3). HEAD first, because it does not
    download the page; GET (body not read) if HEAD got an error status, because
    many servers answer HEAD wrongly (405, 404) for pages that work (D16)."""
    base = ctx.settings.default_domain_delay
    result, verdict = await _fetch_with_retries(ctx, job, method="HEAD")
    if verdict.action is Action.record_broken and result.status_code is not None:
        await wait_for_slot(job.domain_id)  # the GET is a second request to the same domain
        result, verdict = await _fetch_with_retries(ctx, job, method="GET")
    if verdict.action is Action.polite_backoff:
        await _back_off(job, worker_id)
        return
    async with async_session() as session:
        if await complete_job(session, job.id, worker_id, status=OUTCOME_STATUS[verdict.outcome]):
            session.add(_result(job, job.url, result, outcome=verdict.outcome))
            if verdict.action is Action.ok and result.status_code is not None:
                await observe_response(session, job.domain_id, result.elapsed_ms, base_delay=base)
        await session.commit()
    await _finalize(job.crawl_id)


async def _fetch_with_retries(
    ctx: WorkerContext, job: ClaimedJob, *, method: str = "GET"
) -> tuple[FetchResult, Classification]:
    """Fetch, retrying transient failures in this job with exponential back-off.

    The claim reserved a domain slot for the first request only. Every further
    request of this job (a retry, a redirect hop) reserves a slot of its own with
    `wait_for_slot`, exactly as a claim would, so the per-domain rate limit holds
    for every request, not just for claims (D12). Waiting for a slot does not
    count against the fetch deadline: that bounds the site, not our politeness.
    """
    s = ctx.settings

    async def pace() -> None:
        await wait_for_slot(job.domain_id)

    for retries_done in itertools.count():
        result = await fetch(
            ctx.client, job.url, method=method, max_hops=MAX_HOPS, max_body_bytes=s.max_body_bytes,
            deadline_seconds=s.fetch_timeout_seconds, pace=pace, skip_body=job.kind is JobKind.external,
        )
        verdict = classify(
            result, retries_done=retries_done, backoffs_done=job.site_attempts, max_site_retries=s.max_site_retries
        )
        if verdict.action is not Action.retry:
            return result, verdict
        await asyncio.sleep(s.retry_backoff_base_seconds * 2**retries_done)  # give the site a moment
        await wait_for_slot(job.domain_id)  # then queue for the domain like any other request
    raise AssertionError("unreachable")


async def _back_off(job: ClaimedJob, worker_id: str) -> None:
    """429/503: slow the whole domain down, then re-queue the job (counts one site attempt).
    The pushed-out domain slot, not the job, decides when it is retried."""
    async with async_session() as session:
        await apply_backoff(session, job.domain_id)
        await reschedule_job(session, job.id, worker_id, delay_seconds=0)
        await session.commit()


async def _enqueue_links(
    session: AsyncSession, ctx: WorkerContext, job: ClaimedJob, links: Sequence[str], netlocs: set[str]
) -> None:
    """Admit (D10) and enqueue each discovered link, in this job's completing transaction.

    Internal links become page jobs one level deeper. External links become link
    checks at the parent's depth: they never lead anywhere, so they should not be
    cut off by max_depth. Links are grouped by host in sorted order, so concurrent
    completions always touch domain rows in the same order and cannot deadlock.
    """
    s = ctx.settings
    domain_ids: dict[str, int] = {}
    for url in sorted(links, key=lambda u: urlsplit(u).netloc):
        netloc = urlsplit(url).netloc
        internal = netloc in netlocs
        depth = job.depth + 1 if internal else job.depth
        if await admit(session, crawl_id=job.crawl_id, normalized_url=url, depth=depth, settings=s) is not None:
            continue
        if netloc not in domain_ids:
            domain_ids[netloc] = await _domain_id(session, netloc, s)
        await enqueue_job(
            session, crawl_id=job.crawl_id, domain_id=domain_ids[netloc], url=url, normalized_url=url,
            kind=JobKind.page if internal else JobKind.external, depth=depth, path_key=path_key(url),
        )


async def _domain_id(session: AsyncSession, netloc: str, settings: Settings) -> int:
    """Look the domain up first; upsert only if it is new. The upsert locks the row until
    commit, and locked domain rows are skipped by claims (SKIP LOCKED), so we avoid
    locking rows that already exist."""
    found = (await session.execute(text("SELECT id FROM domains WHERE host = :h"), {"h": netloc})).scalar()
    return found if found is not None else await get_or_create_domain(session, netloc, settings.default_domain_delay)


async def _insert_redirect_target(session: AsyncSession, job: ClaimedJob, url: str, settings: Settings) -> int | None:
    """Add the redirect target to the crawl as an already-done job; None if the crawl had it."""
    domain_id = await _domain_id(session, urlsplit(url).netloc, settings)
    target_id = await enqueue_job(
        session, crawl_id=job.crawl_id, domain_id=domain_id, url=url, normalized_url=url,
        kind=JobKind.page, depth=job.depth, path_key=path_key(url),
    )
    if target_id is not None:
        await session.execute(
            text("UPDATE jobs SET status = 'done', finished_at = clock_timestamp() WHERE id = :id"),
            {"id": target_id},
        )
    return target_id


async def _crawl_scope(crawl_id: int) -> tuple[int, list[str]]:
    """The crawl's site and its internal host set."""
    async with async_session() as session:
        row = (
            await session.execute(text("SELECT site_id, internal_netlocs FROM crawls WHERE id = :c"), {"c": crawl_id})
        ).one()
    return row.site_id, row.internal_netlocs


async def _finalize(crawl_id: int) -> None:
    """Opportunistic completion check after each job (D7); the sweeper is the backstop.

    Whoever finishes the crawl analyzes it in the same transaction (findings,
    comparison, health), so a finished crawl always has them: a crash rolls
    back both (D17, D21)."""
    async with async_session() as session:
        if await finalize_if_idle(session, crawl_id):
            await analyze_finished_crawl(session, crawl_id)
        await session.commit()


def result_without_chain(result: FetchResult) -> FetchResult:
    return FetchResult(
        final_url=result.final_url, status_code=result.status_code, error=result.error,
        elapsed_ms=result.elapsed_ms, size_bytes=result.size_bytes, content_type=result.content_type,
    )


def _result(
    job: ClaimedJob,
    url: str,
    result: FetchResult,
    *,
    outcome: str,
    error: str | None = None,
    parsed: ParsedPage | None = None,
    job_id: int | None = None,
) -> PageResult:
    fields = {}
    if parsed is not None:
        fields = dict(
            title=parsed.title, meta_description=parsed.meta_description, h1_count=parsed.h1_count,
            images_missing_alt=parsed.images_missing_alt, robots_meta=parsed.robots_meta,
            canonical=parsed.canonical, links=parsed.links,
        )
    return PageResult(
        job_id=job_id if job_id is not None else job.id,
        crawl_id=job.crawl_id,
        url=url,
        final_url=result.final_url,
        kind=job.kind,
        outcome=outcome,
        error=error if error is not None else (result.error.value if result.error else None),
        status_code=result.status_code,
        response_ms=result.elapsed_ms if result.status_code is not None else None,
        size_bytes=result.size_bytes,
        content_type=result.content_type,
        chain=[{"url": hop.url, "status": hop.status} for hop in result.chain],
        **fields,
    )


# --- the worker process ----------------------------------------------------


async def run_worker(settings: Settings, *, concurrency: int, worker_id: str, stop: asyncio.Event) -> None:
    """Run `concurrency` claim loops and one maintenance task until `stop` is set.

    Each loop has its own worker id (`<worker_id>-<n>`). Fencing compares worker
    ids, so two loops of one process sharing an id could complete each other's
    re-claimed jobs. On stop, loops finish their current job and exit.
    """
    async with worker_context(settings) as ctx, asyncio.TaskGroup() as tg:
        for n in range(concurrency):
            tg.create_task(_claim_loop(ctx, f"{worker_id}-{n}", stop), name=f"{worker_id}-{n}")
        tg.create_task(_maintenance(settings, stop), name=f"{worker_id}-maintenance")


async def _claim_loop(ctx: WorkerContext, loop_id: str, stop: asyncio.Event) -> None:
    while not stop.is_set():
        async with async_session() as session:
            job = await claim_job(session, worker_id=loop_id, lease_seconds=ctx.settings.lease_seconds)
        if job is None:
            await _sleep_unless_stopped(stop, IDLE_POLL_SECONDS)
            continue
        try:
            await execute_job(ctx, job, loop_id)
        except Exception:
            # A bug or a database error on this URL. Leave the job as it is: its
            # lease expires, the reaper re-queues it, and after max_infra_attempts
            # it is dead-lettered (D6). One bad URL never stops the worker.
            log.exception("job %s (%s) failed; leaving it to the reaper", job.id, job.url)


async def _maintenance(settings: Settings, stop: asyncio.Event) -> None:
    """Every worker process reaps and sweeps; SKIP LOCKED and conditional updates make that safe."""
    interval = min(settings.heartbeat_seconds, 5.0)
    while not stop.is_set():
        await _sleep_unless_stopped(stop, interval)
        try:
            async with async_session() as session:
                reaped = await reap_expired(session, max_infra_attempts=settings.max_infra_attempts)
                finished = await finalize_idle_crawls(session)
                for crawl_id in finished:
                    await analyze_finished_crawl(session, crawl_id)
                await session.commit()
            if reaped.requeued or reaped.dead or finished:
                log.info("reaper: requeued %d, dead %d; finished crawls %s", reaped.requeued, reaped.dead, finished)
        except Exception:
            log.exception("maintenance pass failed; retrying next interval")


async def _sleep_unless_stopped(stop: asyncio.Event, seconds: float) -> None:
    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def crawl_until_finished(
    seed_url: str, settings: Settings, *, workers: int = 4, worker_id: str | None = None, timeout: float | None = None
) -> int:
    """Start (or join) a crawl of `seed_url`, run a worker until it finishes, return its id."""
    async with async_session() as session:
        crawl_id = await start_crawl(session, seed_url, settings)
        await session.commit()
    stop = asyncio.Event()
    worker = asyncio.create_task(
        run_worker(settings, concurrency=workers, worker_id=worker_id or f"crawl{crawl_id}", stop=stop)
    )
    try:
        async with asyncio.timeout(timeout):
            while not await _is_finished(crawl_id):
                if worker.done():
                    await worker  # surfaces the error if the worker died
                    raise RuntimeError("worker stopped before the crawl finished")
                await asyncio.sleep(0.1)
    finally:
        stop.set()
        await worker
    return crawl_id


async def _is_finished(crawl_id: int) -> bool:
    async with async_session() as session:
        status = (await session.execute(text("SELECT status FROM crawls WHERE id = :c"), {"c": crawl_id})).scalar_one()
    return status != CrawlStatus.running.value
