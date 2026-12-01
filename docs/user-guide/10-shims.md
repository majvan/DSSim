# Chapter 10: Shim Layers for Other Frameworks

## 10.1 Overview

DSSim provides thin compatibility shims so that code written for other DES frameworks can run on top of DSSim with minimal changes. These shims are API-compatibility layers — they expose familiar class and function names while delegating the actual simulation work to DSSim's engine.

Three shims are available:

| Module | Target framework | Import path |
|---|---|---|
| SimPy shim | SimPy 4 | `dssim.pubsub.parity.simpy` |
| salabim shim | salabim | `dssim.pubsub.parity.salabim` |
| asyncio shim | Python `asyncio` | `dssim.pubsub.parity.asyncio` |

**Scope note**: The shims cover the most common subset of each framework's API. They are designed for migration and experimentation, not as byte-for-byte behavioral clones.

---

## 10.2 SimPy Shim

### 10.2.1 Importing

```python
from dssim.pubsub.parity.simpy import (
    Environment,
    Event,
    Process,
    AnyOf,
    AllOf,
    Resource,
    PriorityResource,
    PreemptiveResource,
    Store,
    FilterStore,
    PriorityStore,
    Interrupt,
)
```

### 10.2.2 Basic SimPy patterns

The shim mirrors the SimPy 4 API surface:

```python
import dssim.pubsub.parity.simpy as simpy

def car(env):
    while True:
        print(f"Start parking at {env.now}")
        yield env.timeout(5)
        print(f"Start driving at {env.now}")
        yield env.timeout(2)

env = simpy.Environment()
env.process(car(env))
env.run(until=15)
```

Key mapped items:

| SimPy | DSSim equivalent |
|---|---|
| `Environment` | shim `Environment` built on `DSSimulation` (`now`, `run(until=)`, `process()`, `timeout()`) |
| `Event` | shim `Event` with `succeed()` / `fail()` / `triggered` / `value` |
| `Process` | shim `Process` with `interrupt()` |
| `AnyOf(env, events)` | shim `AnyOf` |
| `AllOf(env, events)` | shim `AllOf` |
| `Resource` | shim `Resource` |
| `PriorityResource` | shim `PriorityResource` |
| `PreemptiveResource` | shim `PreemptiveResource` |
| `Store` | shim `Store` |
| `FilterStore` | shim `FilterStore` |
| `PriorityStore` | shim `PriorityStore` |

### 10.2.3 Process interruption

SimPy's interrupt pattern is supported:

```python
def interruptible(env):
    try:
        yield env.timeout(10)
    except simpy.Interrupt as i:
        print(f"interrupted: {i.cause}")

def disruptor(env, process):
    yield env.timeout(3)
    process.interrupt("cancel")

env = simpy.Environment()
p = env.process(interruptible(env))
env.process(disruptor(env, p))
env.run()
```

### 10.2.4 AnyOf / AllOf

```python
def waiter(env, e1, e2):
    result = yield env.any_of([e1, e2])
    print(f"one of them fired: {result}")
    result = yield env.all_of([e1, e2])
    print(f"both fired: {result}")
```

---

## 10.3 salabim Shim

The salabim shim exposes salabim-style names on top of DSSim components:

```python
import dssim.pubsub.parity.salabim as sim_sal

class Car(sim_sal.Component):
    async def process(self):
        while True:
            await self.sim.sleep(5)   # park
            await self.sim.sleep(2)   # drive

env = sim_sal.Environment()
Car(name="car_0", sim=env)
env.run(until=15)
```

Mapped names:

| salabim | DSSim equivalent |
|---|---|
| `Environment` | shim `Environment` (`DSSimulation` subclass with `now()`) |
| `Component` | alias to `DSAgent` (auto-schedules `process()`) |
| `ComponentGenerator` | alias to `PCGenerator` |
| `Store` | alias to `DSContainer` |
| `queue(...)` | constructor alias to `DSQueue` |
| `resource(...)` | constructor alias to `DSResource` |
| `priority_resource(...)` | constructor alias to `DSPriorityResource` |
| `state(...)` | constructor alias to `DSState` |

Inside `Component.process()`, use DSSim waits directly (`await self.sim.sleep(...)`, `await self.sim.wait(...)`, or generator equivalents).

---

## 10.4 asyncio Shim

The asyncio shim lets you run DSSim processes as if they were `asyncio` coroutines. It is useful when porting code that uses `asyncio`'s event loop conventions, or when testing async logic without a real event loop:

```python
from dssim.pubsub.parity.asyncio import DSAsyncSimulation, Task, Timeout, CancelledError

sim = DSAsyncSimulation()

async def my_coroutine():
    await sim.sleep(3)
    return 42

task = Task(my_coroutine(), sim=sim)
task.schedule(0)
result = sim.run_until_complete(task)
print(result)   # 42
```

Key classes:

| asyncio | DSSim equivalent |
|---|---|
| `asyncio.get_event_loop()` | `DSAsyncSimulation` instance |
| `asyncio.Task` | `Task(coroutine, sim=sim)` |
| `asyncio.TimeoutError` | `Timeout` context (wraps `DSTimeoutContext`) |
| `asyncio.CancelledError` | `CancelledError` (subclass of `DSAbortException`) |
| `asyncio.Future` | `Future` (a `DSFuture`), made by `sim.create_future()` |
| `asyncio.gather(...)` | `gather(...)`: the awaiter waits for the finish signals of the tasks and futures; a coroutine runs as a `Task` |
| `loop.run_until_complete(coro)` | `sim.run_until_complete(coro)` |
| `loop.run_forever()` | `sim.run_forever()` |

The `DSAsyncSimulation` also supports `create_task`, `create_future`, and `asynccontextmanager` utilities for porting asyncio code.

Cancelling follows asyncio, with the differences below. `future.cancel(msg)` fails the future with `CancelledError(msg)`: `cancelled()` is `True`, `result()` and `exception()` raise the error, each done callback runs once, and every coroutine awaiting the future gets the error raised at its `await` (`abort()` of a native `DSFuture`, by contrast, finishes it with the exception as its value). `task.cancel(msg)` raises `CancelledError(msg)` inside the task's coroutine during the `cancel()` call, where asyncio raises it at the next loop iteration: a task which lets it propagate ends cancelled, and one which catches it and returns ends with its return value. Unlike asyncio, it leaves the future the task awaits pending, and the tasks and futures of a `gather()` the task awaits running. `gather()` counts a cancelled task or future as one which raised `CancelledError`, as asyncio does: the first exception of its awaitables is raised to the awaiter as soon as it happens, while the others run on, or with `return_exceptions=True` the exceptions are returned in the list. An exception which a coroutine lets propagate - also a `CancelledError` from an awaited future or from `gather()` - reaches the caller of `sim.run()` and leaves the task unfinished, as any exception other than a `ValueError` which propagates out of a process (a `ValueError` fails the task as it propagates; see [Chapter 5](05-processes.md)), and the waiters and done callbacks of the failed future which were not notified yet are skipped; asyncio would end the task with the exception (cancelled, for a `CancelledError`), which an `await` or a `gather()` of the task then gets. The shim's `CancelledError` is an `Exception` (a `DSAbortException`), while asyncio's derives directly from `BaseException`, so `except Exception` catches the shim's. When nothing is left to run before its future is done, `sim.run_until_complete()` raises `RuntimeError('Event loop stopped before Future completed.')`, which asyncio raises when its loop is stopped first; with nothing left to run, asyncio's loop would wait for ever instead (`sim.time` is then infinite, as after `sim.run()`).

---

## 10.5 Migration Notes

### From SimPy

1. Replace `import simpy` with `import dssim.pubsub.parity.simpy as simpy`.
2. Most generator-based processes work without change.
3. `env.event()` returns the shim `Event`; use `.value` for the resolved payload.
4. `Resource.request()` / `Resource.release()` context manager semantics are supported.
5. `AnyOf` / `AllOf` are `yield env.any_of(...)` / `yield env.all_of(...)`.

### From salabim

1. Replace `import salabim` with `import dssim.pubsub.parity.salabim as salabim`.
2. Keep component structure, but rewrite wait/control calls to DSSim primitives (`sim.sleep`, `sim.wait`, explicit signaling) inside `process()`.
3. Constructor-style names (`Store`, `queue`, `resource`, `state`) are available in the shim module.
4. `Monitor` / statistics collection: use DSSim probes instead (see [Chapter 9](09-probes.md)).

### Migrating to Native DSSim

After the shim is working, the next step is replacing shim classes with DSSim native equivalents:

- `Environment` → `DSSimulation`
- `Component` → `DSAgent`
- `Store` → `DSQueue` or `DSContainer`
- Generator-only process → generator or `async def` process
- `yield env.timeout(n)` → `await sim.sleep(n)` (async) or `yield from sim.gsleep(n)` (generator)
- `env.event()` → `sim.future()`

---

## 10.6 Key Takeaways

- Three shims let SimPy, salabim, and asyncio code run on DSSim with minimal changes.
- The SimPy shim covers `Environment`, `Event`, `Process`, `AnyOf`/`AllOf`, and the main resource/store types.
- The salabim shim maps `Component` to `DSAgent` and `Environment` to `DSSimulation`.
- The asyncio shim wraps `DSSimulation` with event-loop-like methods and maps `Task`/`Future`/`Timeout`.
- Shims are a migration starting point; native DSSim APIs give access to pubsub, condition filtering, and probes that shims do not expose.
- For a side-by-side capability comparison with SimPy and salabim, see [Chapter 11](11-feature-comparison.md).
