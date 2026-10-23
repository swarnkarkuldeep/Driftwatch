# Driftwatch

A website crawler and monitoring tool: broken links, performance regressions, SEO issues,
content changes and SSL expiry, tracked crawl over crawl. Single-user, runs locally.

Work in progress. Design decisions: `docs/DESIGN.md`. Plan: `docs/superpowers/plans/`.

## Development quick start

    docker compose up -d db
    cd backend
    uv sync --python 3.12
    uv run pytest

## Try the queue (Phase 1)

    cd backend
    uv run alembic upgrade head          # create the tables in the dev database
    uv run python -m driftwatch.demos.queue_demo --jobs 200 --workers 8 --kill-after 3

One worker "crashes" while holding a job; the reaper requeues it after its lease expires and the
crawl still finishes with every job done exactly once.
