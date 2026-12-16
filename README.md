# Driftwatch

A single-user website crawler and monitor. Driftwatch crawls your sites on a schedule and tracks, crawl over crawl:

- broken links, redirect chains and loops, and pages that fail now and then;
- pages that got slower than their own history;
- SEO problems (missing titles, descriptions and headings, duplicates, `noindex`, broken canonicals);
- changes to a page's main text, as a diff;
- certificates about to expire.

Each problem is marked **new**, **ongoing**, **fixed** or **not rechecked** against the previous crawl, and each crawl gets a 0–100 health score.

It is a systems project as much as a tool. The queue, rate limiting, leases and crash recovery are built on Postgres alone, and every design decision is written down with its alternatives in [`docs/DESIGN.md`](docs/DESIGN.md).

## Architecture

```mermaid
flowchart LR
    browser["Browser<br/>dashboard"] -->|"HTTP + SSE"| web["frontend<br/>nginx :8080"]
    web -->|"/api"| api["api<br/>FastAPI :8000"]
    api <-->|"short transactions,<br/>progress polling"| db[("Postgres 16<br/>queue, results,<br/>findings")]
    subgraph worker ["worker process (scale with --scale worker=N)"]
        loops["claim loops<br/>fetch, parse, record"]
        sched["scheduler<br/>starts due crawls"]
        maint["maintenance<br/>reaper + completion sweeper"]
    end
    loops <-->|"FOR UPDATE SKIP LOCKED,<br/>leases, heartbeats"| db
    sched <--> db
    maint <--> db
    loops -->|"rate-limited per domain,<br/>robots.txt respected"| sites["websites<br/>(fixture site in compose)"]
```

- **The queue is a Postgres table.** Workers claim jobs with `FOR UPDATE SKIP LOCKED`: first a domain whose next allowed fetch time has come, then a job on it (D1, D3). One job is one URL fetch (D2).
- **Crash-safe.** A claimed job has a lease that the worker extends with heartbeats. A dead worker's lease expires, and the reaper puts the job back. A job that kills workers three times is dead-lettered and shown apart from findings (D5, D6, D13).
- **Polite.** Every request to a domain reserves a slot in the database, so the per-domain delay holds across any number of workers and processes. It also honours robots.txt, Crawl-delay, 429/503 back-off and an honest User-Agent (D12).
- **Exactly one crawl per site.** A partial unique index allows one running crawl per site, so any number of schedulers, or a "Crawl now" click, cannot start a duplicate (D23).
- **Findings are compared** with the previous crawl. "Fixed" needs evidence: a page that was not re-checked never counts as fixed (D21).

## Running locally

Driftwatch is a single-user tool with no login. It is meant to run on your own machine, and it must not be exposed to the internet as it is: anyone who can reach the dashboard or the API can add, change and delete sites, and start crawls of any address.

- Every port Compose publishes is bound to `127.0.0.1`, so other devices on your network can't reach the dashboard, the API or the database.
- The default Postgres password (`driftwatch`) is for local use only. To use your own, copy `.env.example` to `.env` (git-ignored) and change it *before* the first `docker compose up`; Postgres only sets it when it creates its data volume.
- No secrets are stored in this repository.

## Run it

You need Docker.

```powershell
docker compose up
```

That starts Postgres, runs the migrations, and starts the API, a worker (which also schedules crawls), the dashboard at **http://localhost:8080**, and a fixture site full of known problems at `http://fixture:8800` (inside Compose).

In the dashboard, choose **Add site**, enter `http://fixture:8800`, then **Crawl now**. Progress streams live; the problems appear when the crawl finishes. To see the comparison, fix a problem on the fixture site and crawl again:

```powershell
curl.exe -X POST "http://localhost:8800/__mutate?fix=broken-link"
```

Run more workers with `docker compose up --scale worker=3`. They coordinate only through Postgres.

To stop monitoring a site, use **Delete** on its row or its page. That removes the site with all its crawl history and findings, and stops a crawl that is running (D29). Each site keeps its newest 10 finished crawls; older ones are pruned automatically (`KEEP_LAST_N_CRAWLS_PER_SITE`, D30).

## Develop

Backend (Python 3.12 via [uv](https://docs.astral.sh/uv/)):

```powershell
docker compose up -d db
cd backend
uv sync --python 3.12
uv run alembic upgrade head
uv run pytest
```

The tests create their own database (`driftwatch_test`), so they never touch dev data.

Command line, without the dashboard:

```powershell
uv run python -m driftwatch crawl http://localhost:8800/   # crawl now, print a report
uv run python -m driftwatch findings 3                     # findings of crawl 3
uv run python -m driftwatch compare 2                      # site 2: latest crawl against the one before
uv run python -m driftwatch worker --workers 4             # a long-running worker with the scheduler
```

Frontend (React, TypeScript, Vite, Tailwind):

```powershell
cd frontend
npm install
npm run dev        # http://localhost:5173, proxies /api to localhost:8000
npm test           # Vitest
npm run build      # typecheck and production build
```

Demos of the concurrency machinery live in `backend/driftwatch/demos/` (queue with a crashing worker, crash recovery, a hang, a task leak). `docs/concurrency-notes.md` explains them from first principles.

## Benchmarks

`uv run python -m bench.run --pages 1000` starts the fixture site in its own process with a generated site of N clean pages, then crawls it. The benchmark uses its own database (`driftwatch_bench`): another worker on the same queue would claim its jobs. Method and caveats are in D27.

Windows 11 laptop, Postgres 16 in Docker, everything on one machine:

| pages | worker loops | domain delay | total | pages/s | rate limit respected |
|------:|-------------:|-------------:|------:|--------:|:---------------------|
| 1,000 | 1 | none | 41.8 s | 23.9 | n/a |
| 1,000 | 4 | none | 30.3 s | 33.1 | n/a |
| 1,000 | 16 | none | 35.0 s | 28.6 | n/a |
| 210 | 16 | 20 ms | 9.2 s | 22.8 | yes (min gap 17.4 ms) |

All pages are on one domain, so claims serialize on that domain's row (D3), and parsing and database writes share one Python process. That's why more than a few loops don't help here. Across many domains, or with more worker processes, they would.

## Interview questions, and where the answer is

| Question | Where |
|---|---|
| Why a Postgres queue and not Redis or Celery? | D1 |
| How do two workers never take the same job? How is the per-domain rate limit enforced across processes? | D3, D12 |
| What happens when a worker crashes mid-fetch? When it hangs? | D5, D6, `docs/concurrency-notes.md` |
| How do you know a crawl is finished when workers come and go? | D7 |
| How are duplicate URLs prevented? | D4, D9 |
| How do you avoid crawl traps? | D10 |
| How many requests run at once, and what bounds it? | D11 |
| Which failures are retried, and which are findings? | D13 |
| What is a finding's identity across crawls? | D17 |
| How do you call a page slow without a fixed threshold? | D18 |
| How do you detect a real content change and ignore timestamps? | D19 |
| How do you decide something is fixed? | D21 |
| How is the health score computed? | D22 |
| How do you stop two schedulers from starting the same crawl? | D23 |
| Why SSE by polling, and not WebSockets or LISTEN/NOTIFY? | D24 |
| How was the benchmark done, and what limits throughput? | D27 |
| How do you delete a site while a worker is mid-fetch on it? | D29 |
| How do you prune history without breaking the comparison? | D30 |
| What doesn't it do? | D28 |

## Known limitations

No JavaScript rendering, one Postgres, no login (local use only), and SSE progress polls the database. The full list, with reasons, is in D28.
