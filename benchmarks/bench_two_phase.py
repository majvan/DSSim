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
Benchmark: two-phase (guard + commit) circuit evaluation and routers

Five scenarios, each exercising a distinct part of the two-phase hot path
--------------------------------------------------------------------------
1. put-router-free : DSPutRouter (round_robin) over K unbounded queues;
                     every put succeeds on the first evaluation - measures
                     the pure circuit-evaluation cost (no blocking).
2. put-router-bp   : DSPutRouter + DSGetRouter over K capacity-1 queues;
                     puts and gets block constantly - measures the wakeup
                     path (leaf event -> root fire) under back-pressure.
3. get-router-free : DSGetRouter (round_robin) drains K pre-filled queues -
                     measures get-guard evaluation without blocking.
4. and-transfer    : (get from qa) & (put to qb) rendezvous circuit driven
                     with check_and_gwait + reset per item - measures the
                     general _TwoPhasePlan path (AND is never eligible for
                     OR-only fast paths).
5. ordered-scan    : DSPutRouter (ordered) over K queues with the first K-1
                     permanently full - every put scans K-1 failing guards
                     before the last branch accepts; measures guard-scan and
                     rollback cost.

Metrics per scenario
--------------------
- events/s  : N / mean wall-clock seconds
- mean ms   : average wall-clock time over REPEATS runs
- min ms    : fastest run (best-case, least OS noise)
'''

import sys
import os
import time
import statistics
import argparse

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from dssim import DSSimulation, DSQueue, DSPutRouter, DSGetRouter

# ---------------------------------------------------------------------------
# Parameters
# ---------------------------------------------------------------------------
N_EVENTS = 10_000   # items routed / transferred per run
K_CHANNELS = 4      # queues per router
K_SCAN = 8          # queues in the ordered-scan scenario
REPEATS = 20        # independent timed runs; we report mean + min


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def bench(fn, *args, **kwargs):
    '''Run fn(*args) REPEATS times; return (min, mean, stdev, total) seconds.'''
    times = []
    for _ in range(REPEATS):
        t0 = time.perf_counter()
        fn(*args, **kwargs)
        times.append(time.perf_counter() - t0)
    return min(times), statistics.mean(times), statistics.stdev(times), sum(times)


def report(label, n, min_t, mean_t, stdev_t, total_t):
    print(f'  {label:<20s}  {n/mean_t:>10,.0f} ev/s'
          f'  mean = {mean_t*1e3:7.2f} ± {stdev_t*1e3:5.2f} ms   min = {min_t*1e3:7.2f} ms'
          f'  total = {total_t:6.2f} s')


# ---------------------------------------------------------------------------
# Scenario 1: put-router-free
# ---------------------------------------------------------------------------
def put_router_free(n, k):
    '''Round-robin put router over unbounded queues: every gput commits on the
    first (pre-check) evaluation, so this is pure evaluation cost.'''
    sim = DSSimulation()
    queues = [DSQueue(sim=sim, name=f'q{i}') for i in range(k)]
    router = DSPutRouter(*queues, selector='round_robin', sim=sim)

    def producer():
        for i in range(n):
            yield from router.gput(0, i)

    sim.schedule(0, producer())
    sim.run()
    total = sum(len(q) for q in queues)
    assert total == n, f'put-router-free: expected {n}, got {total}'
    per_queue = {len(q) for q in queues}
    assert per_queue == {n // k}, f'round robin skewed: {sorted(per_queue)}'


# ---------------------------------------------------------------------------
# Scenario 2: put-router-bp (back-pressure wakeups on both sides)
# ---------------------------------------------------------------------------
def put_router_backpressure(n, k):
    '''Capacity-1 queues: producer and consumer block on every item, so each
    item pays a leaf-event wakeup and an immediate root evaluation.'''
    sim = DSSimulation()
    queues = [DSQueue(capacity=1, sim=sim, name=f'q{i}') for i in range(k)]
    put_router = DSPutRouter(*queues, selector='round_robin', sim=sim)
    get_router = DSGetRouter(*queues, selector='round_robin', sim=sim)
    got = 0

    def producer():
        for i in range(n):
            yield from put_router.gput(float('inf'), i)

    def consumer():
        nonlocal got
        while got < n:
            item = yield from get_router.gget(float('inf'))
            assert item is not None
            got += 1

    sim.schedule(0, producer())
    sim.schedule(0, consumer())
    sim.run()
    assert got == n, f'put-router-bp: expected {n}, got {got}'


# ---------------------------------------------------------------------------
# Scenario 3: get-router-free
# ---------------------------------------------------------------------------
def get_router_free(n, k):
    '''Queues pre-filled; the get router drains them without ever blocking.'''
    sim = DSSimulation()
    queues = [DSQueue(sim=sim, name=f'q{i}') for i in range(k)]
    for i in range(n):
        queues[i % k].put_nowait(i)
    router = DSGetRouter(*queues, selector='round_robin', sim=sim)
    got = 0

    def consumer():
        nonlocal got
        for _ in range(n):
            item = yield from router.gget(0)
            assert item is not None
            got += 1

    sim.schedule(0, consumer())
    sim.run()
    assert got == n, f'get-router-free: expected {n}, got {got}'


# ---------------------------------------------------------------------------
# Scenario 4: and-transfer (general plan path; AND has no OR fast path)
# ---------------------------------------------------------------------------
def and_transfer(n):
    '''Atomic (get from qa) & (put to qb) rendezvous, one circuit reused with
    reset() per item - the classic all-or-nothing _TwoPhasePlan workload.'''
    sim = DSSimulation()
    qa = DSQueue(sim=sim, name='qa')
    qb = DSQueue(sim=sim, name='qb')
    for i in range(n):
        qa.put_nowait(i)
    f_get = sim.filter(qa.policy_for_get())
    f_put = sim.filter(qb.policy_for_put('item'))
    circuit = f_get & f_put

    def transfer():
        for _ in range(n):
            payload = yield from circuit.check_and_gwait(1)
            assert payload, 'and-transfer: circuit did not fire'
            circuit.reset()

    sim.schedule(0, transfer())
    sim.run()
    assert len(qa) == 0, f'and-transfer: {len(qa)} items left in qa'
    assert len(qb) == n, f'and-transfer: expected {n} in qb, got {len(qb)}'


# ---------------------------------------------------------------------------
# Scenario 5: ordered-scan (guard failures before the accepting branch)
# ---------------------------------------------------------------------------
def ordered_scan(n, k):
    '''First k-1 queues are permanently full, the last is unbounded: every put
    walks k-1 failing guards (with rollback) before committing into the last.'''
    sim = DSSimulation()
    full = [DSQueue(capacity=1, sim=sim, name=f'full{i}') for i in range(k - 1)]
    for q in full:
        q.put_nowait('blocker')
    sink = DSQueue(sim=sim, name='sink')
    router = DSPutRouter(*full, sink, sim=sim)   # selector='ordered'

    def producer():
        for i in range(n):
            yield from router.gput(0, i)

    sim.schedule(0, producer())
    sim.run()
    assert len(sink) == n, f'ordered-scan: expected {n} in sink, got {len(sink)}'


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
SCENARIOS = {
    'put-router-free': lambda: report('put-router-free', N_EVENTS,
                                      *bench(put_router_free, N_EVENTS, K_CHANNELS)),
    'put-router-bp': lambda: report('put-router-bp', N_EVENTS,
                                    *bench(put_router_backpressure, N_EVENTS, K_CHANNELS)),
    'get-router-free': lambda: report('get-router-free', N_EVENTS,
                                      *bench(get_router_free, N_EVENTS, K_CHANNELS)),
    'and-transfer': lambda: report('and-transfer', N_EVENTS,
                                   *bench(and_transfer, N_EVENTS)),
    'ordered-scan': lambda: report('ordered-scan', N_EVENTS,
                                   *bench(ordered_scan, N_EVENTS, K_SCAN)),
}


def _parse_args():
    parser = argparse.ArgumentParser(description='Two-phase circuit / router benchmark.')
    parser.add_argument('--scenario', choices=['all'] + list(SCENARIOS), default='all',
                        help='Run only a selected scenario (default: all).')
    parser.add_argument('--repeats', type=int, default=REPEATS,
                        help=f'Timed runs per scenario (default: {REPEATS}).')
    return parser.parse_args()


if __name__ == '__main__':
    args = _parse_args()
    REPEATS = args.repeats
    print(f'Python {sys.version.split()[0]}')
    print(f'Parameters: N={N_EVENTS:,}  channels={K_CHANNELS}  scan-channels={K_SCAN}'
          f'  repeats={REPEATS}\n')
    for name, run in SCENARIOS.items():
        if args.scenario in ('all', name):
            run()
    print()
