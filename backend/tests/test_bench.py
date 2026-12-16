"""Benchmark harness (Task 11.1, D27)."""

import httpx
import pytest

from bench.run import check_spacing, run_benchmark
from fixture_site.app import create_app
from tests.conftest import serve_in_thread


def test_rate_limit_check_detects_violation():
    # Three requests inside one 50 ms window: the limiter promises that never happens.
    bad = check_spacing([0.0, 0.06, 0.07, 0.08], delay=0.05)
    assert bad.respected is False and bad.min_gap == pytest.approx(0.01)


def test_rate_limit_check_accepts_spaced_requests():
    ok = check_spacing([0.0, 0.05, 0.10, 0.151, 0.201], delay=0.05)
    assert ok.respected is True and ok.min_gap == pytest.approx(0.05)


def test_rate_limit_check_allows_one_late_request():
    # One request delayed by a stall makes its next gap short; lateness must not
    # accumulate into a burst, and here it does not: still at most 2 per window (D12).
    ok = check_spacing([0.0, 0.05, 0.13, 0.15, 0.20, 0.25], delay=0.05)
    assert ok.respected is True and ok.min_gap == pytest.approx(0.02)


def test_rate_limit_check_rejects_too_fast_overall():
    # Never 3 in a window, but pairs bunched: 20 requests in 0.5 s at a 50 ms limit.
    times = [i * 0.05 + d for i in range(10) for d in (0.0, 0.03)]
    assert check_spacing(sorted(times), delay=0.05).respected is False


@pytest.fixture(scope="module")
def generated_site():
    with serve_in_thread(create_app(gen_pages=100)) as base:
        yield base


async def test_generated_site_links_every_page(generated_site):
    async with httpx.AsyncClient() as c:
        first = await c.get(f"{generated_site}/gen/0")
        last = await c.get(f"{generated_site}/gen/99")
        beyond = await c.get(f"{generated_site}/gen/100")
    assert all(f'href="/gen/{i}"' in first.text for i in range(1, 11))
    assert last.status_code == 200 and beyond.status_code == 404


@pytest.mark.usefixtures("clean_db")
async def test_benchmark_small_site_respects_limit(generated_site):
    result = await run_benchmark(generated_site, pages=100, workers=4, domain_delay=0.05)
    assert result.pages == 100
    assert result.rate_limit_respected is True
    assert result.total_seconds >= 99 * 0.05 * 0.9  # the limit, not the workers, set the pace
    assert result.pages_per_second > 0
