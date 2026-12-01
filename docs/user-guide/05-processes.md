# Chapter 5: Processes

## 5.1 The Basic Concept

A _process_ in DSSim is a unit of simulation behavior that suspends at wait points and resumes when the right event arrives. From the outside, a process is just a Python object registered in the simulation. From the inside, it is a generator or coroutine that pauses at `yield` / `await` and resumes when the scheduler delivers a matching event.

There are several ways to write process logic in DSSim. The table below shows the trade-offs:

| Style | How it looks | Profile | Use case |
|---|---|---|---|
| Plain Python generator | `def proc(): yield ...` | Both | One-off, low overhead, no condition logic |
| `@DSSchedulable` function | `@DSSchedulable def proc(): return ...` | Both | Adapts a plain function to the scheduling protocol |
| `DSProcess` (recommended) | `sim.process(gen)` | PubSubLayer2 | Full lifecycle: conditions, abort, join, timeout |
| `DSAgent` subclass | `class W(DSAgent): async def process(self): ...` | PubSubLayer2 | High-level component with queue/resource helpers |

**Recommendation:** Use `DSProcess` (or `DSAgent`) in new code. Raw generators work in both profiles but lack condition filtering, abort support, and the join interface.

---

## 5.2 Creating and Scheduling a Process

A process wraps an already-instantiated generator or coroutine. You must pass either a generator object or a coroutine object — not a generator _function_:

```python
from dssim import DSSimulation

sim = DSSimulation()

def my_gen():
    print("started")
    yield  # suspend
    print("resumed")

p = sim.process(my_gen())   # wrap the generator instance
p.schedule(0)               # start at time 0
sim.run(until=10)
```

`schedule(time)` places the process in the time queue so the simulation kicks it off at `time`. Calling `schedule()` is usually the last step before `sim.run()`.

Shorthand:

```python
p = sim.process(my_gen()).schedule(0)
```

---

## 5.3 Waiting Inside a Process

The simulation only makes time advance by returning control to the scheduler at a wait point. There are three wait primitives:

### 5.3.1 `sleep` / `gsleep` — pure time delay

```python
async def ticker():
    while True:
        await sim.sleep(1)   # advance time by 1
        print(f"tick at {sim.time}")
```

`sleep` blocks for the given duration, ignoring all events. It is available in both profiles.

### 5.3.2 `wait` / `gwait` — wait with a condition

!!! note "PubSubLayer2"
    The `cond` parameter and the no-spurious-wakeup guarantee are PubSubLayer2-specific. In LiteLayer2, use `sleep` for timed delays; event-driven wake-up is handled through the queue/resource sentinel mechanism rather than a general condition.

```python
# async style (coroutine)
async def producer():
    while True:
        event = await sim.wait(timeout=5, cond=lambda e: isinstance(e, MyEvent))
        if event is None:
            print("timed out")
        else:
            print("got event:", event)

# generator style
def producer():
    while True:
        event = yield from sim.gwait(timeout=5, cond=lambda e: isinstance(e, MyEvent))
        ...
```

- `timeout` — maximum time to wait. If the timeout expires before any matching event arrives, the wait returns `None`.
- `cond` — callable or value that must match. Only events that pass the condition wake the process. Events that do not match are ignored without waking the caller.

This is the **no spurious wakeup** guarantee: user code only resumes when the condition is actually satisfied, or when the timeout expires.

### 5.3.3 `check_and_wait` — pre-check before blocking

!!! note "PubSubLayer2"
    `check_and_wait` relies on condition filtering and is available in PubSubLayer2 only.

```python
async def consumer(queue):
    # Check if already non-empty; if yes, return without blocking
    event = await sim.check_and_wait(timeout=10, cond=lambda _: len(queue) > 0)
```

`check_and_wait` evaluates the condition once immediately. If satisfied, it returns without entering the scheduler. If not satisfied, it behaves like `wait`.

---

## 5.4 `@DSSchedulable` — wrapping plain functions

Some frameworks expect a generator-compatible callable. `@DSSchedulable` turns a plain function into one:

```python
from dssim import DSSimulation, DSSchedulable

@DSSchedulable
def one_shot_task():
    return "done"

sim = DSSimulation()
p = sim.process(one_shot_task()).schedule(0)
sim.run()
print(p.value)  # "done"
```

The decorator is mainly useful for adapting non-generator code for use inside `DSProcess` or `sim.schedule()`. For new code, writing a generator or coroutine directly is usually clearer.

---

## 5.5 Process Lifecycle

!!! note "PubSubLayer2"
    The full lifecycle — including condition stacking, `join()`, and `DSFuture` integration — is a `DSProcess` (PubSubLayer2) feature. In LiteLayer2, processes are lightweight wrappers with scheduled/running/finished states and `abort()`, but no join interface.

A `DSProcess` transitions through three stages:

```mermaid
stateDiagram-v2
  [*] --> scheduled: schedule(time)
  scheduled --> started: time queue delivers startup event
  started --> finished: generator returns / StopIteration
  started --> finished: abort() / exception
  finished --> [*]
```

- **scheduled** — the process sits in the time queue, waiting for `time` to arrive. No generator code runs yet.
- **started** — the generator has received its first kick. Wait points are active.
- **finished** — the generator has returned (or failed). `p.value` holds the return value; `p.exc` holds the exception if it failed.

Check state at any time:

```python
p.started()    # True after first kick
p.finished()   # True after StopIteration or abort
p.value        # return value (set on each yield in generator style)
```

### Events still queued at termination

When a process terminates after its generator / coroutine ran out - it returned, an exception propagated out of it, or `abort()` ended it, also when the process caught the exception and returned - or before it started, DSSim does not search the event queues for what is still queued for it, so that terminating stays O(1) however many events are pending (before the start, only the time slot of its start-up event is searched: O(events in that slot) with `TQBinTree`, plus O(pending time slots) with `TQBisect`). The entries DSSim queued on the process' behalf are gone already: each wait removes its own timeout (also a wait which the exception of `abort()` ended), a `sim.timeout()` context its exception, and the start-up event goes on termination (one taken out for dispatch in the same time step already is delivered, as a no-op; so is the start-up event of a `DSLiteProcess` which was scheduled other than by its own `schedule()`, which an earlier event reached - also one its generator refused - or whose generator other code closed). A `DSLiteProcess` terminated before its generator / coroutine ran any of its code closes it, so a coroutine is not reported as never awaited, and the object cannot be given to another process; a `DSProcess` leaves it as it is. Only a wait woken by a `None` event before its timeout fires cannot tell that `None` from its timeout and leaves the timeout queued (telling them apart would cost a time comparison on every timeout which fires). The queues are not searched either for a `DSProcess` terminated while its generator runs - it terminated itself, or a process it called synchronously (e.g. with `sim.send_object()`) terminated it. Its generator runs on, but it changes the process no more: `value` and `exc` keep what that termination set. A `finish()` or `fail()` made while it runs on (while `sim.pid` is the process) is ignored - one of its own, the `finish()` with its return value, the `fail()` for a `ValueError` raised out of it (which still propagates) - so the process is not signaled again; other code can still call them, as for a `DSFuture`. Nor does `abort()` - also one which another process called - fail it with an exception which propagates out of the generator after the termination: `abort()` drops that exception (see [Aborting a Process](#57-aborting-a-process)). What it yields is stored in `value`, as for any running process, and put back by an internal event which the termination queues at the head of the now-queue: `sim.run()` handles it right after the delivery in which the generator runs, before any other event, so before the finish signal reaches the waiters. Only code which runs on in the same delivery after the yield - such as the process which resumed it with `sim.send_object()` or `abort()` - reads the yielded value. If that delivery ran outside `sim.run()`, or an exception left `run()`, the value is put back when `run()` goes on, after any events the time queue already holds for that time (the finish signal still comes after it). That event counts in `sim.num_events`. Its waits and `sim.timeout()` contexts remove their entries only as far as it runs on: once it waits again, it is never resumed, and what they queued is delivered later and ignored. Any other event still queued for the process (sent by other code, or scheduled by the process for itself with `sim.schedule_event()`) is delivered later and ignored; `value`, `exc` and `finished()` stay as they are. Until they are due, such events count in `sim.time_queue.event_count()` and keep the process object referenced, and an event of a live process due at an equal time joins their time slot: `sim.time` then has the type of the time they were queued with (for example `3.0` or `Fraction(3)` instead of `3`). When delivered they count in `sim.num_events`, the last of them can be the time `sim.run()` returns, and `sim.run(future=m)` stops on a marker `m` addressed to such a process. Call `sim.cleanup(process)` to remove them right away.

This holds for `DSProcess`, `DSLiteProcess` and raw generators / coroutines. Events sent to them after such a termination are ignored as well, and a raw coroutine which returned does not raise `RuntimeError` for them. A process out of which an exception propagated without `fail()` - to the caller of `sim.run()`, or to another process around `sim.send_object()`; also an uncaught `abort()` of a `DSLiteProcess` - is not terminated yet: an event which reaches its ended generator later finishes it with the value `None`, while an ended coroutine raises `RuntimeError` for it, as a raw coroutine which raised does. To a `DSProcess` only a `None` event or an exception gets through: the `None` condition pushed at its start stays in place, as no termination reset it, and any other event is dropped and leaves it unfinished. A `DSTrackableEvent` lists a `DSProcess` or a `DSFuture` in its `publishers` whenever it is delivered to it, so also when it was left queued for one which terminated (a cleanup would have removed it).

A `DSFuture` (also an asyncio-style `create_future()`) which finishes or fails does not search the queues either. Once finished - also with `None`, and also by `fail()` - it ignores every event delivered to it, left queued for it or sent later: the value or exception it finished with stays, and `abort()` of a finished future does nothing. That holds for every delivery through `sim.send_object()` - the run loop delivers so, and a publisher too while the future's `supports_direct_send` stays `False`, the default - whatever subclass or wrapper of `send()` or `finish()` it passes through, and for a direct call of `send()` in which `DSFuture.send()` calls `DSFuture.finish()` itself. A direct call of `send()` which reaches `finish()` otherwise - a subclass' `send()` calls it, or `finish()` is overridden or wrapped - counts as an explicit call. An explicit `finish()` or `fail()` - called by other code - still sets a new value or exception and signals the future again; neither clears the other, so after `fail()` an explicit `finish()` leaves the exception, which waiters still get. An event left queued for a future - e.g. a deadline your code scheduled for it with `sim.schedule_event()`, which raced its reply - keeps the future referenced until it is due and counts as described above; `sim.cleanup(future)` removes it, at O(n). A finished future subscribed in a `CONSUME` tier still consumes each truthy event published to it (its `send()` returns the event). A circuit or a filter handles every event delivered to it in its own `send()`, finished or not (a signaled `LATCH` one answers `True` without evaluating it), and its `finish()` and `fail()` write whenever called; its `finished()` is its signaled state.

DSSim removes everything queued for a process when `finish()` or `fail()` is called while its generator waits at a yield / await (e.g. by another process), as the waits and `sim.timeout()` contexts it waits in did not remove their entries: for a `DSProcess` only when it is its first termination (after one, events are ignored anyway), for a `DSLiteProcess` at every one, and also while its generator runs, as an event queued before must not resume the generator (events sent later still can; `abort()` does not, as it ignores a terminated process). Besides, DSSim cleans up a subscriber which is neither a process, a future nor a generator / coroutine and raised `StopIteration`, and `sim.cleanup()` cleans up when you call it. A cleanup first looks at every queued event, at C speed, so it costs O(queue length).

---

## 5.6 Joining Another Process

!!! note "PubSubLayer2"
    Joining relies on `DSFuture`, which is a PubSubLayer2 primitive.

You can wait for a process to complete from inside another process:

```python
async def master():
    worker = sim.process(worker_gen()).schedule(0)
    result = await sim.wait(cond=worker)   # wait until worker finishes
    print(worker.value)
```

When `cond` is a `DSFuture` (which `DSProcess` is a subtype of), DSSim automatically subscribes to the finish endpoint and resumes only when the future completes.

---

## 5.7 Aborting a Process

!!! note "Both layers"
    `abort()` and `DSAbortException` work in both layers; this section describes `DSProcess.abort()` (PubSubLayer2). `DSLiteProcess.abort()` fails a process which has run none of its code; any other one gets the exception queued (`sim.signal()`), to be raised at its wait when it is delivered. A terminated process of either kind ignores `abort()`.

```python
p.abort()                          # sends DSAbortException into the process
p.abort(MyException("cancelled"))  # send a custom exception
```

Inside the process, `DSAbortException` behaves like any other exception — it can be caught or allowed to propagate:

```python
async def cancellable():
    try:
        await sim.sleep(100)
    except DSAbortException:
        print("I was cancelled, cleaning up")
```

`abort()` returns once the generator has handled the exception, and it does not raise an `Exception` which propagates out of the generator; a `BaseException` which is not an `Exception`, such as `KeyboardInterrupt`, propagates out of `abort()` to its caller, and `abort()` fails nothing with it. An exception which propagates out of it - the abort itself, uncaught, or one raised as the process handles it - fails the process once, with that exception: a `ValueError` fails it as it leaves the generator, as when an event resumed it, and `abort()` does not fail the process again. A process which catches the exception and returns finishes with its return value; one which waits again keeps running.

If the process is terminated as it handles the exception - it calls `finish()` or `fail()` on itself, or a process it calls does - that termination stays (see [Events still queued at termination](#events-still-queued-at-termination)), and `abort()` drops an exception which propagates out of the generator after it, such as the abort, re-raised once the handler finished the process: it neither fails the process with it nor raises it to its caller, which did not cause it. `abort()` of a finished process does nothing - also of one terminated before it started.

If `abort()` is called before the process starts (still in scheduled state), the process is immediately marked as failed without running any generator code.

---

## 5.8 Subscribing to a Publisher Endpoint

!!! note "PubSubLayer2"
    Publisher subscription context managers use delivery tiers and are specific to PubSubLayer2. In LiteLayer2, use `DSLitePub.add_subscriber` directly; there are no tier-based context managers.

A process can register as a subscriber on a `DSPub` endpoint for the duration of a wait. DSSim provides context managers for this:

```python
async def listener(publisher):
    with sim.consume(publisher):          # subscribe to CONSUME phase
        event = await sim.wait(timeout=5)
    # automatically unsubscribed here
```

Available context managers:

| Method | Phase | Meaning |
|---|---|---|
| `sim.observe_pre(pub)` | `PRE` | See all events before consumers |
| `sim.consume(pub)` | `CONSUME` | Compete to consume events |
| `sim.observe_consumed(pub)` | `POST_HIT` | Notified after a consumer accepts |
| `sim.observe_unconsumed(pub)` | `POST_MISS` | Notified when all consumers reject |

These contexts can be combined:

```python
with sim.observe_pre(pub1) + sim.consume(pub2):
    event = await sim.wait(timeout=10)
```

A `DSProcess` used as a subscriber has its own condition stack. Events delivered to the process are checked against the current `cond` before the generator is resumed.

A minimal full example — a producer sends events, a consumer process listens:

```python
from dssim import DSSimulation, DSPub

sim = DSSimulation()
source = sim.publisher(name="source")

async def producer():
    for i in range(3):
        await sim.sleep(1)
        source.signal(i)

async def consumer():
    with sim.consume(source):
        while True:
            val = await sim.wait(timeout=5)
            if val is None:
                break
            print(f"t={sim.time}: got {val}")

sim.process(producer()).schedule(0)
sim.process(consumer()).schedule(0)
sim.run(until=10)
```

### Advanced: Non-consuming subscription via `val=False`

!!! note "PubSubLayer2"
    `val=False` is a PubSubLayer2-only feature. LiteLayer2 has no delivery tiers and no return-value mechanism — every event is delivered to all subscribers unconditionally.

By default, a process subscribed in the `CONSUME` tier claims the event — its `send()` returns `True`, stopping delivery to any subsequent subscribers in that tier. Sometimes you want a process to **receive** the event but deliberately **not claim it**, so the next subscriber still gets a chance.

Pass `val=False` to `sim.wait()`:

```python
async def observer_proc(source):
    with sim.consume(source):
        while True:
            event = await sim.wait(val=False)   # receive event, but do not consume it
            if event is None:
                break
            print(f"t={sim.time}: observed {event}")
```

The `val` is the return value that the process hands back to the publisher's dispatch loop when it is woken. `True` (the default) means "consumed — stop here". `False` means "seen but not consumed — continue to the next subscriber".

The key distinction from `PRE`:

- **`PRE` tier** is intended for pure observers — loggers and probes that watch the stream with no role in processing. PRE always runs before any `CONSUME` decision.
- **`CONSUME` with `val=False`** is intended for pipeline participants — components that genuinely process the event (update state, trigger logic) but must not block other components from also receiving it. Because PRE is guaranteed to have finished before `CONSUME` begins, using `CONSUME` with `val=False` places the component clearly inside the processing tier, after all passive observers have already run.

This PRE / CONSUME separation is a convention, not an enforced rule. DSSim does not prevent a PRE subscriber from having side effects, nor a CONSUME subscriber from using `val=False`. The recommendation exists to keep intent readable: readers of the wiring code can tell at a glance which subscribers are observers and which are active participants.

| `val` | Effect on delivery |
|---|---|
| `True` (default) | Event is consumed; no later subscriber in `CONSUME` sees it |
| `False` | Event passes through; next subscriber in `CONSUME` still gets it |

---

## 5.9 Advanced: Interruptible Context

!!! note "PubSubLayer2"
    `sim.interruptible()` uses condition filtering internally and is available in PubSubLayer2 only.

Sometimes a long sequence of waits should be cleanly interrupted when an external condition fires. The `sim.interruptible()` context manager handles this without scattering `try/except` through every wait:

```python
async def long_task(cancel_signal):
    with sim.interruptible(cond=cancel_signal) as ctx:
        # any wait inside this block can be interrupted
        await sim.sleep(10)
        event = await sim.wait(timeout=5, cond=lambda e: e == "data")
        await sim.sleep(3)
    # after the block:
    if ctx.interrupted():
        print(f"interrupted with value: {ctx.value}")
    else:
        print("completed normally")
```

When an event matches `cancel_signal` during any wait inside the `with` block, a `DSInterruptibleContextError` is raised internally and caught by the context manager. Execution continues after the `with` block. The `ctx.interrupted()` flag and `ctx.value` tell you what happened.

---

## 5.10 Advanced: Timeout Context

!!! note "PubSubLayer2"
    `sim.timeout()` is a `DSProcess` context manager available in PubSubLayer2 only.

`sim.timeout()` lets you set a deadline around a code block:

```python
async def bounded_task():
    with sim.timeout(time=5) as ctx:
        await sim.sleep(3)
        await some_long_operation()
    if ctx.interrupted():
        print("did not finish in time")
```

If the deadline fires before the `with` block exits, a `DSTimeoutContextError` is raised and caught. The `ctx.interrupted()` flag reflects whether the timeout fired.

You can also reschedule the timeout deadline:

```python
with sim.timeout(time=2) as ctx:
    result = await quick_attempt()
    ctx.reschedule(5)  # give more time if first phase succeeded
    result2 = await slow_attempt()
```

---

## 5.11 DSAgent — Process-Centric Components

!!! note "PubSubLayer2"
    `DSAgent` is built on `DSProcess` and is available in PubSubLayer2 only.

`DSAgent` is a base class that bundles a `DSProcess` with queue and resource helper methods. It is the recommended pattern when a component drives its own behavior:

```python
from dssim import DSSimulation, DSAgent

class Worker(DSAgent):
    def __init__(self, work_queue, **kwargs):
        self.work_queue = work_queue
        super().__init__(**kwargs)

    async def process(self):
        while True:
            item = await self.pop(self.work_queue, timeout=float('inf'))
            await self.sim.sleep(1)   # model processing time
            print(f"{self.name}: processed {item}")

sim = DSSimulation()
q = sim.queue(capacity=10)
worker = Worker(q, name="worker", sim=sim)

for i in range(5):
    q.put_nowait(f"task-{i}")

sim.run(until=20)
```

`DSAgent` auto-starts its own process at time 0. The `process()` method can be a coroutine (`async def`) or a generator function (`def ... yield`). Queue and resource helpers (`enter`, `pop`, `get`, `put`, etc.) are available as methods on the agent.

See [Chapter 6](06-components.md) for details on `DSQueue`, `DSContainer`, and `DSResource`.

---

## 5.12 Key Takeaways

- Plain generators and coroutines plus `sleep` are available in both profiles.
- `sim.wait(timeout, cond)` and `check_and_wait` are **PubSubLayer2** — condition filtering with no spurious wakeups.
- `DSProcess` full lifecycle (abort, join via `DSFuture`) is **PubSubLayer2**.
- Publisher subscription context managers (`sim.consume`, `sim.observe_pre`, etc.) are **PubSubLayer2** — they rely on delivery tiers.
- `sim.interruptible()` and `sim.timeout()` are **PubSubLayer2** context managers for bounded cancellation.
- `DSAgent` is the recommended self-driving component pattern and is **PubSubLayer2**.
