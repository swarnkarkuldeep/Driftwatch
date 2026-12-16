"""The expected-findings manifest: every known problem on the fixture site.

Crawler tests compare what Driftwatch reports against this list, so it must be
exact. Each category maps to a list of entries. An entry names the route (the
path template it is registered under in app.py) with `route`, or `routes` for a
group spanning several pages. `test_expected_manifest_lists_every_route_with_a_known_problem`
checks that the routes tagged as problems in app.py and the routes named here
are the same set, category by category.

`{external}` stands for the base URL of the second fixture instance that plays
the external site; `manifest_for()` fills it in.

Every page not named here is meant to be clean: it has a unique title, a unique
meta description, one h1, alt text on images, and no broken links.
"""

import json
from typing import Any

EXPECTED: dict[str, list[dict[str, Any]]] = {
    # Findings are reported on the page that contains the link.
    "broken_internal_links": [
        {"route": "/broken-links", "link": "/missing-page", "status": 404},
        {"route": "/broken-links", "link": "/gone", "status": 410},
    ],
    "broken_external_links": [
        {"route": "/broken-links", "link": "{external}/missing-page", "status": 404},
    ],
    # More than 2 hops is a finding. /redirect/two/{n:int} (2 hops) is the clean control.
    "redirect_chains": [
        {"route": "/redirect/chain/{n:int}", "start": "/redirect/chain/1", "hops": 3, "final": "/ok"},
    ],
    "redirect_loops": [
        {
            "route": "/redirect/loop/{name}",
            "start": "/redirect/loop/a",
            "cycle": ["/redirect/loop/a", "/redirect/loop/b"],
        },
    ],
    # 500 twice, then 200: succeeds on the last of 3 attempts (1 + 2 retries).
    "intermittent": [
        {"route": "/flaky", "status": 500, "failures_before_success": 2},
    ],
    # One 429 (Retry-After: 1), then 200. Expected: the domain backs off and the
    # page is fetched fine, so this produces NO finding.
    "politeness_signals": [
        {"route": "/ratelimited", "status": 429, "finding": False},
    ],
    # Problems that belong to a single page.
    "seo": [
        {"route": "/seo/missing-title", "issues": ["missing_title"]},
        {"route": "/seo/missing-description", "issues": ["missing_meta_description"]},
        {"route": "/seo/missing-h1", "issues": ["missing_h1"]},
        {"route": "/seo/img-no-alt", "issues": ["image_without_alt"]},
        {"route": "/seo/noindex", "issues": ["noindex"]},
        {"route": "/seo/broken-canonical", "issues": ["broken_canonical"], "canonical": "/seo/canonical-gone"},
    ],
    # Problems that only exist across pages.
    "duplicate_title_groups": [
        {"routes": ["/seo/dup-title-a", "/seo/dup-title-b"], "title": "Duplicate title"},
    ],
    "duplicate_meta_description_groups": [
        {
            "routes": ["/seo/dup-desc-a", "/seo/dup-desc-b"],
            "description": "A description shared by two pages.",
        },
    ],
    # Stable until POST /__mutate?fix=changing; then a real text change.
    "content_changes": [
        {"route": "/changing", "mutation": "changing"},
    ],
    # Differs on every request only by a timestamp and an inline script: no change.
    "noise_only": [
        {"route": "/noise"},
    ],
    # Links to the previous and next month forever.
    "traps": [
        {"route": "/calendar/{year:int}/{month:int}", "start": "/calendar/2026/01"},
    ],
    # Three spellings of one URL: expected to be fetched once.
    "duplicate_urls": [
        {
            "route": "/dup",
            "variants": ["/dup?a=1&b=2", "/dup?b=2&a=1", "/dup?a=1&b=2&utm_source=newsletter"],
            "normalized": "/dup?a=1&b=2",
        },
    ],
    # Disallowed by robots.txt: recorded as skipped, never fetched, not broken.
    "robots_disallowed": [
        {"route": "/private/secret"},
    ],
    # Fetched (and checked) but never parsed for links.
    "not_parsed": [
        {"route": "/file.pdf", "reason": "not_html"},
        {"route": "/big", "reason": "too_large", "bytes": 6 * 1024 * 1024},
    ],
    # The parser must return a result for these, never raise.
    "parser_edge_cases": [
        {"route": "/latin1", "charset": "iso-8859-1"},
        {"route": "/malformed"},
        # Only these two links survive: mailto/tel/javascript/empty/fragment-only
        # are ignored, and "page" resolves against <base href="/base/">.
        {"route": "/special-links", "links": ["/base/page", "/ok"]},
    ],
}

# POST /__mutate?fix=<key>. Used by comparison tests (a problem gets fixed
# between two crawls) and content-change tests. /__reset undoes all of them.
MUTATIONS: dict[str, str] = {
    "broken-link": "/broken-links stops linking to /missing-page (the /gone link stays).",
    "changing": "/changing gets new text (each call is one more version).",
}


def routes_by_category(manifest: dict[str, list[dict[str, Any]]]) -> dict[str, set[str]]:
    """Category -> the set of route templates its entries name."""
    result: dict[str, set[str]] = {}
    for category, entries in manifest.items():
        routes = result.setdefault(category, set())
        for entry in entries:
            if "route" in entry:
                routes.add(entry["route"])
            routes.update(entry.get("routes", ()))
    return result


def manifest_for(external_base: str) -> dict[str, list[dict[str, Any]]]:
    """EXPECTED with `{external}` replaced by the external site's base URL."""
    return json.loads(json.dumps(EXPECTED).replace("{external}", external_base.rstrip("/")))
