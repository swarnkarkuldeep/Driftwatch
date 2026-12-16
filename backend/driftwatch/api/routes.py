"""REST routes under /api (Task 9.2). Every handler is one short transaction;
writes go through the same functions the CLI and scheduler use."""

from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.analysis.compare import FindingStatus
from driftwatch.api.schemas import SiteCreate, SiteUpdate
from driftwatch.config import Settings
from driftwatch.crawl.normalize import normalize_url
from driftwatch.db import async_session
from driftwatch.debug import dump_tasks
from driftwatch.scheduler import add_site, delete_site, trigger_now

router = APIRouter()


async def get_session() -> AsyncIterator[AsyncSession]:
    async with async_session() as session:
        yield session


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def _site_out(row: Any) -> dict:
    return {"id": row.id, "url": row.url, "name": row.name, "interval_hours": row.interval_seconds / 3600,
            "enabled": row.enabled}


async def _site_or_404(session: AsyncSession, site_id: int) -> Any:
    row = (await session.execute(
        text("SELECT id, url, name, interval_seconds, enabled FROM sites WHERE id = :s"), {"s": site_id})).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no site {site_id}")
    return row


async def crawl_progress(session: AsyncSession, crawl_id: int) -> dict[str, int]:
    """Counts for a crawl's live view (also streamed by sse.py). Two indexed counts."""
    jobs = (await session.execute(text(
        "SELECT count(*) FILTER (WHERE status = 'pending') AS queue_size, "
        "       count(*) FILTER (WHERE status = 'running') AS running, "
        "       count(*) FILTER (WHERE status = 'dead') AS dead "
        "FROM jobs WHERE crawl_id = :c"), {"c": crawl_id})).one()
    pages = (await session.execute(text(
        # pages_crawled counts pages, as the trends and the health score do; errors
        # counts every broken result, external link checks included.
        "SELECT count(*) FILTER (WHERE kind = 'page') AS crawled, "
        "       count(*) FILTER (WHERE outcome = 'broken') AS errors "
        "FROM page_results WHERE crawl_id = :c"), {"c": crawl_id})).one()
    return {"pages_crawled": pages.crawled, "queue_size": jobs.queue_size, "running": jobs.running,
            "errors": pages.errors, "dead": jobs.dead}


async def _latest_finished(session: AsyncSession, site_id: int) -> int | None:
    return (await session.execute(text(
        "SELECT id FROM crawls WHERE site_id = :s AND status = 'finished' ORDER BY id DESC LIMIT 1"),
        {"s": site_id})).scalar_one_or_none()


# --- sites ---------------------------------------------------------------------

_OVERVIEW = text("""
    SELECT s.id, s.url, s.name, s.interval_seconds, s.enabled,
           last.id AS last_id, last.status AS last_status, last.started_at AS last_started_at,
           last.finished_at AS last_finished_at, last.health_score AS last_health,
           done.id AS done_id, done.health_score AS health_score,
           (SELECT count(*) FROM findings f WHERE f.crawl_id = done.id AND f.status = 'new') AS new_issues,
           (SELECT c.id FROM crawls c WHERE c.site_id = s.id AND c.status = 'running') AS running_crawl_id
      FROM sites s
      LEFT JOIN LATERAL (SELECT * FROM crawls c WHERE c.site_id = s.id ORDER BY c.id DESC LIMIT 1) last ON true
      LEFT JOIN LATERAL (SELECT * FROM crawls c WHERE c.site_id = s.id AND c.status = 'finished'
                          ORDER BY c.id DESC LIMIT 1) done ON true
     ORDER BY s.id
""")


@router.get("/sites")
async def list_sites(session: AsyncSession = Depends(get_session)) -> list[dict]:
    """Overview: each site with its health (latest finished crawl), last crawl and new-issue count."""
    out = []
    for r in await session.execute(_OVERVIEW):
        last = None if r.last_id is None else {
            "id": r.last_id, "status": r.last_status, "started_at": r.last_started_at,
            "finished_at": r.last_finished_at, "health_score": r.last_health}
        out.append(_site_out(r) | {"last_crawl": last, "health_score": r.health_score,
                                   "new_issues": r.new_issues if r.done_id else 0,
                                   "running_crawl_id": r.running_crawl_id})
    return out


@router.post("/sites", status_code=status.HTTP_201_CREATED)
async def create_site(body: SiteCreate, session: AsyncSession = Depends(get_session)) -> dict:
    url = normalize_url(body.url)
    if url is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"not a crawlable http(s) URL: {body.url!r}")
    if (await session.execute(text("SELECT 1 FROM sites WHERE url = :u"), {"u": url})).first():
        raise HTTPException(status.HTTP_409_CONFLICT, f"{url} is already monitored")
    site = await add_site(session, url, interval_seconds=round(body.interval_hours * 3600), enabled=body.enabled,
                          name=body.name)
    await session.commit()
    return _site_out(site)


@router.get("/sites/{site_id}")
async def get_site(site_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    return _site_out(await _site_or_404(session, site_id))


@router.patch("/sites/{site_id}")
async def update_site(site_id: int, body: SiteUpdate, session: AsyncSession = Depends(get_session)) -> dict:
    await _site_or_404(session, site_id)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    if "interval_hours" in changes:
        changes["interval_seconds"] = round(changes.pop("interval_hours") * 3600)
    if changes:
        assignments = ", ".join(f"{column} = :{column}" for column in changes)  # column names from the schema only
        await session.execute(text(f"UPDATE sites SET {assignments} WHERE id = :id"), changes | {"id": site_id})
        await session.commit()
    return _site_out(await _site_or_404(session, site_id))


@router.delete("/sites/{site_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_site(site_id: int, session: AsyncSession = Depends(get_session)) -> Response:
    """Delete a site with all its crawls and findings; a running crawl is cancelled first (D29)."""
    if not await delete_site(session, site_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no site {site_id}")
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/sites/{site_id}/trigger")
async def trigger(site_id: int, response: Response, session: AsyncSession = Depends(get_session),
                  settings: Settings = Depends(get_settings)) -> dict:
    """Crawl now. 202 with a new crawl, or 200 with the crawl already running."""
    try:
        crawl_id, created = await trigger_now(session, site_id, settings)
    except LookupError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no site {site_id}") from None
    await session.commit()
    response.status_code = status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK
    return {"crawl_id": crawl_id, "created": created}


@router.get("/sites/{site_id}/findings")
async def site_findings(site_id: int, crawl_id: int | None = None,
                        session: AsyncSession = Depends(get_session)) -> dict:
    """One crawl's findings (default: the latest finished), grouped by type, each with its status."""
    await _site_or_404(session, site_id)
    if crawl_id is None:
        crawl_id = await _latest_finished(session, site_id)
    crawl = None if crawl_id is None else (await session.execute(
        text("SELECT id, health_score FROM crawls WHERE id = :c AND site_id = :s"),
        {"c": crawl_id, "s": site_id})).one_or_none()
    if crawl_id is not None and crawl is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"site {site_id} has no crawl {crawl_id}")
    rows = [] if crawl is None else (await session.execute(text(
        "SELECT type, page_url, detail_key, detail, status FROM findings WHERE crawl_id = :c "
        "ORDER BY type, page_url, detail_key"), {"c": crawl_id})).all()
    counts = {s.value: 0 for s in FindingStatus}
    groups: dict[str, dict] = {}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1
        group = groups.setdefault(r.type, {"type": r.type, "counts": {}, "findings": []})
        group["counts"][r.status] = group["counts"].get(r.status, 0) + 1
        group["findings"].append({"page_url": r.page_url, "detail_key": r.detail_key, "detail": r.detail,
                                  "status": r.status})
    return {"crawl_id": crawl_id, "health_score": crawl.health_score if crawl else None, "counts": counts,
            "groups": list(groups.values())}


@router.get("/sites/{site_id}/trends")
async def site_trends(site_id: int, session: AsyncSession = Depends(get_session)) -> list[dict]:
    """One point per finished crawl, oldest first: health, size, finding counts, response time."""
    await _site_or_404(session, site_id)
    rows = await session.execute(text("""
        SELECT c.id AS crawl_id, c.started_at, c.finished_at, c.health_score,
               (SELECT count(*) FROM page_results p WHERE p.crawl_id = c.id AND p.kind = 'page') AS pages_crawled,
               (SELECT avg(p.response_ms) FROM page_results p
                 WHERE p.crawl_id = c.id AND p.kind = 'page' AND p.outcome = 'ok') AS avg_response_ms,
               (SELECT count(*) FILTER (WHERE f.status = 'new') FROM findings f WHERE f.crawl_id = c.id) AS new,
               (SELECT count(*) FILTER (WHERE f.status = 'fixed') FROM findings f WHERE f.crawl_id = c.id) AS fixed,
               (SELECT count(*) FILTER (WHERE f.status IN ('new', 'ongoing', 'unverified'))
                  FROM findings f WHERE f.crawl_id = c.id) AS open
          FROM crawls c WHERE c.site_id = :s AND c.status = 'finished' ORDER BY c.id"""), {"s": site_id})
    return [dict(r._mapping) for r in rows]


# --- pages and crawls -----------------------------------------------------------

@router.get("/pages")
async def page_detail(site_id: int, url: str, session: AsyncSession = Depends(get_session)) -> dict:
    """One page over time: response times per crawl, its findings in the latest
    finished crawl, and its content changes with diffs."""
    timings = (await session.execute(text("""
        SELECT p.crawl_id, c.started_at, p.status_code, p.outcome, p.response_ms
          FROM page_results p JOIN crawls c ON c.id = p.crawl_id
         WHERE c.site_id = :s AND p.url = :u ORDER BY c.started_at, c.id"""), {"s": site_id, "u": url})).all()
    if not timings:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{url} was never crawled for site {site_id}")
    latest = await _latest_finished(session, site_id)
    findings = [] if latest is None else (await session.execute(text(
        "SELECT type, detail_key, detail, status FROM findings WHERE crawl_id = :c AND page_url = :u "
        "ORDER BY type, detail_key"), {"c": latest, "u": url})).all()
    changes = (await session.execute(text("""
        SELECT s.crawl_id, c.started_at, s.diff FROM content_snapshots s JOIN crawls c ON c.id = s.crawl_id
         WHERE s.site_id = :s AND s.url = :u AND s.diff IS NOT NULL ORDER BY s.id"""), {"s": site_id, "u": url})).all()
    return {"url": url, "timings": [dict(r._mapping) for r in timings],
            "findings": [dict(r._mapping) for r in findings], "changes": [dict(r._mapping) for r in changes]}


@router.get("/crawls/{crawl_id}")
async def crawl_detail(crawl_id: int, session: AsyncSession = Depends(get_session)) -> dict:
    crawl = (await session.execute(text(
        "SELECT id, site_id, status, started_at, finished_at, capped, health_score FROM crawls WHERE id = :c"),
        {"c": crawl_id})).one_or_none()
    if crawl is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no crawl {crawl_id}")
    return dict(crawl._mapping) | {"progress": await crawl_progress(session, crawl_id)}


@router.get("/crawls/{crawl_id}/dead")
async def crawl_dead_jobs(crawl_id: int, session: AsyncSession = Depends(get_session)) -> list[dict]:
    """Jobs our own infrastructure gave up on (dead-lettered): not findings about the site."""
    if (await session.execute(text("SELECT 1 FROM crawls WHERE id = :c"), {"c": crawl_id})).first() is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no crawl {crawl_id}")
    rows = await session.execute(text(
        "SELECT url, kind, depth, infra_attempts, finished_at FROM jobs "
        "WHERE crawl_id = :c AND status = 'dead' ORDER BY url"), {"c": crawl_id})
    return [dict(r._mapping) for r in rows]


@router.get("/debug/tasks")
async def debug_tasks() -> list[str]:
    """Every asyncio task in the API process and what it is waiting on (concurrency-notes part 2)."""
    return dump_tasks()
