---
title: std:thread
order: 13.5
section: Async & system
summary: Run jobs on other threads, share cells through atomic blocks, and pass messages through channels.
---

# `std:thread`

Run work on other OS threads. A **thread** is a queue of jobs: you start one
with `thread.spawn()`, hand it jobs with `detach(t) expr` or `t.run(f,
...args)`, and get a Promise for each. Jobs queued on one thread run one at a
time, in the order you queued them; `workers: n` makes a pool that runs `n`
at a time.

```mah
import thread from "std:thread"

fn checksum(data) {
    let total = 0
    for let x in data { total = (total * 31 + x) % 1000003 }
    total
}

let worker = thread.spawn(name: "worker")
let p = detach(worker) checksum([3, 1, 4, 1, 5])   # runs on `worker`
let q = worker.run(checksum, [2, 7, 1, 8])         # the same, for a function and arguments
print(p.await, q.await)
worker.join()                                      # close it and wait for its jobs
```

On the Rust VM jobs run **in parallel**; on the Python VM they run on real
threads too, but one at a time (the GIL), with exactly the same results.
`std:thread` needs bytecode 1.21.

## Jobs run on copies

A job sees a **copy** of every global and of everything it captures, taken
when it is queued. Changing them in the job changes the copy; its result (or
error) comes back as a copy too.

```mah
import thread from "std:thread"

let names = ["ada"]
let worker = thread.spawn()
let job = detach(worker) {
    names.push(thread.name())    # the job's own copy
    names.len()
}
print(job.await, names.len())    # 2 1
```

So ordinary variables need no protection: a job can't change
anything another thread sees, except through `shared` variables, semaphores
and channels (below), files and sockets (their handles are shared by every
thread), and its result.

- `detach(t) expr` is the thread form when the operand starts on the **same
  line** as `detach(t)`. The whole operand runs on the thread, even the
  arguments of `detach(t) f(x)`. `detach (a + b)` with nothing after it is
  still the ordinary same-thread [detach](/docs/async).
- A job's error is caught as usual: `try { p.await } catch { e: MyError =>
  ... }`.
- A Promise can't be sent to another thread: one inside `t.run`'s arguments,
  a job's result or a channel message throws `ThreadError` `not_sendable`. A
  pending Promise a job reaches through a global fails with `foreign_promise`
  when the job awaits it.
- A job ends when its root call has finished and nothing it started is
  pending — a detached task, a timer, or a task waiting in `retry` (below)
  keeps it, and the program, alive.
- **Random numbers**: `std:random`'s state is a global, so each job continues
  the submitter's sequence from the same point, and identical jobs draw
  **identical numbers**. Seed per job, `random.seed(thread.id() * 1000 + n)`,
  or pass a seed as an argument.

## Shared cells and `atomic`

Create a shared cell with `thread.ref(value)` at module scope or inside a
function. Each call creates a fresh cell. A closure, job argument, channel
message, or job result can carry a reference to the same cell.

```mah
import thread from "std:thread"

fn count_jobs() {
    let count = thread.ref(0)
    let worker = thread.spawn()
    let job = worker.run(fn(cell) {
        atomic { cell.set(cell.get() + 1) }
    }, count)
    job.await
    worker.join()
    atomic { count.get() }
}

print(count_jobs())  # 1
```

- `cell.get()` reads the transaction's working value. If it is a collection
  or struct, you can mutate the working value inside that transaction.
  `cell.set(value)` replaces it with a copy. Both methods need an active
  transaction, including when called through a helper.
- `atomic { body }` publishes changes to all the cells together. The
  runtime reruns the body on a conflict. An error escaping the transaction
  discards its changes. Nested `atomic` blocks join the outer transaction.
  Put related reads and writes in the same block.
- `let snapshot = atomic { cell.get() }` gives you a local value. Changing
  that value afterward has no effect on the cell. Reads from several cells
  belong in one block when they need to agree.
- `retry` ends the current attempt, waits until a cell it read changes, and
  runs the body again. For a queue, use
  `atomic { if queue.get().len() == 0 { retry }; queue.get().pop_start() }`.
- Allocate cells, do I/O, and wait on jobs outside transactions. The runtime
  reports `ThreadError` with kind `outside_atomic` for cell access without a
  transaction and `in_atomic` for disallowed effects inside one. A cell
  cannot hold a value containing a Promise.

## Waits that can never end

An `.await` or `join` that would wait, through threads, for itself — two jobs
on different threads each joining the other's thread, or `t.join()` from one
of `t`'s own jobs — throws `ThreadError` `deadlock` at once instead of hanging.
When every thread is waiting for something only another thread could do (a
semaphore, a channel, a join, a job, or a `retry` nobody can wake), the waits
fail with `stuck`; a `retry` in an attempt that read no shared cell fails
with `stuck` at once. A wait that only *another running thread* could end (a
server loop, a timer) keeps waiting.

## Semaphores

A counting semaphore allows at most `permits` holders at once, across every
thread. Permits belong to nobody, so give them back with `defer`:

```mah
import thread from "std:thread"

let downloads = thread.semaphore(2)

fn fetch(n) {
    downloads.acquire()          # waits while 2 are running
    defer downloads.release()
    n * 10
}

let pool = thread.spawn(workers: 4)
let jobs = []
for let n in 1..=4 { jobs.push(pool.run(fetch, n)) }
for let j in jobs { print(j.await) }
print(downloads.available())     # 2
```

## Channels

A channel is a queue of messages shared by every thread; each message is
copied when it is sent. `for let m in ch` receives until the channel is
closed and empty:

```mah
import thread from "std:thread"

fn square_all(tasks: thread.Channel, results: thread.Channel) throws ThreadError {
    for let n in tasks { results.send(n * n) }
}

let tasks = thread.channel()
let results = thread.channel()
let pool = thread.spawn(workers: 3)
for let i in 0..3 { pool.run(square_all, tasks, results) }
for let n in 1..=5 { tasks.send(n) }
tasks.close()
let sum = 0
for let i in 0..5 { sum = sum + results.recv() }
print(sum)                       # 55
pool.join()
```

`capacity: n` bounds a channel (a send waits while it's full); `capacity: 0`
makes every send wait until a receiver takes the message.

## Errors

Everything here throws `ThreadError { kind, message }`, a built-in type:

| kind | when |
|---|---|
| `"closed"` | queueing on a closed thread; sending on a closed channel; receiving from a closed, empty one |
| `"full"` | queueing more than `workers + capacity` jobs |
| `"cancelled"` | a queued job dropped by `close(cancel: true)` |
| `"deadlock"` | an `.await` or `join` that would wait, through threads, for itself; `join` from the thread's own job |
| `"stuck"` | a wait that can never finish because every thread is waiting (including a `retry` nobody can wake); `retry` in an attempt that read no shared cell |
| `"not_sendable"` | a Promise inside a value sent to another thread, used to initialize a shared cell, or committed by an `atomic` |
| `"foreign_promise"` | awaiting, in a job, a Promise that was still pending when it was copied |
| `"over_release"` | `release()` with every permit free |
| `"outside_atomic"` | `Ref.get()` or `Ref.set(value)` without an active transaction |
| `"in_atomic"` | `.await`, `detach`, I/O or another side effect inside a transaction (`'NAME' can't run inside 'atomic { }': its body may run more than once`) |

With several failed job Promises that nobody awaited, which one the program
reports at exit can differ from run to run.

## Reference

| Function | |
|---|---|
| `spawn(name = none, workers = 1, capacity = none)` | a `Thread`: `workers` OS threads sharing one job queue; `capacity` limits how many jobs may wait to start |
| `id()`, `name()` | the current thread's id and name (`0`, `"main"` on the main thread) |
| `cores()` | how many threads this machine runs at once |
| `ref(value)` | a new `Ref<T>` initialized with a copy of `value` |
| `semaphore(permits)` | a `Semaphore` |
| `channel(capacity = none)` | a `Channel` (none: never full; 0: hand-over) |

| `Thread` | |
|---|---|
| `id`, `name`, `workers`, `capacity` | how it was made |
| `run(f, ...args)` | queue `f(...args)`, a Promise of its result (`detach(t) expr` queues any expression) |
| `close(cancel = false)` | take no more jobs; `cancel: true` drops the queued ones |
| `join()` | close, then wait until every job has finished |
| `pending()` | jobs queued or running |

| `Ref<T>` | |
|---|---|
| `get() -> T` | read the working value in the current transaction |
| `set(value: T)` | replace the working value in the current transaction |

| `Semaphore` | |
|---|---|
| `acquire()` | wait for a permit and take it |
| `try_acquire()` | take one if free now: `true`/`false` |
| `release()` | give one back |
| `available()` | free permits |

| `Channel` | |
|---|---|
| `send(value)` | send a copy, waiting while full |
| `recv()` | the next message, waiting for one |
| `try_recv()` | `some(message)` if one is there now, else `none` |
| `close()` | no more sends; queued messages can still be received |
| `len()`, `closed()` | queued messages; whether it's closed |
| `for let m in ch { }` | receive until closed and empty |

Not yet: `or_else` (choosing between transactions), acquire timeouts, `select` over several channels,
interrupting a running job.
