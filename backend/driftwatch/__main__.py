"""Command line.

    uv run python -m driftwatch crawl <url> [--workers N] [--max-pages N] [--delay SECONDS]
        Start (or join) a crawl of <url>, run a worker in this process until it
        finishes, print a summary.
    uv run python -m driftwatch findings <crawl_id>
        List a finished crawl's findings, grouped by type, and its dead jobs.
    uv run python -m driftwatch compare <site_id>
        The site's latest finished crawl against the one before: new, ongoing,
        fixed and unverified findings, and the health score.
    uv run python -m driftwatch changes <crawl_id>
        Show the content diffs of pages that changed since the site's previous crawl.
    uv run python -m driftwatch ssl <host[:port]>
        Print how many days the host's TLS certificate has left.
    uv run python -m driftwatch worker [--workers N] [--id NAME]
        Run a worker until interrupted. Start several, in several terminals or
        machines, against one database: they coordinate through Postgres alone.

Settings come from the environment (DATABASE_URL, LEASE_SECONDS, ...); see config.py.
"""

import argparse
import asyncio
import logging
import os
import socket
import sys
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.analysis.compare import FindingStatus, previous_crawl_id
from driftwatch.analysis.findings import dead_jobs
from driftwatch.analysis.ssl_check import certificate_not_after, days_left, split_netloc
from driftwatch.config import Settings
from driftwatch.crawl.report import CrawlReport, crawl_report
from driftwatch.crawl.worker import crawl_until_finished, run_worker
from driftwatch.db import async_session, get_engine, init_engine


def format_report(report: CrawlReport) -> str:
    out = [
        f"Crawl {report.crawl_id} (site {report.site_id}): {'finished' if report.finished else 'NOT finished'}"
        + (" (capped at max pages: not every page was reached)" if report.capped else ""),
        f"Pages fetched: {report.pages}   External links checked: {report.external_links}",
        "",
    ]

    def section(title: str, lines: list[str]) -> None:
        out.append(f"{title} ({len(lines)})")
        out.extend(f"  {line}" for line in lines or ["none"])
        out.append("")

    section("Broken links", [
        f"{b.status!s:>6}  {b.url}{'  [external]' if b.external else ''}" + (f"\n          on {b.referrer}" if b.referrer else "")
        for b in report.broken_links
    ])
    section("Redirect chains over 2 hops", [f"{r.hops} hops  {r.url} -> {r.final_url}" for r in report.long_redirects])
    section("Redirect loops", [f"{r.error}  {r.url}" for r in report.redirect_loops])
    section("Intermittent (failed, then worked on retry)", report.intermittent)
    section("Skipped by robots.txt", report.skipped_robots)
    section("Dead jobs (crashed workers 3 times; not a site finding)", report.dead)
    return "\n".join(out).rstrip() + "\n"


async def format_findings(session: AsyncSession, crawl_id: int) -> str:
    rows = (await session.execute(
        text("SELECT type, page_url, detail_key, detail FROM findings WHERE crawl_id = :c "
             "ORDER BY type, page_url, detail_key"), {"c": crawl_id})).all()
    by_type: dict[str, list] = {}
    for row in rows:
        by_type.setdefault(row.type, []).append(row)
    out = [f"Crawl {crawl_id}: {len(rows)} findings", ""]
    for type_, items in by_type.items():
        out.append(f"{type_} ({len(items)})")
        for r in items:
            line = f"  {r.page_url}"
            if r.detail_key:
                status = r.detail.get("status")
                line += f"\n      -> {r.detail_key}" + (f"  [{status}]" if status is not None else "")
            out.append(line)
        out.append("")
    dead = await dead_jobs(session, crawl_id)
    out.append(f"Dead jobs ({len(dead)}): URLs that crashed our workers, not site findings")
    out.extend(f"  {j.url}" for j in dead)
    return "\n".join(out).rstrip() + "\n"


async def format_comparison(session: AsyncSession, site_id: int) -> str:
    latest = (await session.execute(text(
        "SELECT id, health_score FROM crawls WHERE site_id = :s AND status = 'finished' ORDER BY id DESC LIMIT 1"),
        {"s": site_id})).one_or_none()
    if latest is None:
        return f"Site {site_id}: no finished crawl yet\n"
    header = f"Crawl {latest.id} of site {site_id}: health {latest.health_score}/100"
    prev = await previous_crawl_id(session, site_id, latest.id)
    if prev is None:
        header += " (first crawl: everything is new)"
    else:
        prev_health = (await session.execute(
            text("SELECT health_score FROM crawls WHERE id = :c"), {"c": prev})).scalar_one()
        header += f", compared with crawl {prev} (health {prev_health}/100)"
    rows = (await session.execute(text(
        "SELECT status, type, page_url, detail_key FROM findings WHERE crawl_id = :c ORDER BY type, page_url, detail_key"),
        {"c": latest.id})).all()
    out = [header, ""]
    for status in FindingStatus:
        items = [r for r in rows if r.status == status]
        out.append(f"{status} ({len(items)})")
        out.extend(f"  {r.type}  {r.page_url}" + (f"  -> {r.detail_key}" if r.detail_key else "") for r in items)
        out.append("")
    return "\n".join(out).rstrip() + "\n"


async def _compare(args: argparse.Namespace) -> int:
    settings = Settings()
    init_engine(settings.database_url)
    try:
        async with async_session() as session:
            print(await format_comparison(session, args.site_id))
    finally:
        await get_engine().dispose()
    return 0


async def format_changes(session: AsyncSession, crawl_id: int) -> str:
    rows = (await session.execute(
        text("SELECT url, diff FROM content_snapshots WHERE crawl_id = :c AND diff IS NOT NULL ORDER BY url"),
        {"c": crawl_id})).all()
    out = [f"Crawl {crawl_id}: {len(rows)} page{'' if len(rows) == 1 else 's'} changed", ""]
    for row in rows:
        out += [row.url, row.diff, ""]
    return "\n".join(out).rstrip() + "\n"


async def _changes(args: argparse.Namespace) -> int:
    settings = Settings()
    init_engine(settings.database_url)
    try:
        async with async_session() as session:
            print(await format_changes(session, args.crawl_id))
    finally:
        await get_engine().dispose()
    return 0


async def _ssl(args: argparse.Namespace) -> int:
    host, port = split_netloc(args.host)
    not_after = await certificate_not_after(host, port)
    if not_after is None:
        print(f"{args.host}: no TLS handshake (unreachable, or not serving TLS)")
        return 1
    left = days_left(not_after, datetime.now(timezone.utc))
    print(f"{args.host}: {left} days left (expires {not_after:%Y-%m-%d %H:%M} UTC)")
    return 0


async def _findings(args: argparse.Namespace) -> int:
    settings = Settings()
    init_engine(settings.database_url)
    try:
        async with async_session() as session:
            print(await format_findings(session, args.crawl_id))
    finally:
        await get_engine().dispose()
    return 0


async def _crawl(args: argparse.Namespace) -> int:
    overrides = {}
    if args.max_pages is not None:
        overrides["max_pages"] = args.max_pages
    if args.delay is not None:
        overrides["default_domain_delay"] = args.delay
    settings = Settings(**overrides)
    init_engine(settings.database_url)
    try:
        crawl_id = await crawl_until_finished(args.url, settings, workers=args.workers)
        async with async_session() as session:
            report = await crawl_report(session, crawl_id)
    finally:
        await get_engine().dispose()
    print(format_report(report))
    return 0


async def _worker(args: argparse.Namespace) -> int:
    settings = Settings()
    init_engine(settings.database_url)
    worker_id = args.id or f"{socket.gethostname()}-{os.getpid()}"
    logging.getLogger(__name__).info("worker %s starting %d loops", worker_id, args.workers)
    try:
        await run_worker(settings, concurrency=args.workers, worker_id=worker_id, stop=asyncio.Event(), schedule=True)
    finally:
        await get_engine().dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="driftwatch")
    sub = parser.add_subparsers(dest="command", required=True)
    crawl = sub.add_parser("crawl", help="crawl one site now and print a summary")
    crawl.add_argument("url")
    crawl.add_argument("--workers", type=int, default=8, help="concurrent claim loops (default 8)")
    crawl.add_argument("--max-pages", type=int, help="override max_pages for this crawl")
    crawl.add_argument("--delay", type=float, help="default per-domain delay in seconds (default 1)")
    findings = sub.add_parser("findings", help="list a finished crawl's findings")
    findings.add_argument("crawl_id", type=int)
    compare = sub.add_parser("compare", help="latest crawl of a site against the one before")
    compare.add_argument("site_id", type=int)
    changes = sub.add_parser("changes", help="show content diffs found by a crawl")
    changes.add_argument("crawl_id", type=int)
    ssl_cmd = sub.add_parser("ssl", help="days until a host's TLS certificate expires")
    ssl_cmd.add_argument("host", help="host or host:port (default port 443)")
    worker = sub.add_parser("worker", help="run a worker until interrupted")
    worker.add_argument("--workers", type=int, default=8)
    worker.add_argument("--id", help="worker id prefix (default host-pid)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        command = {"crawl": _crawl, "findings": _findings, "compare": _compare, "changes": _changes, "ssl": _ssl,
                   "worker": _worker}[args.command]
        return asyncio.run(command(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
