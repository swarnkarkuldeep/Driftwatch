"""Is this page slow? Judged against the page's own history (D18).

A product page that always takes 1.2 s is not "slow" today at 1.3 s; a page
that always takes 80 ms is, at 900 ms. So there is no global threshold: each
page is compared with its own recent response times.

    threshold = max(median + 3 x spread, median + 200 ms)
    spread    = max(1.4826 x MAD, 10% of the median)

- Median and MAD (median absolute deviation), not mean and standard deviation:
  one past 5 s spike would drag a mean up and inflate a standard deviation so
  much that a real slowdown later goes unnoticed. The median ignores it.
- 1.4826 x MAD estimates the standard deviation for normally distributed data,
  so "3 x spread" reads like the usual three-sigma rule.
- The 10% floor: a page with identical history has MAD 0, and any wobble
  would alert.
- The 200 ms floor: 10 ms to 40 ms is 4x slower, and no visitor notices.
- Fewer than MIN_SAMPLES past results: never an alert (spec 10a item 7).
"""

from collections.abc import Sequence
from statistics import median

MIN_SAMPLES = 5
HISTORY = 20  # past results considered: recent enough to follow a site that changed
ABSOLUTE_FLOOR_MS = 200
RELATIVE_FLOOR = 0.10
MAD_TO_SIGMA = 1.4826


def slow_threshold(history_ms: Sequence[float], *, min_samples: int = MIN_SAMPLES) -> float | None:
    """The response time above which this page counts as slow; None without enough history."""
    if len(history_ms) < min_samples:
        return None
    mid = median(history_ms)
    mad = median(abs(x - mid) for x in history_ms)
    spread = max(MAD_TO_SIGMA * mad, RELATIVE_FLOOR * mid)
    return max(mid + 3 * spread, mid + ABSOLUTE_FLOOR_MS)


def is_slow(history_ms: Sequence[float], new_ms: float, *, min_samples: int = MIN_SAMPLES) -> bool:
    threshold = slow_threshold(history_ms, min_samples=min_samples)
    return threshold is not None and new_ms > threshold
