"""REST API (Task 9.2)."""

import pytest
from sqlalchemy import text

from driftwatch.analysis.finish import analyze_finished_crawl
from driftwatch.db import async_session
from driftwatch.models import JobKind
from tests.analysis.helpers import add_result, next_crawl, seed_crawl
from tests.api.helpers import api_client

pytestmark = pytest.mark.usefixtures("clean_db")


async def finish(seed) -> None:
    async with async_session() as s:
        await analyze_finished_crawl(s, seed.crawl_id)
        await s.execute(text("UPDATE crawls SET status = 'finished', finished_at = now() WHERE id = :c"),
                        {"c": seed.crawl_id})
        await s.commit()


async def two_crawls():
    """Crawl 1: /a without a title, /b without an h1. Crawl 2: /a fixed, /b still missing its h1, /c new problem."""
    seed = await seed_crawl()
    await add_result(seed, "/a", title=None, response_ms=100.0)
    await add_result(seed, "/b", h1_count=0)
    await finish(seed)
    first = seed.crawl_id
    seed = await next_crawl(seed)
    await add_result(seed, "/a", response_ms=80.0)
    await add_result(seed, "/b", h1_count=0)
    await add_result(seed, "/c", meta_description=None)
    await finish(seed)
    return seed, first


async def test_create_site_validates_url():
    async with api_client() as c:
        bad = await c.post("/api/sites", json={"url": "ftp://example.com/", "interval_hours": 6})
        assert bad.status_code == 422
        too_often = await c.post("/api/sites", json={"url": "http://example.com/", "interval_hours": 0.001})
        assert too_often.status_code == 422
        ok = await c.post("/api/sites", json={"url": "HTTP://Example.com", "interval_hours": 6})
        assert ok.status_code == 201
        assert ok.json() | {"id": 0} == {"id": 0, "url": "http://example.com/", "name": "example.com",
                                         "interval_hours": 6.0, "enabled": True}
        again = await c.post("/api/sites", json={"url": "http://example.com/"})
        assert again.status_code == 409


async def test_patch_site_schedule_and_enabled():
    async with api_client() as c:
        site = (await c.post("/api/sites", json={"url": "http://example.com/"})).json()
        r = await c.patch(f"/api/sites/{site['id']}", json={"interval_hours": 12, "enabled": False})
        assert r.status_code == 200 and r.json()["interval_hours"] == 12 and r.json()["enabled"] is False
        assert (await c.patch(f"/api/sites/{site['id']}", json={"interval_hours": 0})).status_code == 422


async def test_trigger_twice_returns_same_crawl():
    async with api_client() as c:
        site = (await c.post("/api/sites", json={"url": "http://example.com/"})).json()
        first = await c.post(f"/api/sites/{site['id']}/trigger")
        second = await c.post(f"/api/sites/{site['id']}/trigger")
    assert first.status_code == 202 and first.json()["created"] is True
    assert second.status_code == 200 and second.json() == {"crawl_id": first.json()["crawl_id"], "created": False}


async def test_unknown_site_404():
    async with api_client() as c:
        for method, path in [("GET", "/api/sites/99"), ("PATCH", "/api/sites/99"), ("POST", "/api/sites/99/trigger"),
                             ("GET", "/api/sites/99/findings"), ("GET", "/api/sites/99/trends"),
                             ("GET", "/api/crawls/99")]:
            r = await c.request(method, path, json={} if method == "PATCH" else None)
            assert r.status_code == 404, (method, path, r.status_code)


async def test_sites_overview_has_health_last_crawl_and_new_issues():
    seed, _ = await two_crawls()
    async with api_client() as c:
        [site] = (await c.get("/api/sites")).json()
    assert site["id"] == seed.site_id
    assert site["last_crawl"]["id"] == seed.crawl_id and site["last_crawl"]["status"] == "finished"
    assert site["health_score"] == site["last_crawl"]["health_score"] is not None
    assert site["new_issues"] == 1  # /c missing description
    assert site["running_crawl_id"] is None


async def test_findings_grouped_with_status():
    seed, first = await two_crawls()
    async with api_client() as c:
        latest = (await c.get(f"/api/sites/{seed.site_id}/findings")).json()
        older = (await c.get(f"/api/sites/{seed.site_id}/findings", params={"crawl_id": first})).json()
    assert latest["crawl_id"] == seed.crawl_id
    assert latest["counts"] == {"new": 1, "ongoing": 1, "fixed": 1, "unverified": 0}
    groups = {g["type"]: g for g in latest["groups"]}
    assert groups["missing_title"]["counts"] == {"fixed": 1}
    assert [(f["page_url"], f["status"]) for f in groups["missing_h1"]["findings"]] == [("http://a.test/b", "ongoing")]
    assert older["crawl_id"] == first and older["counts"]["new"] == 2


async def test_findings_crawl_of_another_site_404():
    seed, _ = await two_crawls()
    other = await seed_crawl("b.test")
    async with api_client() as c:
        r = await c.get(f"/api/sites/{seed.site_id}/findings", params={"crawl_id": other.crawl_id})
    assert r.status_code == 404


async def test_trends_one_point_per_finished_crawl_in_order():
    seed, first = await two_crawls()
    async with api_client() as c:
        points = (await c.get(f"/api/sites/{seed.site_id}/trends")).json()
    assert [p["crawl_id"] for p in points] == [first, seed.crawl_id]
    assert [p["pages_crawled"] for p in points] == [2, 3]
    assert [p["new"] for p in points] == [2, 1] and points[1]["fixed"] == 1
    assert all(isinstance(p["health_score"], int) for p in points)


async def test_page_history_ordered_by_time():
    seed, first = await two_crawls()
    async with api_client() as c:
        page = (await c.get("/api/pages", params={"site_id": seed.site_id, "url": "http://a.test/a"})).json()
        missing = await c.get("/api/pages", params={"site_id": seed.site_id, "url": "http://a.test/nope"})
    assert [(t["crawl_id"], t["response_ms"]) for t in page["timings"]] == [(first, 100.0), (seed.crawl_id, 80.0)]
    assert [(f["type"], f["status"]) for f in page["findings"]] == [("missing_title", "fixed")]
    assert page["changes"] == []
    assert missing.status_code == 404


async def test_page_content_changes_with_diffs():
    seed = await seed_crawl()
    url = await add_result(seed, "/a")
    async with async_session() as s:
        await s.execute(text(
            "INSERT INTO content_snapshots (site_id, crawl_id, url, content_hash, text, diff) "
            "VALUES (:s, :c, :u, 'h1', 'old', NULL), (:s, :c, :u, 'h2', 'new', '-old\n+new')"),
            {"s": seed.site_id, "c": seed.crawl_id, "u": url})
        await s.commit()
    async with api_client() as c:
        page = (await c.get("/api/pages", params={"site_id": seed.site_id, "url": url})).json()
    assert [ch["diff"] for ch in page["changes"]] == ["-old\n+new"]


async def test_crawl_progress():
    seed = await seed_crawl()
    await add_result(seed, "/a")
    await add_result(seed, "/b", outcome="broken", status_code=404, parsed=False)
    await add_result(seed, "http://elsewhere.test/x", kind=JobKind.external, outcome="broken", status_code=404,
                     parsed=False)
    async with api_client() as c:
        crawl = (await c.get(f"/api/crawls/{seed.crawl_id}")).json()
    assert crawl["id"] == seed.crawl_id and crawl["status"] == "running"
    assert crawl["progress"]["pages_crawled"] == 2  # the external check is not a page
    assert crawl["progress"]["errors"] == 2
    assert set(crawl["progress"]) == {"pages_crawled", "queue_size", "running", "errors", "dead"}


async def test_debug_tasks_lists_running_tasks():
    async with api_client() as c:
        tasks = (await c.get("/api/debug/tasks")).json()
    assert isinstance(tasks, list) and tasks and all(isinstance(t, str) for t in tasks)


async def test_crawl_dead_jobs_listed_apart():
    seed = await seed_crawl()
    await add_result(seed, "/a")
    async with async_session() as s:
        await s.execute(text(
            "INSERT INTO jobs (crawl_id, domain_id, url, normalized_url, path_key, kind, depth, status, infra_attempts) "
            "VALUES (:c, :d, 'http://a.test/crash', 'http://a.test/crash', 'a.test/crash', 'page', 1, 'dead', 3)"),
            {"c": seed.crawl_id, "d": seed.domain_ids["a.test"]})
        await s.commit()
    async with api_client() as c:
        dead = (await c.get(f"/api/crawls/{seed.crawl_id}/dead")).json()
        missing = await c.get("/api/crawls/999/dead")
    assert [(d["url"], d["infra_attempts"]) for d in dead] == [("http://a.test/crash", 3)]
    assert missing.status_code == 404


async def test_delete_site_204_then_gone():
    seed, _ = await two_crawls()
    async with api_client() as c:
        r = await c.delete(f"/api/sites/{seed.site_id}")
        assert r.status_code == 204 and r.content == b""
        assert (await c.get(f"/api/sites/{seed.site_id}")).status_code == 404
        assert (await c.get("/api/sites")).json() == []
        assert (await c.delete(f"/api/sites/{seed.site_id}")).status_code == 404


async def test_delete_unknown_site_404():
    async with api_client() as c:
        assert (await c.delete("/api/sites/999")).status_code == 404
