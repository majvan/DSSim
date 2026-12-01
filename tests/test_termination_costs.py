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
Tests for what a termination costs: whether it searches the queues, and what an
event left queued for the terminated subscriber costs.

test_return_without_cleanup.py and test_stale_entries.py pin most terminations;
this file pins the rest:

- No search for a DSProcess terminated while its generator runs (it finishes or
  fails itself), for a DSAgent aborted in one of its helpers, nor for a process
  aborted, finished or failed before its start, which removes its start-up entry
  from that entry's time slot only. With many events queued, such a termination
  looks at none of their buckets. The event other code queued for the process
  stays queued, is delivered later and ignored.
- The documented costs of such a leftover, for terminations which searched the
  queues before (an abort, a future finished by a call): until it is due, it
  keeps the subscriber referenced, and a live event due at an equal time joins
  its time slot, so sim.time takes the type of the leftover's time.
- The kills which still search: a DSLiteProcess which finishes or fails itself
  while its generator runs, and the second of two kills while the generator
  waits, for a DSLiteProcess but not for a DSProcess.
'''
import gc
import sys
import unittest
import weakref
from collections import deque
from unittest.mock import Mock, call

from dssim import DSAgent, DSSimulation, LiteLayer2, PubSubLayer2, TQBinTree, TQBisect, DSAbortException

QUEUES = (TQBinTree, TQBisect)
LAYERS = (('pubsub', PubSubLayer2), ('lite', LiteLayer2))
STYLES = ('generator', 'coroutine')

M = 1000      # events queued far in the future, each at a time of its own
FAR = 10_000  # the time of the first of them; no test runs that far
LEFT = 5      # when the event other code queued for the subscriber is due


def _sim(layer, tq):
    return DSSimulation(layer2=layer, timequeue=tq)


def _debugger_attached():
    ''' Whether a debugger runs the test (pydevd: debugpy, e.g. VS Code's "Debug Test", or
    PyCharm). It keeps the traceback of the last exception raised, and so its frames: the
    exception of an abort holds the frame of the process's send(), whose self is the
    process, which would be freed otherwise. '''
    monitoring = getattr(sys, 'monitoring', None)  # Python 3.12+
    return 'pydevd' in sys.modules or (
        monitoring is not None and monitoring.get_tool(monitoring.DEBUGGER_ID) is not None)


def _spawn(sim, schedulable, time=0):
    ''' Schedule a generator / coroutine as a process of the simulation's layer. '''
    if isinstance(sim, PubSubLayer2[0]):
        return sim.schedule(time, schedulable)
    return sim.process(schedulable).schedule(time)


def _forbid_cleanup(sim):
    ''' Make every search of the queues for a terminated subscriber fail loudly. '''
    sim.cleanup = Mock(side_effect=AssertionError('sim.cleanup() searched the queues'))
    sim.time_queue.delete_sub = Mock(side_effect=AssertionError('delete_sub() searched the time queue'))
    sim.time_queue.delete_val = Mock(side_effect=AssertionError('delete_val() searched the time queue'))


def _count_cleanups(sim):
    ''' Let sim.cleanup() run, recording its calls. '''
    cleanup = Mock(wraps=sim.cleanup)
    sim.cleanup = cleanup
    return cleanup


class _Sink:
    ''' A plain subscriber which records the time and the event of each delivery. '''
    def __init__(self, sim):
        self.sim = sim
        self.got = []

    def send(self, event):
        self.got.append((self.sim.time, event))


class _SpyBucket(deque):
    ''' A bucket which counts how often it is iterated: a search of the queues for a
    subscriber iterates every bucket (see delete_sub()). '''
    iterations = 0

    def __iter__(self):
        _SpyBucket.iterations += 1
        return deque.__iter__(self)


def _queue_far_events(sim):
    ''' Queue M events far in the future, each at a time of its own, in buckets which
    spy. Call it first, on a fresh simulation: only these buckets spy. '''
    sink = _Sink(sim)
    for i in range(M):
        sim.schedule_event(FAR + i, i, sink)
    tq = sim.time_queue
    if isinstance(tq, TQBinTree):
        for t in tq._buckets:
            tq._buckets[t] = _SpyBucket(tq._buckets[t])
    else:
        tq._queue = deque((t, _SpyBucket(b)) for t, b in tq._queue)
    _SpyBucket.iterations = 0


def _self_killer(sim, procs, how, style, resumed):
    ''' A generator / coroutine which, woken by its timeout at 2, finishes or fails its
    own process procs['p'], then waits on without a timeout; whatever resumes it is
    appended to `resumed`. '''
    def kill():
        if how == 'finish':
            procs['p'].finish('self')
        else:
            procs['p'].fail(KeyError('self'))

    def g():
        yield from sim.gwait(2)
        kill()
        resumed.append((yield from sim.gwait()))

    async def c():
        await sim.wait(2)
        kill()
        resumed.append(await sim.wait())

    return g() if style == 'generator' else c()


class _GenAgent(DSAgent):
    def process(self):
        yield from self.gwait(10)


class _CoroAgent(DSAgent):
    async def process(self):
        await self.wait(10)


# ---------------------------------------------------------------------------
# Terminations which do not search the queues
# ---------------------------------------------------------------------------

class TestNoSearch(unittest.TestCase):
    ''' Each test queues M events far in the future (see _queue_far_events()) and
    makes every search fail (see _forbid_cleanup()). '''

    def _assert_no_search(self, sim, looked):
        ''' No search ran, also none whose AssertionError was caught on the way, and
        no bucket of the far events was iterated since `looked`. '''
        for search in (sim.cleanup, sim.time_queue.delete_sub, sim.time_queue.delete_val):
            search.assert_not_called()
        self.assertEqual(_SpyBucket.iterations, looked)

    def _assert_left_and_ignored(self, sim, p):
        ''' The event other code queued for the terminated process `p` is still queued
        besides the far events. It is delivered at LEFT, the only event due before FAR,
        and changes nothing. Call it once all the termination signalled is dispatched. '''
        self.assertEqual(sim.time_queue.event_count(), M + 1)
        state = (p.value, p.exc, p.finished(), p.started())
        n0, looked = sim.num_events, _SpyBucket.iterations
        self.assertEqual(sim.run(FAR), (LEFT, n0 + 1))
        self.assertEqual((p.value, p.exc, p.finished(), p.started()), state)
        self.assertEqual(_SpyBucket.iterations, looked)
        self.assertEqual(sim.time_queue.event_count(), M)

    def test1_dsprocess_which_terminates_itself(self):
        ''' A DSProcess which finishes or fails itself, while its generator runs, is not
        cleaned up. The generator, which waits on, is never resumed. '''
        for how in ('finish', 'fail'):
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(how=how, style=style, tq=tq.__name__):
                        sim = _sim(PubSubLayer2, tq)
                        _queue_far_events(sim)
                        procs, resumed = {}, []
                        schedulable = _self_killer(sim, procs, how, style, resumed)
                        try:
                            p = procs['p'] = sim.schedule(0, schedulable)
                            sim.schedule_event(LEFT, 'left', p)
                            sim.run(2)
                            _forbid_cleanup(sim)
                            looked = _SpyBucket.iterations
                            sim.run(3)  # at 2 its timeout fires and it terminates itself
                            self._assert_no_search(sim, looked)
                            self.assertTrue(p.finished())  # p.value: what the generator yields next, as ever
                            if how == 'fail':
                                self.assertEqual(p.exc.args, ('self',))
                            self._assert_left_and_ignored(sim, p)
                            self.assertEqual(resumed, [])
                        finally:
                            schedulable.close()

    def test2_dsprocess_aborted_in_a_dsagent_helper(self):
        ''' The exception of abort() propagates out of the gwait() / wait() helper of a
        DSAgent, which does not abort the process again: the one termination does not
        search the queues. '''
        for style in STYLES:
            for tq in QUEUES:
                with self.subTest(style=style, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    _queue_far_events(sim)
                    p = (_GenAgent if style == 'generator' else _CoroAgent)(sim=sim)._scheduled_process
                    try:
                        sim.schedule_event(LEFT, 'left', p)
                        sim.run(1)
                        self.assertEqual(sim.time_queue.event_count(), M + 2)  # the leftover, the helper's timeout
                        _forbid_cleanup(sim)
                        looked = _SpyBucket.iterations
                        p.abort()
                        sim.run(3)
                        self._assert_no_search(sim, looked)
                        self.assertIsInstance(p.exc, DSAbortException)
                        self.assertTrue(p.finished())
                        self._assert_left_and_ignored(sim, p)  # the timeout went with the wait
                    finally:
                        p.generator.close()

    def test3_kill_before_start_looks_only_at_its_start_up_slot(self):
        ''' abort(), finish() or fail() before the start-up runs no code of the process
        and removes its start-up entry, looking at that entry's time slot only. '''
        for lname, layer in LAYERS:
            for how in ('abort', 'finish', 'fail'):
                for style in STYLES:
                    for tq in QUEUES:
                        with self.subTest(layer=lname, how=how, style=style, tq=tq.__name__):
                            sim = _sim(layer, tq)
                            _queue_far_events(sim)
                            ran = []

                            def g():
                                ran.append(sim.time)
                                yield from sim.gwait(1)

                            async def c():
                                ran.append(sim.time)
                                await sim.wait(1)

                            schedulable = g() if style == 'generator' else c()
                            try:
                                p = _spawn(sim, schedulable, time=4)
                                sim.schedule_event(LEFT, 'left', p)
                                _forbid_cleanup(sim)
                                looked = _SpyBucket.iterations
                                if how == 'abort':
                                    p.abort()
                                elif how == 'finish':
                                    p.finish('early')
                                else:
                                    p.fail(KeyError('early'))
                                sim.run(3)  # dispatches the finish signal of a DSProcess
                                self._assert_no_search(sim, looked)
                                self.assertTrue(p.finished())
                                self.assertFalse(p.started())
                                if how == 'finish':
                                    self.assertEqual(p.value, 'early')
                                else:
                                    self.assertIsInstance(p.exc, DSAbortException if how == 'abort' else KeyError)
                                self._assert_left_and_ignored(sim, p)  # the start-up entry went
                                self.assertEqual(ran, [])
                            finally:
                                schedulable.close()  # a DSProcess leaves it as it is


# ---------------------------------------------------------------------------
# What an event left queued for a terminated subscriber costs
# ---------------------------------------------------------------------------

def _aborted_process(sim, at):
    ''' A process aborted at 1 while it waits; it catches the exception and returns. '''
    def g():
        try:
            yield from sim.gwait(10)
        except DSAbortException:
            return 'aborted'

    p = _spawn(sim, g())
    sim.schedule_event(at, 'left', p)
    sim.run(1)
    p.abort()
    sim.run(3)  # a DSLiteProcess gets the exception in this time step
    return p


def _finished_future(sim, at):
    ''' A DSFuture finished by a call, e.g. with the reply which beat a deadline queued
    for it (the leftover). '''
    fut = sim.future()
    sim.schedule_event(at, 'left', fut)
    fut.finish('reply')
    sim.run(3)
    return fut


# (layer, kind, terminate): terminate(sim, at) returns the subscriber, terminated by
# the time 3, with an event left queued for it at the absolute time `at`. Each of
# these terminations searched the queues before.
_COSTLY = (
    ('pubsub', 'DSProcess.abort()', _aborted_process),
    ('lite', 'DSLiteProcess.abort()', _aborted_process),
    ('pubsub', 'DSFuture.finish()', _finished_future),
)


class TestLeftoverCosts(unittest.TestCase):
    ''' The costs documented for an event left queued for a terminated subscriber. For
    a process which returned they were there before, see test_return_without_cleanup.py. '''

    def test1_sim_time_takes_the_type_of_the_leftovers_time(self):
        ''' The leftover queued for 5.0 made its time slot; a live event due at 5 joins
        it, so sim.time is 5.0 when that one is delivered. '''
        for lname, kind, terminate in _COSTLY:
            for tq in QUEUES:
                with self.subTest(layer=lname, kind=kind, tq=tq.__name__):
                    sim = _sim(dict(LAYERS)[lname], tq)
                    terminate(sim, float(LEFT))
                    self.assertEqual(repr(sim.time), '3')
                    witness = _Sink(sim)
                    sim.schedule_event(2, 'live', witness)  # due at 5, an int
                    sim.run()
                    self.assertEqual(witness.got, [(LEFT, 'live')])
                    self.assertIs(type(witness.got[0][0]), float)

    def test2_the_subscriber_stays_referenced_until_the_leftover_is_due(self):
        ''' The leftover keeps the subscriber alive; once it was delivered, nothing does.
        A DSProcess and a DSFuture are in reference cycles: the test collects them, and
        collects only what it creates. '''
        if _debugger_attached():
            self.skipTest('a debugger keeps the frames of the last exception, and so the subscriber, alive')
        gc_enabled = gc.isenabled()
        gc.disable()
        gc.collect()
        gc.freeze()
        try:
            for lname, kind, terminate in _COSTLY:
                for tq in QUEUES:
                    with self.subTest(layer=lname, kind=kind, tq=tq.__name__):
                        sim = _sim(dict(LAYERS)[lname], tq)
                        ref = weakref.ref(terminate(sim, LEFT))
                        gc.collect()
                        self.assertIsNotNone(ref())  # referenced by the event left for it
                        self.assertEqual(sim.run(LEFT + 1)[0], LEFT)  # delivered
                        gc.collect()
                        self.assertIsNone(ref())
        finally:
            gc.unfreeze()
            if gc_enabled:
                gc.enable()


# ---------------------------------------------------------------------------
# Kills which still search the queues
# ---------------------------------------------------------------------------

class TestKillsWhichSearch(unittest.TestCase):

    def test1_lite_process_which_terminates_itself(self):
        ''' A DSLiteProcess which finishes or fails itself while its generator runs is
        cleaned up (a DSProcess is not, see TestNoSearch): the event queued for it before
        must not resume the generator, which waits on. '''
        for how in ('finish', 'fail'):
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(how=how, style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        procs, resumed = {}, []
                        schedulable = _self_killer(sim, procs, how, style, resumed)
                        try:
                            p = procs['p'] = sim.process(schedulable).schedule(0)
                            sim.schedule_event(LEFT, 'left', p)
                            cleanup = _count_cleanups(sim)
                            sim.run(3)  # at 2 its timeout fires and it terminates itself
                            self.assertEqual(cleanup.call_args_list, [call(p)])
                            self.assertTrue(p.finished())
                            if how == 'fail':
                                self.assertEqual(p.exc.args, ('self',))
                            self.assertEqual(sim.time_queue.event_count(), 0)  # the leftover went
                            self.assertEqual(sim.run(), (3, 2))  # the start-up and the timeout only
                            self.assertEqual(resumed, [])
                        finally:
                            schedulable.close()

    def test2_second_kill_while_the_generator_waits(self):
        ''' Killed twice by another process while its generator waits: a DSProcess is
        cleaned up at the first kill only, so the event queued for it in between is
        delivered and ignored; a DSLiteProcess at both kills, as that event could
        resume its generator. '''
        for lname, layer in LAYERS:
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(layer=lname, style=style, tq=tq.__name__):
                        sim = _sim(layer, tq)
                        woke, procs = [], {}

                        def victim():
                            woke.append((yield from sim.gwait(10)))

                        async def avictim():
                            woke.append(await sim.wait(10))

                        def killer():
                            yield from sim.gwait(2)
                            procs['v'].finish('first')
                            sim.schedule_event(2, 'between', procs['v'])  # due at 4
                            yield from sim.gwait(1)
                            procs['v'].fail(KeyError('again'))

                        schedulable = victim() if style == 'generator' else avictim()
                        try:
                            v = procs['v'] = _spawn(sim, schedulable)
                            _spawn(sim, killer())
                            cleanup = _count_cleanups(sim)
                            retval = sim.run()
                            self.assertEqual(woke, [])
                            self.assertEqual((v.value, v.exc.args), ('first', ('again',)))
                            if lname == 'pubsub':
                                self.assertEqual(cleanup.call_args_list, [call(v)])
                                # 0: two start-ups; 2: the killer's timeout, v's finish signal;
                                # 3: the killer's timeout, the finish signals of v and the
                                # killer; 4: 'between', ignored.
                                self.assertEqual(retval, (4, 8))
                            else:
                                self.assertEqual(cleanup.call_args_list, [call(v), call(v)])
                                # 0: two start-ups; 2 and 3: the killer's timeouts ('between' went).
                                self.assertEqual(retval, (3, 4))
                            self.assertEqual(sim.time_queue.event_count(), 0)
                        finally:
                            schedulable.close()


if __name__ == '__main__':
    unittest.main()
