#!/usr/bin/env python3
# Copyright 2026- majvan (majvan@gmail.com)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
'''
Benchmark: DSSim simulator core throughput

Ten scenarios
-------------
1. timed-callbacks : N events at strictly increasing timestamps dispatched to
                     one generator; stresses schedule_event + time_queue pop/dispatch
2. now-burst       : one generator emits N zero-time events via signal;
                     a second generator consumes them — stresses now_queue append + drain
3. now-chain       : a generator reschedules itself via signal N times;
                     stresses zero-time dispatch with dynamic event generation
4. generator-wakeup: a generator yields N times, woken by N zero-time events from a
                     producer generator; stresses coroutine send path in the loop
5. cross-signal    : two waiting processes alternately wake each other with zero-time
                     signals; stresses mutual blocking/unblocking dispatch path
6. bucketed-burst  : K workers, L time buckets; event i is delivered to
                     worker (i % K) at time (i % L); stresses routed fan-out
                     and many-events-per-time-bucket dispatch
7. future-reply    : a client sends each request with a fresh reply future to a
                     server process and waits on the future, which the server
                     finish()es; stresses future creation, the wait on a future
                     and its termination (sim.cleanup() with both queues empty)
8. early-wakeup    : W watchdogs wait with a timeout (gwait), each deadline in a
                     time bucket of its own; a kicker wakes all W every time unit,
                     before their deadlines; stresses cancelling the timeout of a
                     wait woken early
9. spawn-wait      : P processes are spawned at t=0; each starts and blocks in an
                     untimed wait, so the run ends with all P alive and waiting;
                     stresses process creation + start-up, and reports the memory
                     a live waiting process holds
10. batch-drain    : a producer signals a burst of B messages per time step; the
                     consumer takes the first with gwait() and drains the rest
                     with gwait(0) until one times out; stresses zero-timeout
                     waits woken in their own time step (each cancels a timeout
                     due now)

Each scenario is measured for three DSSim configurations:
  - raw        : DSSimulation(layer2=None), schedule_event(), plain yield
  - LiteLayer2 : DSSimulation(layer2=LiteLayer2), sim.schedule(), yield from sim.gwait()
  - PubSubLayer2: DSSimulation(layer2=PubSubLayer2), sim.schedule() → DSProcess,
                  yield from sim.gwait(cond=AlwaysTrue)
Scenario 7 has the PubSubLayer2 row only: futures (sim.future()) need PubSubLayer2.
Scenario 8 has no raw row: a timed wait (sim.gwait(timeout)) needs a layer2.
Scenario 9 has a fourth DSSim row, LiteProcess: DSSimulation(layer2=LiteLayer2),
sim.process(gen).schedule(0) → DSLiteProcess, yield from sim.gwait(). All rows of
scenario 9 start on a collected heap and make one untimed warm-up run (bench_warm()):
the cyclic GC frees a run's DSProcess / SimPy / salabim population during the next
run, the first timed one included.
Scenario 10 has no raw row (as scenario 8): sim.gwait(0) needs a layer2.

SimPy and salabim 23 are included once per scenario for comparison.

Metrics per scenario
--------------------
- events/s  : N / mean wall-clock seconds (scenario 7: requests / s,
              scenario 9: processes spawned and started / s)
- mean ms   : average wall-clock time over REPEATS runs
- min ms    : fastest run (best-case, least OS noise)
- B/proc    : (spawn-wait only) bytes a live waiting process holds: tracemalloc
              after gc.collect() over one extra untimed run per row (after a
              100-process warm-up run), handles list excluded
'''

import sys
import os
import time
import statistics
import argparse
import gc
import tracemalloc
from contextlib import contextmanager


sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------
N_EVENTS = 100_000  # logical events per scenario run
REPEATS  = 20       # independent timed runs; we report mean + min
BUCKET_PROC_COUNT = 10   # K (number of target processes) for scenario 6
BUCKET_COUNT = 100       # L (number of time buckets) for scenario 6
FUTURE_REQUESTS = 50_000  # requests (logical ops) for scenario 7; each one creates a future
WATCHDOG_COUNT = 10      # W (number of watchdog processes) for scenario 8
WATCHDOG_TIMEOUT = 2     # T for scenario 8: watchdog i waits T + (i + 0.5) / W (kicked every 1, so an integer T >= 1)
SPAWN_PROC_COUNT = 20_000  # P (number of processes left alive and waiting) for scenario 9
DRAIN_BATCH = 10         # B (messages per time step) for scenario 10

_simpy = None
_salabim = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def bench(fn, *args, **kwargs):
    '''Run fn(*args) REPEATS times; return (min_sec, mean_sec, stdev_sec, total_sec).'''
    times = []
    for _ in range(REPEATS):
        t0 = time.perf_counter()
        fn(*args, **kwargs)
        times.append(time.perf_counter() - t0)
    return min(times), statistics.mean(times), statistics.stdev(times), sum(times)


def report(label, n, min_t, mean_t, stdev_t, total_t):
    print(f'  {label:<26s}  {n/mean_t:>10,.0f} ev/s'
          f'  mean = {mean_t*1e3:7.2f} ± {stdev_t*1e3:3.2f} ms   min = {min_t*1e3:7.2f} ms'
          f'  total = {total_t:6.2f} s')


def bench_warm(fn, *args):
    '''
    bench() for a run that leaves a population of processes behind: once dropped it is cyclic
    garbage (DSProcess, SimPy, salabim), which the cyclic GC collects during a later run.  Starts
    on a collected heap and makes one untimed warm-up run, so that every timed run collects
    exactly one population of its own row (the previous run's; the warm-up's for the first
    one) and none of the row before.
    '''
    gc.collect()
    fn(*args)
    return bench(fn, *args)


def bench_memory(fn, n):
    '''
    Bytes still allocated per process after one run of fn(n), which returns the handles of the
    n processes it left alive and waiting: tracemalloc after gc.collect(), the handles list
    itself excluded.  A small untimed warm-up run first keeps one-off allocations (caches,
    specialisation) out of the count.
    '''
    fn(min(n, 100))
    gc.collect()
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        handles = fn(n)
        gc.collect()
        traced = tracemalloc.get_traced_memory()[0] - base - sys.getsizeof(handles)
    finally:
        tracemalloc.stop()
    del handles
    gc.collect()  # collect the population here, not inside whatever runs next
    return traced / n


def report_memory(label, n, per_proc):
    print(f'  {label:<26s}  {per_proc:>10,.0f} B/proc'
          f'  ({per_proc * n / 1e6:6.1f} MB for {n:,} waiting processes)')


# ===========================================================================
# DSSim — raw (layer2=None)
# ===========================================================================
from dssim import DSSimulation
from dssim.timequeue import TQBinTree, TQBisect

ACTIVE_TQ_VARIANTS = [('TQBinTree', TQBinTree)]


@contextmanager
def _with_timequeue(tq_cls):
    '''Temporarily force DSSimulation default timequeue class in this module.'''
    global DSSimulation
    base_cls = DSSimulation

    class _DSSimulationWithTQ(base_cls):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault('timequeue', tq_cls)
            super().__init__(*args, **kwargs)

    DSSimulation = _DSSimulationWithTQ
    try:
        yield
    finally:
        DSSimulation = base_cls


def report_dssim_tq(label, n, fn, *args):
    for tq_name, tq_cls in ACTIVE_TQ_VARIANTS:
        with _with_timequeue(tq_cls):
            report(f'{label} [{tq_name}]', n, *bench(fn, *args))


def report_dssim_tq_warm(label, n, fn, *args):
    '''report_dssim_tq() with bench_warm(), for a row whose run leaves a population of processes.'''
    for tq_name, tq_cls in ACTIVE_TQ_VARIANTS:
        with _with_timequeue(tq_cls):
            report(f'{label} [{tq_name}]', n, *bench_warm(fn, *args))


def report_dssim_tq_memory(label, n, fn):
    for tq_name, tq_cls in ACTIVE_TQ_VARIANTS:
        with _with_timequeue(tq_cls):
            report_memory(f'{label} [{tq_name}]', n, bench_memory(fn, n))


def dssim_raw_timed_callbacks(n):
    '''
    Schedules N events at strictly increasing timestamps, all dispatched to
    one generator.  Stresses schedule_event + time_queue pop/dispatch.
    '''
    sim = DSSimulation(layer2=None)
    handled = 0

    def sink():
        nonlocal handled
        while True:
            yield
            handled += 1

    consumer = sink()
    sim.schedule_event(0, None, consumer)  # sim.signal(None, consumer) possible, too
    for i in range(n):
        sim.schedule_event(i + 1, i, consumer)
    sim.run()
    assert handled == n, f'raw timed-callbacks: expected {n}, got {handled}'


def dssim_raw_now_burst(n):
    '''
    One scheduled generator emits N zero-time events via signal;
    a second generator consumes them.  Stresses now_queue append + drain.
    '''
    sim = DSSimulation(layer2=None)
    handled = 0

    def sink():
        nonlocal handled
        while True:
            yield
            handled += 1

    def burst(sink_cb):
        for _ in range(n):
            sim.signal(None, sink_cb)

    sink_cb = sink()
    sim.schedule_event(0, None, sink_cb)  # sim.signal(None, sink_cb) possible, too
    burst_cb = burst(sink_cb)
    sim.schedule_event(0, None, burst_cb)  # sim.signal(None, burst_cb) possible, too
    sim.run()
    assert handled == n, f'raw now-burst: expected {n}, got {handled}'


def dssim_raw_now_chain(n):
    '''
    One generator reschedules itself via signal until N iterations.
    Stresses zero-time dispatch with dynamic event generation.
    '''
    sim = DSSimulation(layer2=None)
    fired = 0
    chain_cb = None

    def chain():
        nonlocal fired, chain_cb
        while True:
            yield
            fired += 1
            if fired < n:
                sim.signal(None, chain_cb)

    chain_cb = chain()
    sim.schedule_event(0, None, chain_cb)  # sim.signal(None, chain_cb) possible, too
    sim.schedule_event(0, None, chain_cb)  # pass first yield; sim.signal(None, chain_cb) possible, too
    sim.run()
    assert fired == n, f'raw now-chain: expected {n}, got {fired}'


def dssim_raw_generator_wakeup(n):
    '''
    A generator yields N times; a producer generator schedules N zero-time
    events to it.  Stresses coroutine send path in the simulation loop.
    '''
    sim = DSSimulation(layer2=None)
    received = 0
    waiter_ref = None

    def waiter():
        nonlocal received
        for _ in range(n):
            yield
            received += 1

    def producer():
        for i in range(n):
            sim.signal(i, waiter_ref)

    waiter_ref = waiter()
    sim.schedule_event(0, None, waiter_ref)  # sim.signal(None, waiter_ref) possible, too
    producer_gen = producer()
    sim.schedule_event(0, None, producer_gen)  # sim.signal(None, producer_gen) possible, too
    sim.run()
    assert received == n, f'raw generator-wakeup: expected {n}, got {received}'


def dssim_raw_cross_signal(n):
    '''
    Two generators wait on each other and alternately wake each other via
    signal.  Each received signal counts as one step; total steps == N.
    '''
    sim = DSSimulation(layer2=None)
    total = 0
    a_cb = None
    b_cb = None

    def proc_a():
        nonlocal total, b_cb
        while True:
            yield
            total += 1
            if total < n:
                sim.signal(None, b_cb)

    def proc_b():
        nonlocal total, a_cb
        while True:
            yield
            total += 1
            if total < n:
                sim.signal(None, a_cb)

    a_cb = proc_a()
    b_cb = proc_b()
    sim.schedule_event(0, None, a_cb)  # prime to first yield; sim.signal(None, a_cb) possible, too
    sim.schedule_event(0, None, b_cb)  # prime to first yield; sim.signal(None, b_cb) possible, too
    sim.schedule_event(0, None, a_cb)  # seed ping-pong; sim.signal(None, a_cb) possible, too
    sim.run()
    assert total == n, f'raw cross-signal: expected {n}, got {total}'


def dssim_raw_bucketed_burst(n, k, l):
    '''
    K workers, L time buckets. Event i targets worker (i % K) at time (i % L).
    '''
    sim = DSSimulation(layer2=None)
    process_count = max(1, k)
    bucket_count = max(1, l)
    hits = [0] * process_count
    workers = []

    def worker(idx):
        while True:
            yield
            hits[idx] += 1

    for idx in range(process_count):
        w = worker(idx)
        workers.append(w)
        sim.schedule_event(0, None, w)  # prime worker

    for i in range(n):
        sim.schedule_event(i % bucket_count, i, workers[i % process_count])

    sim.run()
    assert sum(hits) == n, f'raw bucketed-burst: expected {n}, got {sum(hits)}'


def dssim_raw_spawn_wait(n):
    '''
    P = n generators are spawned at t=0 (each primed by schedule_event); each starts
    and blocks at a plain yield, so the run ends with all P alive and waiting.
    Stresses spawn + start-up.  Returns the generators, which a model keeps to
    wake them later; bench_memory() measures them.
    '''
    sim = DSSimulation(layer2=None)
    started = 0

    def client():
        nonlocal started
        started += 1
        yield  # wait for a wakeup; this run sends none

    clients = [client() for _ in range(n)]
    for c in clients:
        sim.schedule_event(0, None, c)  # start: runs the client to its first yield
    sim.run()
    assert started == n, f'raw spawn-wait: expected {n}, got {started}'
    return clients


# ===========================================================================
# DSSim — LiteLayer2
# ===========================================================================
from dssim import LiteLayer2


def dssim_lite_timed_callbacks(n):
    '''
    Schedules N events at strictly increasing timestamps, all dispatched to
    one generator.  Uses sim.schedule() and yield from sim.gwait().
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    handled = 0

    def sink():
        nonlocal handled
        while True:
            yield from sim.gwait()
            handled += 1

    consumer = sink()
    sim.schedule(0, consumer)           # prime: advances consumer to first gwait
    for i in range(n):
        sim.schedule(i + 1, consumer)   # wake consumer N times
    sim.run()
    assert handled == n, f'lite timed-callbacks: expected {n}, got {handled}'


def dssim_lite_now_burst(n):
    '''
    One scheduled generator emits N zero-time events via signal;
    a second generator consumes them.  Stresses now_queue append + drain.
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    handled = 0

    def sink():
        nonlocal handled
        while True:
            yield from sim.gwait()
            handled += 1

    def burst():
        for _ in range(n):
            sim.signal(None, sink_cb)
        yield from sim.gwait()  # suspend after emitting all events

    sink_cb = sink()
    sim.schedule(0, sink_cb)    # prime sink first so it is ready to receive
    sim.schedule(0, burst())    # burst runs its loop then suspends
    sim.run()
    assert handled == n, f'lite now-burst: expected {n}, got {handled}'


def dssim_lite_now_chain(n):
    '''
    One generator reschedules itself via signal until N iterations.
    Stresses zero-time dispatch with dynamic event generation.
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    fired = 0

    def chain():
        nonlocal fired, chain_cb
        while True:
            yield from sim.gwait()
            fired += 1
            if fired < n:
                sim.signal(None, chain_cb)

    chain_cb = chain()
    sim.schedule(0, chain_cb)   # prime: advances chain_cb to first gwait
    sim.schedule(0, chain_cb)   # trigger first iteration
    sim.run()
    assert fired == n, f'lite now-chain: expected {n}, got {fired}'


def dssim_lite_generator_wakeup(n):
    '''
    A generator yields N times; a producer generator schedules N zero-time
    events to it.  Stresses coroutine send path in the simulation loop.
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    received = 0

    def waiter():
        nonlocal received
        for _ in range(n):
            yield from sim.gwait()
            received += 1

    def producer():
        for i in range(n):
            sim.signal(i, waiter_ref)
        yield from sim.gwait()  # suspend after scheduling all events

    waiter_ref = waiter()
    sim.schedule(0, waiter_ref)  # prime waiter
    sim.schedule(0, producer())  # producer fills now_queue then suspends
    sim.run()
    assert received == n, f'lite generator-wakeup: expected {n}, got {received}'


def dssim_lite_cross_signal(n):
    '''
    Two LiteLayer2 generators alternately wake each other via signal while
    both spend most of their time blocked in gwait().
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    total = 0
    a_cb = None
    b_cb = None

    def proc_a():
        nonlocal total, b_cb
        while True:
            yield from sim.gwait()
            total += 1
            if total < n:
                sim.signal(None, b_cb)

    def proc_b():
        nonlocal total, a_cb
        while True:
            yield from sim.gwait()
            total += 1
            if total < n:
                sim.signal(None, a_cb)

    a_cb = proc_a()
    b_cb = proc_b()
    sim.schedule(0, a_cb)  # prime to first gwait
    sim.schedule(0, b_cb)  # prime to first gwait
    sim.schedule_event(0, None, a_cb) # seed ping-pong
    sim.run()
    assert total == n, f'lite cross-signal: expected {n}, got {total}'


def dssim_lite_bucketed_burst(n, k, l):
    '''
    K workers, L time buckets. Event i targets worker (i % K) at time (i % L).
    LiteLayer2 variant.
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    process_count = max(1, k)
    bucket_count = max(1, l)
    hits = [0] * process_count
    workers = []

    def worker(idx):
        while True:
            yield from sim.gwait()
            hits[idx] += 1

    for idx in range(process_count):
        workers.append(sim.schedule(0, worker(idx)))

    for i in range(n):
        sim.schedule_event(i % bucket_count, i, workers[i % process_count])

    sim.run()
    assert sum(hits) == n, f'lite bucketed-burst: expected {n}, got {sum(hits)}'


def dssim_lite_early_wakeup(n, w, t):
    '''
    W watchdog generators each wait for a kick with yield from sim.gwait(timeout);
    watchdog i has timeout T + (i + 0.5) / W, so the deadlines differ from each
    other and from the kicker's whole-number ticks: every timeout has a time-queue
    bucket of its own.  A kicker generator kicks them round-robin via signal, all
    W once per time unit, before any deadline: every wait is woken early and
    cancels its timeout.  Stresses the cancel of the timeout of an early-woken wait.
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    process_count = max(1, w)
    kicked = 0
    watchdogs = []

    def watchdog(timeout):
        nonlocal kicked
        while True:
            event = yield from sim.gwait(timeout)
            if event is None:  # no kick in time (after the last kick): the watchdog fires
                return
            kicked += 1

    def kicker():
        for i in range(n):
            sim.signal(i, watchdogs[i % process_count])
            if (i + 1) % process_count == 0:
                yield from sim.gwait(1)  # next round of kicks one time unit later

    for idx in range(process_count):
        watchdogs.append(sim.schedule(0, watchdog(t + (idx + 0.5) / process_count)))
    sim.schedule(0, kicker())
    sim.run()
    assert kicked == n, f'lite early-wakeup: expected {n}, got {kicked}'


def dssim_lite_spawn_wait(n):
    '''
    P = n generators are spawned at t=0 with sim.schedule(); each starts and blocks
    in yield from sim.gwait(), so the run ends with all P alive and waiting.
    Stresses spawn + start-up.  Returns the generators for bench_memory().
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    started = 0

    def client():
        nonlocal started
        started += 1
        yield from sim.gwait()  # wait for a wakeup; this run sends none

    clients = [sim.schedule(0, client()) for _ in range(n)]
    sim.run()
    assert started == n, f'lite spawn-wait: expected {n}, got {started}'
    return clients


def dssim_lite_process_spawn_wait(n):
    '''
    As dssim_lite_spawn_wait, with each generator wrapped in DSLiteProcess
    (sim.process(gen).schedule(0)), LiteLayer2's process object.
    Returns the processes for bench_memory().
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    started = 0

    def client():
        nonlocal started
        started += 1
        yield from sim.gwait()  # wait for a wakeup; this run sends none

    clients = [sim.process(client()).schedule(0) for _ in range(n)]
    sim.run()
    assert started == n, f'lite-process spawn-wait: expected {n}, got {started}'
    return clients


def dssim_lite_batch_drain(n, b):
    '''
    A producer signals a burst of B messages per time step; the consumer
    blocks in gwait() until the first one, then drains the rest of the step
    with gwait(0) until one times out (the batch is complete).  Each gwait(0)
    but the last of a step is woken by a message of its own time step, which
    cancels its timeout due now.  LiteLayer2 variant.
    '''
    sim = DSSimulation(layer2=LiteLayer2)
    received = 0
    batches = 0

    def consumer():
        nonlocal received, batches
        while True:
            yield from sim.gwait()                        # the first message of a time step
            received += 1
            while (yield from sim.gwait(0)) is not None:  # the rest of that step's burst
                received += 1
            batches += 1                                  # gwait(0) timed out: the batch is complete

    def producer():
        for first in range(0, n, b):
            for i in range(first, min(first + b, n)):
                sim.signal(i, consumer_ref)               # message i (never None: None is a timeout)
            yield from sim.gwait(1)                       # next time step

    consumer_ref = sim.schedule(0, consumer())  # prime consumer first so it waits for the first burst
    sim.schedule(0, producer())
    sim.run()
    assert received == n, f'lite batch-drain: expected {n}, got {received}'
    assert batches == (n + b - 1) // b, f'lite batch-drain: expected {(n + b - 1) // b} batches, got {batches}'


# ===========================================================================
# DSSim — PubSubLayer2
# ===========================================================================
from dssim import PubSubLayer2
from dssim.pubsub.base import AlwaysTrue


def dssim_pubsub_timed_callbacks(n):
    '''
    Schedules N events at strictly increasing timestamps, all dispatched to
    one process.  Uses sim.schedule() → DSProcess and yield from sim.gwait(cond=AlwaysTrue).
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    handled = 0

    def sink():
        nonlocal handled
        while True:
            yield from sim.gwait(cond=AlwaysTrue)
            handled += 1

    consumer = sim.schedule(0, sink())      # returns DSProcess
    for i in range(n):
        sim.schedule_event(i + 1, i, consumer)  # wake the DSProcess N times
    sim.run()
    assert handled == n, f'pubsub timed-callbacks: expected {n}, got {handled}'


def dssim_pubsub_now_burst(n):
    '''
    One scheduled process emits N zero-time events via signal;
    a second process consumes them.  Stresses now_queue append + drain.
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    handled = 0

    def sink():
        nonlocal handled
        while True:
            yield from sim.gwait(cond=AlwaysTrue)
            handled += 1

    def burst(sink_process):
        for _ in range(n):
            sim.signal(None, sink_process)
        yield from sim.gwait(cond=AlwaysTrue)  # suspend after emitting all events

    sink_process = sim.schedule(0, sink())          # prime sink, get DSProcess
    sim.schedule(0, burst(sink_process))            # burst targets DSProcess
    sim.run()
    assert handled == n, f'pubsub now-burst: expected {n}, got {handled}'


def dssim_pubsub_now_chain(n):
    '''
    One process reschedules itself via signal until N iterations.
    Stresses zero-time dispatch with dynamic event generation.
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    fired = 0

    def chain():
        nonlocal fired, chain_process
        while True:
            yield from sim.gwait(cond=AlwaysTrue)
            fired += 1
            if fired < n:
                sim.signal(None, chain_process)

    chain_process = sim.schedule(0, chain())    # prime, get DSProcess
    sim.schedule_event(0, None, chain_process)  # add first kick-up; sim.signal(None, chain_process) possible too
    sim.run() 
    assert fired == n, f'pubsub now-chain: expected {n}, got {fired}'


def dssim_pubsub_generator_wakeup(n):
    '''
    A process yields N times; a producer process schedules N zero-time
    events to it.  Stresses coroutine send path in the simulation loop.
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    received = 0

    def waiter():
        nonlocal received
        for _ in range(n):
            yield from sim.gwait(cond=AlwaysTrue)
            received += 1

    def producer(waiter_process):
        for i in range(n):
            sim.signal(i, waiter_process)
        yield from sim.gwait(cond=AlwaysTrue)  # suspend after scheduling all events

    waiter_process = sim.schedule(0, waiter())      # prime waiter, get DSProcess
    sim.schedule(0, producer(waiter_process))       # producer targets DSProcess
    sim.run()
    assert received == n, f'pubsub generator-wakeup: expected {n}, got {received}'


def dssim_pubsub_cross_signal(n):
    '''
    Two DSProcesses alternately wake each other via signal while both block
    in gwait(cond=AlwaysTrue) between wakeups.
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    total = 0
    a_proc = None
    b_proc = None

    def proc_a():
        nonlocal total, b_proc
        while True:
            yield from sim.gwait(cond=AlwaysTrue)
            total += 1
            if total < n:
                sim.signal(None, b_proc)

    def proc_b():
        nonlocal total, a_proc
        while True:
            yield from sim.gwait(cond=AlwaysTrue)
            total += 1
            if total < n:
                sim.signal(None, a_proc)

    a_proc = sim.schedule(0, proc_a())      # prime to first gwait
    b_proc = sim.schedule(0, proc_b())      # prime to first gwait
    # Seed via time-queue at t=0 (inserted after starters) so both DSProcesses
    # are initialized before the first cross-signal is delivered.
    sim.schedule_event(0, None, a_proc)  # sim.signal(None, a_proc) possible, too
    sim.run()
    assert total == n, f'pubsub cross-signal: expected {n}, got {total}'


def dssim_pubsub_bucketed_burst(n, k, l):
    '''
    K workers, L time buckets. Event i targets worker (i % K) at time (i % L).
    PubSubLayer2 variant.
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    process_count = max(1, k)
    bucket_count = max(1, l)
    hits = [0] * process_count
    workers = []

    def worker(idx):
        while True:
            yield from sim.gwait(cond=AlwaysTrue)
            hits[idx] += 1

    for idx in range(process_count):
        workers.append(sim.schedule(0, worker(idx)))

    for i in range(n):
        sim.schedule_event(i % bucket_count, i, workers[i % process_count])

    sim.run()
    assert sum(hits) == n, f'pubsub bucketed-burst: expected {n}, got {sum(hits)}'


def dssim_pubsub_future_reply(n):
    '''
    A client sends N requests to a server process, each with a fresh reply
    future (sim.future()), and waits on it with reply.gwait(); the server
    resolves it with finish().  One request is in flight at a time, so the
    queues are empty whenever finish() cleans the future up (sim.cleanup()).
    Stresses future creation, the wait on a future and its termination.
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    replied = 0

    def server():
        while True:
            request, reply = yield from sim.gwait(cond=AlwaysTrue)
            reply.finish(request)                   # resolve the client's future

    def client(server_process):
        nonlocal replied
        for i in range(n):
            reply = sim.future()
            sim.signal((i, reply), server_process)  # hand the request over
            yield from reply.gwait()                # woken when the server finishes it
            if reply.value == i:
                replied += 1

    server_process = sim.schedule(0, server())      # prime server, get DSProcess
    sim.schedule(0, client(server_process))         # client targets DSProcess
    sim.run()
    assert replied == n, f'pubsub future-reply: expected {n}, got {replied}'


def dssim_pubsub_early_wakeup(n, w, t):
    '''
    W watchdog processes each wait for a kick with
    yield from sim.gwait(timeout, cond=AlwaysTrue); watchdog i has timeout
    T + (i + 0.5) / W, so every deadline has a time-queue bucket of its own.
    A kicker process kicks them round-robin via signal, all W once per time unit,
    before any deadline: every wait is woken early and cancels its timeout.
    PubSubLayer2 variant.
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    process_count = max(1, w)
    kicked = 0
    watchdogs = []

    def watchdog(timeout):
        nonlocal kicked
        while True:
            event = yield from sim.gwait(timeout, cond=AlwaysTrue)
            if event is None:  # no kick in time (after the last kick): the watchdog fires
                return
            kicked += 1

    def kicker():
        for i in range(n):
            sim.signal(i, watchdogs[i % process_count])
            if (i + 1) % process_count == 0:
                yield from sim.gwait(1, cond=AlwaysTrue)  # next round one time unit later

    for idx in range(process_count):
        watchdogs.append(sim.schedule(0, watchdog(t + (idx + 0.5) / process_count)))
    sim.schedule(0, kicker())
    sim.run()
    assert kicked == n, f'pubsub early-wakeup: expected {n}, got {kicked}'


def dssim_pubsub_spawn_wait(n):
    '''
    P = n DSProcesses are spawned at t=0 with sim.schedule(); each starts and blocks
    in gwait(cond=AlwaysTrue), so the run ends with all P alive and waiting.
    Stresses DSProcess creation + start-up (through its one-shot starter).
    Returns the processes for bench_memory().
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    started = 0

    def client():
        nonlocal started
        started += 1
        yield from sim.gwait(cond=AlwaysTrue)  # wait for a wakeup (sim.signal(x, process)); this run sends none

    clients = [sim.schedule(0, client()) for _ in range(n)]
    sim.run()
    assert started == n, f'pubsub spawn-wait: expected {n}, got {started}'
    return clients


def dssim_pubsub_batch_drain(n, b):
    '''
    A producer process signals a burst of B messages per time step; the
    consumer process blocks in gwait(cond=AlwaysTrue) until the first one,
    then drains the rest of the step with gwait(0, cond=AlwaysTrue) until one
    times out.  Each gwait(0) but the last of a step is woken by a message of
    its own time step, which cancels its timeout due now.  PubSubLayer2 variant.
    '''
    sim = DSSimulation(layer2=PubSubLayer2)
    received = 0
    batches = 0

    def consumer():
        nonlocal received, batches
        while True:
            yield from sim.gwait(cond=AlwaysTrue)                          # the first message of a time step
            received += 1
            while (yield from sim.gwait(0, cond=AlwaysTrue)) is not None:  # the rest of that step's burst
                received += 1
            batches += 1                                                   # gwait(0) timed out: the batch is complete

    def producer(consumer_process):
        for first in range(0, n, b):
            for i in range(first, min(first + b, n)):
                sim.signal(i, consumer_process)       # message i (never None: None is a timeout)
            yield from sim.gwait(1, cond=AlwaysTrue)  # next time step

    consumer_process = sim.schedule(0, consumer())    # prime consumer first, get DSProcess
    sim.schedule(0, producer(consumer_process))
    sim.run()
    assert received == n, f'pubsub batch-drain: expected {n}, got {received}'
    assert batches == (n + b - 1) // b, f'pubsub batch-drain: expected {(n + b - 1) // b} batches, got {batches}'


# ===========================================================================
# SimPy
# ===========================================================================
def simpy_timed_callbacks(n):
    '''
    N SimPy timeout events at strictly increasing times dispatched via callbacks.
    '''
    env = _simpy.Environment()
    handled = 0

    def sink(event):
        nonlocal handled
        handled += 1

    for i in range(n):
        ev = env.timeout(i + 1, value=i)
        ev.callbacks.append(sink)
    env.run()
    assert handled == n, f'simpy timed-callbacks: expected {n}, got {handled}'


def simpy_now_burst(n):
    '''
    A seed callback emits N timeout(0) events; a second callback counts each.
    '''
    env = _simpy.Environment()
    handled = 0

    def sink(event):
        nonlocal handled
        handled += 1

    def burst(event):
        for _ in range(n):
            ev = env.timeout(0)
            ev.callbacks.append(sink)

    seed = env.timeout(0)
    seed.callbacks.append(burst)
    env.run()
    assert handled == n, f'simpy now-burst: expected {n}, got {handled}'


def simpy_now_chain(n):
    '''
    A callback reschedules itself via timeout(0) until N iterations.
    '''
    env = _simpy.Environment()
    fired = 0

    def chain(event):
        nonlocal fired
        fired += 1
        if fired < n:
            ev = env.timeout(0)
            ev.callbacks.append(chain)

    seed = env.timeout(0)
    seed.callbacks.append(chain)
    env.run()
    assert fired == n, f'simpy now-chain: expected {n}, got {fired}'


def simpy_process_wakeup(n):
    '''
    A SimPy process waits on a shared event N times; producer recreates and
    triggers the event each iteration with timeout(0) between each.
    '''
    env = _simpy.Environment()
    received = 0
    wakeup = env.event()

    def waiter():
        nonlocal received, wakeup
        for _ in range(n):
            yield wakeup
            received += 1
            wakeup = env.event()

    def producer():
        for i in range(n):
            wakeup.succeed(i)
            yield env.timeout(0)

    env.process(waiter())
    env.process(producer())
    env.run()
    assert received == n, f'simpy process-wakeup: expected {n}, got {received}'


def simpy_cross_signal(n):
    '''
    Two SimPy processes alternately wake each other by succeeding each
    other's event, then block again on a fresh event.
    '''
    env = _simpy.Environment()
    total = {'n': 0}
    wake = {'a': env.event(), 'b': env.event()}

    def proc_a():
        while True:
            yield wake['a']
            wake['a'] = env.event()
            total['n'] += 1
            if total['n'] < n:
                wake['b'].succeed(None)
            else:
                break

    def proc_b():
        while True:
            yield wake['b']
            wake['b'] = env.event()
            total['n'] += 1
            if total['n'] < n:
                wake['a'].succeed(None)
            else:
                break

    env.process(proc_a())
    env.process(proc_b())
    wake['a'].succeed(None)  # seed ping-pong
    env.run()
    assert total['n'] == n, f'simpy cross-signal: expected {n}, got {total["n"]}'


def simpy_bucketed_burst(n, k, l):
    '''
    K workers, L time buckets. Event i targets worker (i % K) at time (i % L).
    SimPy variant.
    '''
    from collections import deque
    env = _simpy.Environment()
    process_count = max(1, k)
    bucket_count = max(1, l)
    hits = [0] * process_count
    mailboxes = [deque() for _ in range(process_count)]
    wakeup = [env.event() for _ in range(process_count)]

    def worker(idx):
        while True:
            if not mailboxes[idx]:
                ev = wakeup[idx]
                yield ev
                wakeup[idx] = env.event()
            while mailboxes[idx]:
                mailboxes[idx].popleft()
                hits[idx] += 1

    def deliver(idx, payload):
        # callback invoked when timeout fires
        was_empty = not mailboxes[idx]
        mailboxes[idx].append(payload)
        if was_empty and not wakeup[idx].triggered:
            wakeup[idx].succeed(None)

    for idx in range(process_count):
        env.process(worker(idx))

    for i in range(n):
        target = i % process_count
        ev = env.timeout(i % bucket_count, value=i)
        ev.callbacks.append(lambda event, idx=target, val=i: deliver(idx, val))

    env.run()
    assert sum(hits) == n, f'simpy bucketed-burst: expected {n}, got {sum(hits)}'


def simpy_future_reply(n):
    '''
    A client sends N requests to a server process, each with a fresh reply
    event (env.event(), SimPy's future), and waits on it; the server
    resolves it with succeed().  The server waits on an inbox event, which
    it renews for each request.
    '''
    env = _simpy.Environment()
    replied = 0
    inbox = {'ev': env.event()}

    def server():
        while True:
            request, reply = yield inbox['ev']
            inbox['ev'] = env.event()
            reply.succeed(request)                  # resolve the client's future

    def client():
        nonlocal replied
        for i in range(n):
            reply = env.event()
            inbox['ev'].succeed((i, reply))         # hand the request over
            value = yield reply                     # woken when the server succeeds it
            if value == i:
                replied += 1

    env.process(server())
    env.process(client())
    env.run()
    assert replied == n, f'simpy future-reply: expected {n}, got {replied}'


def simpy_early_wakeup(n, w, t):
    '''
    W watchdog processes each wait for a kick or their timeout,
    yield kick | env.timeout(timeout) (AnyOf), timeouts as in the DSSim rows;
    a kicker process succeeds their kick events round-robin, all W once per time
    unit, before any deadline.  SimPy cannot cancel a timeout: each early wake
    leaves its timeout in the event heap until it expires, so the heap holds about
    W * (T + 1) of them (bounded).
    '''
    env = _simpy.Environment()
    process_count = max(1, w)
    kicked = 0
    kicks = [None] * process_count

    def watchdog(idx, timeout):
        nonlocal kicked
        while True:
            kick = kicks[idx] = env.event()
            yield kick | env.timeout(timeout)
            if not kick.triggered:  # no kick in time (after the last kick): the watchdog fires
                return
            kicked += 1

    def kicker():
        for i in range(n):
            kicks[i % process_count].succeed(i)
            if (i + 1) % process_count == 0:
                yield env.timeout(1)

    for idx in range(process_count):
        env.process(watchdog(idx, t + (idx + 0.5) / process_count))
    env.process(kicker())
    env.run()
    assert kicked == n, f'simpy early-wakeup: expected {n}, got {kicked}'


def simpy_spawn_wait(n):
    '''
    P = n SimPy processes start at t=0; each blocks on its own wakeup event, which
    the model keeps to wake it later (as DSSim keeps the process), so the run
    ends with all P alive and waiting.  Returns the events for bench_memory().
    '''
    env = _simpy.Environment()
    started = 0

    def client(wakeup):
        nonlocal started
        started += 1
        yield wakeup  # this run never triggers it

    wakeups = [env.event() for _ in range(n)]
    for wakeup in wakeups:
        env.process(client(wakeup))
    env.run()
    assert started == n, f'simpy spawn-wait: expected {n}, got {started}'
    return wakeups


def simpy_batch_drain(n, b):
    '''
    A producer process puts a burst of B items per time step into an
    unbounded Store; the consumer waits for the first with store.get(), then
    drains the rest of the step with store.get() | env.timeout(0) until the
    timeout wins, and cancels that get.  SimPy never cancels a timeout: each
    Timeout(0) is processed later in the same time step.
    '''
    env = _simpy.Environment()
    store = _simpy.Store(env)
    received = 0
    batches = 0

    def consumer():
        nonlocal received, batches
        while True:
            yield store.get()                # the first message of a time step
            received += 1
            while True:
                get = store.get()
                yield get | env.timeout(0)   # the rest of that step's burst
                if not get.triggered:        # timed out: the batch is complete
                    get.cancel()
                    break
                received += 1
            batches += 1

    def producer():
        for first in range(0, n, b):
            for i in range(first, min(first + b, n)):
                store.put(i)                 # unbounded store: the put succeeds at once
            yield env.timeout(1)             # next time step

    env.process(consumer())
    env.process(producer())
    env.run()
    assert received == n, f'simpy batch-drain: expected {n}, got {received}'
    assert batches == (n + b - 1) // b, f'simpy batch-drain: expected {(n + b - 1) // b} batches, got {batches}'


# ===========================================================================
# salabim 23
# ===========================================================================
def salabim_timed_callbacks(n):
    '''
    DSTimer component holds 1 time unit, activates Sink, repeats N times.
    Sink passivates between wakeups.  Stresses salabim's time-queue and the
    passivate/activate path.
    '''
    env = _salabim.Environment(trace=False)
    handled = [0]
    sink_ref = [None]

    class Sink(_salabim.Component):
        def process(self):
            while True:
                yield self.passivate()
                handled[0] += 1

    class DSTimer(_salabim.Component):
        def process(self):
            for _ in range(n):
                yield self.hold(1)
                sink_ref[0].activate()

    sink_ref[0] = Sink(env=env)
    DSTimer(env=env)
    env.run()
    assert handled[0] == n, f'salabim timed-callbacks: expected {n}, got {handled[0]}'


def salabim_now_burst(n):
    '''
    Burst component activates Sink N times with zero-time holds between each
    activation to allow Sink to run.  Stresses zero-time scheduling.
    Note: salabim has no direct "fire N events from one component to another
    without yielding" path; hold(0) is the idiomatic zero-time yield point.
    '''
    env = _salabim.Environment(trace=False)
    handled = [0]
    sink_ref = [None]

    class Sink(_salabim.Component):
        def process(self):
            for _ in range(n):
                yield self.passivate()
                handled[0] += 1

    class Burst(_salabim.Component):
        def process(self):
            for _ in range(n):
                sink_ref[0].activate()
                yield self.hold(0)

    sink_ref[0] = Sink(env=env)
    Burst(env=env)
    env.run()
    assert handled[0] == n, f'salabim now-burst: expected {n}, got {handled[0]}'


def salabim_now_chain(n):
    '''
    Chain component reschedules itself N times via hold(0).
    Stresses zero-time event processing with a single active component.
    '''
    env = _salabim.Environment(trace=False)
    fired = [0]

    class Chain(_salabim.Component):
        def process(self):
            for _ in range(n):
                yield self.hold(0)
                fired[0] += 1

    Chain(env=env)
    env.run()
    assert fired[0] == n, f'salabim now-chain: expected {n}, got {fired[0]}'


def salabim_generator_wakeup(n):
    '''
    Waiter passivates N times; Producer activates it once per hold(0) step.
    Stresses the passivate/activate interleaving path.
    '''
    env = _salabim.Environment(trace=False)
    received = [0]
    waiter_ref = [None]

    class Waiter(_salabim.Component):
        def process(self):
            for _ in range(n):
                yield self.passivate()
                received[0] += 1

    class Producer(_salabim.Component):
        def process(self):
            for _ in range(n):
                waiter_ref[0].activate()
                yield self.hold(0)

    waiter_ref[0] = Waiter(env=env)
    Producer(env=env)
    env.run()
    assert received[0] == n, f'salabim generator-wakeup: expected {n}, got {received[0]}'


def salabim_cross_signal(n):
    '''
    Two components passivate and alternately activate each other; each
    activation counts as one step until N total steps.
    '''
    env = _salabim.Environment(trace=False)
    total = [0]
    a_ref = [None]
    b_ref = [None]

    class A(_salabim.Component):
        def process(self):
            while True:
                yield self.passivate()
                total[0] += 1
                if total[0] < n:
                    b_ref[0].activate()
                else:
                    break

    class B(_salabim.Component):
        def process(self):
            while True:
                yield self.passivate()
                total[0] += 1
                if total[0] < n:
                    a_ref[0].activate()
                else:
                    break

    if n <= 0:
        return

    class Seeder(_salabim.Component):
        def process(self):
            # Let A and B reach passivate() first, then seed the first wakeup.
            yield self.hold(0)
            a_ref[0].activate()

    a_ref[0] = A(env=env)
    b_ref[0] = B(env=env)
    Seeder(env=env)
    env.run()
    assert total[0] == n, f'salabim cross-signal: expected {n}, got {total[0]}'


def salabim_bucketed_burst(n, k, l):
    '''
    K workers, L time buckets. Event i targets worker (i % K) at time (i % L).
    '''
    env = _salabim.Environment(trace=False)
    process_count = max(1, k)
    bucket_count = max(1, l)
    hits = [0] * process_count
    pending = [0] * process_count
    workers = []

    class Worker(_salabim.Component):
        def setup(self, idx):
            self.idx = idx

        def process(self):
            while True:
                yield self.passivate()
                while pending[self.idx] > 0:
                    pending[self.idx] -= 1
                    hits[self.idx] += 1

    class Scheduler(_salabim.Component):
        def process(self):
            buckets = [[] for _ in range(bucket_count)]
            for i in range(n):
                buckets[i % bucket_count].append(i % process_count)
            for t in range(bucket_count):
                if t > 0:
                    yield self.hold(1)
                for idx in buckets[t]:
                    was_zero = pending[idx] == 0
                    pending[idx] += 1
                    if was_zero:
                        workers[idx].activate()

    for idx in range(process_count):
        workers.append(Worker(env=env, idx=idx))

    Scheduler(env=env)
    env.run()
    assert sum(hits) == n, f'salabim bucketed-burst: expected {n}, got {sum(hits)}'


def salabim_future_reply(n):
    '''
    A client sends N requests to a passive server component and passivates
    until the server activates it with the reply.  salabim has no future:
    its idiomatic request/reply hand-off is passivate()/activate() of the
    requesting component itself (as in its clerk/customer models).
    '''
    env = _salabim.Environment(trace=False)
    replied = [0]
    inbox = [None]     # (client, request) being served
    answer = [None]    # the server's reply
    server_ref = [None]

    class Server(_salabim.Component):
        def process(self):
            while True:
                yield self.passivate()
                client, request = inbox[0]
                answer[0] = request
                client.activate()                   # resolve the client's wait

    class Client(_salabim.Component):
        def process(self):
            for i in range(n):
                inbox[0] = (self, i)
                server_ref[0].activate()            # hand the request over
                yield self.passivate()              # woken when the server replies
                if answer[0] == i:
                    replied[0] += 1

    server_ref[0] = Server(env=env)  # created first: passive before the first request
    Client(env=env)
    env.run()
    assert replied[0] == n, f'salabim future-reply: expected {n}, got {replied[0]}'


def salabim_early_wakeup(n, w, t):
    '''
    W watchdog components each hold(timeout) waiting for a kick, timeouts as in
    the DSSim rows; a kicker component activates them round-robin, all W once per
    time unit, before any deadline: activate() ends the hold early and removes its
    scheduled wake-up (salabim's cancel of a timed wait), which it looks up by a
    linear scan of the event list (about W + 1 entries here).  activate() carries
    no value, so the kick is passed in an attribute.
    '''
    env = _salabim.Environment(trace=False)
    process_count = max(1, w)
    kicked = [0]
    watchdogs = []

    class Watchdog(_salabim.Component):
        def setup(self, timeout):
            self.timeout = timeout
            self.kick = None

        def process(self):
            while True:
                yield self.hold(self.timeout)
                if self.kick is None:  # held to the end (after the last kick): the watchdog fires
                    return
                self.kick = None
                kicked[0] += 1

    class Kicker(_salabim.Component):
        def process(self):
            for i in range(n):
                watchdog = watchdogs[i % process_count]
                watchdog.kick = i
                watchdog.activate()
                if (i + 1) % process_count == 0:
                    yield self.hold(1)

    for idx in range(process_count):
        watchdogs.append(Watchdog(env=env, timeout=t + (idx + 0.5) / process_count))
    Kicker(env=env)
    env.run()
    assert kicked[0] == n, f'salabim early-wakeup: expected {n}, got {kicked[0]}'


def salabim_spawn_wait(n):
    '''
    P = n components are created at t=0; each starts and passivates, so the run
    ends with all P alive and passive (activate() would wake one).  Returns the
    components for bench_memory().  salabim's default environment keeps them
    alive until the next Environment is created.  salabim 26 spends about 0.25 ms
    creating each Component (mostly inspect.signature() calls): at P = 20,000 this
    row takes about two minutes.
    '''
    env = _salabim.Environment(trace=False)
    started = [0]

    class Client(_salabim.Component):
        def process(self):
            started[0] += 1
            yield self.passivate()  # until activate(); this run calls none

    clients = [Client(env=env) for _ in range(n)]
    env.run()
    assert started[0] == n, f'salabim spawn-wait: expected {n}, got {started[0]}'
    return clients


def salabim_batch_drain(n, b):
    '''
    A producer component enters a burst of B items per time step into a
    Store; the consumer waits for the first with from_store(), then drains
    the rest of the step with from_store(fail_delay=0) until it fails.  The
    items are B data components reused every step (a salabim store holds
    components).  item.enter(store) honours a waiting from_store() at once,
    so the producer, like signal() and SimPy's put(), does not yield per
    message.  A from_store() which finds an item schedules no fail event.
    No statistics are kept, as DSSim and SimPy keep none.  salabim 26 itself
    still grows by about 75 B per message until the store is freed: each
    from_store() which finds an item leaves an entry behind in the store.
    '''
    env = _salabim.Environment(trace=False)
    store = _salabim.Store('mailbox', monitor=False, env=env)
    store.from_store_requesters().monitor(False)  # nor for the store's queue of waiting consumers
    items = [_salabim.Component(env=env) for _ in range(b)]
    received = [0]
    batches = [0]

    class Consumer(_salabim.Component):
        def process(self):
            while True:
                yield self.from_store(store)                    # the first message of a time step
                received[0] += 1
                while True:
                    yield self.from_store(store, fail_delay=0)  # the rest of that step's burst
                    if self.failed():                           # timed out: the batch is complete
                        break
                    received[0] += 1
                batches[0] += 1

    class Producer(_salabim.Component):
        def process(self):
            for first in range(0, n, b):
                for item in items[:min(b, n - first)]:
                    item.enter(store)                           # honours a waiting from_store() at once
                yield self.hold(1)                              # next time step

    Consumer(env=env)
    Producer(env=env)
    env.run()
    assert received[0] == n, f'salabim batch-drain: expected {n}, got {received[0]}'
    assert batches[0] == (n + b - 1) // b, f'salabim batch-drain: expected {(n + b - 1) // b} batches, got {batches[0]}'


# ===========================================================================
# main
# ===========================================================================
def _parse_args():
    parser = argparse.ArgumentParser(
        description='Simulator benchmark (DSSim by default, optional SimPy/salabim via flags).',
    )
    parser.add_argument(
        '--scenario',
        choices=['all', 'timed-callbacks', 'now-burst', 'now-chain', 'generator-wakeup', 'cross-signal', 'bucketed-burst',
                 'future-reply', 'early-wakeup', 'spawn-wait', 'batch-drain'],
        default='all',
        help='Run only a selected scenario (default: all).',
    )
    parser.add_argument('--with-simpy', action='store_true', help='Include SimPy rows.')
    parser.add_argument('--with-salabim', action='store_true', help='Include salabim rows.')
    parser.add_argument('--with-dssim-pubsub', dest='with_dssim_pubsub', action='store_true', default=True,
                        help='Include DSSim PubSub rows (default: on).')
    parser.add_argument('--without-dssim-pubsub', dest='with_dssim_pubsub', action='store_false',
                        help='Exclude DSSim PubSub rows.')
    parser.add_argument('--with-dssim-lite', dest='with_dssim_lite', action='store_true', default=True,
                        help='Include DSSim Lite rows (default: on).')
    parser.add_argument('--without-dssim-lite', dest='with_dssim_lite', action='store_false',
                        help='Exclude DSSim Lite rows.')
    parser.add_argument('--with-tq-bintree', dest='with_tq_bintree', action='store_true', default=True,
                        help='Include TQBinTree runs (default: on).')
    parser.add_argument('--without-tq-bintree', dest='with_tq_bintree', action='store_false',
                        help='Exclude TQBinTree runs.')
    parser.add_argument('--with-tq-bisect', dest='with_tq_bisect', action='store_true', default=False,
                        help='Include TQBisect runs (default: off).')
    parser.add_argument('--without-tq-bisect', dest='with_tq_bisect', action='store_false',
                        help='Exclude TQBisect runs.')
    return parser.parse_args()


if __name__ == '__main__':
    args = _parse_args()
    ACTIVE_TQ_VARIANTS = []
    if args.with_tq_bintree:
        ACTIVE_TQ_VARIANTS.append(('TQBinTree', TQBinTree))
    if args.with_tq_bisect:
        ACTIVE_TQ_VARIANTS.append(('TQBisect', TQBisect))
    if not ACTIVE_TQ_VARIANTS:
        print('No DSSim timequeue selected; DSSim rows will be skipped.')
    run_simpy = False
    run_salabim = False

    if args.with_simpy:
        try:
            import simpy as _simpy_mod
            _simpy = _simpy_mod
            run_simpy = True
        except Exception as exc:
            print(f'SimPy requested but unavailable: {exc}')

    if args.with_salabim:
        try:
            import salabim as _salabim_mod
            _salabim = _salabim_mod
            _salabim.yieldless(False)
            run_salabim = True
        except Exception as exc:
            print(f'salabim requested but unavailable: {exc}')

    print(f'Python {sys.version.split()[0]}')
    print(f'Parameters: N={N_EVENTS:,}  repeats={REPEATS}  K={BUCKET_PROC_COUNT}  L={BUCKET_COUNT}  requests={FUTURE_REQUESTS:,}'
          f'  W={WATCHDOG_COUNT}  T={WATCHDOG_TIMEOUT}  P={SPAWN_PROC_COUNT:,}  B={DRAIN_BATCH}\n')
    run_all = args.scenario == 'all'

    # ---- scenario 1 --------------------------------------------------------
    if run_all or args.scenario == 'timed-callbacks':
        print(f'=== Scenario 1: timed-callbacks  (N={N_EVENTS:,}) ===')
        if ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim raw        ', N_EVENTS, dssim_raw_timed_callbacks, N_EVENTS)
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim LiteLayer2 ', N_EVENTS, dssim_lite_timed_callbacks, N_EVENTS)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim PubSub     ', N_EVENTS, dssim_pubsub_timed_callbacks, N_EVENTS)
        if run_simpy:
            report('SimPy            ', N_EVENTS, *bench(simpy_timed_callbacks,         N_EVENTS))
        if run_salabim:
            report('salabim          ', N_EVENTS, *bench(salabim_timed_callbacks,       N_EVENTS))

    # ---- scenario 2 --------------------------------------------------------
    if run_all or args.scenario == 'now-burst':
        print(f'\n=== Scenario 2: now-burst  (1 burst → N zero-time events, N={N_EVENTS:,}) ===')
        if ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim raw        ', N_EVENTS, dssim_raw_now_burst, N_EVENTS)
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim LiteLayer2 ', N_EVENTS, dssim_lite_now_burst, N_EVENTS)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim PubSub     ', N_EVENTS, dssim_pubsub_now_burst, N_EVENTS)
        if run_simpy:
            report('SimPy            ', N_EVENTS, *bench(simpy_now_burst,         N_EVENTS))
        if run_salabim:
            report('salabim          ', N_EVENTS, *bench(salabim_now_burst,       N_EVENTS))

    # ---- scenario 3 --------------------------------------------------------
    if run_all or args.scenario == 'now-chain':
        print(f'\n=== Scenario 3: now-chain  (self-rescheduling, N={N_EVENTS:,}) ===')
        if ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim raw        ', N_EVENTS, dssim_raw_now_chain, N_EVENTS)
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim LiteLayer2 ', N_EVENTS, dssim_lite_now_chain, N_EVENTS)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim PubSub     ', N_EVENTS, dssim_pubsub_now_chain, N_EVENTS)
        if run_simpy:
            report('SimPy            ', N_EVENTS, *bench(simpy_now_chain,         N_EVENTS))
        if run_salabim:
            report('salabim          ', N_EVENTS, *bench(salabim_now_chain,       N_EVENTS))

    # ---- scenario 4 --------------------------------------------------------
    if run_all or args.scenario == 'generator-wakeup':
        print(f'\n=== Scenario 4: generator-wakeup  (1 waiter + 1 producer, N={N_EVENTS:,}) ===')
        if ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim raw        ', N_EVENTS, dssim_raw_generator_wakeup, N_EVENTS)
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim LiteLayer2 ', N_EVENTS, dssim_lite_generator_wakeup, N_EVENTS)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim PubSub     ', N_EVENTS, dssim_pubsub_generator_wakeup, N_EVENTS)
        if run_simpy:
            report('SimPy            ', N_EVENTS, *bench(simpy_process_wakeup,           N_EVENTS))
        if run_salabim:
            report('salabim          ', N_EVENTS, *bench(salabim_generator_wakeup,       N_EVENTS))

    # ---- scenario 5 --------------------------------------------------------
    if run_all or args.scenario == 'cross-signal':
        print(f'\n=== Scenario 5: cross-signal  (2 waiting peers ping-pong, N={N_EVENTS:,}) ===')
        if ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim raw        ', N_EVENTS, dssim_raw_cross_signal, N_EVENTS)
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim LiteLayer2 ', N_EVENTS, dssim_lite_cross_signal, N_EVENTS)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim PubSub     ', N_EVENTS, dssim_pubsub_cross_signal, N_EVENTS)
        if run_simpy:
            report('SimPy            ', N_EVENTS, *bench(simpy_cross_signal,         N_EVENTS))
        if run_salabim:
            report('salabim          ', N_EVENTS, *bench(salabim_cross_signal,       N_EVENTS))

    # ---- scenario 6 --------------------------------------------------------
    if run_all or args.scenario == 'bucketed-burst':
        print(f'\n=== Scenario 6: bucketed-burst  (K={BUCKET_PROC_COUNT}, L={BUCKET_COUNT}, N={N_EVENTS:,}) ===')
        if ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim raw        ', N_EVENTS, dssim_raw_bucketed_burst, N_EVENTS, BUCKET_PROC_COUNT, BUCKET_COUNT)
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim LiteLayer2 ', N_EVENTS, dssim_lite_bucketed_burst, N_EVENTS, BUCKET_PROC_COUNT, BUCKET_COUNT)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim PubSub     ', N_EVENTS, dssim_pubsub_bucketed_burst, N_EVENTS, BUCKET_PROC_COUNT, BUCKET_COUNT)
        if run_simpy:
            report('SimPy            ', N_EVENTS, *bench(simpy_bucketed_burst,        N_EVENTS, BUCKET_PROC_COUNT, BUCKET_COUNT))
        if run_salabim:
            report('salabim          ', N_EVENTS, *bench(salabim_bucketed_burst,      N_EVENTS, BUCKET_PROC_COUNT, BUCKET_COUNT))

    # ---- scenario 7 --------------------------------------------------------
    if run_all or args.scenario == 'future-reply':
        print(f'\n=== Scenario 7: future-reply  (1 client + 1 server, reply via future, requests={FUTURE_REQUESTS:,}) ===')
        # No raw / LiteLayer2 rows: futures (sim.future()) exist only in PubSubLayer2.
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim PubSub     ', FUTURE_REQUESTS, dssim_pubsub_future_reply, FUTURE_REQUESTS)
        if run_simpy:
            report('SimPy            ', FUTURE_REQUESTS, *bench(simpy_future_reply,         FUTURE_REQUESTS))
        if run_salabim:
            report('salabim          ', FUTURE_REQUESTS, *bench(salabim_future_reply,       FUTURE_REQUESTS))

    # ---- scenario 8 --------------------------------------------------------
    if run_all or args.scenario == 'early-wakeup':
        assert WATCHDOG_TIMEOUT >= 1 and WATCHDOG_TIMEOUT == int(WATCHDOG_TIMEOUT), \
            'scenario 8 needs an integer WATCHDOG_TIMEOUT >= 1 (every wait woken before its deadline)'
        print(f'\n=== Scenario 8: early-wakeup  (W={WATCHDOG_COUNT} watchdogs kicked before their timeout, '
              f'T={WATCHDOG_TIMEOUT}, N={N_EVENTS:,}) ===')
        # No raw row: DSSimulation(layer2=None) has no timed wait (gwait() comes with a layer2).
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim LiteLayer2 ', N_EVENTS, dssim_lite_early_wakeup, N_EVENTS, WATCHDOG_COUNT, WATCHDOG_TIMEOUT)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim PubSub     ', N_EVENTS, dssim_pubsub_early_wakeup, N_EVENTS, WATCHDOG_COUNT, WATCHDOG_TIMEOUT)
        if run_simpy:
            report('SimPy            ', N_EVENTS, *bench(simpy_early_wakeup,          N_EVENTS, WATCHDOG_COUNT, WATCHDOG_TIMEOUT))
        if run_salabim:
            report('salabim          ', N_EVENTS, *bench(salabim_early_wakeup,        N_EVENTS, WATCHDOG_COUNT, WATCHDOG_TIMEOUT))

    # ---- scenario 9 --------------------------------------------------------
    if run_all or args.scenario == 'spawn-wait':
        print(f'\n=== Scenario 9: spawn-wait  (P={SPAWN_PROC_COUNT:,} processes spawned, started and left waiting) ===')
        # A dropped PubSub, SimPy or salabim population is cyclic garbage, collected during a later run:
        # bench_warm() starts each row on a collected heap and makes one untimed warm-up run, so every
        # timed run collects exactly one population of its own row.
        if ACTIVE_TQ_VARIANTS:
            report_dssim_tq_warm('DSSim raw        ', SPAWN_PROC_COUNT, dssim_raw_spawn_wait, SPAWN_PROC_COUNT)
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq_warm('DSSim LiteLayer2 ', SPAWN_PROC_COUNT, dssim_lite_spawn_wait, SPAWN_PROC_COUNT)
            report_dssim_tq_warm('DSSim LiteProcess', SPAWN_PROC_COUNT, dssim_lite_process_spawn_wait, SPAWN_PROC_COUNT)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq_warm('DSSim PubSub     ', SPAWN_PROC_COUNT, dssim_pubsub_spawn_wait, SPAWN_PROC_COUNT)
        if run_simpy:
            report('SimPy            ', SPAWN_PROC_COUNT, *bench_warm(simpy_spawn_wait,         SPAWN_PROC_COUNT))
        if run_salabim:
            report('salabim          ', SPAWN_PROC_COUNT, *bench_warm(salabim_spawn_wait,       SPAWN_PROC_COUNT))
        if ACTIVE_TQ_VARIANTS or run_simpy or run_salabim:
            print('  memory per waiting process (tracemalloc after gc.collect(), one untimed run per row'
                  ' after a 100-process warm-up):')
        if ACTIVE_TQ_VARIANTS:
            report_dssim_tq_memory('DSSim raw        ', SPAWN_PROC_COUNT, dssim_raw_spawn_wait)
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq_memory('DSSim LiteLayer2 ', SPAWN_PROC_COUNT, dssim_lite_spawn_wait)
            report_dssim_tq_memory('DSSim LiteProcess', SPAWN_PROC_COUNT, dssim_lite_process_spawn_wait)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq_memory('DSSim PubSub     ', SPAWN_PROC_COUNT, dssim_pubsub_spawn_wait)
        if run_simpy:
            report_memory('SimPy            ', SPAWN_PROC_COUNT, bench_memory(simpy_spawn_wait,   SPAWN_PROC_COUNT))
        if run_salabim:
            report_memory('salabim          ', SPAWN_PROC_COUNT, bench_memory(salabim_spawn_wait, SPAWN_PROC_COUNT))
            _salabim.Environment(trace=False)  # salabim's default environment kept that population alive: release it
            gc.collect()

    # ---- scenario 10 -------------------------------------------------------
    if run_all or args.scenario == 'batch-drain':
        print(f'\n=== Scenario 10: batch-drain  (bursts of B={DRAIN_BATCH} drained with gwait(0), N={N_EVENTS:,}) ===')
        # No raw row: DSSimulation(layer2=None) has no timed wait, so there is no timeout to cancel.
        if args.with_dssim_lite and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim LiteLayer2 ', N_EVENTS, dssim_lite_batch_drain, N_EVENTS, DRAIN_BATCH)
        if args.with_dssim_pubsub and ACTIVE_TQ_VARIANTS:
            report_dssim_tq('DSSim PubSub     ', N_EVENTS, dssim_pubsub_batch_drain, N_EVENTS, DRAIN_BATCH)
        if run_simpy:
            report('SimPy            ', N_EVENTS, *bench(simpy_batch_drain,         N_EVENTS, DRAIN_BATCH))
        if run_salabim:
            report('salabim          ', N_EVENTS, *bench(salabim_batch_drain,       N_EVENTS, DRAIN_BATCH))

    print()
