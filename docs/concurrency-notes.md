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
