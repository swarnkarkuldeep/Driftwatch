"""A plain summary of one crawl, read back from page_results and jobs.

This is the Phase 5 view: what the fetches found. Findings with identity and
crawl-over-crawl comparison (new / fixed / ongoing) come in Phases 6 and 8.
"""

from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class BrokenLink:
    referrer: str  # the page containing the link ("" for the seed, which nothing links to)
    url: str
    status: int | str  # HTTP status, or the fetch error ("dns", "timeout", ...)
    external: bool


@dataclass(frozen=True)
class RedirectProblem:
    url: str
    hops: int
    final_url: str
    error: str | None  # None for a chain that ended; "redirect_loop" / "too_many_redirects"


@dataclass
class CrawlReport:
    crawl_id: int
    site_id: int
    finished: bool
    capped: bool
    pages: int = 0
    external_links: int = 0
    broken_links: list[BrokenLink] = field(default_factory=list)
    long_redirects: list[RedirectProblem] = field(default_factory=list)  # more than 2 hops
    redirect_loops: list[RedirectProblem] = field(default_factory=list)
    intermittent: list[str] = field(default_factory=list)
    skipped_robots: list[str] = field(default_factory=list)
    dead: list[str] = field(default_factory=list)


async def crawl_report(session: AsyncSession, crawl_id: int) -> CrawlReport:
    async def rows(sql: str) -> list:
        return list((await session.execute(text(sql), {"c": crawl_id})).all())

    (crawl,) = await rows("SELECT site_id, status, capped FROM crawls WHERE id = :c")
    report = CrawlReport(crawl_id, crawl.site_id, finished=crawl.status == "finished", capped=crawl.capped)
    for r in await rows("SELECT kind, count(*) AS n FROM page_results WHERE crawl_id = :c GROUP BY kind"):
        if r.kind == "page":
            report.pages = r.n
        else:
            report.external_links = r.n

    # A broken page is reported once per page that links to it (`links ? url`:
    # does the JSON array contain this string), the same rule as findings.
    broken = await rows(
        """
        SELECT b.url, b.kind, coalesce(b.status_code::text, b.error) AS status, coalesce(ref.url, '') AS referrer
          FROM page_results b
          JOIN jobs j ON j.id = b.job_id
          LEFT JOIN page_results ref ON ref.crawl_id = b.crawl_id AND ref.links ? b.url
         WHERE b.crawl_id = :c AND b.outcome = 'broken'
           AND coalesce(b.error, '') NOT IN ('redirect_loop', 'too_many_redirects')
           -- a broken URL nobody links to (a canonical or redirect target) is not a
           -- broken link; only the seed is reported without a linking page (D17)
           AND (ref.url IS NOT NULL OR j.depth = 0)
         ORDER BY b.url, referrer
        """
    )
    report.broken_links = [
        BrokenLink(r.referrer, r.url, int(r.status) if r.status.isdigit() else r.status, r.kind == "external")
        for r in broken
    ]

    for r in await rows(
        "SELECT url, final_url, jsonb_array_length(chain) AS hops, error FROM page_results "
        "WHERE crawl_id = :c AND (jsonb_array_length(chain) > 2 "
        "  OR error IN ('redirect_loop', 'too_many_redirects')) ORDER BY url"
    ):
        problem = RedirectProblem(r.url, r.hops, r.final_url, r.error)
        (report.long_redirects if r.error is None else report.redirect_loops).append(problem)

    report.intermittent = [r.url for r in await rows(
        "SELECT url FROM page_results WHERE crawl_id = :c AND outcome = 'intermittent' ORDER BY url")]
    report.skipped_robots = [r.url for r in await rows(
        "SELECT url FROM page_results WHERE crawl_id = :c AND outcome = 'skipped' AND error = 'robots' ORDER BY url")]
    report.dead = [r.url for r in await rows(
        "SELECT url FROM jobs WHERE crawl_id = :c AND status = 'dead' ORDER BY url")]
    return report
