"""Hand-made crawl results for analysis tests: exact control over every field,
no network. Everything here commits."""

from typing import Any

from driftwatch.db import async_session
from driftwatch.models import Job, JobKind, JobStatus, PageResult
from tests.queue.helpers import Seed, seed_crawl

__all__ = ["Seed", "add_result", "next_crawl", "seed_crawl"]

HOST = "a.test"


async def add_result(
    seed: Seed,
    path: str,
    *,
    outcome: str = "ok",
    status_code: int | None = 200,
    kind: JobKind = JobKind.page,
    job_status: JobStatus | None = None,
    parsed: bool = True,
    depth: int = 1,
    **fields: Any,
) -> str:
    """One finished job and its PageResult. `parsed=True` fills clean SEO fields
    (unique title and description from the path, one h1); override any field."""
    url = path if "://" in path else f"http://{HOST}{path}"
    values: dict[str, Any] = {}
    if parsed:
        values = dict(
            title=f"Title of {path}", meta_description=f"About {path}", h1_count=1,
            images_missing_alt=[], robots_meta=None, canonical=None, links=[],
        )
    values.update(fields)
    if job_status is None:
        job_status = {"ok": JobStatus.done, "intermittent": JobStatus.done,
                      "broken": JobStatus.failed, "skipped": JobStatus.skipped}[outcome]
    async with async_session() as s:
        job = Job(crawl_id=seed.crawl_id, domain_id=seed.domain_ids[HOST], url=url, normalized_url=url,
                  path_key=url.split("://", 1)[1].split("?")[0], kind=kind, depth=depth, status=job_status)
        s.add(job)
        await s.flush()
        s.add(PageResult(job_id=job.id, crawl_id=seed.crawl_id, url=url, final_url=values.pop("final_url", url),
                         kind=kind, outcome=outcome, status_code=status_code, **values))
        await s.commit()
    return url


async def next_crawl(seed: Seed) -> Seed:
    """Finish the seed's crawl and start the site's next one (same domains)."""
    from sqlalchemy import text

    async with async_session() as s:
        await s.execute(text("UPDATE crawls SET status = 'finished' WHERE id = :c"), {"c": seed.crawl_id})
        crawl_id = (await s.execute(
            text("INSERT INTO crawls (site_id, status) VALUES (:s, 'running') RETURNING id"), {"s": seed.site_id}
        )).scalar_one()
        await s.commit()
    return Seed(crawl_id, seed.site_id, seed.domain_ids)
