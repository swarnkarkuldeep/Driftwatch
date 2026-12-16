"""The fixture site: a Starlette app with known problems (listed in expected.py).

Every route that has a known problem is registered with the manifest
categories it belongs to (`add(..., "category")`), so a test can check the
manifest is complete. Routes registered with no category are meant to be clean.

State (request counters, applied mutations, arrival log) lives in one
`FixtureState` per app. All endpoints are `async def`, so they run on the
server's single event-loop thread, one at a time between awaits: a counter
`+= 1` with no await in between cannot interleave, so no lock is needed.
The `/__*` endpoints are test controls; state-changing ones are POST only so a
crawler following links can never trigger them.
"""

import asyncio
import os
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from typing import Any, Awaitable, Callable

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from fixture_site.expected import MUTATIONS, manifest_for

DEFAULT_EXTERNAL_BASE = "http://127.0.0.1:8801"
BIG_BODY_BYTES = 6 * 1024 * 1024
PIXEL = "data:image/gif;base64,R0lGODlhAQABAAAAACw="


@dataclass
class FixtureState:
    hits: Counter[str] = field(default_factory=Counter)
    fixed: set[str] = field(default_factory=set)
    change_version: int = 1
    arrivals: defaultdict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))

    def reset(self) -> None:
        self.hits.clear()
        self.fixed.clear()
        self.change_version = 1
        self.arrivals.clear()


def state(request: Request) -> FixtureState:
    return request.app.state.fixture


# --- HTML ------------------------------------------------------------------

_DEFAULT: Any = object()


def page(
    title: str | None,
    body: str,
    *,
    description: str | None = _DEFAULT,
    h1: str | None = _DEFAULT,
    head: str = "",
) -> str:
    """A complete page, SEO-clean unless told otherwise: pass None to drop a part."""
    if description is _DEFAULT:
        description = f"{title} on the Driftwatch fixture site."
    if h1 is _DEFAULT:
        h1 = title
    parts = ['<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">']
    if title is not None:
        parts.append(f"<title>{escape(title)}</title>")
    if description is not None:
        parts.append(f'<meta name="description" content="{escape(description)}">')
    if head:
        parts.append(head)
    parts.append("</head>\n<body>")
    if h1 is not None:
        parts.append(f"<h1>{escape(h1)}</h1>")
    parts.append(body)
    parts.append("</body>\n</html>\n")
    return "\n".join(parts)


def links(*hrefs: str) -> str:
    return "<ul>\n" + "\n".join(f'<li><a href="{escape(h)}">{escape(h)}</a></li>' for h in hrefs) + "\n</ul>"


# --- clean pages -----------------------------------------------------------


async def home(request: Request) -> HTMLResponse:
    ext = request.app.state.external_base
    body = links(
        "/about",
        "/ok",
        "/broken-links",
        "/redirect/chain/1",
        "/redirect/two/1",
        "/redirect/loop/a",
        "/slow?ms=200",
        "/calendar/2026/01",
        "/dup?a=1&b=2",
        "/dup?b=2&a=1",
        "/dup?a=1&b=2&utm_source=newsletter",
        "/seo/missing-title",
        "/seo/missing-description",
        "/seo/missing-h1",
        "/seo/img-no-alt",
        "/seo/noindex",
        "/seo/broken-canonical",
        "/seo/dup-title-a",
        "/seo/dup-title-b",
        "/seo/dup-desc-a",
        "/seo/dup-desc-b",
        "/changing",
        "/noise",
        "/flaky",
        "/ratelimited",
        "/private/secret",
        "/file.pdf",
        "/big",
        "/latin1",
        "/malformed",
        "/special-links",
        f"{ext}/ok",
    )
    return HTMLResponse(page("Fixture home", body))


async def about(request: Request) -> HTMLResponse:
    return HTMLResponse(page("About the fixture site", "<p>A site with known problems.</p>" + links("/")))


async def ok(request: Request) -> HTMLResponse:
    return HTMLResponse(page("OK page", "<p>Nothing wrong here.</p>" + links("/")))


async def gone(request: Request) -> HTMLResponse:
    return HTMLResponse(page("Gone", "<p>This page was removed.</p>"), status_code=410)


async def slow(request: Request) -> HTMLResponse:
    ms = min(int(request.query_params.get("ms", "500")), 30_000)
    await asyncio.sleep(ms / 1000)
    # The query is in the title so every variant stays SEO-clean (unique title).
    return HTMLResponse(page(f"Slow page ({request.url.query or ms})", f"<p>Answered after {ms} ms.</p>"))


async def slow_links(request: Request) -> HTMLResponse:
    # Six distinct slow pages: crash tests need jobs that stay "running" long
    # enough to kill a worker in the middle of one.
    hrefs = [f"/slow?ms=1500&n={i}" for i in range(1, 7)]
    return HTMLResponse(page("Slow links", links(*hrefs)))


async def moved(request: Request) -> RedirectResponse:
    # The whole site moved to another host (like apex -> www): the crawl must
    # treat the target host as internal (Review Focus 2).
    return RedirectResponse(request.app.state.external_base + "/", status_code=301)


async def base_page(request: Request) -> HTMLResponse:
    return HTMLResponse(page("Base page", "<p>Reached through a base href.</p>"))


# --- broken links ----------------------------------------------------------


async def broken_links(request: Request) -> HTMLResponse:
    ext = request.app.state.external_base
    hrefs = ["/ok", "/gone", f"{ext}/ok", f"{ext}/missing-page"]
    if "broken-link" not in state(request).fixed:
        hrefs.insert(1, "/missing-page")
    return HTMLResponse(page("Broken links", links(*hrefs)))


# --- redirects -------------------------------------------------------------


async def redirect_chain(request: Request) -> Response:
    # /1 -> /2 -> /3 -> /ok: three hops.
    n = request.path_params["n"]
    targets = {1: "/redirect/chain/2", 2: "/redirect/chain/3", 3: "/ok"}
    if n not in targets:
        return PlainTextResponse("Not Found", status_code=404)
    return RedirectResponse(targets[n], status_code=301)


async def redirect_two(request: Request) -> Response:
    # /1 -> /2 -> /ok: two hops, the allowed maximum (clean control).
    n = request.path_params["n"]
    targets = {1: "/redirect/two/2", 2: "/ok"}
    if n not in targets:
        return PlainTextResponse("Not Found", status_code=404)
    return RedirectResponse(targets[n], status_code=301)


async def redirect_loop(request: Request) -> Response:
    targets = {"a": "/redirect/loop/b", "b": "/redirect/loop/a"}
    name = request.path_params["name"]
    if name not in targets:
        return PlainTextResponse("Not Found", status_code=404)
    return RedirectResponse(targets[name], status_code=302)


# --- traps and duplicates --------------------------------------------------


async def calendar(request: Request) -> Response:
    year, month = request.path_params["year"], request.path_params["month"]
    if not 1 <= month <= 12:
        return PlainTextResponse("Not Found", status_code=404)
    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
    body = links(f"/calendar/{prev_y}/{prev_m:02d}", f"/calendar/{next_y}/{next_m:02d}")
    return HTMLResponse(page(f"Calendar {year}-{month:02d}", body))


async def dup(request: Request) -> HTMLResponse:
    return HTMLResponse(page("Duplicate URL target", "<p>Same page under several spellings.</p>"))


# --- SEO -------------------------------------------------------------------


async def seo_missing_title(request: Request) -> HTMLResponse:
    return HTMLResponse(page(None, "<p>No title.</p>", description="A page with no title.", h1="Missing title"))


async def seo_missing_description(request: Request) -> HTMLResponse:
    return HTMLResponse(page("Missing description", "<p>No meta description.</p>", description=None))


async def seo_missing_h1(request: Request) -> HTMLResponse:
    return HTMLResponse(page("Missing h1", "<p>No h1.</p>", h1=None))


async def seo_img_no_alt(request: Request) -> HTMLResponse:
    body = f'<img src="{PIXEL}" alt="A described pixel">\n<img src="{PIXEL}">'
    return HTMLResponse(page("Image without alt", body))


async def seo_noindex(request: Request) -> HTMLResponse:
    head = '<meta name="robots" content="noindex">'
    return HTMLResponse(page("Accidental noindex", "<p>Hidden from search.</p>", head=head))


async def seo_broken_canonical(request: Request) -> HTMLResponse:
    head = '<link rel="canonical" href="/seo/canonical-gone">'
    return HTMLResponse(page("Broken canonical", "<p>Canonical points at a 404.</p>", head=head))


async def seo_dup_title(request: Request) -> HTMLResponse:
    which = request.url.path.rsplit("-", 1)[1]
    return HTMLResponse(
        page("Duplicate title", f"<p>Variant {which}.</p>", description=f"Duplicate title page {which}.")
    )


async def seo_dup_desc(request: Request) -> HTMLResponse:
    which = request.url.path.rsplit("-", 1)[1]
    return HTMLResponse(
        page(f"Duplicate description {which}", "<p>Shares a description.</p>",
             description="A description shared by two pages.")
    )


# --- content change --------------------------------------------------------


async def changing(request: Request) -> HTMLResponse:
    v = state(request).change_version
    body = f"<p>This is version {v} of the changing page.</p>\n<p>Release notes for version {v}.</p>"
    return HTMLResponse(page("Changing page", body))


async def noise(request: Request) -> HTMLResponse:
    s = state(request)
    s.hits["noise"] += 1
    stamp = datetime.now().isoformat(timespec="microseconds")
    body = (
        "<p>The words on this page never change.</p>\n"
        f"<p>Generated at {stamp}</p>\n"
        f"<script>window.requestNumber = {s.hits['noise']};</script>"
    )
    return HTMLResponse(page("Noise-only page", body))


# --- retries and politeness ------------------------------------------------


async def flaky(request: Request) -> HTMLResponse:
    s = state(request)
    s.hits["flaky"] += 1
    if s.hits["flaky"] <= 2:
        return HTMLResponse("Internal Server Error", status_code=500)
    return HTMLResponse(page("Flaky page", "<p>Worked on the third try.</p>"))


async def ratelimited(request: Request) -> HTMLResponse:
    s = state(request)
    s.hits["ratelimited"] += 1
    if s.hits["ratelimited"] == 1:
        return HTMLResponse("Too Many Requests", status_code=429, headers={"Retry-After": "1"})
    return HTMLResponse(page("Rate-limited page", "<p>Allowed after backing off.</p>"))


async def ratelimited_links(request: Request) -> HTMLResponse:
    """/ratelimited first, then eight fast pages: the back-off and the relax after it,
    in an order the 429 test can rely on (claims are breadth-first, by id)."""
    body = links("/ratelimited", *(f"/ok?n={n}" for n in range(1, 9)))
    return HTMLResponse(page("Rate-limited links", body))


async def robots(request: Request) -> PlainTextResponse:
    lines = ["User-agent: *", "Disallow: /" if request.app.state.disallow_all else "Disallow: /private/"]
    delay = request.app.state.crawl_delay
    if delay:
        lines.append(f"Crawl-delay: {delay:g}")
    return PlainTextResponse("\n".join(lines) + "\n")


async def private(request: Request) -> HTMLResponse:
    return HTMLResponse(page("Private page", "<p>robots.txt asks crawlers to stay out.</p>"))


# --- bodies the parser must survive ----------------------------------------


async def pdf(request: Request) -> Response:
    content = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF\n"
    return Response(content, media_type="application/pdf")


async def big(request: Request) -> StreamingResponse:
    # Streamed without Content-Length, so a client can only enforce a size cap
    # by counting bytes as they arrive.
    head = page("Big page", "").split("</body>")[0].encode()
    chunk = b"<p>" + b"x" * 1017 + b"</p>\n"  # 1 KiB

    async def body():
        yield head
        for _ in range(BIG_BODY_BYTES // len(chunk)):
            yield chunk
        yield b"</body></html>\n"

    return StreamingResponse(body(), media_type="text/html")


async def latin1(request: Request) -> Response:
    html = page("Latin-1 page", "<p>Café crème, à la carte.</p>", head="")
    html = html.replace('<meta charset="utf-8">', '<meta charset="iso-8859-1">')
    return Response(html.encode("latin-1"), media_type="text/html; charset=iso-8859-1")


MALFORMED = """<html><head><title>Malformed page</title>
<meta name="description" content="Broken markup the parser must survive.">
<body><h1>Malformed page<div><p>Unclosed paragraph <a href=/ok>unquoted link</a>
</div></div></table><p>Overlapping <b>bold <i>italic</b></i>
<a href="/about">about
"""


async def malformed(request: Request) -> HTMLResponse:
    return HTMLResponse(MALFORMED)


async def special_links(request: Request) -> HTMLResponse:
    body = (
        '<a href="mailto:owner@example.com">mail</a>\n'
        '<a href="tel:+911234567890">phone</a>\n'
        '<a href="javascript:void(0)">script</a>\n'
        '<a href="">empty</a>\n'
        '<a href="#top">fragment only</a>\n'
        '<a href="page">relative to base</a>\n'
        '<a href="/ok">absolute path</a>'
    )
    return HTMLResponse(page("Special links", body, head='<base href="/base/">'))


# --- test controls ---------------------------------------------------------


async def expected(request: Request) -> JSONResponse:
    return JSONResponse(manifest_for(request.app.state.external_base))


async def reset(request: Request) -> JSONResponse:
    state(request).reset()
    return JSONResponse({"ok": True})


async def mutate(request: Request) -> JSONResponse:
    key = request.query_params.get("fix", "")
    if key not in MUTATIONS:
        return JSONResponse({"error": f"unknown fix {key!r}", "known": sorted(MUTATIONS)}, status_code=400)
    s = state(request)
    if key == "changing":
        s.change_version += 1
    else:
        s.fixed.add(key)
    return JSONResponse({"ok": True, "fix": key})


async def stats(request: Request) -> JSONResponse:
    return JSONResponse({"requests": state(request).arrivals})


class RecordArrivals:
    """ASGI middleware: log every non-control request's arrival time, per Host header.

    Uses time.perf_counter(): monotonic (never jumps backwards) and high
    resolution. time.monotonic() ticks only every ~15.6 ms on Windows, too coarse
    for checking gaps of tens of milliseconds. The absolute value means nothing
    outside this process.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not scope["path"].startswith("/__"):
            fixture: FixtureState = scope["app"].state.fixture
            host = Headers(scope=scope).get("host", "")
            fixture.arrivals[host].append(
                {
                    "path": scope["path"],
                    "query": scope["query_string"].decode(),
                    "method": scope["method"],
                    "t": time.perf_counter(),
                }
            )
        await self.app(scope, receive, send)


# --- generated site (benchmarks) ------------------------------------------------

GEN_FANOUT = 10


async def generated(request: Request) -> Response:
    """Page n of a clean generated site of `gen_pages` pages. Page n links to pages
    10n+1 .. 10n+10, so every page is reachable from /gen/0 within log10(N) hops
    (well under the crawler's max depth even for 10,000 pages)."""
    n = request.path_params["n"]
    total = request.app.state.gen_pages
    if n >= total:
        return HTMLResponse(page("Not found", "<p>No such page.</p>"), status_code=404)
    children = range(GEN_FANOUT * n + 1, min(GEN_FANOUT * n + GEN_FANOUT, total - 1) + 1)
    links = "".join(f'<li><a href="/gen/{c}">Page {c}</a></li>' for c in children)
    body = (f"<p>Generated page {n} of {total}, for benchmarking the crawler.</p>"
            f"<p>{'Some steady text for the content extractor. ' * 20}</p><ul>{links}</ul>")
    return HTMLResponse(page(f"Generated page {n}", body))


# --- assembly --------------------------------------------------------------

Endpoint = Callable[[Request], Awaitable[Response]]


def create_app(
    crawl_delay: float = 0, external_base: str = DEFAULT_EXTERNAL_BASE, *, disallow_all: bool = False,
    gen_pages: int | None = None,
) -> Starlette:
    """`gen_pages`: size of the generated site under /gen/{n} (default: FIXTURE_PAGES, else 1000)."""
    routes: list[Route] = []
    problems: dict[str, set[str]] = {}

    def add(path: str, endpoint: Endpoint, *categories: str, methods: list[str] | None = None) -> None:
        routes.append(Route(path, endpoint, methods=methods))
        for category in categories:
            problems.setdefault(category, set()).add(path)

    add("/", home)
    add("/about", about)
    add("/ok", ok)
    add("/gone", gone)
    add("/slow", slow)
    add("/base/page", base_page)
    add("/slow-links", slow_links)
    add("/moved", moved)
    add("/broken-links", broken_links, "broken_internal_links", "broken_external_links")
    add("/redirect/chain/{n:int}", redirect_chain, "redirect_chains")
    add("/redirect/two/{n:int}", redirect_two)
    add("/redirect/loop/{name}", redirect_loop, "redirect_loops")
    add("/calendar/{year:int}/{month:int}", calendar, "traps")
    add("/dup", dup, "duplicate_urls")
    add("/seo/missing-title", seo_missing_title, "seo")
    add("/seo/missing-description", seo_missing_description, "seo")
    add("/seo/missing-h1", seo_missing_h1, "seo")
    add("/seo/img-no-alt", seo_img_no_alt, "seo")
    add("/seo/noindex", seo_noindex, "seo")
    add("/seo/broken-canonical", seo_broken_canonical, "seo")
    add("/seo/dup-title-a", seo_dup_title, "duplicate_title_groups")
    add("/seo/dup-title-b", seo_dup_title, "duplicate_title_groups")
    add("/seo/dup-desc-a", seo_dup_desc, "duplicate_meta_description_groups")
    add("/seo/dup-desc-b", seo_dup_desc, "duplicate_meta_description_groups")
    add("/changing", changing, "content_changes")
    add("/noise", noise, "noise_only")
    add("/flaky", flaky, "intermittent")
    add("/ratelimited", ratelimited, "politeness_signals")
    add("/ratelimited-links", ratelimited_links)
    add("/robots.txt", robots)
    add("/private/secret", private, "robots_disallowed")
    add("/file.pdf", pdf, "not_parsed")
    add("/big", big, "not_parsed")
    add("/latin1", latin1, "parser_edge_cases")
    add("/malformed", malformed, "parser_edge_cases")
    add("/special-links", special_links, "parser_edge_cases")
    add("/__expected", expected)
    add("/gen/{n:int}", generated)
    add("/__stats", stats)
    add("/__reset", reset, methods=["POST"])
    add("/__mutate", mutate, methods=["POST"])

    app = Starlette(routes=routes, middleware=[Middleware(RecordArrivals)])
    app.state.fixture = FixtureState()
    app.state.crawl_delay = crawl_delay
    app.state.gen_pages = gen_pages if gen_pages is not None else int(os.environ.get("FIXTURE_PAGES", "1000"))
    app.state.disallow_all = disallow_all
    app.state.external_base = external_base.rstrip("/")
    app.state.problem_routes = problems
    return app


def problem_routes(app: Starlette) -> dict[str, set[str]]:
    """Manifest category -> route templates tagged with it at registration."""
    return app.state.problem_routes
