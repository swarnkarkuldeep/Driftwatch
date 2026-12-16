# Driftwatch design decisions

Each entry records what we chose, what else we considered, and why. Entries are
numbered so the README and the interview-prep index can point at them. Spec:
`docs/superpowers/specs/2026-10-23-driftwatch-design.md`.

Entry template:

    ## Dn. Title
    **Decision:** what we chose.
    **Alternatives:** what else we weighed.
    **Why:** the reasons, in order of weight.
    **Trade-offs:** what this costs us and when it would stop being right.

## D0. Tooling and test setup (Phase 0)

**Decision:** Python 3.12 managed by `uv` (virtualenv in `backend/.venv`); Postgres 16 in Docker Compose, exposed on host port 5433; tests run on the host against a separate `driftwatch_test` database that is dropped and recreated once per test session and truncated per DB test; pytest-asyncio runs the whole session on one event loop (`asyncio_default_*_loop_scope = session`).

**Alternatives:** testcontainers (a throwaway Postgres per run); SQLite for tests; one event loop per test.

**Why:**
- The queue relies on Postgres-only behaviour (`FOR UPDATE SKIP LOCKED`, `ON CONFLICT`, row locks), so tests must run on real Postgres. SQLite would pass tests that prove nothing.
- Reusing the compose `db` service means no extra tooling and the same Postgres you run the app on.
- An async engine owns a connection pool, and pooled connections are bound to the event loop that created them. With a loop per test the shared pool would be used from a loop that no longer exists; one session-wide loop avoids that.
- Port 5433 avoids colliding with a Postgres already installed on the host.

**Trade-offs:** tests need `docker compose up -d db` first. Tests share one loop, so a test that leaks a background task can affect the next one (we'll watch for this; see D11 once written).

**Lease rule is enforced in code, not just documented:** `Settings` refuses `lease_seconds < 2 * max_fetch_budget_seconds` and `heartbeat_seconds >= lease_seconds / 2`. Full rationale in D5.

## D1. The queue is a Postgres table, not Redis or Celery (Phase 1)

**Decision:** jobs live in the `jobs` table; workers claim them with `SELECT ... FOR UPDATE SKIP LOCKED`.

**Alternatives:** Redis lists or streams; Celery (with Redis or RabbitMQ as broker); an in-process `asyncio.Queue`.

**Why:**
- The queue state must be *consistent with the crawl data*. Marking a job done and enqueuing the links it found is one Postgres transaction (D4, D7). With an external broker that becomes two systems that can disagree after a crash, and you would need idempotency tricks to repair it.
- Dedup, fairness, per-domain rate limiting and crawl-completion are all queries over the same rows. In Redis each would be extra data structures kept in step by hand.
- One fewer moving part in `docker compose up`, and the queue is inspectable with plain SQL.
- `SKIP LOCKED` (Postgres 9.5+) exists precisely for this pattern: concurrent consumers each take a different unlocked row without waiting on each other.

**Trade-offs:** a Postgres queue tops out at thousands of claims per second, not hundreds of thousands. A crawler is bounded by the network and politeness delays, not by the queue, so this is far below the ceiling (Phase 11 measures it). Polling, not push: idle workers poll every ~50 ms.

## D2. One job is one URL fetch (Phase 1)

**Decision:** a row in `jobs` is one URL in one crawl, not one whole site crawl.

**Alternatives:** one job per crawl, with the crawler as a long async loop inside it.

**Why:** a dead worker loses at most one page, not a half-finished crawl; fairness between sites is a claim-time choice (D3); the queue *is* the crawl's state, so a crawl is resumable by construction.

**Trade-offs:** many more rows and claims, and completion has to be detected explicitly (D7).

## D3. Claiming a job: reserve a domain slot, then take a job (Phase 1)

**Decision:** `claim_job` runs two statements in one transaction.
1. Reserve a slot: `UPDATE domains SET next_allowed_fetch_at = clock_timestamp() + delay` on the due domain that has waited longest, found with `FOR UPDATE SKIP LOCKED` and restricted to domains that have a due pending job.
2. Claim one pending job of that domain, shallowest first (`ORDER BY depth, id`), again `FOR UPDATE SKIP LOCKED`.
If step 2 finds nothing, roll back so the slot is not spent.

**Alternatives:** an in-process token bucket per domain (breaks with more than one worker process); Postgres advisory locks (give "one request in flight", not "N per second"); Redis (excluded, D1).

**Why it is correct:**
- The row lock plus the `next_allowed_fetch_at <= clock_timestamp()` test is a compare-and-swap. Two workers cannot reserve the same slot.
- Ordering by oldest `next_allowed_fetch_at` makes domains take turns, so a 10,000-page site cannot starve a 20-page site (`test_fairness_small_site_not_starved`).
- `clock_timestamp()`, not `now()`: in Postgres `now()` is the time the *transaction started*, which can be stale by the time we act and would make the limiter slightly loose.
- Only the database clock is used, so worker clock skew cannot matter.

**Things to know:**
- `claim_job` returning `None` means "nothing claimable *right now*", not "queue empty": domains other workers have locked are skipped, and domains inside their delay are not due. Callers sleep and retry; completion is decided separately (D7).
- The slot is reserved at claim time, so it spaces *claims*; the HTTP request goes out a few milliseconds later, with a little jitter. The rate-limit test therefore allows a small tolerance.
- A worker that crashes right after reserving wastes one slot. Harmless.
- Batching more than one job per claim only makes sense across different domains; several jobs from one domain would defeat the limit. Default batch size is 1 (Phase 11 benchmarks larger).

## D4. Deduplication is a unique constraint (Phase 1)

**Decision:** `UNIQUE (crawl_id, normalized_url)` plus `INSERT ... ON CONFLICT DO NOTHING`; the `jobs` table is also the dedup set.

**Alternatives:** an in-memory `seen` set per worker; a separate Redis set; check-then-insert.

**Why:** check-then-insert races, and an in-memory set is per-process, so two workers would both crawl the same page. The unique index is checked atomically: if two transactions insert the same URL at once, the second blocks on the first's uncommitted index entry, then hits the conflict and `DO NOTHING` yields zero rows (`test_concurrent_enqueue_same_url_one_row`: 50 concurrent inserts, one row).

**Trade-offs:** the unique index grows with the crawl. Redirect targets must go through the same insert (Phase 5).

## D5. Leases, heartbeats and fencing (Phase 1)

**Decision:** a claimed job has `lease_expires_at`. The worker extends it every `heartbeat_seconds`. If the worker dies the lease runs out and the reaper (one `UPDATE ... SKIP LOCKED` statement, run by every worker process) puts the job back to `pending` and increments `infra_attempts`. Every worker operation (`heartbeat`, `complete_job`, `reschedule_job`) is conditional on `status = 'running' AND worker_id = me`.

**What happens if two workers grab the same job?** They cannot: `SKIP LOCKED` hands each locked row to exactly one transaction. And if a worker *stalls* (not dies) past its lease and the job is given to a second worker, the first, when it wakes, has its `complete_job` refused because `worker_id` no longer matches (`test_zombie_cannot_complete_requeued_job`). That conditional update is called **fencing**.

**What if a worker dies mid-crawl?** It stops heartbeating, the lease expires, the reaper requeues the job, another worker finishes it. Because one job is one URL (D2), at most one page of work is lost. See `python -m driftwatch.demos.queue_demo --kill-after 3`.

**The lease rule:** `lease_seconds` must be comfortably longer than the longest a healthy fetch can take, including every retry and backoff. Otherwise a slow-but-alive worker looks dead, its job is handed out twice, and fencing has to clean up. `Settings` enforces `lease_seconds >= 2 x max_fetch_budget_seconds` and `heartbeat_seconds < lease_seconds / 2` (defaults: 120 s, 15 s, budget 48 s). The heartbeat is a safety margin on top: it keeps long-but-healthy jobs alive; the rule keeps a *stuck* heartbeat from causing double work.

**Alternatives:** no leases, mark jobs "running" forever (a crash loses the job); a worker registry with liveness pings (more state to keep consistent than one timestamp per job).

**Trade-offs:** recovery takes up to `lease_seconds` after a crash. Work done by a stalled worker after it lost the lease is wasted (but never applied).

## D6. Dead-letter for jobs that keep killing workers (Phase 1)

**Decision:** `infra_attempts` counts lease expiries only. When it reaches `max_infra_attempts` (default 3) the reaper sets the job to `dead` instead of `pending`. `dead` is terminal for crawl completion and is reported separately from site findings.

**Why:** a URL that crashes the worker (a parser bug, memory blowup) would otherwise loop forever, taking a worker with it each time. Keeping infrastructure attempts apart from *site* attempts (`site_attempts`, for timeouts/5xx retries) means a flaky site never gets dead-lettered and a crashing URL is never reported as a broken link.

## D7. Detecting that a crawl is finished (Phase 1)

**Decision:** a crawl is finished when it has at least one job and no job is `pending` or `running`. Workers check opportunistically after completing a job; a periodic sweep (`finalize_idle_crawls`) is the backstop. Finalizing is a conditional `UPDATE ... WHERE status = 'running'`, so only one caller wins.

**Why it is safe:**
- The condition is *stable*: only a running job can create new jobs, and `complete_job` enqueues a job's children in the same transaction that marks it done, so there is never a moment where the parent is done but its children are not yet visible.
- Hence "no open jobs" is never a false positive. The only race (two workers finish the last two jobs at once; each still sees the other as running) causes a *missed* detection, which the sweep fixes.
- The "at least one job" clause matters: an empty crawl trivially has no open jobs and would otherwise be finished the instant it is created, before its seed job exists (`test_crawl_with_no_jobs_is_not_finalized`).

**Alternatives rejected:** a `pending_count` on the crawl row (a hot row that every job updates, and it drifts after crashes); locking the crawl row on every completion (correct but serializes all completions of a crawl).

**Terminal job states:** `done`, `failed` (the site failed: a finding), `dead` (D6), `skipped` (robots.txt or the page cap).

## D8. Fixture-driven testing: the expected manifest is the oracle (Phase 2)

**Decision:** a small Starlette site in the repo (`fixture_site/`) with deliberately planted problems, plus `fixture_site/expected.py`, which lists every one of them (`EXPECTED`, also served at `/__expected`). Crawler tests in later phases crawl the fixture and compare what Driftwatch reports against the manifest: nothing missing, nothing extra. Every route with a planted problem is tagged with its manifest categories where it is registered, and a test checks the tags and the manifest name the same routes, category by category, in both directions.

**Alternatives:** testing against real websites; mocking HTTP responses per test (respx-style); hand-written expected values inside each test.

**Why:**
- Real sites change, rate-limit and go down, so tests against them are neither repeatable nor exact. "We found 7 broken links" means nothing unless you know there are exactly 7.
- Mocked responses test the parser against what we *think* HTTP looks like. The fixture is a real server on a real socket, so redirects, `Retry-After`, chunked bodies with no `Content-Length`, Latin-1 bytes and slow responses all go through the real client stack.
- One manifest instead of expectations scattered across tests: when a problem is added, the tag-versus-manifest test fails until it is documented, so the oracle cannot silently go stale.
- Every page *not* in the manifest is clean by construction (unique title and description, an h1, alt text), so "no extra findings" is a real assertion, not wishful thinking.

**How it is controlled:**
- State (request counters for `/flaky` and `/ratelimited`, applied mutations, the arrival log) lives in one object per app. Tests reset it before each test, so the session-wide server does not leak state between tests.
- `POST /__mutate?fix=<key>` changes the site between two crawls (fix a broken link, change `/changing`), for comparison and change-detection tests. Control endpoints that change state are POST-only, so a crawler following links can never trigger them.
- `/__stats` records each request's arrival time per Host, with the server's monotonic clock, so a test can check request spacing from the *server's* side, independent of what the crawler believes it did.
- A second instance on another port plays the external site (another port means another site, since scope is `host:port`).

**Trade-offs:** the fixture only contains the problems we thought of, so passing it proves the crawler handles *those* cases, not the whole web. The manifest has to be kept in step with the site by hand (the tag test catches a missing entry, not a wrong detail such as a hop count; per-route tests cover those). Slowness is not in the manifest: it is judged against a page's own history (Phase 7), which `/slow?ms=N` lets tests construct.
