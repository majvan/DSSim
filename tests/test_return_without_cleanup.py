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
Tests for terminating without searching the queues.

A process (DSProcess, DSLiteProcess) or a raw generator / coroutine which
returns, a process ended by an exception or by abort(), a process terminated
before it started, a DSProcess which terminates itself, and a future (DSFuture,
DSCircuit, an asyncio Future) finishing or failing are not cleaned up:
terminating does not search the queues, so it stays O(1) however many events are
pending. The events still queued for the subscriber are delivered later and
ignored; a finished DSFuture ignores what is delivered to it, while a circuit
evaluates it. Only finish() or fail() of a process whose generator waits (e.g.
called by another process; for a DSLiteProcess also while it runs) and an
explicit sim.cleanup() remove everything queued for the subscriber.
'''
import gc
import sys
import unittest
import weakref
from unittest.mock import Mock

from dssim import DSAgent, DSSimulation, LiteLayer2, PubSubLayer2, TQBinTree, TQBisect, DSAbortException
from dssim.base import is_closed
from dssim.pubsub import DSTrackableEvent
from dssim.pubsub.parity.asyncio import DSAsyncSimulation

QUEUES = (TQBinTree, TQBisect)


def _sim(layer, tq):
    return DSSimulation(layer2=layer, timequeue=tq)


def _debugger_attached():
    ''' Whether a debugger runs the test (pydevd: debugpy, e.g. VS Code's "Debug Test", or
    PyCharm). It keeps the traceback of the last exception raised, and so its frames: the
    StopIteration of a generator which returned holds the frame of DSLiteProcess.send(),
    whose self is the process, which reference counting would free otherwise. '''
    monitoring = getattr(sys, 'monitoring', None)  # Python 3.12+
    return 'pydevd' in sys.modules or (
        monitoring is not None and monitoring.get_tool(monitoring.DEBUGGER_ID) is not None)


def _kinds():
    ''' (layer name, kind, tq, sim factory, spawn(sim, generator_fn, coroutine_fn)) for every
    kind of subscriber which can return: processes of both layers and raw generators / coroutines. '''
    kinds = (
        ('pubsub', 'DSProcess(generator)', PubSubLayer2, lambda sim, g, c: sim.schedule(0, g())),
        ('pubsub', 'DSProcess(coroutine)', PubSubLayer2, lambda sim, g, c: sim.schedule(0, c())),
        ('lite', 'DSLiteProcess(generator)', LiteLayer2, lambda sim, g, c: sim.process(g()).schedule(0)),
        ('lite', 'DSLiteProcess(coroutine)', LiteLayer2, lambda sim, g, c: sim.process(c()).schedule(0)),
        ('lite', 'raw generator', LiteLayer2, lambda sim, g, c: sim.schedule(0, g())),
        ('lite', 'raw coroutine', LiteLayer2, lambda sim, g, c: sim.schedule(0, c())),
    )
    for lname, kind, layer, spawn in kinds:
        for tq in QUEUES:
            yield lname, kind, tq, (lambda layer=layer, tq=tq: _sim(layer, tq)), spawn


def _buckets(tq):
    ''' {time: bucket object} of either backend. '''
    if isinstance(tq, TQBinTree):
        return dict(tq._buckets)
    return {t: b for t, b in tq._queue}


def _forbid_cleanup(sim):
    ''' Make every search of the queues for a terminated subscriber fail loudly. '''
    sim.cleanup = Mock(side_effect=AssertionError('sim.cleanup() searched the queues'))
    sim.time_queue.delete_sub = Mock(side_effect=AssertionError('delete_sub() searched the time queue'))
    sim.time_queue.delete_val = Mock(side_effect=AssertionError('delete_val() searched the time queue'))


def _count_cleanups(sim):
    ''' Let sim.cleanup() run, counting the calls per subscriber. '''
    cleanup = Mock(wraps=sim.cleanup)
    sim.cleanup = cleanup
    return cleanup


# ---------------------------------------------------------------------------
# Returning normally: no search of the queues
# ---------------------------------------------------------------------------

class TestReturnIsO1(unittest.TestCase):

    def test1_return_does_not_search_the_queues(self):
        ''' Workers return while plenty of events are queued for them and others. '''
        for lname, kind, tq, make, spawn in _kinds():
            with self.subTest(kind=kind, tq=tq.__name__):
                sim = make()
                n = 40
                seen = []

                def bystander():
                    yield from sim.gwait(1000)

                def g(i):
                    yield from sim.gwait(i + 1)
                    return i

                async def c(i):
                    await sim.wait(i + 1)
                    return i

                sim.schedule(0, bystander())
                workers = [spawn(sim, lambda i=i: g(i), lambda i=i: c(i)) for i in range(n)]
                for w in workers:
                    sim.schedule_event(500, 'left', w)  # still queued when the worker returns

                def probe():
                    yield from sim.gwait(0.5)
                    seen.append(_buckets(sim.time_queue)[1000])
                    yield from sim.gwait(100)
                    seen.append(_buckets(sim.time_queue)[1000])
                    seen.append(sim.time_queue.event_count())

                sim.schedule(0, probe())
                _forbid_cleanup(sim)
                retval = sim.run()
                self.assertIs(seen[0], seen[1])  # n terminations, no bucket rebuilt
                self.assertEqual(seen[2], n + 1)  # the events left for the workers and the bystander's timeout
                sim.cleanup.assert_not_called()
                if not kind.startswith('raw'):
                    self.assertEqual([w.value for w in workers], list(range(n)))
                    self.assertTrue(all(w.finished() for w in workers))
                self.assertEqual(retval[0], 1000)

    def test2_agent_return_does_not_search_the_queues(self):
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)

                class Agent(DSAgent):
                    def process(self):
                        yield from self.gwait(1)
                        return 'done'

                agents = [Agent(sim=sim) for _ in range(5)]
                for a in agents:
                    sim.schedule_event(50, 'left', a._scheduled_process)
                _forbid_cleanup(sim)
                self.assertEqual(sim.run(10), (1, 15))  # start-ups, timeouts, finish signals
                self.assertEqual(sim.time_queue.event_count(), 5)
                self.assertTrue(all(a._scheduled_process.value == 'done' and a.state == 'finished' for a in agents))


# ---------------------------------------------------------------------------
# Events left for a subscriber which returned
# ---------------------------------------------------------------------------

class TestEventsLeftQueued(unittest.TestCase):

    def test1_delivered_later_and_ignored(self):
        ''' Left queued in the same time step, later and far later: counted, otherwise no effect. '''
        for lname, kind, tq, make, spawn in _kinds():
            with self.subTest(kind=kind, tq=tq.__name__):
                sim = make()
                log = []

                def g():
                    ev = yield from sim.gwait(1)
                    log.append((sim.time, ev))
                    return 'done'

                async def c():
                    ev = await sim.wait(1)
                    log.append((sim.time, ev))
                    return 'done'

                P = spawn(sim, g, c)
                sim.schedule_event(1, 'same time', P)  # wakes it in the time step of its deadline
                sim.schedule_event(1, 'also now', P)
                sim.schedule_event(3, 'later', P)
                sim.schedule_event(30, 'far', P)
                # start-up, wake-up (+ the finish signal of a DSProcess): what a cleanup would leave
                base = 3 if lname == 'pubsub' else 2
                self.assertEqual(sim.run(10), (3, base + 2))
                self.assertEqual(sim.time_queue.event_count(), 1)  # 'far' is still queued
                self.assertEqual(sim.run(), (30, base + 3))
                self.assertEqual(log, [(1, 'same time')])
                self.assertEqual(sim.time_queue.event_count(), 0)
                if not kind.startswith('raw'):
                    self.assertEqual(P.value, 'done')
                    self.assertTrue(P.finished() and P.started())
                    self.assertIsNone(P.exc)

    def test2_process_is_not_finished_again(self):
        ''' The finish endpoint of a DSProcess is signalled once; its condition is reset. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                log = []

                def p():
                    yield from sim.gwait(1)
                    return 'done'

                P = sim.schedule(0, p())

                def watcher():
                    with sim.observe_pre(P):
                        for _ in range(3):
                            ev = yield from sim.gwait(10, cond=lambda e: e is P)
                            log.append((sim.time, ev is P))

                sim.schedule(0, watcher())
                for t in (2, 3, 4):
                    sim.schedule_event(t, 'left', P)
                sim.run()
                self.assertEqual(log, [(1, True), (11, False), (21, False)])
                self.assertEqual(P.value, 'done')
                self.assertEqual(P.get_cond().conds, [])  # as a cleanup leaves it

    def test3_run_future_stops_on_a_marker_left_for_it(self):
        for lname, kind, tq, make, spawn in _kinds():
            with self.subTest(kind=kind, tq=tq.__name__):
                sim = make()
                MARK = object()
                ticks = []

                def g():
                    yield from sim.gwait(2)

                async def c():
                    await sim.wait(2)

                P = spawn(sim, g, c)
                sim.schedule_event(5, MARK, P)

                def ticker():
                    for _ in range(5):
                        yield from sim.gwait(3)
                        ticks.append(sim.time)

                sim.schedule(0, ticker())
                retval = sim.run(future=MARK)
                self.assertEqual(retval[0], 5)
                self.assertEqual(ticks, [3])
                self.assertEqual(sim.time, 5)

    def test4_explicit_cleanup_removes_them(self):
        for lname, kind, tq, make, spawn in _kinds():
            with self.subTest(kind=kind, tq=tq.__name__):
                sim = make()

                def g():
                    yield from sim.gwait(1)
                    return 'done'

                async def c():
                    await sim.wait(1)
                    return 'done'

                P = spawn(sim, g, c)
                for t in (3, 30):
                    sim.schedule_event(t, 'left', P)
                sim.run(2)
                self.assertEqual(sim.time_queue.event_count(), 2)
                sim.cleanup(P)
                self.assertEqual(sim.time_queue.event_count(), 0)
                self.assertEqual(sim.run()[0], 2)

    def test5_trackable_event_lists_the_returned_process_it_reaches(self):
        ''' DSProcess.send() is unchanged: a DSTrackableEvent delivered to a finished process
        lists it in its publishers, as ever - so also one left queued for a process which
        returned, which a cleanup would have removed. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)

                def p():
                    yield from sim.gwait(1)
                    return 'p'

                def q():
                    for _ in range(2):
                        yield from sim.gwait(10)

                def k():
                    yield from sim.gwait(100)

                P, Q, K = sim.schedule(0, p()), sim.schedule(0, q()), sim.schedule(0, k())
                left = DSTrackableEvent('left')
                sim.schedule_event(5, left, P)  # left queued when P returns at 1
                sim.schedule_event(5, left, Q)
                sim.run(2)
                K.finish('killed')  # from outside: K is cleaned up
                after = DSTrackableEvent('after')
                for sub in (K, P, Q):
                    sim.signal(after, sub)
                sim.run()
                self.assertEqual(left.publishers, [P, Q])
                self.assertEqual(after.publishers, [K, P, Q])  # sent after the terminations
                self.assertEqual((P.value, K.value), ('p', 'killed'))

    def test6_lite_process_gets_a_stand_in(self):
        ''' DSLiteProcess.send() is not shadowed on the instance (that would slow down every
        live process); the ended generator / coroutine is replaced instead. '''
        for style in ('generator', 'coroutine'):
            for tq in QUEUES:
                with self.subTest(style=style, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)

                    def g():
                        yield from sim.gwait(1)
                        return 'done'

                    async def c():
                        await sim.wait(1)
                        return 'done'

                    schedulable = g() if style == 'generator' else c()
                    P = sim.process(schedulable).schedule(0)
                    sim.schedule_event(3, 'left', P)
                    sim.run(2)
                    self.assertNotIn('send', vars(P))
                    self.assertIsNot(P._schedulable, schedulable)
                    self.assertIs(P._schedulable._schedulable, schedulable)  # kept for inspection
                    self.assertEqual(P.send('direct'), 'done')
                    sim.run()
                    self.assertEqual((P.value, P.started(), P.finished()), ('done', True, True))

    def test7_raw_generator_late_events_stay_o1(self):
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)

                def g():
                    yield from sim.gwait(1)

                G = sim.schedule(0, g())
                for t in range(2, 52):
                    sim.schedule_event(t, ('left', t), G)
                _forbid_cleanup(sim)
                self.assertEqual(sim.run(), (51, 52))
                self.assertEqual(sim.send_object(G, 'direct'), None)

    def test8_returned_lite_process_is_freed_by_reference_counting(self):
        ''' The stand-in references its DSLiteProcess weakly, so a process which returned
        is no reference cycle: it is freed as soon as nothing references it any more (here
        the event left for it), without the cyclic garbage collector. '''
        if _debugger_attached():
            self.skipTest('a debugger keeps the frames of the last exception, and so the process, alive')
        gc_enabled = gc.isenabled()
        gc.disable()
        try:
            for style in ('generator', 'coroutine'):
                for tq in QUEUES:
                    with self.subTest(style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)

                        def g():
                            yield from sim.gwait(1)
                            return 'done'

                        async def c():
                            await sim.wait(1)
                            return 'done'

                        P = sim.process(g() if style == 'generator' else c()).schedule(0)
                        Q = sim.process(g() if style == 'generator' else c()).schedule(0)
                        sim.schedule_event(3, 'left', P)
                        refs = weakref.ref(P), weakref.ref(Q)
                        sim.run(2)
                        stand_in = P._schedulable
                        del P, Q
                        self.assertIsNotNone(refs[0]())  # referenced by the event left for it
                        self.assertIsNone(refs[1]())  # nothing queued for it: gone right away
                        sim.run()
                        self.assertIsNone(refs[0]())  # the event was delivered: gone too
                        self.assertIsNone(stand_in.send('direct'))  # without its process
        finally:
            if gc_enabled:
                gc.enable()


# ---------------------------------------------------------------------------
# Raw coroutines which returned
# ---------------------------------------------------------------------------

class TestReturnedCoroutines(unittest.TestCase):

    def test1_late_event_is_dropped(self):
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)

                async def c():
                    await sim.wait(1)
                    return 'c'

                C = sim.schedule(0, c())
                sim.schedule_event(5, 'left', C)
                self.assertEqual(sim.run(), (5, 3))
                self.assertIsNone(sim.send_object(C, 'direct'))
                # Recorded weakly: the record goes with the coroutine.
                self.assertEqual(len(sim._returned_coroutines), 1)
                del C
                gc.collect()
                self.assertEqual(len(sim._returned_coroutines), 0)

    def test2_coroutine_which_raised_keeps_raising(self):
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)

                async def c():
                    await sim.wait(1)
                    raise KeyError('boom')

                C = sim.schedule(0, c())
                sim.schedule_event(3, 'later', C)
                with self.assertRaises(KeyError):
                    sim.run()
                with self.assertRaisesRegex(RuntimeError, 'cannot reuse already awaited coroutine'):
                    sim.run()
                self.assertNotIn(weakref.ref(C), sim._returned_coroutines)

    def test3_coroutine_closed_by_the_user_keeps_raising(self):
        sim = _sim(LiteLayer2, TQBinTree)

        async def c():
            await sim.wait()

        coro = c()
        C = sim.schedule(0, coro)
        sim.run(1)
        coro.close()
        sim.signal('x', C)
        with self.assertRaisesRegex(RuntimeError, 'cannot reuse already awaited coroutine'):
            sim.run()

    def test4_runtime_error_of_a_live_coroutine_propagates(self):
        sim = _sim(LiteLayer2, TQBinTree)

        async def c():
            await sim.wait(1)
            raise RuntimeError('mine')

        sim.schedule(0, c())
        with self.assertRaisesRegex(RuntimeError, 'mine'):
            sim.run()

    def test5_restart_forgets_them(self):
        sim = _sim(LiteLayer2, TQBinTree)

        async def c():
            return 'c'
            await sim.wait(1)  # makes it a coroutine which awaits

        C = sim.schedule(0, c())
        sim.run()
        self.assertIn(weakref.ref(C), sim._returned_coroutines)
        sim.restart()
        sim.signal('after restart', C)
        with self.assertRaisesRegex(RuntimeError, 'cannot reuse already awaited coroutine'):
            sim.run()

    def test6_at_the_recursion_limit(self):
        ''' The check of a coroutine's RuntimeError runs no Python code: at the recursion
        limit, a dead coroutine still raises its RuntimeError, not a RecursionError. '''
        sim = _sim(LiteLayer2, TQBinTree)

        async def c():
            await sim.wait(1)
            raise KeyError('boom')

        C = sim.schedule(0, c())
        with self.assertRaises(KeyError):
            sim.run()
        outcomes = set()

        def deep(n):
            if n:
                return deep(n - 1)
            try:
                sim.send_object(C, 'late')
            except RecursionError as e:
                # Raised before send_object() could run (fine), or by its handler while it
                # handled the coroutine's RuntimeError, which it would replace.
                if isinstance(e.__context__, RuntimeError) and not isinstance(e.__context__, RecursionError):
                    outcomes.add('replaced')
                raise
            except RuntimeError:
                outcomes.add('RuntimeError')

        def nested_depth():
            depth, f = 0, sys._getframe()
            while f is not None:
                depth, f = depth + 1, f.f_back
            return depth

        # From below the limit to beyond it, one frame deeper each time.
        base = nested_depth()
        for n in range(max(0, sys.getrecursionlimit() - base - 30), sys.getrecursionlimit() - base + 5):
            try:
                deep(n)
            except RecursionError:
                pass
        self.assertEqual(outcomes, {'RuntimeError'})


# ---------------------------------------------------------------------------
# Other terminations: no search once the generator runs no more code; a kill
# while it is suspended is still cleaned up
# ---------------------------------------------------------------------------

class TestOtherTerminations(unittest.TestCase):

    def _proc_kinds(self):
        for lname, layer in (('pubsub', PubSubLayer2), ('lite', LiteLayer2)):
            for style in ('generator', 'coroutine'):
                for tq in QUEUES:
                    yield lname, layer, style, tq

    @staticmethod
    def _spawn(sim, lname, schedulable, time=0):
        if lname == 'pubsub':
            return sim.schedule(time, schedulable)
        return sim.process(schedulable).schedule(time)

    def test1_finish_from_outside(self):
        ''' The process is cleaned up; as before, a DSProcess is frozen and a DSLiteProcess
        is resumed by events sent to it later. '''
        for lname, layer, style, tq in self._proc_kinds():
            with self.subTest(layer=lname, style=style, tq=tq.__name__):
                sim = _sim(layer, tq)
                log, procs = [], {}

                def g():
                    ev = yield from sim.gwait(1000)
                    log.append(('woke', sim.time, ev))
                    return 'returned'

                async def c():
                    ev = await sim.wait(1000)
                    log.append(('woke', sim.time, ev))
                    return 'returned'

                def killer():
                    yield from sim.gwait(5)
                    procs['p'].finish('killed')
                    log.append(('killed', sim.time, sim.time_queue.event_count()))
                    yield from sim.gwait(5)
                    sim.signal('poke', procs['p'])

                procs['p'] = self._spawn(sim, lname, g() if style == 'generator' else c())
                sim.schedule(0, killer())
                sim.schedule_event(7, 'queued before', procs['p'])
                cleanup = _count_cleanups(sim)
                retval = sim.run()
                self.assertIn(((procs['p'],),), [c[:1] for c in cleanup.call_args_list])
                if lname == 'pubsub':
                    self.assertEqual(log, [('killed', 5, 0)])
                    self.assertEqual(procs['p'].value, 'killed')
                    self.assertEqual(retval[0], 10)
                else:
                    self.assertEqual(log, [('killed', 5, 0), ('woke', 10, 'poke')])
                    self.assertEqual(procs['p'].value, 'returned')
                    self.assertEqual(retval[0], 10)

    def test2_fail_from_outside(self):
        for lname, layer, style, tq in self._proc_kinds():
            with self.subTest(layer=lname, style=style, tq=tq.__name__):
                sim = _sim(layer, tq)
                procs = {}

                def g():
                    yield from sim.gwait(1000)

                async def c():
                    await sim.wait(1000)

                def killer():
                    yield from sim.gwait(5)
                    procs['p'].fail(KeyError('killed'))

                procs['p'] = self._spawn(sim, lname, g() if style == 'generator' else c())
                sim.schedule(0, killer())
                sim.schedule_event(50, 'pending', procs['p'])
                self.assertEqual(sim.run()[0], 5)
                self.assertIsInstance(procs['p'].exc, KeyError)
                self.assertEqual(sim.time_queue.event_count(), 0)

    def test3_return_after_abort(self):
        ''' A process which catches the abort and returns later is not cleaned up: the
        abort ended its wait, which removed its timeout, and the event other code queued
        for it is delivered later and ignored. '''
        for lname, layer, style, tq in self._proc_kinds():
            with self.subTest(layer=lname, style=style, tq=tq.__name__):
                sim = _sim(layer, tq)
                log = []

                def g():
                    try:
                        yield from sim.gwait(10)
                    except DSAbortException:
                        log.append(('aborted', sim.time))
                        yield from sim.gwait(3)
                        log.append(('returns', sim.time))
                        return 'after abort'

                async def c():
                    try:
                        await sim.wait(10)
                    except DSAbortException:
                        log.append(('aborted', sim.time))
                        await sim.wait(3)
                        log.append(('returns', sim.time))
                        return 'after abort'

                p = self._spawn(sim, lname, g() if style == 'generator' else c())
                sim.run(1)
                sim.schedule_event(50, 'pending', p)
                cleanup = _count_cleanups(sim)
                p.abort()
                retval = sim.run()
                self.assertEqual(log, [('aborted', 1), ('returns', 4)])
                self.assertEqual(p.value, 'after abort')  # kept when 'pending' arrives
                cleanup.assert_not_called()
                self.assertEqual(retval[0], 51)  # 'pending' delivered and ignored
                self.assertEqual(sim.time_queue.event_count(), 0)

    def test4_raised_value_error(self):
        for lname, layer, style, tq in self._proc_kinds():
            with self.subTest(layer=lname, style=style, tq=tq.__name__):
                sim = _sim(layer, tq)

                def g():
                    yield from sim.gwait(1)
                    raise ValueError('boom')

                async def c():
                    await sim.wait(1)
                    raise ValueError('boom')

                p = self._spawn(sim, lname, g() if style == 'generator' else c())
                sim.schedule_event(5, 'pending', p)
                cleanup = _count_cleanups(sim)
                with self.assertRaises(ValueError):
                    sim.run()
                self.assertIsInstance(p.exc, ValueError)
                cleanup.assert_not_called()
                self.assertEqual(sim.time_queue.event_count(), 1)  # 'pending' is left for it
                self.assertEqual(sim.run()[0], 5)  # delivered and ignored
                self.assertIsInstance(p.exc, ValueError)
                self.assertTrue(p.finished())

    def test5_finish_again(self):
        ''' A second finish() of a process which returned does not search the queues
        either; it sets the value, and the event left for the process stays ignored. '''
        for lname, layer, style, tq in self._proc_kinds():
            with self.subTest(layer=lname, style=style, tq=tq.__name__):
                sim = _sim(layer, tq)

                def g():
                    yield from sim.gwait(1)
                    return 'done'

                async def c():
                    await sim.wait(1)
                    return 'done'

                p = self._spawn(sim, lname, g() if style == 'generator' else c())
                sim.schedule_event(5, 'left', p)
                sim.run(2)
                self.assertEqual(sim.time_queue.event_count(), 1)
                cleanup = _count_cleanups(sim)
                p.finish('again')
                cleanup.assert_not_called()
                self.assertEqual(sim.time_queue.event_count(), 1)
                self.assertEqual(p.value, 'again')
                self.assertEqual(sim.run()[0], 5)
                self.assertEqual(p.value, 'again')

    def test6_abort_before_start(self):
        ''' No code of the process runs. Its start-up entry is removed from its bucket;
        the queues are not searched, so the event other code queued for it is delivered
        later and ignored. '''
        for lname, layer, style, tq in self._proc_kinds():
            with self.subTest(layer=lname, style=style, tq=tq.__name__):
                sim = _sim(layer, tq)
                ran = []

                def g():
                    ran.append(sim.time)
                    yield from sim.gwait(1)

                async def c():
                    ran.append(sim.time)
                    await sim.wait(1)

                schedulable = g() if style == 'generator' else c()
                try:
                    p = self._spawn(sim, lname, schedulable, time=3)
                    sim.schedule_event(5, 'pending', p)
                    cleanup = _count_cleanups(sim)
                    p.abort()
                    cleanup.assert_not_called()
                    self.assertEqual(sim.time_queue.event_count(), 1)  # the start-up entry went
                    self.assertEqual(sim.run()[0], 5)
                    self.assertEqual(ran, [])
                    self.assertTrue(p.finished() and not p.started())
                    if lname == 'lite':
                        self.assertTrue(is_closed(schedulable))  # closed by the abort: no "never awaited" warning
                finally:
                    schedulable.close()  # a DSProcess leaves it as it is; a failed check leaves it too

    def test7_exception_caught_by_another_process(self):
        ''' A process out of which an exception propagated did not return: when a later
        event finishes it (sent into the ended generator, it raises StopIteration), the
        queues are not searched. Here the exception went into a process which caught it;
        the generator ran its finally blocks as the exception left it. '''
        for lname, layer in (('pubsub', PubSubLayer2), ('lite', LiteLayer2)):
            for tq in QUEUES:
                with self.subTest(layer=lname, tq=tq.__name__):
                    sim = _sim(layer, tq)
                    log, procs = [], {}

                    def server():
                        ev = yield from sim.gwait(100)
                        raise KeyError(ev)  # no fail() for it: the server is not finished

                    def client():
                        yield from sim.gwait(1)
                        try:
                            sim.send_object(procs['s'], 'request')
                        except KeyError:
                            log.append(('caught', sim.time, procs['s'].finished()))
                        sim.schedule_event(5, 'late', procs['s'])
                        sim.schedule_event(50, 'later', procs['s'])
                        yield from sim.gwait(2)
                        sim.signal(None, procs['s'])  # None: a DSProcess still accepts it
                        yield from sim.gwait(1)
                        log.append(('finished', sim.time, procs['s'].finished(), sim.time_queue.event_count()))

                    procs['s'] = self._spawn(sim, lname, server())
                    sim.schedule(0, client())
                    cleanup = _count_cleanups(sim)
                    retval = sim.run()
                    self.assertEqual(log, [('caught', 1, False), ('finished', 4, True, 2)])
                    cleanup.assert_not_called()
                    self.assertEqual(retval[0], 51)  # 'late' and 'later' delivered and ignored
                    self.assertIsNone(procs['s'].value)

    def test8_run_raised_and_resumed(self):
        ''' The exception propagated out of run(). Resumed, the next event for the process
        finishes it, without searching the queues: the later event is ignored. '''
        for lname, layer in (('pubsub', PubSubLayer2), ('lite', LiteLayer2)):
            for tq in QUEUES:
                with self.subTest(layer=lname, tq=tq.__name__):
                    sim = _sim(layer, tq)

                    def g():
                        yield from sim.gwait(1)
                        raise KeyError('boom')

                    p = self._spawn(sim, lname, g())
                    for t in (3, 30):
                        sim.schedule_event(t, None, p)
                    with self.assertRaises(KeyError):
                        sim.run()
                    self.assertFalse(p.finished())
                    cleanup = _count_cleanups(sim)
                    self.assertEqual(sim.run()[0], 30)
                    self.assertTrue(p.finished())
                    cleanup.assert_not_called()
                    self.assertEqual(sim.time_queue.event_count(), 0)

    def test9_uncaught_abort_and_task_cancel(self):
        ''' The exception of abort() - also of the asyncio parity Task.cancel() - ends the
        wait and propagates out of the process, which fails without searching the queues;
        the event other code queued for it is delivered later and ignored. '''
        for how in ('abort', 'cancel'):
            for tq in QUEUES:
                with self.subTest(how=how, tq=tq.__name__):
                    if how == 'abort':
                        sim = _sim(PubSubLayer2, tq)
                        p = sim.schedule(0, (lambda: (yield from sim.gwait(10)))())
                    else:
                        sim = DSAsyncSimulation(timequeue=tq)
                        p = sim.create_task((lambda: sim.sleep(10))())
                    sim.run(1)
                    sim.schedule_event(5, 'pending', p)
                    _forbid_cleanup(sim)
                    p.abort() if how == 'abort' else p.cancel()
                    self.assertIsInstance(p.exc, DSAbortException)
                    self.assertTrue(p.finished())
                    self.assertEqual(sim.time_queue.event_count(), 1)  # 'pending': its timeout went
                    self.assertEqual(sim.run()[0], 6)
                    self.assertIsInstance(p.exc, DSAbortException)


# ---------------------------------------------------------------------------
# Futures: finishing does not search the queues; a finished future ignores
# what is delivered to it
# ---------------------------------------------------------------------------

class TestFutures(unittest.TestCase):

    def test1_none_result_then_later_signals(self):
        ''' finish(None) finishes a future: a None result counts. The values delivered
        later are ignored (the first writer wins), and so is an event queued before. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                log = []
                sim.schedule_event(4, 'late', fut)

                def p():
                    yield from sim.gwait(1)
                    fut.finish(None)
                    log.append(('finish(None)', sim.time, fut.finished(), sim.time_queue.event_count()))
                    ev = yield from sim.gwait(10, cond=fut)
                    log.append(('woken', sim.time, ev is fut, fut.value))
                    for value in ('x', 'y'):
                        sim.signal(value, fut)
                        yield from sim.gwait(1)
                        log.append((value, sim.time, fut.value, fut.finished()))

                sim.schedule(0, p())
                self.assertEqual(sim.run(), (4, 9))  # 'x', 'y' and 'late' delivered, no finish signal
                self.assertEqual(log, [('finish(None)', 1, True, 1), ('woken', 1, True, None),
                                       ('x', 2, None, True), ('y', 3, None, True)])
                self.assertIsNone(fut.value)

    def test2_events_queued_for_a_future_are_ignored(self):
        ''' The first event delivered finishes the future; the events queued for it
        stay queued and are ignored when delivered. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                sim.signal('now', fut)
                sim.schedule_event(1, 'first', fut)
                sim.schedule_event(5, 'late', fut)
                self.assertEqual(sim.run(), (5, 4))  # 'now', the finish signal, 'first', 'late'
                self.assertEqual(fut.value, 'now')
                self.assertEqual(sim.time_queue.event_count(), 0)

    def test3_no_future_searches_the_queues(self):
        ''' DSFuture.finish() / fail() - also as inherited by circuits and the asyncio
        parity Future - leave what is queued for the future. '''
        def plain(sim):
            return sim.future()

        def circuit(sim):
            return sim.filter(lambda e: e == 'a') | sim.filter(lambda e: e == 'b')

        def asyncio_future(sim):
            return sim.create_future()

        for make in (plain, circuit, asyncio_future):
            for how in ('finish', 'fail'):
                with self.subTest(future=make.__name__, how=how):
                    sim = DSAsyncSimulation() if make is asyncio_future else DSSimulation()
                    fut = make(sim)
                    sim.schedule_event(5, 'late', fut)
                    _forbid_cleanup(sim)
                    if how == 'finish':
                        fut.finish('r')
                        self.assertEqual(fut.value, 'r')
                    else:
                        fut.fail(KeyError('k'))
                        self.assertIsInstance(fut.exc, KeyError)
                    self.assertEqual(sim.time_queue.event_count(), 1)

    def test4_delivery_to_a_finished_future_is_ignored(self):
        ''' A delivered event (also abort(), which delivers its exception) does not finish
        a finished future again; explicit finish() and fail() calls still set a new value
        or exception and signal the finish endpoint. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                log = []

                def watcher():
                    with sim.observe_pre(fut):
                        while True:
                            yield from sim.gwait(cond=lambda e: e is fut)
                            log.append((sim.time, fut.value, type(fut.exc).__name__))

                def driver():
                    fut.finish('explicit')
                    yield from sim.gwait(1)
                    sim.signal('delivered', fut)
                    fut.abort()
                    yield from sim.gwait(1)
                    fut.finish('explicit again')
                    yield from sim.gwait(1)
                    fut.fail(KeyError('k'))
                    yield from sim.gwait(1)
                    sim.signal('delivered after fail', fut)

                sim.schedule(0, watcher())
                sim.schedule(0, driver())
                _forbid_cleanup(sim)
                sim.run(10)
                self.assertEqual(log, [(0, 'explicit', 'NoneType'), (2, 'explicit again', 'NoneType'),
                                       (3, 'explicit again', 'KeyError')])
                self.assertEqual(fut.value, 'explicit again')


if __name__ == '__main__':
    unittest.main()
