"""Health score (Task 8.2, D22)."""

from driftwatch.analysis.health import SITE_WIDE, WEIGHTS, health_score


def test_clean_site_is_100():
    assert health_score({}, pages_crawled=50) == 100


def test_more_broken_links_lower_score():
    scores = [health_score({"broken_link": n}, pages_crawled=100) for n in (1, 5, 20)]
    assert scores == sorted(scores, reverse=True) and len(set(scores)) == 3


def test_score_never_below_zero():
    assert health_score({"broken_link": 10_000, "ssl_expiring": 1}, pages_crawled=10) == 0


def test_penalty_scales_with_page_count():
    assert health_score({"broken_link": 3}, pages_crawled=1000) > health_score({"broken_link": 3}, pages_crawled=10)


def test_worked_example_from_design():
    # D22: 100 pages, 2 broken links (10 each) and 10 missing descriptions (2 each):
    # 40 points over 100 pages = 0.4 per page, x 10 = 4 off.
    assert health_score({"broken_link": 2, "missing_meta_description": 10}, pages_crawled=100) == 96


def test_site_wide_problems_are_a_flat_penalty():
    # An expiring certificate hurts a 10-page site and a 10,000-page site alike.
    assert health_score({"ssl_expiring": 1}, pages_crawled=10) == health_score({"ssl_expiring": 1}, pages_crawled=10_000)
    assert health_score({"ssl_expiring": 1}, pages_crawled=100) == 100 - SITE_WIDE["ssl_expiring"]


def test_severity_order():
    # A broken link is worse than a missing h1, which is worse than an image without alt.
    assert WEIGHTS["broken_link"] > WEIGHTS["missing_h1"] > WEIGHTS["image_without_alt"]


def test_unknown_type_still_costs_something():
    assert health_score({"something_new": 20}, pages_crawled=10) < 100


def test_no_pages_does_not_divide_by_zero():
    assert health_score({"broken_link": 1}, pages_crawled=0) < 100
