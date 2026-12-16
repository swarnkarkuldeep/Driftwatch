"""The failure taxonomy (spec 5.6, D13) as a table: one row per rule."""

import pytest

from driftwatch.crawl.classify import Action, Classification, classify
from driftwatch.crawl.fetcher import FetchError, FetchResult

OK = Classification(Action.ok, "ok")
BROKEN = Classification(Action.record_broken, "broken")
RETRY = Classification(Action.retry, None)
BACKOFF = Classification(Action.polite_backoff, None)


def status(code: int) -> FetchResult:
    return FetchResult(final_url="http://e.test/", status_code=code)


def error(err: FetchError, code: int | None = None) -> FetchResult:
    return FetchResult(final_url="http://e.test/", status_code=code, error=err)


# (result, retries_done, backoffs_done, expected)
ROWS = [
    # success
    (status(200), 0, 0, OK),
    (status(204), 0, 0, OK),
    # a 3xx we could not follow (Location to mailto:, or none) is a response, not a failure
    (status(302), 0, 0, OK),
    # an oversized page was fetched fine; it is just not parsed
    (error(FetchError.too_large, 200), 0, 0, OK),
    # definitive: recorded at once, never retried
    (status(404), 0, 0, BROKEN),
    (status(410), 0, 0, BROKEN),
    (status(403), 0, 0, BROKEN),
    (status(501), 0, 0, BROKEN),
    (error(FetchError.dns), 0, 0, BROKEN),
    (error(FetchError.refused), 0, 0, BROKEN),
    (error(FetchError.ssl), 0, 0, BROKEN),
    (error(FetchError.redirect_loop, 302), 0, 0, BROKEN),
    (error(FetchError.too_many_redirects, 301), 0, 0, BROKEN),
    # transient: retried while retries remain, then broken
    (error(FetchError.timeout), 0, 0, RETRY),
    (error(FetchError.timeout), 1, 0, RETRY),
    (error(FetchError.timeout), 2, 0, BROKEN),
    (error(FetchError.network), 0, 0, RETRY),
    (status(500), 0, 0, RETRY),
    (status(502), 1, 0, RETRY),
    (status(504), 2, 0, BROKEN),
    # politeness signals: back off the domain and re-queue, broken after the budget
    (status(429), 0, 0, BACKOFF),
    (status(503), 0, 1, BACKOFF),
    (status(429), 0, 2, BROKEN),
    # success after a retry is intermittent, not healthy...
    (status(200), 1, 0, Classification(Action.ok, "intermittent")),
    (status(200), 2, 0, Classification(Action.ok, "intermittent")),
    # ...but success after a polite back-off is just ok (fixture /ratelimited: no finding)
    (status(200), 0, 1, OK),
]


@pytest.mark.parametrize(("result", "retries", "backoffs", "expected"), ROWS)
def test_classify(result, retries, backoffs, expected):
    assert classify(result, retries_done=retries, backoffs_done=backoffs, max_site_retries=2) == expected


def test_budget_follows_max_site_retries():
    assert classify(status(500), retries_done=2, backoffs_done=0, max_site_retries=3).action is Action.retry
    assert classify(status(500), retries_done=0, backoffs_done=0, max_site_retries=0).action is Action.record_broken
