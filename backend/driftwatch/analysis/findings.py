"""Turn a finished crawl's page_results into Finding rows (D17).

Fetch-outcome findings, and where each is reported:
  broken_link / timeout    on every page that links to the failing URL;
                           detail_key = that URL. The seed, which nothing links
                           to, is reported on itself.
  redirect_chain_too_long  on the URL that starts a chain of more than 2 hops
  redirect_loop            on the URL whose chain repeats a URL
  intermittent             on the page that failed, then worked on a retry
  slow_page                on the page, against its own history (perf.py, D18)
  ssl_expiring             on https://<host>/, fewer than 14 days left or expired (D20)
plus the SEO checks in seo.py. A broken URL nobody links to (a canonical or a
redirect target) is reported where it is used, not as a broken link.

Dead jobs are not findings: a URL that crashed our workers says nothing about
the site (spec 5.6). They are listed separately by `dead_jobs`.
"""

from statistics import median

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.analysis.perf import HISTORY, slow_threshold
from driftwatch.analysis.seo import FindingDraft, crawl_seo_findings, page_seo_findings
from driftwatch.analysis.ssl_check import WARNING_DAYS, days_left
from driftwatch.models import Finding, Job, JobStatus

MAX_CLEAN_HOPS = 2  # a chain of more than 2 hops is a finding (spec)
INSERT_BATCH = 1000  # 5 parameters per row; Postgres allows 32767 per statement
REDIRECT_ERRORS = ("redirect_loop", "too_many_redirects")

# Each broken URL with each page in the crawl that links to it. `links ? url`:
# does the JSON array of links contain this string (served by no index; fine at
# hundreds of pages, the first thing to change at many thousands).
_BROKEN = text(
    """
    SELECT b.url, b.kind, b.status_code, b.error, ref.url AS referrer, j.depth
      FROM page_results b
      JOIN jobs j ON j.id = b.job_id
      LEFT JOIN page_results ref ON ref.crawl_id = b.crawl_id AND ref.links ? b.url
     WHERE b.crawl_id = :c AND b.outcome = 'broken'
       AND coalesce(b.error, '') NOT IN ('redirect_loop', 'too_many_redirects')
    """
)

_REDIRECTS = text(
    """
    SELECT url, final_url, chain, error FROM page_results
     WHERE crawl_id = :c
       AND (jsonb_array_length(chain) > :hops OR error IN ('redirect_loop', 'too_many_redirects'))
    """
)

# Each healthy page of this crawl, with its response times from the site's
# previous HISTORY crawls (crawl ids grow with time). Only clean 2xx results
# count, here and in the history: a timeout is not a response time.
_HEALTHY = "r.kind = 'page' AND r.outcome = 'ok' AND r.status_code BETWEEN 200 AND 299 AND r.response_ms IS NOT NULL"
_TIMINGS = text(
    f"""
    WITH cur AS (
        SELECT r.url, r.response_ms FROM page_results r WHERE r.crawl_id = :c AND {_HEALTHY}
    ), past AS (
        SELECT r.url, r.response_ms,
               row_number() OVER (PARTITION BY r.url ORDER BY r.crawl_id DESC) AS n
          FROM page_results r
          JOIN crawls k ON k.id = r.crawl_id
         WHERE k.site_id = (SELECT site_id FROM crawls WHERE id = :c)
           AND r.crawl_id < :c AND {_HEALTHY}
           AND r.url IN (SELECT url FROM cur)
    )
    SELECT cur.url, cur.response_ms,
           coalesce(array_agg(past.response_ms) FILTER (WHERE past.url IS NOT NULL), '{{}}') AS history
      FROM cur LEFT JOIN past ON past.url = cur.url AND past.n <= :history
     GROUP BY cur.url, cur.response_ms
    """
)

_SEO_ROWS = text(
    """
    SELECT url, title, meta_description, h1_count, images_missing_alt, robots_meta
      FROM page_results r
     WHERE r.crawl_id = :c AND r.kind = 'page' AND r.status_code BETWEEN 200 AND 299 AND r.h1_count IS NOT NULL
    """
)


async def fetch_findings(session: AsyncSession, crawl_id: int) -> list[FindingDraft]:
    drafts: list[FindingDraft] = []
    params = {"c": crawl_id}

    for url, kind, status, error, referrer, depth in await session.execute(_BROKEN, params):
        if referrer is None and depth != 0:
            continue  # nobody links to it: reported where it is used (canonical, redirect source)
        type_ = "timeout" if error == "timeout" else "broken_link"
        detail = {"status": status if status is not None else error, "external": kind == "external"}
        drafts.append(FindingDraft(referrer or url, type_, url, detail))

    for url, final_url, chain, error in await session.execute(_REDIRECTS, {**params, "hops": MAX_CLEAN_HOPS}):
        if error == "redirect_loop":
            drafts.append(FindingDraft(url, "redirect_loop", "", {"chain": chain}))
        else:
            detail = {"hops": len(chain), "final_url": final_url, "chain": chain}
            if error == "too_many_redirects":
                detail["gave_up"] = True  # we stopped following; the real chain is longer
            drafts.append(FindingDraft(url, "redirect_chain_too_long", "", detail))

    for (url,) in await session.execute(
        text("SELECT url FROM page_results WHERE crawl_id = :c AND outcome = 'intermittent'"), params
    ):
        drafts.append(FindingDraft(url, "intermittent"))

    for url, ms, history in await session.execute(_TIMINGS, {**params, "history": HISTORY}):
        threshold = slow_threshold(history)
        if threshold is not None and ms > threshold:
            detail = {"ms": round(ms), "median_ms": round(median(history)),
                      "threshold_ms": round(threshold), "samples": len(history)}
            drafts.append(FindingDraft(url, "slow_page", "", detail))

    for host, not_after, checked_at in await session.execute(
        text("SELECT host, not_after, checked_at FROM ssl_checks WHERE crawl_id = :c AND not_after IS NOT NULL"), params
    ):
        left = days_left(not_after, checked_at)
        if left < WARNING_DAYS:
            detail = {"days_left": left, "not_after": not_after.isoformat()}
            drafts.append(FindingDraft(f"https://{host}/", "ssl_expiring", "", detail))
    return drafts


async def record_findings(session: AsyncSession, crawl_id: int) -> int:
    """Store every finding of the crawl. Returns how many rows were added.

    Idempotent: a finding already stored for this crawl is skipped (unique
    identity per crawl), so running it twice, or after a crash, is harmless.
    Does not commit: the caller records findings in the transaction that
    finishes the crawl, so a finished crawl always has its findings.
    """
    drafts = await fetch_findings(session, crawl_id)
    for row in await session.execute(_SEO_ROWS, {"c": crawl_id}):
        drafts.extend(page_seo_findings(row.url, row))
    drafts.extend(await crawl_seo_findings(session, crawl_id))
    added = 0
    for start in range(0, len(drafts), INSERT_BATCH):
        result = await session.execute(
            insert(Finding)
            .values([
                {"crawl_id": crawl_id, "page_url": d.page_url, "type": d.type, "detail_key": d.detail_key,
                 "detail": d.detail}
                for d in drafts[start:start + INSERT_BATCH]
            ])
            .on_conflict_do_nothing(constraint="uq_findings_crawl_identity")
            .returning(Finding.id)
        )
        added += len(result.all())
    return added


async def dead_jobs(session: AsyncSession, crawl_id: int) -> list[Job]:
    """Jobs that crashed workers max_infra_attempts times: shown apart from findings."""
    rows = await session.execute(
        select(Job).where(Job.crawl_id == crawl_id, Job.status == JobStatus.dead).order_by(Job.url)
    )
    return list(rows.scalars())
