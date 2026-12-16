"""Slowness against the page's own history (Task 7.1, D18)."""

import pytest
from sqlalchemy import text

from driftwatch.analysis.findings import record_findings
from driftwatch.analysis.perf import HISTORY, is_slow
from driftwatch.db import async_session
from tests.analysis.helpers import add_result, next_crawl, seed_crawl


def test_fewer_than_min_samples_never_alerts():
    assert not is_slow([100, 100, 100, 100], 5000)
    assert is_slow([100] * 5, 5000)


def test_stable_history_small_wobble_ok():
    assert not is_slow([300, 320, 290, 310, 305, 295], 360)


def test_big_jump_alerts():
    assert is_slow([300, 320, 290, 310, 305, 295], 1500)


def test_zero_variance_uses_percent_floor():
    # Identical history has MAD 0; without the 10% floor any +1 ms would alert
    # (the absolute 200 ms floor would then be the only guard).
    history = [1000] * 8
    assert not is_slow(history, 1250)  # threshold 1000 + 3 x 100 = 1300
    assert is_slow(history, 1350)


def test_absolute_floor_suppresses_tiny_pages():
    assert not is_slow([10, 11, 10, 9, 10], 40)  # 4x slower, but only 30 ms: nobody notices


def test_one_past_outlier_does_not_shift_baseline():
    # Median and MAD ignore one 5 s spike; mean and standard deviation would
    # have raised the bar so far that a real 4x slowdown passes unnoticed.
    history = [100] * 9 + [5000]
    assert is_slow(history, 400)


def test_noisy_history_widens_the_band():
    history = [200, 900, 250, 800, 300, 700, 220]  # MAD large: this page is just erratic
    assert not is_slow(history, 700)  # it has taken this long before


# --- the finding ----------------------------------------------------------------


@pytest.mark.usefixtures("clean_db")
async def test_slow_page_finding_against_earlier_crawls():
    seed = await seed_crawl()
    for ms in (100, 110, 95, 105, 100):
        await add_result(seed, "/p", response_ms=ms)
        await add_result(seed, "/q", response_ms=ms)
        seed = await next_crawl(seed)
    url = await add_result(seed, "/p", response_ms=900)
    await add_result(seed, "/q", response_ms=120)
    async with async_session() as s:
        await record_findings(s, seed.crawl_id)
        await s.commit()
        rows = (await s.execute(text("SELECT page_url, type, detail FROM findings WHERE crawl_id = :c"),
                                {"c": seed.crawl_id})).all()
    assert [(r.page_url, r.type) for r in rows] == [(url, "slow_page")]
    assert rows[0].detail == {"ms": 900, "median_ms": 100, "threshold_ms": 300, "samples": 5}


@pytest.mark.usefixtures("clean_db")
async def test_baseline_uses_only_the_last_crawls_and_healthy_results():
    seed = await seed_crawl()
    for _ in range(25):  # old history: the page used to take 2 s (counted, it would flip the median)
        await add_result(seed, "/p", response_ms=2000)
        seed = await next_crawl(seed)
    for _ in range(HISTORY):  # recent history: 100 ms
        await add_result(seed, "/p", response_ms=100)
        seed = await next_crawl(seed)
    await add_result(seed, "/p", response_ms=None, status_code=None, outcome="broken", parsed=False, error="timeout")
    seed = await next_crawl(seed)
    url = await add_result(seed, "/p", response_ms=900)
    async with async_session() as s:
        await record_findings(s, seed.crawl_id)
        await s.commit()
        types = (await s.execute(text("SELECT type FROM findings WHERE crawl_id = :c"), {"c": seed.crawl_id})).scalars()
        assert list(types) == ["slow_page"], url
