# Driftwatch

Driftwatch crawls your websites on a schedule and tells you what changed since the last time it looked.

Every crawl it checks for:

- **Broken links,** internal and external, with the page that contains each one.
- **Redirect chains and loops.**
- **Pages that fail now and then** (they failed, then worked on a retry).
- **Pages that got slower** than their own history.
- **SEO problems:** missing titles, descriptions and headings, duplicates, `noindex`, broken canonicals, images without alt text.
- **Changes to a page's main text,** shown as a diff, with dates and timestamps ignored.
- **TLS certificates** close to expiry.

Each problem is then compared with the previous crawl and marked **new**, **ongoing**, **fixed** or **not rechecked**. Each crawl also gets a health score from 0 to 100.

Driftwatch is a single-user tool that runs on your own machine. It is also a systems project. The job queue, the per-domain rate limit, leases, crash recovery and the scheduler are all built on Postgres alone, with no Redis, Celery or message broker. Every design decision is written down with its alternatives and trade-offs in [`docs/DESIGN.md`](docs/DESIGN.md) (D0 to D31).

## Contents

- [Results](#results)
- [How it works](#how-it-works)
- [How each check decides](#how-each-check-decides)
- [Running locally](#running-locally)
- [Quick start](#quick-start)
- [Using it](#using-it): dashboard, command line, REST API
- [Configuration](#configuration)
- [Developing and testing](#developing-and-testing)
- [Project layout](#project-layout)
- [Design decisions, by question](#design-decisions-by-question)
- [Known limitations](#known-limitations)

## Results

### It finds what is planted, and nothing else

The repository includes a fixture site (`fixture_site/`) with known problems planted in it, plus a manifest listing every one of them (`fixture_site/expected.py`). Every page not in the manifest is clean by construction. The test suite crawls this site and requires Driftwatch's findings to match the manifest **exactly**: nothing missing, nothing extra (`test_finished_crawl_findings_match_expected_manifest`, D8).

A real run against it (17 December 2026, Windows 11 laptop, Postgres 16 in Docker, no rate limit):

```text
Crawl 49 (site 38): finished
Pages fetched: 52   External links checked: 2      took 14.9 s, health 88/100

broken_link                  3   /broken-links -> /gone [410], /missing-page [404], external /missing-page [404]
duplicate_title              2   /seo/dup-title-a, /seo/dup-title-b
duplicate_meta_description   2   /seo/dup-desc-a, /seo/dup-desc-b
broken_canonical             1   /seo/broken-canonical -> /seo/canonical-gone [404]
redirect_chain_too_long      1   /redirect/chain/1 (3 hops)
redirect_loop                1   /redirect/loop/a
intermittent                 1   /flaky (failed, then worked on a retry)
missing_title                1   /seo/missing-title
missing_meta_description     1   /seo/missing-description
missing_h1                   1   /seo/missing-h1
noindex                      1   /seo/noindex
image_without_alt            1   /seo/img-no-alt
                            --
                            16 findings
```

The same crawl also handled the cases that must *not* become findings:

- `/private/secret` was skipped because `robots.txt` disallows it.
- The calendar crawl trap (`/calendar/2026/10`, …) stopped at the depth and variant limits instead of running forever.
- Duplicate spellings of one URL were fetched once.
- `/noise`, whose timestamps change on every request, was not reported as changed.
- No job was dead-lettered.

### Crawl over crawl

The fixture can be changed between crawls. Fixing one broken link and crawling again:

```text
> curl.exe -X POST "http://localhost:8800/__mutate?fix=broken-link"
> python -m driftwatch compare 38

Crawl 50 of site 38: health 90/100, compared with crawl 49 (health 88/100)

new (0)
ongoing (14)    the 14 problems still there
fixed (2)
  broken_link   /broken-links -> /missing-page     the link was removed
  intermittent  /flaky                             this time it worked on the first try
unverified (0)
```

A problem is called **fixed** only when the new crawl collected the evidence that would have reported it again. A crawl that was cut short never makes problems look solved (D21).

Changing the text of `/changing` and crawling a third time reports exactly one changed page, with a diff:

```text
> python -m driftwatch changes 51

Crawl 51: 1 page changed

http://127.0.0.1:8800/changing
--- before
+++ after
-This is version 1 of the changing page.
-Release notes for version 1.
+This is version 2 of the changing page.
+Release notes for version 2.
```

### Throughput and politeness

`uv run python -m bench.run --pages 1000` crawls a generated site of clean pages, served from its own process, using its own database (D27). The rate limit is checked against the fixture server's own arrival timestamps, not the crawler's clocks.

| pages | worker loops | domain delay | total | pages/s | rate limit respected |
|------:|-------------:|-------------:|------:|--------:|:---------------------|
| 1,000 | 1 | none | 41.8 s | 23.9 | n/a |
| 1,000 | 4 | none | 30.3 s | 33.1 | n/a |
| 1,000 | 16 | none | 35.0 s | 28.6 | n/a |
| 210 | 16 | 20 ms | 9.2 s | 22.8 | yes (smallest gap 17.4 ms) |

All pages are on one domain. Claims on one domain are serialized by design (one request slot at a time, D3), and parsing shares one Python process, so more than about 4 loops don't help *here*. Across many sites, or with more worker processes, the loops overlap. The single-domain number is a floor.

The 17.4 ms gap is allowed: a late request can be followed by an on-time one. What the design guarantees is never three requests inside one delay window, and never faster than one per delay over the whole crawl (D12).

### Tests

**481 tests: 453 backend (pytest, against a real Postgres) and 28 frontend (Vitest).** All pass.

| area | tests | what they cover |
|---|---:|---|
| crawl | 202 | fetching, redirects, URL normalization, robots.txt, traps, politeness, retries, the worker loop |
| analysis | 116 | findings, SEO, slowness, content changes, SSL, comparison, health score |
| queue | 43 | claiming, leases, heartbeats, fencing, the reaper, dead-lettering, crawl completion |
| fixture site | 20 | the manifest names exactly the routes that plant problems |
| API | 19 | every endpoint, including SSE progress and DELETE |
| scheduler | 11 | due sites, duplicate-free starts, ten schedulers racing |
| other | 42 | deleting sites, pruning, crash recovery, concurrency helpers, CLI, config, benchmark checks |
| frontend | 28 | findings grouping, time formatting, diffs, live progress, the delete dialog |

The concurrency claims each have a test that reproduces the race on purpose, not one that hopes to hit it:

- Two workers never take the same job.
- A crashed worker's job is reclaimed.
- A worker whose lease expired cannot write its result.
- Exactly one worker finalizes a crawl.
- Ten schedulers start one crawl, not ten.
- A delete racing the scheduler leaves no crawl behind.
- A worker mid-fetch on a deleted site writes nothing.

Several of these were checked by breaking the code and watching the test fail.

## How it works

```mermaid
flowchart LR
    browser["Browser<br/>dashboard"] -->|"HTTP + SSE"| web["frontend<br/>nginx :8080"]
    web -->|"/api"| api["api<br/>FastAPI :8000"]
    api <-->|"short transactions,<br/>progress polling"| db[("Postgres 16<br/>queue, results,<br/>findings")]
    subgraph worker ["worker process (scale with --scale worker=N)"]
        loops["claim loops<br/>fetch, parse, record"]
        sched["scheduler<br/>starts due crawls"]
        maint["maintenance<br/>reaper, sweeper, pruning"]
    end
    loops <-->|"FOR UPDATE SKIP LOCKED,<br/>leases, heartbeats"| db
    sched <--> db
    maint <--> db
    loops -->|"rate-limited per domain,<br/>robots.txt respected"| sites["websites<br/>(fixture site in compose)"]
```

There are three processes besides the database: the **API**, which the dashboard talks to; one or more **workers**; and **nginx**, which serves the dashboard. Workers never talk to each other or to the API. Everything is coordinated through Postgres.

### The life of a crawl

1. **Start.** Every 30 seconds the scheduler starts a crawl for each site that is due. You can also click **Crawl now**. One SQL statement inserts the crawl, and its first job is the site's home page. A partial unique index allows only one running crawl per site, so any number of schedulers and clicks can never start a duplicate (D23).
2. **Claim.** Each worker runs several claim loops. A loop first reserves a request slot on a domain whose next allowed fetch time has come, then takes a pending job on that domain. Both steps use `FOR UPDATE SKIP LOCKED`, so workers never wait on each other or take the same job (D1, D3). One job is one URL fetch (D2).
3. **Fetch.** The worker checks `robots.txt`, then fetches the URL with timeouts everywhere. It follows redirects by hand, one hop at a time, so it can see chains and loops. Transient failures are retried with back-off, and each retry reserves its own rate-limit slot (D11, D12, D15). External links are checked with a HEAD request (GET if needed) and never parsed (D16).
4. **Classify.** The result is either a property of the site (a 404, a timeout, a loop: these become findings) or a failure of our own infrastructure, which is retried and never reported (D13).
5. **Record.** The page result, the links it found (as new jobs), its content snapshot and its timing are written in **one transaction**, together with marking the job done. If anything fails, nothing is half-written (D14). Duplicate URLs are stopped by a unique constraint on the normalized URL (D4, D9). Crawl traps are bounded by depth, URL length, page count and query-string variants (D10).
6. **Finish.** When a crawl has no pending or running jobs left, it is marked finished, by whichever worker sees it first or by the sweeper. Exactly one wins (D7). In the same transaction it records the findings (D17), compares them with the previous crawl (D21) and computes the health score (D22).
7. **Watch.** While it runs, the dashboard shows live progress over Server-Sent Events, which poll the database once a second (D24).

### When something goes wrong

- **A worker crashes mid-fetch.** Its job has a lease, which the worker extends with a heartbeat. When the lease runs out, the reaper puts the job back in the queue. If the old worker comes back late, its write is refused: every write checks that the job is still running *and still owned by that worker* (fencing, D5).
- **A URL keeps killing workers.** After three infrastructure failures the job is dead-lettered and shown apart from findings, because it says something about our code, not the site (D6).
- **A site is deleted mid-crawl.** The crawl is cancelled and everything the site owns is deleted in one transaction. A worker still fetching one of its pages is fenced out and writes nothing (D29).

`docs/concurrency-notes.md` explains the asyncio and Postgres concurrency from first principles. `backend/driftwatch/demos/` has runnable demos: a queue with a crashing worker, crash recovery, a hung fetch and a task leak.

### Politeness

Driftwatch is built to be a good citizen on other people's servers (D12):

- **Per-domain delay**, 1 second by default, enforced in the database, so it holds across any number of workers and processes.
- **`robots.txt` respected,** including `Crawl-delay`, which can only make the delay longer.
- **Back-off:** a `429` or `503` doubles the domain's delay and honours `Retry-After`. Slow responses also stretch the delay.
- **An honest User-Agent:** `Driftwatch/0.1 (website monitor; student project)`.

## How each check decides

| check | how it decides | design |
|---|---|---|
| Broken link | The target returned 4xx or 5xx, or failed on DNS, connection or TLS. It is reported on **each page that links to it**, since that page is what you edit. | D17 |
| Timeout | Still timing out after the retries. | D13, D17 |
| Intermittent | Failed, then worked on a retry: a different problem from a dead page. | D13, D17 |
| Redirect chain | More than 2 hops before the final page. | D15, D17 |
| Redirect loop | A chain that comes back to a URL it already visited. | D15, D17 |
| SEO | Runs only on pages that returned 2xx and were parsed: missing `<title>`, meta description or `<h1>`; `noindex`; images without `alt`; titles and descriptions shared by several pages; a canonical URL that is broken. | D17 |
| Slow page | Slower than its own history. The baseline is the page's last 20 healthy response times, and it needs at least 5. Slow means above `max(median + 3 × spread, median + 200 ms)`, where spread is `1.4826 × MAD`, at least 10% of the median. The median and MAD ignore one past outage, which a mean and standard deviation would not. | D18 |
| Content change | Takes the main text (`<main>`, then `<article>`, then `<body>`), drops scripts, navigation, headers, footers and hidden elements, removes dates and times line by line, hashes the result, and shows a diff when the hash changes. A change is news, not a problem, so it is not a finding. | D19 |
| Certificate | One TLS handshake per HTTPS host per crawl. Fewer than 14 days left is a finding. | D20 |

### New, ongoing, fixed, not rechecked

| status | meaning |
|---|---|
| new | found now, not open in the previous crawl |
| ongoing | found now and open in the previous crawl |
| fixed | open before, absent now, **and this crawl looked again** |
| not rechecked | open before, absent now, but this crawl didn't look again (for example, it was capped), so it is still open |

"Looked again" depends on the type. A broken link counts as fixed only when its page was parsed again *and* either the link is gone or its target was fetched again. Re-fetching the page alone isn't enough (D21).

### Health score

```text
score = 100 − 10 × (sum of weight × count, for each page-level finding) / pages crawled
            − 25 if a certificate is expiring
clamped to 0..100; counted over new, ongoing and not-rechecked findings
```

Weights reflect severity: a broken link 10, a redirect loop 8, a timeout 6, a broken canonical 5, a missing title 4, an intermittent page 4, a slow page 3, a long chain 3, a missing description 2, `noindex` 2, a missing h1 1, a duplicate title 1, a duplicate description 0.5, a missing alt 0.5.

Example: 100 pages with 2 broken links and 10 missing descriptions gives (2 × 10 + 10 × 2) / 100 × 10 = 4 points off, so 96. The score is for tracking one site over time, not for ranking sites against each other (D22).

### Deleting sites and pruning history

- **Delete** removes a site with all its crawls, jobs, results, findings and snapshots in one transaction, and cancels a running crawl first. Domain rows and the `robots.txt` cache are shared between sites, so they stay (D29).
- **Pruning:** each site keeps its newest 10 finished crawls, and the maintenance loop deletes older ones. At least 2 are always kept, so the comparison always has the previous crawl. Problems carried forward are copied into each crawl, so nothing older is ever needed (D30).

## Running locally

Driftwatch is a single-user tool with no login. It is meant to run on your own machine, and **it must not be exposed to the internet as it is**: anyone who can reach the dashboard or the API can add, change and delete sites, and start crawls of any address.

- Every port Compose publishes is bound to `127.0.0.1`, so other devices on your network can't reach the dashboard, the API or the database (D31).
- The default Postgres password (`driftwatch`) is for local use only. To use your own, copy `.env.example` to `.env` (git-ignored) and change it *before* the first `docker compose up`. Postgres only sets it when it creates its data volume.
- No secrets are stored in this repository or its history.

## Quick start

You need Docker.

```powershell
docker compose up
```

That starts Postgres, runs the migrations, and starts the API, a worker (which also runs the scheduler), the dashboard at **http://localhost:8080**, and the fixture site.

1. Open http://localhost:8080 and choose **Add site**.
2. Enter `http://fixture:8800`, the fixture site's address inside Compose.
3. Click **Crawl now**. Progress streams live, and the problems appear when the crawl finishes.
4. Fix a problem on the fixture site and crawl again to see it marked fixed:

```powershell
curl.exe -X POST "http://localhost:8800/__mutate?fix=broken-link"
```

To run more workers: `docker compose up --scale worker=3`. They coordinate only through Postgres.

## Using it

### Dashboard

- **Overview:** every site with its health, last crawl, new problems and schedule, plus **Crawl now**, **Edit** and **Delete**.
- **Site:** problems grouped by type and filtered by status, jobs that failed on our side listed apart, and trend charts of open problems, average response time and health. While a crawl runs, its progress is shown live.
- **Page:** one URL's response time per crawl, its problems, and a diff of each content change.

The dashboard works down to phone width and has a light and a dark theme.

### Command line

Run these from `backend/`:

```powershell
uv run python -m driftwatch crawl http://localhost:8800/   # crawl now and print a report
uv run python -m driftwatch findings 3                     # all findings of crawl 3
uv run python -m driftwatch compare 2                      # site 2: latest crawl against the one before
uv run python -m driftwatch changes 3                      # content diffs found by crawl 3
uv run python -m driftwatch ssl example.com                # days until a certificate expires
uv run python -m driftwatch worker --workers 4             # a long-running worker with the scheduler
```

### REST API

All endpoints are under `/api`.

| method and path | what it does |
|---|---|
| `GET /sites` | all sites, each with its latest crawl, health and new-problem count |
| `POST /sites` | add a site: `{url, name?, interval_hours?, enabled?}` (409 if the URL exists, 422 if it's invalid) |
| `GET /sites/{id}` | one site |
| `PATCH /sites/{id}` | change name, interval or enabled |
| `DELETE /sites/{id}` | delete a site and everything it owns; 204, or 404 |
| `POST /sites/{id}/trigger` | crawl now: 202 if started, 200 if one is already running |
| `GET /sites/{id}/findings?crawl_id=` | findings of the latest (or a given) finished crawl, with their status |
| `GET /sites/{id}/trends` | health and problem counts over past crawls |
| `GET /pages?site_id=&url=` | one page: timings, problems, content changes |
| `GET /crawls/{id}` | a crawl with its progress |
| `GET /crawls/{id}/events` | live progress as Server-Sent Events |
| `GET /crawls/{id}/dead` | dead-lettered jobs of a crawl |

## Configuration

Settings come from environment variables or `.env`, case-insensitive (`backend/driftwatch/config.py`).

| setting | default | meaning |
|---|---|---|
| `DATABASE_URL` | local Postgres on port 5433 | where the queue and results live |
| `DEFAULT_DOMAIN_DELAY` | 1.0 s | minimum time between requests to one domain |
| `MAX_PAGES` | 500 | pages per crawl |
| `MAX_DEPTH` | 10 | link hops from the home page |
| `MAX_QUERY_VARIANTS` | 20 | distinct query strings per path (crawl-trap guard) |
| `FETCH_TIMEOUT_SECONDS` | 15 | per request |
| `MAX_SITE_RETRIES` | 2 | retries of a transient site failure |
| `LEASE_SECONDS` / `HEARTBEAT_SECONDS` | 120 / 15 | how long a claimed job is owned, and how often that is renewed |
| `MAX_INFRA_ATTEMPTS` | 3 | worker crashes before a job is dead-lettered |
| `SCHEDULER_INTERVAL_SECONDS` | 30 | how often due sites are checked |
| `KEEP_LAST_N_CRAWLS_PER_SITE` | 10 | finished crawls kept per site (at least 2) |
| `USER_AGENT` | `Driftwatch/0.1 (…)` | sent with every request |

Compose also reads `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB` from `.env` (see `.env.example`).

## Developing and testing

**Backend** (Python 3.12 via [uv](https://docs.astral.sh/uv/)):

```powershell
docker compose up -d db
cd backend
uv sync --python 3.12
uv run alembic upgrade head
uv run pytest
```

The tests create their own database (`driftwatch_test`) and never touch your data. They need Postgres running, start the fixture site themselves, and take about 5 minutes.

**Frontend** (React, TypeScript, Vite, Tailwind):

```powershell
cd frontend
npm install
npm run dev        # http://localhost:5173, proxies /api to localhost:8000
npm test           # Vitest
npm run build      # typecheck and production build
```

**Fixture site,** to crawl by hand (run from the repository root):

```powershell
uv run --project backend python -m fixture_site --port 8800
```

**Benchmark** (from `backend/`):

```powershell
uv run python -m bench.run --pages 1000
```

## Project layout

```text
backend/
  driftwatch/
    queue/       the Postgres queue: claim, lease and heartbeat, reaper, completion, pruning
    crawl/       fetcher, robots.txt, politeness, URL normalization, parser, traps, the worker
    analysis/    findings, SEO, slowness, content changes, SSL, comparison, health score
    api/         FastAPI routes, request schemas, SSE progress
    scheduler.py add, delete and schedule sites
    models.py    tables; migrations are in backend/alembic/
    demos/       runnable concurrency demos
  bench/         the benchmark
  tests/         pytest, against a real Postgres
fixture_site/    the test site with planted problems, and its manifest
frontend/        React dashboard, served by nginx in Compose
docs/
  DESIGN.md             every decision, with alternatives and trade-offs (D0 to D31)
  concurrency-notes.md  the concurrency model from first principles
```

**Stack:** Python 3.12, asyncio, httpx, selectolax, SQLAlchemy 2 (async) with asyncpg, Alembic, FastAPI, Postgres 16; React 19, TypeScript, Vite and Tailwind v4, with hand-drawn SVG charts; Docker Compose and nginx.

## Design decisions, by question

| question | where |
|---|---|
| Why a Postgres queue and not Redis or Celery? | D1 |
| How do two workers never take the same job? How is the per-domain rate limit enforced across processes? | D3, D12 |
| What happens when a worker crashes mid-fetch? When it hangs? | D5, D6, `docs/concurrency-notes.md` |
| How do you know a crawl is finished when workers come and go? | D7 |
| How do you test a crawler without depending on real websites? | D8 |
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
| How is a local tool kept local? | D31 |
| What doesn't it do? | D28 |

## Known limitations

- **No JavaScript rendering.** Pages are parsed as served, so content built by client-side scripts is invisible.
- **One Postgres.** It is the coordination point by design, which also makes it the single point of failure and the throughput ceiling.
- **One request at a time per domain.** Intended: politeness comes first.
- **No login.** Local use only.
- **Live progress polls the database.** Fine for one user.
- **Pruning is by crawl count, not disk size.**
- **A gradual slowdown never alerts,** because the baseline drifts with it.

The full list, with reasons, is in D28.
