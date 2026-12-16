"""Turn a FetchResult into what the worker should do next (spec 5.6, DESIGN D13).

Pure and table-driven: every rule is one entry in the sets below, so the whole
policy can be read (and tested) in one screen. Two kinds of "try again" are
counted separately, because they mean different things:

- `retries_done`: in-process retries of transient failures (timeout, 500, 502,
  504, a dropped connection) within one job. If one of these later succeeds,
  the page is **intermittent**: it failed for real at least once.
- `backoffs_done`: times the job was re-queued because the site said "slow
  down" (429, 503); this is the job's `site_attempts` in the database. Success
  after a back-off is plain **ok**: being rate-limited is the site's politeness
  policy, not a fault in the page.
"""

import enum
from dataclasses import dataclass

from driftwatch.crawl.fetcher import FetchError, FetchResult


class Action(enum.StrEnum):
    ok = "ok"  # record the page (outcome ok or intermittent)
    record_broken = "record_broken"  # record a broken-page finding, job done
    retry = "retry"  # wait (exponential backoff) and fetch again in this job
    polite_backoff = "polite_backoff"  # slow the domain down, re-queue the job


@dataclass(frozen=True)
class Classification:
    action: Action
    outcome: str | None  # "ok" | "intermittent" | "broken"; None while undecided

    # ("skipped", for robots.txt and the page cap, is decided before any fetch.)


# Failures that will not change if we ask again: record them immediately.
DEFINITIVE_ERRORS = {
    FetchError.dns,
    FetchError.refused,
    FetchError.ssl,
    FetchError.redirect_loop,
    FetchError.too_many_redirects,
}
# Failures that often go away on their own.
TRANSIENT_ERRORS = {FetchError.timeout, FetchError.network}
TRANSIENT_STATUSES = {500, 502, 504}
# The site asking us to slow down.
POLITENESS_STATUSES = {429, 503}

_BROKEN = Classification(Action.record_broken, "broken")


def classify(
    result: FetchResult, *, retries_done: int, backoffs_done: int, max_site_retries: int = 2
) -> Classification:
    if result.error in DEFINITIVE_ERRORS:
        return _BROKEN
    if result.error in TRANSIENT_ERRORS or result.status_code in TRANSIENT_STATUSES:
        return Classification(Action.retry, None) if retries_done < max_site_retries else _BROKEN
    if result.status_code in POLITENESS_STATUSES:
        return Classification(Action.polite_backoff, None) if backoffs_done < max_site_retries else _BROKEN

    # From here on we have an HTTP response. (FetchError.too_large still has
    # its 200: the page exists, it is just too big to parse.)
    assert result.status_code is not None, f"unclassified fetch error {result.error}"
    if result.status_code >= 400:  # every other 4xx and 5xx is definitive
        return _BROKEN
    return Classification(Action.ok, "intermittent" if retries_done > 0 else "ok")
