# Concurrency notes

Written for the owner, built up phase by phase. Each part explains an idea first, then points at where Driftwatch uses it.

## Part 1: the event loop, tasks, and what `await` really does

**One thread, many jobs.** `asyncio` runs on a single OS thread. There is no parallelism inside one event loop: at any instant exactly one piece of your code is executing. What `asyncio` gives you is *concurrency*: while one job waits for something slow (a network reply, a database answer, a sleep), the loop runs another job. A crawler spends nearly all its time waiting on the network, so this is a very good fit.

**The event loop** is a loop that keeps a list of things that are ready to run, runs each until it hits a point where it must wait, then picks the next ready one. When something it was waiting for finishes (the OS says "data arrived on this socket"), that job becomes ready again.

**Coroutines and tasks.**
- `async def f(): ...` defines a *coroutine function*. Calling `f()` does **not** run it; it returns a coroutine object, like a paused recipe.
- `await f()` runs that coroutine *right here*, to completion, as part of the current job. Nothing else is created.
- `asyncio.create_task(f())` hands the coroutine to the loop to run as its own independent job, and returns a `Task` you can wait on or cancel. This is how you get two things going at once.
- `await asyncio.gather(a(), b(), c())` wraps each in a task, runs them concurrently, and waits for all.

**`await` is the only place switching happens.** The loop can only switch to another job when the running job reaches an `await` on something that is not ready yet. Two consequences you must be able to explain:
1. *Code between two `await`s is atomic with respect to other tasks in the same loop.* No other task can run in the middle of it. (This does not protect you across processes, which is why the queue uses database locks, not Python locks.)
2. *A function that never awaits blocks everybody.* `time.sleep(5)` or a big CPU loop inside a coroutine freezes the whole loop for 5 seconds: no heartbeats, no other fetches. Use `await asyncio.sleep(5)`. Anything blocking (CPU-heavy parsing, blocking libraries) belongs elsewhere (`asyncio.to_thread`), which is why the test harness runs Alembic that way.

**Where this shows up in Driftwatch (Phase 1).** Look at `driftwatch/demos/queue_demo.py`:
- Each worker is one task running a `while` loop: claim, work, complete.
- While a worker does its (fake) fetch, a *second* task, the heartbeat loop, runs beside it and keeps the lease alive. Both are tasks in the same loop; the heartbeat only gets to run because the worker is sitting in an `await asyncio.sleep(...)`.
- The `finally: beat.cancel()` is not decoration. A task nobody cancels keeps running after the job it belonged to is finished: a leak. Every `create_task` needs an answer to "who stops this?".
- The "crash" raises an exception that skips `complete_job`, and the `finally` cancels the heartbeat. That models a dead *process*: no completion and no heartbeats, which is exactly what the reaper detects.

**Questions to be able to answer:** What is the difference between `await f()` and `create_task(f())`? Why can't two tasks interleave between two lines with no `await`? What would happen to the heartbeat if a worker did a 10-second CPU-bound parse inside a coroutine?

(Part 2, in Phase 4: semaphores, connection pools, timeouts, how hangs and leaks look and how to find them.)

### Aside (Phase 2): two event loops in one test run

The fixture-site tests run a real web server *inside* the test process. `conftest.serve_in_thread` starts uvicorn in a separate OS thread, and uvicorn calls `asyncio.run()` there, so that thread has **its own event loop**. Why not just run the server as a task on the test's loop? It would work while the test is awaiting, but any blocking step on the test side (a sync fixture that calls `time.sleep`, a slow `to_thread` hand-off) would freeze the server too, and a test that hangs would take its own server down with it, which makes hangs confusing to debug. Two threads, two loops: the test loop sends a request and awaits; the OS wakes the server's loop when bytes arrive on its socket; the reply wakes the test loop. They share nothing but the socket (and the fixture's state object, which tests only touch between requests).

Inside the server, every endpoint is `async def`, so all of them run on that one server thread. That is why `s.hits["flaky"] += 1` needs no lock: there is no `await` between reading and writing the counter, so no other request can run in the middle (part 1's rule). If the endpoints were plain `def`, Starlette would run them in a thread pool, and that same line would become a real race.

## Part 2: semaphores, connection pools, timeouts, leaks and hangs

**A semaphore is a counter of permits.** `sem = asyncio.Semaphore(5)` starts with 5. `async with sem:` takes one (if none are left, the task *waits* at that line, suspended, without blocking anyone else) and gives it back on the way out, even if the block raised. So at most 5 tasks are ever inside the block. That is all `bounded_gather` (`driftwatch/concurrency.py`) is: wrap each coroutine in `async with sem`, run them all. `test_bounded_gather_never_exceeds_limit` records the peak number inside the block: exactly 5.

Two different limits, often confused:
- **Our own resources:** how many requests we have in flight at once (sockets, memory). That is the semaphore.
- **The site's patience:** how often we hit one domain. That is the domain slot (D3) and the delay (D12), enforced in the database because it must hold across processes. A semaphore is per process and cannot do this.

**What `gather` gets wrong, and `TaskGroup` gets right.** `await asyncio.gather(a(), b(), c())`: if `b` raises, `gather` raises immediately, but `a` and `c` keep running in the background with nobody awaiting them: orphans, still holding connections. `async with asyncio.TaskGroup() as tg:` waits for every task before the block ends, and the first failure *cancels* the rest. Cancellation means: the next time that task reaches an `await`, a `CancelledError` is raised inside it, so its `finally` and `async with` cleanups run. `test_failure_cancels_siblings` checks all three siblings were cancelled.

**Connection pools and keep-alive.** Opening a TCP connection costs a round trip; HTTPS adds a TLS handshake (one or two more). HTTP/1.1 keep-alive lets one connection carry many requests, one after another. An `httpx.AsyncClient` owns a *pool* of such connections, keyed by host. Hence the rule: **one client for the whole program, closed at shutdown**. Run `uv run python -m driftwatch.demos.leak_demo` (from `backend/`): a client per request that is never closed leaves one socket open per request (the server counts 20); `async with` per request closes each (0, but 20 handshakes); one shared client uses 1 connection and closes it at the end.

A leak is any resource whose "close" depends on someone remembering to call it. The cure is always the same shape: `async with` (or `try/finally`) right where the resource is created, so the close runs on every path out, exceptions and cancellation included.

**Hangs: a wait for something that never comes.** An `await` with no timeout on a server that accepted the connection and never answers waits forever. No exception, no log line: the program just stops making progress. Run `uv run python -m driftwatch.demos.hang_demo`. It starts such a fetch, waits 2 s, and prints `dump_tasks()`:

```
fetch-without-timeout [pending]: AsyncClient.get (_client.py:1768)
    -> ... -> AsyncHTTP11Connection._receive_response_headers (http11.py:177)
    -> ... -> SocketStream.receive (_asyncio.py:1431)
    -> Event.wait (locks.py:212)
    -> <_asyncio.FutureIter object ...>
```

**How to read a task dump:** the left end is where the task started; each `->` is "which awaited"; the right end is what it is actually blocked on. Here: the request was sent, and it is waiting for response *headers* to arrive on the socket. So the server never answered (versus, say, stuck in `connect`, which would mean the server never accepted, or stuck in our own `Event.wait`, which would mean our own code forgot to `set()` something). Then the fix: `async with asyncio.timeout(1): ...` cancels the operation after 1 s and raises `TimeoutError`, which we can handle like any other failure.

**Two layers of timeout in Driftwatch** (`driftwatch/crawl/fetcher.py`): httpx's timeout bounds each socket operation (connect, each read), and `fetch(..., deadline_seconds=...)` bounds the whole attempt. Why both? A server that sends one byte every 4 s never trips a 5 s read timeout, yet the page takes forever. The lease rule (D5) promises an attempt takes at most `fetch_timeout_seconds`; only an overall deadline keeps that promise.

**Questions to be able to answer:** Why can't a semaphore enforce a per-domain rate limit across worker processes? What happens to the other tasks when one task in a `gather` raises, and in a `TaskGroup`? Why does a never-closed `AsyncClient` leak a socket even after its request finished? A crawler has stopped making progress but has not crashed: how do you find out what it is waiting on? Why is httpx's read timeout not enough to bound a fetch?
