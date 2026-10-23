from driftwatch.demos.queue_demo import run_demo


async def test_demo_completes_despite_crashed_worker():
    summary = await run_demo(jobs=40, workers=4, kill_after=0.3, lease_seconds=1, verbose=False)
    assert summary.done == 40
    assert summary.duplicates == 0  # no job was completed twice
    assert summary.requeued >= 1  # the crashed worker's job went back through the reaper
    assert summary.crawl_finished


async def test_demo_without_crash_requeues_nothing():
    summary = await run_demo(jobs=20, workers=4, kill_after=None, lease_seconds=1, verbose=False)
    assert summary.done == 20
    assert summary.requeued == 0
    assert summary.duplicates == 0
