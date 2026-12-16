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
- Batching more than one job per claim only makes sense across different domains; several jobs from one domain would defeat the limit. Claims are one job at a time; batching was not built, because on one domain it would not raise throughput (the slot is the limit) and across domains the claim is not the bottleneck (D27).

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

## D9. URL normalization rules (Phase 3)

**Decision:** every URL goes through `normalize_url` before it is deduplicated, admitted or fetched. The normalized string is the dedup key (D4), so these rules define "the same page". The parametrized cases in `tests/crawl/test_normalize.py` are the executable version of this list.

| Rule | Why |
|---|---|
| Lower-case scheme and host; path left alone | Hosts are case-insensitive (DNS); paths are case-sensitive on most servers, so `/A` and `/a` may differ. |
| Drop the port if it is the scheme's default (80, 443) | `http://e.com:80/` and `http://e.com/` are the same request. |
| Drop the fragment | Browsers never send `#...` to the server; `/a#x` and `/a#y` are one fetch. |
| Sort query pairs by key, keeping the order of repeated keys | `?b=2&a=1` and `?a=1&b=2` are the same to nearly every server. Repeated keys (`?a=2&a=1`) may be read as an ordered list, so their order is kept (stable sort). |
| Strip `utm_*`, `gclid`, `fbclid` (any case) | Tracking tags change the URL, not the page. Without this, every newsletter link is a "new" page. |
| Drop empty pairs (`&&`), and `?` with nothing after it | They carry no information. Empty values (`?a=`) are kept: `a` present but empty can differ from `a` absent. |
| Remove a trailing slash, except on `/` | See trade-off below. |
| Resolve `.` and `..` segments | `/a/./b/../c` is `/a/c` to every server. |
| Canonical percent-encoding: decode unreserved (`%7E` → `~`), upper-case other escapes (`%2f` → `%2F`), encode unsafe characters as UTF-8 (`é` → `%C3%A9`) | RFC 3986 says these spellings are equivalent. Reserved escapes stay encoded because `/a%2Fb` (one segment) and `/a/b` (two) are different paths. |
| Reject anything not http(s) (`mailto:`, `tel:`, `javascript:`, `data:`, `ftp:`), URLs with credentials, unparseable URLs | Nothing to fetch, or (credentials) nothing we should ever store or send. |

Every rule is idempotent: `normalize(normalize(u)) == normalize(u)` is tested over all cases, so a URL stored in the database normalizes to itself.

**The trailing-slash trade-off:** strictly, `/about/` and `/about` are different URLs, and a server may serve different pages. In practice almost every site serves the same page or redirects one to the other. Treating them as one avoids fetching (and reporting findings on) every page twice. The cost: on the rare site where they differ, we only check one of them. Because redirects go through the same normalization (Phase 5), a site that redirects `/about` → `/about/` maps to one job, not a redirect loop.

**Alternatives:** a library (`url-normalize`, `w3lib`), or fewer rules. A library hides the decisions we need to defend in an interview; fewer rules mean duplicate fetches. We do not lower-case paths, remove `index.html` or `www.`, or decode `+` in queries: each can change which resource is served.

## D10. Crawl-trap protection, and why the counts come from the database (Phase 3)

**Decision:** before a discovered URL is enqueued, `admit()` checks it against five limits. Three only need the URL (`check_static`): depth > `max_depth` (10 hops), length > `max_url_length` (2000), or any path segment appearing 3+ times (`a/b/a/b/a/b`). Two need to know what the crawl already holds, and are counted in the `jobs` table: more than `max_query_variants` (20) distinct query strings on one path, or the crawl reaching `max_pages` (500) jobs. Hitting the page cap sets `crawls.capped = true`.

**Why each rule:** a trap is a site that generates URLs forever. Each rule bounds one way of doing that: a calendar's "next month" link grows depth (`test_calendar_trap_stopped_by_depth`: exactly 11 rows, not infinity); relative links on a misconfigured page grow repeating paths; faceted search grows query combinations; anything else is caught by the page cap. `capped` matters later: a capped crawl did not see the whole site, so comparison must not call unreached pages "fixed" (spec 5.9).

**Why the database, not memory:** several worker processes add jobs to the same crawl. A per-process counter sees only its own inserts and would let N workers each add 500 pages. The jobs table already holds every URL of the crawl (it is the dedup set, D4), so one aggregate query over it answers all three questions: how many jobs, how many query variants of this path, and is this URL already queued. A URL already queued is admitted, because it is a duplicate that `ON CONFLICT DO NOTHING` absorbs, not a new page. Counting it against the cap would wrongly mark the crawl capped.

**Trade-off (soft caps):** admission reads counts, then the caller inserts. Two workers completing pages at the same moment can both read 499 and both insert, so a crawl can end slightly over 500. It is bounded: by about one page's links per concurrent worker. Making it exact would need every enqueue to lock the crawl row, which serializes all completions of a crawl (the same reason D7 rejects a counter on the crawl row). These caps protect us from infinity, not from 503, so soft is the right price. Inside one transaction the counts do include its own earlier uncommitted inserts, so one page with 1,000 links cannot blow through the cap on its own.

**Alternatives:** a Bloom filter or in-memory set per crawl (per-process, lost on crash); pattern-matching known traps like calendars (fragile, and every site's calendar looks different).

## D11. Concurrency model: worker loops, one shared client, a semaphore, timeouts everywhere (Phase 4)

**Decision:** one worker process runs N asyncio worker loops (claim, fetch, complete). They share one `httpx.AsyncClient` (one connection pool), and a semaphore caps how many HTTP requests are in flight at once. Every network wait has a timeout: httpx's per-operation timeout, plus an `asyncio.timeout` deadline around each whole fetch attempt (`fetch(..., deadline_seconds=...)`). Groups of concurrent work use `bounded_gather` (a semaphore plus `asyncio.TaskGroup`), never bare `gather`. Scaling out means more worker *processes*; the database coordinates them (D1-D7).

**Alternatives:** threads (`ThreadPoolExecutor` with `requests`); one process per request; plain `asyncio.gather` with no limit.

**Why:**
- A crawler spends nearly all its time waiting on the network. One event loop can keep hundreds of requests waiting at once for the memory of a few hundred coroutine frames; a thread per request costs a stack (~1 MB reserved by default on Windows) and OS scheduling.
- With asyncio, switches happen only at `await`, so code between awaits cannot be interrupted by another task in the same process. Threads can be preempted anywhere, so shared counters and caches need locks.
- **One shared client** reuses TCP and TLS connections (keep-alive). A client per request pays a new handshake every time; a client that is never closed leaks a socket every time (`python -m driftwatch.demos.leak_demo`: 20 requests, 20 open sockets).
- **The semaphore** bounds the load we put on our own machine (sockets, memory) independently of how many jobs are claimable. Politeness toward the *site* is a separate mechanism (D3, D12).
- **Two layers of timeout:** httpx's timeout is per socket operation, so a server trickling a byte every few seconds never trips it. The lease rule (D5) assumes one attempt takes at most `fetch_timeout_seconds`, so the whole attempt gets an `asyncio.timeout` deadline. A wait with no timeout is a hang waiting to happen (`python -m driftwatch.demos.hang_demo`).
- **`bounded_gather` instead of `gather`:** if one task in a plain `gather` fails, the others keep running in the background, still holding connections, with nobody waiting for them. `TaskGroup` cancels the siblings and waits for them, so no orphan tasks are left behind.

**Trade-offs:** CPU-heavy work (parsing a big page) blocks the loop and every other task in it, heartbeats included. Pages are capped at 5 MB and parsed with a fast C parser (selectolax); if parsing ever shows up as slow, it moves to `asyncio.to_thread`. A single loop uses one CPU core; more cores means more worker processes.

## D12. Politeness: robots.txt, Crawl-delay, back-off, slow-response back-off, honest User-Agent (Phase 4)

**Decision:** all of it is stored in the `domains` row, and every change is a single SQL `UPDATE`:
- **robots.txt** is parsed by our own RFC 9309 parser (longest match wins, Allow wins ties, `*` and `$` wildcards; our product token's group replaces `*`). It is cached in the domain row for 24 h, so the first job on a domain fetches it and every worker in every process uses the cache.
- **What a robots.txt failure means** reuses the page policy (`classify`, D13): a 4xx (usually 404) or a permanent failure (DNS, refused, TLS) means "no rules" and is cached; a transient one (5xx, timeout, 429) raises `RobotsUnavailable` so the job is re-queued. After `max_site_retries` failures (counted in the row, shared by all workers) we proceed as allowed rather than stall forever.
- **Delay:** base = max(robots.txt `Crawl-delay`, our configured floor), capped at 300 s. A 429/503, or a response more than 3x the domain's own average response time (an exponentially weighted moving average, judged only after 5 samples), doubles the delay (at least 1 s, at most 300 s) and pushes the next slot out. Each healthy response halves it, never below the base.
- **User-Agent:** `Driftwatch/0.1 (website monitor; student project)`, configurable, matched against robots.txt groups by its product token.

**Alternatives:** `urllib.robotparser`; a fixed delay; an in-memory token bucket per domain; ignoring slowness.

**Why:**
- `urllib.robotparser` applies the first matching rule, so `Disallow: /shop/` followed by `Allow: /shop/public/` blocks the public pages that Google would crawl. Our parser is ~60 lines and every rule is tested.
- Single-statement updates (`delay = least(delay * 2, cap)`) are atomic in Postgres: two workers backing off the same domain at once both apply, and every process sees the new delay at its next claim. An in-memory bucket would be per-process (D3).
- A slow response is the earliest sign a server is struggling, often before it starts returning 503. Comparing against the domain's own average, not a fixed threshold, works for fast and slow sites alike.
- Halving back toward the base (instead of jumping straight back) avoids hammering a server that has only just recovered.

**Every request takes a slot (added in Phase 5).** A claim reserves a slot for a job's *first* request. A job can send more: an in-job retry, a redirect hop, the GET after a failed HEAD. Each of those calls `wait_for_slot`, which reserves the domain's next slot (possibly in the future) with one atomic `UPDATE` and sleeps until it starts. A robots.txt fetch uses the job's own slot, so the job is then released back to the queue (`release_job`, no attempt counted) and the next slot is pushed a full delay out. Without this, the server saw requests 16 ms apart at a 300 ms delay; `tests/crawl/test_rate_limit_across_workers.py` measures the gaps on the server's side.

**What it guarantees, exactly:** no two slot *reservations* for a domain are closer than its delay (database clock). A request goes out some time after its slot starts: a database round trip, plus however long its event loop is busy. Call that lag L. Then any k consecutive requests span at least k x delay - L. **The lateness never accumulates:** a late request shortens the gap after it and lengthens the gap before it, and the next slot is still a full delay after the last reservation. So while stalls stay under one delay, no delay-long window ever holds three requests. A single gap can be short only if a request stalled. In tests (fixture server in the same process, sharing the GIL) we measured loop stalls of 20-100 ms, and once a gap of 16 ms after a long stall under the full suite. `assert_spaced` in the rate-limit tests checks exactly this guarantee. A strict per-gap guarantee would need a check at send time ("if my slot started more than X ago, give it up and reserve a new one"), and even that leaves the gap between the check and the bytes leaving. A token bucket of size 1 has the same one-request bunching.

**Trade-offs:** after a client stall, the server can see two requests closer than the delay (once, not repeatedly). A robots.txt fetch costs one extra claim per domain per 24 h. A redirect to *another* host waits on the original domain's slot, not the target's. A robots.txt change takes up to 24 h to apply. Patterns are matched against the normalized URL, so a pattern written with different percent-encoding may not match. We do not read `Retry-After` yet; the doubling usually exceeds it.

## D13. Failure taxonomy: site failures versus infrastructure failures (Phase 4)

**Decision:** `fetch` never raises for anything the site does; it returns a `FetchResult` with a `FetchError` (`dns`, `refused`, `ssl`, `timeout`, `network`, `too_many_redirects`, `redirect_loop`, `too_large`) or a status code. `classify` maps that to one of four actions with a short, table-driven policy (`tests/crawl/test_classify.py` is the table):

| Result | Action |
|---|---|
| 2xx (or `too_large` with its 200, or an unfollowable 3xx) | `ok`: outcome `ok`, or `intermittent` if an in-job retry came first |
| 404, 410, any other 4xx, 5xx other than below; `dns`, `refused`, `ssl`, `redirect_loop`, `too_many_redirects` | `record_broken` at once (definitive: asking again will not change it) |
| `timeout`, `network`, 500, 502, 504 | `retry` in this job with exponential backoff, up to `max_site_retries` (2), then `record_broken` |
| 429, 503 | `polite_backoff`: slow the domain (D12) and re-queue the job, up to `max_site_retries` re-queues, then `record_broken` |

**Two counters, on purpose:** in-job retries (`retries_done`) and polite re-queues (`backoffs_done`, the job's `site_attempts`) are counted separately. Success after a real failure is **intermittent**, because the page did fail. Success after a 429 is plain **ok**, because being rate-limited is the site's policy, not a fault in the page (the fixture's `/ratelimited` must produce no finding). The plan's single counter would have mixed the two, since `reschedule_job` increments `site_attempts`.

**Infrastructure failures are not here:** a worker that dies or stalls is handled by leases and the reaper (D5, D6), counted in `infra_attempts`. A flaky site can never be dead-lettered, and a URL that crashes workers is never reported as a broken link.

**Why `network` was added:** "connected, then the connection broke" (a reset, a malformed response) is transient, unlike "could not connect at all". The plan's enum had no place for it. Any connect failure that is not DNS or TLS maps to `refused`: from the outside, "refused" and "unreachable" look the same, and both are definitive.

## D14. The worker loop: claim, process with a heartbeat, record atomically (Phase 5)

**Decision:** a worker process (`python -m driftwatch worker`) runs N claim loops and one maintenance task in one `asyncio.TaskGroup`:

```
claim loop:   claim_job -> execute_job -> repeat   (sleep 100 ms when nothing is claimable)
execute_job:  task 1: process_job   (robots -> fetch with retries -> parse -> record)
              task 2: heartbeat     (extend the lease; if it was lost, cancel task 1)
maintenance:  every min(heartbeat, 5 s): reap expired leases, finish idle crawls
```

Recording a page is one transaction: `complete_job` (fenced on `worker_id`), the `PageResult` row(s), admission (D10) and insertion of every discovered link, and the domain's response-time update. Only then is the crawl checked for completion (D7).

**Why each part:**
- **Each loop has its own worker id** (`A-0`, `A-1`, ...). Fencing (D5) compares worker ids; if two loops of one process shared one, a stalled loop could complete the job its sibling re-claimed after the reaper requeued it.
- **The heartbeat cancels the work when the lease is lost.** A false heartbeat means the reaper has given the job away; finishing it is wasted work that fencing would refuse anyway (`test_lost_lease_cancels_fetch`: a 1.8 s fetch abandoned after 0.6 s, nothing written). The `finally` always stops the heartbeat, so it never outlives its job (Part 2's "who stops this task?").
- **Everything recorded in one transaction** keeps D7's guarantee: a job is never `done` while its children are invisible, and a fenced-out worker writes neither children nor results.
- **One bad URL never stops the worker.** An exception in a job is logged and the job left `running`; its lease expires, the reaper requeues it, and after three expiries it is `dead` (D6; `test_poison_url_goes_dead`). This also covers database errors such as a deadlock.
- **No transaction is held across the network.** Each step opens a short session; fetching and parsing happen between transactions, so a slow site never holds a database connection or a row lock.

**Two locking lessons the tests taught us:**
- *Deadlock:* inserting a job takes a `FOR KEY SHARE` lock on its domain row (the foreign-key check). The response-time update then locked the row `FOR UPDATE`, which conflicts with `KEY SHARE`, so two workers finishing pages of one domain waited on each other. `FOR NO KEY UPDATE` (what a plain `UPDATE` of non-key columns takes) does not conflict with `KEY SHARE`. Links are also inserted grouped by host in sorted order, so concurrent transactions lock domain rows in the same order.
- *Lock contention:* existing domain rows are looked up with a plain `SELECT` and only upserted when new, because the upsert locks the row until commit, and claims skip locked domain rows.

**Proof:** `tests/test_crash_recovery.py` kills a real worker process (`Popen.kill()`) while it holds a slow job; another worker reaps its jobs after the lease and finishes the crawl, with exactly one `PageResult` per job. `python -m driftwatch.demos.crash_demo` shows the job table before and after.

**Alternatives:** a thread per job; one long transaction per job (holds a connection for the whole fetch); a process-wide worker id (breaks fencing between loops).

**Trade-offs:** each loop polls when idle (100 ms); with many idle workers that is many small queries (LISTEN/NOTIFY could replace polling). The heartbeat opens a session every few seconds per running job. The database pool (10 + 10 overflow) caps useful concurrency per process at about 15 loops.

## D15. Redirects and the crawl's internal host set (Phase 5)

**Decision:** a crawl's own site is a set of netlocs (`host:port`) stored on the crawl row (`crawls.internal_netlocs`). It starts with the seed's netloc. If the *seed* redirects to another netloc (apex to www, http to https on another port), that netloc is added, in the same transaction that completes the seed job, before any of its links are classified. Only the seed can extend the set.

Within one job, redirects are followed by hand (D13; chains over 2 hops and loops are findings). Where the page content goes:
- No redirect: to the job's own `PageResult`.
- Redirect to an internal URL **new to the crawl**: the target is inserted as a job created already `done`, with its own `PageResult` holding the content and links; the source's result keeps the status and the chain. The target is then never fetched again (spec 5.3), and its SEO findings belong to the URL that really has them.
- Redirect to an internal URL the crawl **already has**: its own job records it; the source keeps only status and chain, and nothing is parsed twice.
- Redirect to an external URL: status and chain only; external content is never parsed.

**Why:** a moved site (`example.com` -> `www.example.com`) would otherwise crawl one page and call every other link external. Storing the set on the crawl row, not in memory, means every worker in every process classifies links the same way. Inserting redirect targets through the same unique constraint (D4) means "first discovery wins" holds for redirects too.

**Trade-offs:** a target is only known by following the chain, so a page linked directly *and* reached by redirects is requested once per path to it (the fixture's `/ok`: 3 times). Only the seed's redirect extends the set: a site that links to its own www host from deep pages treats it as external. Redirect targets skip admission (they were already fetched), so they can push a crawl a little past `max_pages`.

## D16. External links: checked once, HEAD then GET, never parsed (Phase 5)

**Decision:** a link to a netloc outside the crawl's set becomes a job of kind `external` at its parent's depth (a link check is a leaf, so `max_depth` should not hide it). The dedup constraint (D4) makes it one check per crawl however many pages link to it. The check sends HEAD; if HEAD returns an error status it retries once with GET, without reading the body (`skip_body`). robots.txt is not consulted, but the domain rate limit and our User-Agent still apply, and the GET takes its own slot.

**Why:**
- HEAD gets the status without downloading the page. Many servers answer HEAD wrongly (405, 404, 403) for pages that work in a browser, so an error from HEAD alone would be a false "broken link". GET confirms (`test_external_links_checked_once_head_then_get`: `/ok` gets one HEAD; `/missing-page` gets HEAD then GET).
- robots.txt governs crawling. A link check fetches one URL a page of ours points at, the way a browser following the link would, and never follows anything from it (spec 10a item 3).
- Never parsing external pages keeps the crawl inside the site and makes its size predictable.

**Trade-offs:** a server that rejects both HEAD and plain GET from non-browsers (bot protection) is reported broken. That is a known limitation of every link checker. The finding says what we saw (403, 429), so a person can judge.

## D17. Findings: what a finding is, where it is reported, and its identity (Phase 6)

**Decision:** a finding is a row `(crawl_id, page_url, type, detail_key, detail)`. Its identity is `(page_url, type, detail_key)` (spec 5.9): the same three values in two crawls are the same problem, so Phase 8 can call it new, ongoing or fixed. `detail` (status, chain, the other pages of a duplicate group) is for display and is not part of the identity.

| type | reported on (`page_url`) | `detail_key` |
|---|---|---|
| `broken_link` (4xx/5xx, DNS, refused, TLS) | each page that links to the URL | the broken URL |
| `timeout` (still timing out after retries) | each page that links to the URL | the URL |
| `redirect_chain_too_long` (> 2 hops, or we gave up at 5) | the URL that starts the chain | "" |
| `redirect_loop` | the URL whose chain repeats | "" |
| `intermittent` (failed, then worked on a retry) | the page | "" |
| `missing_title`, `missing_meta_description`, `missing_h1`, `noindex` | the page | "" |
| `image_without_alt` | the page | the image URL |
| `duplicate_title`, `duplicate_meta_description` | every page in the group | the shared text |
| `broken_canonical` | the page | the canonical URL |

**Why these choices:**
- **A broken link belongs to the page that contains it.** The page is what the site owner edits to fix it. Two pages linking to one dead URL are two fixes, so two findings. The seed is the exception: nothing links to it, so it is reported on itself. A broken URL that nobody links to (a canonical or redirect target) is reported where it is used (`broken_canonical`, or the redirect source's own broken link), never twice.
- **`timeout` and `intermittent` are separate types**, not flavours of broken: a page that works on the third try is a different problem from a dead one, and a different problem from "slow" (spec 5.6). A redirect loop is not also reported as a broken link.
- **SEO checks run only on parsed 2xx pages.** The fetcher also reads error pages' HTML, but a 404 page's missing description is not worth fixing. Several `<h1>`s are not a finding (HTML5 allows them). `noindex` comes from `<meta name="robots">` only; the `X-Robots-Tag` header is not stored yet.
- **Canonical URLs are crawled.** A page's canonical is enqueued like a link, because "your canonical points at a 404" can only be known if we fetch it.
- **Findings are recorded in the transaction that finishes the crawl** (the worker's opportunistic finalizer and the sweeper both do it). A crash rolls back both, so there is never a finished crawl without findings. Recording is idempotent (`ON CONFLICT DO NOTHING` on the identity), so calling it again is harmless.
- **The identity is hashed.** `identity = md5(type, page_url, detail_key)` is a stored generated column with `UNIQUE (crawl_id, identity)`. A title or URL can be longer than a btree entry allows (~2.7 kB). A newline separates the parts so different splits cannot collide. Postgres computes the hash itself, so the application can never write one inconsistent with the row.
- **Dead jobs are not findings.** A URL that crashed our workers three times tells us about our code, not the site. `dead_jobs()` lists them separately.

**Alternatives:** findings computed on read (no table: every comparison would redo every crawl's analysis); a finding per broken URL instead of per linking page (hides how many pages need fixing); a natural-key unique index on the three text columns (breaks on long titles).

**Trade-offs:** finding broken links uses `links ? url` on JSONB, which no index serves: fine at hundreds of pages, the first query to change at many thousands (a `page_links` table). A title change on a duplicate group makes it a new finding (the text is in the identity). Two titles that differ only in letter case are not treated as duplicates.

## D18. Slowness: each page against its own history, with median and MAD (Phase 7)

**Decision:** a page is slow when its response time is above

```
threshold = max(median + 3 x spread, median + 200 ms)
spread    = max(1.4826 x MAD, 10% of median)
```

computed over that page's last 20 healthy results (2xx, outcome `ok`) from earlier crawls of the same site. With fewer than 5 past results there is no judgement at all. A slow page gets a `slow_page` finding whose detail says the time, the median, the threshold and how many samples it rests on.

**Why each part:**
- **Its own history, not a global threshold.** A search page that always takes 1.2 s is not slow at 1.3 s; a static page that always takes 80 ms is slow at 900 ms.
- **Median and MAD instead of mean and standard deviation.** One past 5 s outage would drag the mean up and blow up the standard deviation, so a real 4x slowdown later would pass unnoticed (`test_one_past_outlier_does_not_shift_baseline`). The median ignores a minority of outliers; MAD is the median of the distances from it.
- **1.4826 x MAD** estimates the standard deviation for normal data, so "3 x spread" reads like the familiar three-sigma rule.
- **10% floor:** identical history has MAD 0, and any jitter would alert.
- **200 ms floor:** 10 ms to 40 ms is 4x slower and nobody notices.
- **Last 20, healthy only:** recent enough to follow a site that got permanently faster or slower; a timeout is not a response time.

**Alternatives:** a fixed threshold (wrong for most pages); mean and standard deviation (outlier-sensitive); percentiles across the whole site (a slow page hides among slow pages).

**Trade-offs:** a site that gets slower gradually never alerts (the baseline drifts with it). The 20 results come from 20 crawls, so a new page waits 5 crawls for its first judgement. Response time is measured by our worker, from one place, so network hiccups between us and the site count too.

## D19. Content change detection: extract, strip listed noise, hash, diff (Phase 7)

**Decision:** for every parsed 2xx page, take its main text, normalize it, hash it, and compare with the page's latest snapshot (`content_snapshots`, keyed by site and URL). Same hash: nothing is stored. Different (or first ever): store the normalized text, with a unified line diff against the previous text. `python -m driftwatch changes <crawl_id>` shows the diffs. Content changes are *not* findings: a change is news, not a problem, and has no "fixed".

**Extraction rules** (each removes something that changes without the page's content changing):

| rule | removes | why |
|---|---|---|
| `script`, `style`, `noscript`, `template` | code and markup | not text a reader sees (the `/noise` page's per-request script) |
| comments | `<!-- -->` | never text (selectolax leaves them out) |
| `nav`, `header`, `footer`, `aside` | site chrome | a new menu entry or footer year is not this page changing |
| `[hidden]`, `[aria-hidden=true]`, `style="display:none"` | hidden elements | readers never see them (tracking pixels, icon fonts) |
| prefer `<main>`, then `<article>`, then `<body>` | everything outside the main content | sidebars and widgets |
| source whitespace collapsed; only block elements break lines | re-wrapped HTML | a newline in HTML source renders as a space |

**Noise rules** (`NOISE_RULES` in `content.py`, applied to each line in this order; every rule has a test, enforced by `test_every_noise_rule_has_a_test`): ISO datetimes (`2026-12-16T21:30:05Z`), ISO dates, month-name dates both orders (`December 16, 2026`, `16 Dec 2026`), slash dates (`16/12/2026`; slashes only, so version `1.2.10` survives), relative times (`5 minutes ago`, `just now`), clock times (`9:42 PM`). Then whitespace is collapsed and empty lines dropped.

**Why:** a hash makes "unchanged" cheap (no row, no diff) and exact. Every rule is one line someone can read, so a wrong "changed" or "unchanged" can be traced to the rule responsible. Spec 5.7 asked for exactly this: no fuzzy similarity, no ML.

**Alternatives:** similarity thresholds (what does 93% similar mean?); hashing the raw HTML (every CSRF token is a change); DOM diffing (complex, and still needs the same noise rules).

**Trade-offs:** a change *only* in a date or time is invisible (an event moved from 16 to 18 December). `<pre>` loses its internal whitespace. A site whose main content sits outside `<main>`/`<article>` alongside chrome without semantic tags gets its chrome compared too. Snapshots store full text (only on change), which is also exactly the input a future full-text search index needs.

## D20. SSL expiry: one handshake per HTTPS host per crawl, as a side step (Phase 7)

**Decision:** the first worker to fetch a page on an HTTPS host in a crawl also checks that host's certificate. It claims the check by inserting `(crawl_id, host)` into `ssl_checks` (`ON CONFLICT DO NOTHING RETURNING id`); only the worker whose insert returned a row opens the TLS connection, then stores `not_after`. Fewer than 14 days left (or already expired) is an `ssl_expiring` finding on `https://<host>/`. `python -m driftwatch ssl <host[:port]>` runs the same check by hand.

**Why each part:**
- **Not a queue job type** (spec 10a item 6): it is one handshake per host, and a job type would need its own claim, retry and completion rules for no gain.
- **The unique key is the lock.** Eight workers asking at once produce one handshake (`test_each_host_checked_once_per_crawl_however_many_workers_ask`), across processes, with no lock held during the network call.
- **Done before the page job completes.** While the job is running the crawl cannot finish, so the crawl's findings (recorded at finish, D17) always see the result.
- **Read without verification.** We want the expiry date even of an expired, self-signed or wrong-name certificate. Validity is the fetcher's business (an `ssl` broken link). Python's `ssl` module gives no fields for an unverified certificate, so the raw DER bytes are parsed with `cryptography` (the one dependency this phase added).
- **Days counted from when we checked** (`checked_at`), rounded down: expired an hour ago is -1, not 0, and recording findings later does not change the number.
- **Bounded by the fetch timeout,** so one handshake never takes longer than one fetch attempt; the heartbeat keeps the lease alive meanwhile (it is not added to the lease budget).

**Trade-offs:** if the worker dies between claiming and storing, that crawl has no SSL result for the host (the row stays with `checked_at` NULL; the next crawl checks again). Only hosts the crawl fetched pages on are checked; external link hosts are not (not the owner's certificates).

## D21. Comparison: new, ongoing, fixed, unverified, and "fixed needs evidence" (Phase 8)

**Decision:** when a crawl finishes, its findings are compared, by identity (D17), with the *open* findings of the site's previous finished crawl (open = new, ongoing or unverified):

| status | meaning |
|---|---|
| `new` | in this crawl, not open in the previous one |
| `ongoing` | in this crawl and open in the previous one |
| `fixed` | open before, absent now, **and this crawl collected the evidence that would have produced it again** |
| `unverified` | open before, absent now, but this crawl did not look again: still open, carried forward |

Fixed and unverified findings are stored as rows of the *current* crawl (copies with that status). So each comparison only ever needs the crawl right before it, and a problem carried through three truncated crawls is still there in the fourth.

**What counts as evidence**, per type (`_RECHECKED` in `compare.py`):
- broken link / timeout: the linking page was parsed again (2xx), and either it no longer links to the target or the target was fetched again. Re-fetching the page alone is not enough: if the crawl was capped before reaching the target, the link was never re-tested.
- broken canonical: the page was parsed again, and either its canonical changed or the target was fetched again.
- duplicate title/description: the page was parsed again, and either its text changed or every other page of the group was parsed again.
- single-page SEO: the page was parsed again (a 500 this time says nothing about its title).
- redirect, loop, intermittent: the URL was fetched again. slow_page: a healthy timing again. ssl_expiring: the host was checked again.
- a type with no rule is never fixed by default.

**Why:** the spec's rule (5.9) is "fixed only if re-fetched", so a truncated crawl never makes problems look solved. Working through cases showed that "re-fetched" has to mean "the evidence was re-collected", which differs by type. A mutation test (treat every absence as fixed) fails 7 of the 16 comparison tests.

**Alternatives:** compare against all past crawls (expensive, and ambiguous when they disagree); drop unverified findings (a capped crawl would look like a cleanup); mark only by page re-fetch (the broken-link and duplicate cases above would be falsely fixed).

**Trade-offs:** a page removed from the site keeps its findings as unverified forever (nothing proves them fixed); Phase 10 can show their age. Copies of carried findings grow the table by the number of open findings per crawl.

## D22. Health score (Phase 8)

**Decision:**

```
score = 100 - 10 x (sum of weight x count, page-level findings) / pages crawled
            - flat penalties for site-wide findings (ssl_expiring: 25)
clamped to 0..100, rounded; counted over open findings (new, ongoing, unverified)
```

Weights (points per finding): broken_link 10, redirect_loop 8, timeout 6, broken_canonical 5, intermittent 4, missing_title 4, redirect_chain_too_long 3, slow_page 3, noindex 2, missing_meta_description 2, missing_h1 1, duplicate_title 1, duplicate_meta_description 0.5, image_without_alt 0.5. Any other type: 1.

**Worked example:** 100 pages, 2 broken links and 10 missing descriptions: (2 x 10 + 10 x 2) / 100 = 0.4 points per page, x 10 = 4 off, score 96.

**Why:** per-page normalisation makes three broken links on a 10-page site much worse than on a 1,000-page site, which matches how a visitor experiences it. Weights encode severity in an order a person can argue with line by line: a dead end (10) is worse than a missing snippet (2). An expiring certificate breaks every page at once, so it is a flat deduction that does not shrink as the site grows. Unverified findings still count: a crawl that saw less must not score better.

**Alternatives:** a letter grade (less precise to track over time); a count of findings (ignores severity and size); a ratio of clean pages (a page with one missing alt counts like a page with a dead link).

**Trade-offs:** the weights are judgement, not data. The score is for trends on one site, not for comparing sites. Many image findings on one page can outweigh one broken link.

## D23. Scheduler: duplicate-free crawl starts without a lock of our own (Phase 9)

**Decision:** every worker process runs a scheduler loop (every `scheduler_interval_seconds`, default 30). A site is due when it is enabled, has no running crawl, and no crawl of it started within its interval. Starting a crawl is one statement plus the seed job, in one transaction:

```sql
INSERT INTO crawls (site_id, status, internal_netlocs)
SELECT s.id, 'running', ARRAY[:netloc] FROM sites s
 WHERE s.id = :site AND (:force OR <due>)
ON CONFLICT (site_id) WHERE status = 'running' DO NOTHING
RETURNING id
```

"Crawl now" (`trigger_now`, `POST /sites/{id}/trigger`) is the same statement with `force`: it skips the interval and `enabled`, and when a crawl is already running it returns that one (`created: false`).

**Why it is safe with any number of schedulers:** two layers.
1. The due check and the insert are one statement. Under READ COMMITTED, a statement sees everything committed before it started. So a crawl another scheduler committed earlier makes the site not due.
2. Two inserts at the same moment cannot see each other (neither is committed). The partial unique index (one running crawl per site, D1) makes the second wait for the first to commit, then `ON CONFLICT DO NOTHING` skips it.

`test_scheduler_racing_an_uncommitted_crawl_skips_the_site` forces case 2 deterministically: one transaction holds an uncommitted crawl while a second scheduler runs. Without `ON CONFLICT`, that test fails with a unique violation. (The 10-concurrent-schedulers test alone did not catch it: the schedulers rarely overlap.) Sites are taken in id order, so schedulers that do wait on each other wait in the same order and cannot deadlock.

**Alternatives:** one dedicated scheduler process (a single point of failure, and a second one started by mistake would double-schedule); an advisory lock around scheduling (works, but adds a lock the database already gives us through the index); cron expressions (the spec asks for fixed intervals).

**Trade-offs:** a crawl can start up to one scheduler interval late. "Started within the interval" counts from start time, so a crawl that runs long pushes the next one less than "interval after it finished" would.

## D24. Live progress: SSE by polling the database (Phase 9)

**Decision:** `GET /api/crawls/{id}/events` is a Server-Sent Events stream. Every `sse_interval_seconds` (default 1) it reads two counts (jobs by status, results by outcome) in a short session of its own and sends a `progress` event. When the crawl is no longer running it sends one `finished` event (status, health, final counts) and ends the stream.

**Why polling, not LISTEN/NOTIFY:** the workers are separate processes; the database is the only thing they share. NOTIFY would need every worker to send a notification per page, plus one dedicated listening connection per API process, fanned out in memory to the open streams. That's more moving parts for a dashboard that refreshes once a second. Two indexed counts per second per open tab cost almost nothing for a single user. Polling also cannot miss an event: each poll reads the current state, not a stream of changes.

**Why SSE, not WebSockets:** data flows one way, server to browser. SSE is plain HTTP, and the browser's `EventSource` reconnects by itself.

**Cleanup on disconnect:** Starlette's `StreamingResponse` waits for `http.disconnect` alongside the generator and cancels the generator when the client leaves. Because each poll's session is an `async with` block that ends before the sleep, an abandoned stream holds no database connection. The test checks this with `dump_tasks()` (nothing of the stream left) and `pool.checkedout() == 0`. A mutation that leaves a background task behind fails it.

**Trade-offs:** progress is up to one interval stale; each open tab costs one query pair per second. At many concurrent viewers, LISTEN/NOTIFY with one shared listener would be the next step.

## D25. Frontend architecture and API consumption (Phase 10)

**Decision:** a Vite + React + TypeScript single-page app in `frontend/`, styled with Tailwind v4.
- **Data:** one typed client (`src/api/client.ts`, types in `api/types.ts`) and one small hook, `useApi(load, deps)`, which returns `{data, error, loading, reload}` and lets a newer load win over an older one. No global store: each page loads what it shows, and the site list is loaded once in `App` (sidebar and overview share it).
- **Routing:** hash routes (`#/`, `#/sites/2`, `#/sites/2/page?url=...`, `lib/router.ts`), so the build is static files any server can host.
- **Live progress:** the browser's `EventSource` on `/api/crawls/{id}/events`. It is closed on `finished` and on unmount (a Vitest test with a fake `EventSource` checks both). While any crawl runs, the site list is refreshed every 5 s so "Crawling now" clears by itself.
- **Pure logic in `src/lib/`, tested with Vitest:** `groupFindings` and `countByStatus`, `formatRelativeTime`, `parseUnifiedDiff` and `sideBySide` (the stored unified diff turned into before/after rows).
- **Serving:** in development, Vite on :5173 proxies `/api` to :8000. In Compose, a two-stage image (Node builds, nginx serves) on :8080 proxies `/api` to the API, so the browser sees one origin and no CORS is needed. The SSE route has its own nginx block with `proxy_buffering off` (otherwise nginx would hold events back) and a long read timeout.
- **Charts:** hand-drawn SVG, no chart library. Each shows one series per crawl, with a hover/focus crosshair and tooltip and a "Show table" view of the same numbers.
- **API addition:** `GET /api/crawls/{id}/dead` lists dead-lettered jobs, shown apart from findings and not counted in health.

**Why:** the dashboard is a thin view over an API that already does the work. Fewer moving parts (no router library, store or chart library) means less to explain and nothing to configure. Hash routing and same-origin proxying avoid server rewrites and CORS.

**Trade-offs:** no client cache, so moving between pages refetches; that's fine for a single user on a local API. The overview fetches trends once per site, which is fine for a handful of sites. Hand-drawn charts have fewer features than a library.

## D26. Visual direction (Phase 10)

**Decision:** inspired by the reference the owner chose: a light monochrome developer tool with a grey sidebar, white page, thin grey borders, and solid dark panels for the key numbers, with dark-header tables and black primary buttons. It is made specific to a website monitor:
- **Harbour navy** (`#0E1B2B`) instead of generic near-black for panels and buttons ("drift", "watch").
- **The one bold element:** on the site page the navy health panel is a tank. Water stands at the health level, and its surface traces health over past crawls. The overview rows repeat it as a small waterline.
- **Status colours** are labelled and never stand alone: new = buoy red, ongoing = amber, fixed = green, and "not rechecked" (unverified) = grey with a *dashed* outline, because it is uncertain. Diffs use −/+ signs as well as tints.
- **Type:** IBM Plex Sans with tabular numbers; IBM Plex Mono only for URLs and diffs (content that is code-like, not labels). Bundled with the app, no font CDN.
- **Copy:** plain words a site owner uses ("Broken links", "Hidden from search engines", "Failed on our side"), not internal type names.
- Dark mode has its own palette steps (a toggle, defaulting to the system setting). Focus rings are visible, reduced motion is respected, and the layout goes down to phone width (the table becomes cards; health comes first).

**Why:** the owner picked the reference. The navy tint, the tank and the dashed "unverified" ring tie it to this product, so it doesn't read as a generic admin template.

## D27. Benchmark methodology (Phase 11)

**Decision:** `uv run python -m bench.run --pages N` (`backend/bench/run.py`):
- **Fixture in its own process**, serving a generated site of N clean pages under `/gen/{n}`. Page n links to pages 10n+1 to 10n+10, so 10,000 pages are 4 hops deep, well within the depth limit. Separate processes keep the server from competing with the workers for one GIL, which would distort both timings and gaps.
- **Its own database** (`driftwatch_bench`, created and migrated on first use). The first runs used the dev database, and the Compose `worker` container, which was running, claimed the benchmark's jobs and fetched them from inside Docker, where the fixture's address was unreachable. A benchmark must not share its queue.
- **Throughput:** no rate limit, 1, 4 and 16 worker loops in one process, timed from crawl start to `finished`, including the analysis at finalization. Pages per second = pages fetched / that time.
- **Politeness:** a crawl with a per-domain delay. It is checked against the fixture's *own* arrival timestamps (`perf_counter`; `monotonic` ticks every ~15.6 ms on Windows), not the workers' clocks. "Respected" means the D12 guarantee: never three requests inside one delay window, and over the whole crawl no faster than one per delay. It does not mean every gap ≥ delay: a late request (a stalled worker) can make the gap after it short, and the reservation design allows that without letting lateness accumulate. Unit tests feed the check a burst and a too-fast series and expect a failure.

**Results** (Windows 11 laptop, Postgres in Docker, one machine; in the README): about 24 pages/s with 1 loop, 33 with 4, and no gain at 16. The rate limit was respected at a 20 ms delay, with the smallest observed gap 17.4 ms (a late request followed by an on-time one).

**Why throughput flattens:** every page is on one domain. A claim locks that domain's row (`FOR UPDATE SKIP LOCKED`, D3), so claims on one domain are serialized and other loops skip it and back off. Parsing, extraction and the per-page transaction also share one Python process. With many domains, or more worker processes, the loops would overlap. That is the realistic case for a monitor of several sites, and the benchmark's single-domain number is a floor.

**Not measured:** the 10,000-page run (the harness supports `--pages 10000`; it was cut short and dropped to save time), batch claiming (not built: on one domain the slot is the limit, D3) and multi-process scaling (`docker compose up --scale worker=N`), which would need the fixture reachable from the containers.

## D28. Known limitations (Phase 11)

- **Pruning is by count, not size.** Each site keeps its newest N finished crawls (D30, added after this list was written). There is no size cap: a site crawled often with large pages still grows until its oldest crawls fall out of the window.
- **No JavaScript rendering.** Pages are parsed as served; content built by client-side scripts is invisible. Rendering would need a headless browser per worker: much more CPU and memory, and a new failure class.
- **One Postgres.** The queue, rate limits and results share one database. It is the coordination point by design (D1), and also the single point of failure and the throughput ceiling. Scaling out would partition by domain.
- **SSE by polling.** Each open progress stream runs two counts a second (D24). Fine for one user; many viewers would need one shared LISTEN/NOTIFY listener.
- **robots.txt on 5xx.** A transient robots failure (5xx, timeout, 429) re-queues the job; after `max_site_retries` failures the crawl proceeds as if allowed, rather than stall a site forever. RFC 9309 suggests treating a long-unreachable robots.txt as "disallow all"; we chose availability, and the choice is in one place (`crawl/robots.py`).
- **Single user.** No accounts or auth; the API trusts whoever can reach it. It is local-only by design (D31).
- **Throughput per domain** is bounded by one claim at a time per domain (D27), which is intended: politeness first.
- **Scheduling precision.** A crawl can start up to one scheduler interval (30 s) late, and intervals count from the start of the previous crawl (D23).

## D29. Deleting a site: cancel, then cascade, in one transaction

**Decision:** `DELETE /api/sites/{id}` (204, or 404) calls `delete_site(session, site_id)` (`scheduler.py`). Everything happens in one transaction:
1. `SELECT … FROM sites WHERE id = :id FOR UPDATE`. A missing row means 404. The lock is what serializes the delete against the scheduler (below).
2. Cancel the site's running crawl: its pending jobs become `dead`, and the crawl becomes `failed`.
3. `DELETE FROM sites WHERE id = :id`. Foreign keys cascade: sites → crawls, content_snapshots; crawls → jobs, page_results, findings, ssl_checks, content_snapshots. `jobs.domain_id → domains` is `NO ACTION`, so domain rows, which hold the rate-limit slot and the robots.txt cache and are shared between sites, are never touched.

The dashboard shows a Delete button on each overview row and on the site page. A confirmation dialog says the crawl history and findings go too, and that a running crawl is stopped.

**Why one transaction:** other transactions see the whole site or none of it, so there is no half-deleted state to clean up after a crash. Step 2 is invisible outside the transaction. It's kept because it states the intent and costs nothing; the real protection is that the job rows disappear atomically at commit.

**A worker mid-fetch** on one of the site's jobs is fenced out (D5):
- **Delete commits first:** the worker's `heartbeat` and `complete_job` find no running job owned by it and return `False`. The worker adds its page result and content only after `complete_job` succeeds (D14), so it writes nothing. Tested: `test_delete_during_running_crawl_fences_out_the_worker`.
- **The worker's write commits first:** the delete waits on the row locks the worker's transaction holds, then cascades those rows away. Tested: `test_delete_waits_for_a_worker_already_writing_then_removes_its_rows`.

Both tests check that no row of the site remains in any table.

**The scheduler race:** the scheduler's due check is a snapshot, so it can see a site that a not-yet-committed delete is removing.
- **Before:** its `INSERT … SELECT` then waited on the foreign-key check, and failed with a foreign-key violation once the delete committed. That error rolled back the whole scheduler tick, *other sites' new crawls included*. The race test reproduced this before the fix.
- **Fix:** the insert's `SELECT` now takes `FOR KEY SHARE OF s`. It waits for the delete; Postgres then re-checks the row, finds it gone, and selects nothing. That site is skipped and the tick goes on.
- `FOR KEY SHARE` doesn't conflict with editing a site's schedule (`FOR NO KEY UPDATE`), only with deleting it.

**Alternatives:**
- A soft delete (a `deleted_at` column): every query would have to filter on it, and the data stays.
- Hand-written per-table deletes: the cascades already describe ownership, and a manual list drifts when a table is added.
- Cancelling and then deleting in two transactions: it leaves a window where a cancelled site still exists.

**Trade-offs:** deleting a site with a long history is one large transaction. That's fine at local scale, and pruning (D30) bounds it.

## D30. Pruning: keep the newest N finished crawls per site

**Decision:** the maintenance loop that already runs in every worker process (reaper and sweeper) also calls `prune_old_crawls(session, keep=settings.keep_last_n_crawls_per_site)`, default 10. It runs in its own short transaction, so a large cascade never holds up the reaper. One statement:

```sql
DELETE FROM crawls c
 USING (SELECT id, row_number() OVER (PARTITION BY site_id ORDER BY id DESC) AS newest
          FROM crawls WHERE status = 'finished') ranked
 WHERE c.id = ranked.id AND ranked.newest > :keep
```

The cascade removes each pruned crawl's jobs, results, findings, SSL checks and snapshots. Running crawls are never ranked, so never touched. The setting refuses values below 2 (`Settings` validation, and the function itself).

**Why at least 2 is enough:** the comparison (D21) reads only the previous finished crawl. Carried findings (unverified, fixed) are *copied into each crawl's own rows*, so nothing older is ever needed. `test_comparison_survives_pruning_of_the_crawl_that_found_it` deletes the crawl that found a problem, and the problem is still reported as fixed two crawls later. That copy-forward design (D21) is what makes pruning safe.

**Effect on slowness detection:** the baseline (D18) uses up to 20 healthy samples of a page from earlier crawls. With N = 10 it gets at most 9, still above its minimum of 5. Raise N for longer baselines.

**Concurrency:** several worker processes may prune at once. The second waits on the first's row locks, then finds those rows gone, which is a no-op. A crawl that finishes while pruning runs is either ranked or not, and both are correct.

**Alternatives:** delete by age (a site crawled weekly and one crawled hourly need different ages); a size cap (D28; harder to explain and to keep the comparison safe); a separate cleanup process (one more thing to run).

**Trade-offs:** trend charts show only the kept crawls. A deleted crawl's content snapshots go too, but each crawl has its own snapshot of every page it fetched, so the latest text is always kept.

## D31. Local only: localhost ports, no secrets in the repo

**Decision:** Driftwatch is a single-user tool for your own machine (README, "Running locally").
- **Every port Compose publishes is bound to `127.0.0.1`** (dashboard 8080, API 8000, Postgres 5433, fixture 8800), so other devices on the network can't reach them. Docker otherwise publishes on all interfaces, and Docker's own firewall rules can bypass the host firewall.
- **Credentials come from `.env`** (git-ignored), with `.env.example` as the template. Compose interpolates `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB`, and builds the services' `DATABASE_URL` from them. The backend reads the same repo-root `.env` (`env_file=("../.env", ".env")`). The defaults (`driftwatch`/`driftwatch`) remain so a fresh clone runs. They are documented as local-only.
- **A sweep of the working tree and the full git history** found no secrets: no key files and no tokens, only that local default password.

**Why not a login:** a login is the first step towards running it as a service, which the owner ruled out. Binding to localhost removes the network exposure, which is the realistic risk for a laptop tool.

**Trade-offs:**
- To reach the dashboard from another device you'd have to change the binding yourself, deliberately.
- Changing the password in `.env` after Postgres has created its volume has no effect until the volume is recreated, as `.env.example` warns.
- The test suite reads `TEST_ADMIN_DSN` and `TEST_DATABASE_URL` from the shell, not from `.env`.
