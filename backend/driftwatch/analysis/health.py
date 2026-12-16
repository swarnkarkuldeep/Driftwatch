"""Health score: one number, 0-100, for "how is this site doing" (D22).

    score = 100 - 10 x (sum of weight x count over page-level findings) / pages crawled
                - sum of flat penalties for site-wide findings
    clamped to 0..100, rounded.

Penalties are per page crawled, so three broken links hurt a 10-page site far
more than a 1,000-page one. Site-wide problems (an expiring certificate) are a
flat deduction: they affect every page whatever the site's size.

Weights are points per occurrence and encode severity: a visitor hitting a
dead link (10) is worse than a search snippet without a description (2),
which is worse than an image without alt text (0.5). Counted: open findings
(new, ongoing and unverified; an unverified problem has not been shown fixed).
"""

from collections.abc import Mapping

WEIGHTS: dict[str, float] = {
    "broken_link": 10,  # visitors hit a dead end
    "redirect_loop": 8,  # the page never loads
    "timeout": 6,  # the page did not answer in time, retries included
    "broken_canonical": 5,  # search engines are pointed at a dead page
    "intermittent": 4,  # failed, then worked: some visitors see errors
    "missing_title": 4,  # the search result has no headline
    "redirect_chain_too_long": 3,  # slower, and crawlers may give up
    "slow_page": 3,  # much slower than this page usually is
    "noindex": 2,  # hidden from search; often deliberate, so mild
    "missing_meta_description": 2,  # search engines improvise a snippet
    "missing_h1": 1,
    "duplicate_title": 1,
    "duplicate_meta_description": 0.5,
    "image_without_alt": 0.5,  # one per image, and pages often have many
}
DEFAULT_WEIGHT = 1.0  # a finding type added later still costs something
SITE_WIDE: dict[str, float] = {"ssl_expiring": 25}  # flat points off, whatever the size
PAGE_SCALE = 10  # one weight point per page costs 10 points of score


def health_score(counts: Mapping[str, int], pages_crawled: int) -> int:
    page_points = sum(WEIGHTS.get(t, DEFAULT_WEIGHT) * n for t, n in counts.items() if t not in SITE_WIDE)
    flat = sum(SITE_WIDE[t] for t, n in counts.items() if t in SITE_WIDE and n > 0)
    score = 100 - PAGE_SCALE * page_points / max(pages_crawled, 1) - flat
    return round(min(100, max(0, score)))
