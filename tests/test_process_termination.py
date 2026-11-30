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
Tests for terminating a DSProcess (pubsub layer) with finish(), fail() or abort(),
and for is_created() / is_suspended() of dssim.base, the generator / coroutine
states which decide whether such a termination searches the queues.

finish() and fail() search the queues - sim.cleanup(), one look at every queued
event - only when the first termination finds the generator waiting at a yield /
await (e.g. called by another process): the waits and sim.timeout() contexts it
waits in did not remove what they queued, and it is not resumed to do it. No other
termination searches them: a later one, one before the start (its start-up entry
goes from its time slot) and one while the generator runs - the process terminates
itself, a process it called synchronously terminates it, or a DSAgent helper aborts
its own process again. A process terminated while its generator runs is not
purged: once it waits again it is never resumed, and what its waits and
sim.timeout() contexts queued stays queued, to be delivered later and ignored.
Processes which return or raise, also after abort(), are covered by
test_return_without_cleanup.py.
'''
import contextlib
import io
import types
import unittest
from unittest.mock import Mock

from dssim import DSAgent, DSSimulation, PubSubLayer2, TQBinTree, TQBisect, DSAbortException, DSTimeoutContextError
from dssim.base import ISubscriber, is_closed, is_created, is_suspended
from dssim.pubsub.base import StackedCond
from dssim.pubsub.process import _StartProcess

QUEUES = (TQBinTree, TQBisect)
STYLES = ('generator', 'coroutine')
KILLS = ('finish', 'fail')


def _sim(tq):
    return DSSimulation(layer2=PubSubLayer2, timequeue=tq)


def _buckets(tq):
    ''' {time: bucket object} of either backend. '''
    if isinstance(tq, TQBinTree):
        return dict(tq._buckets)
    return {t: b for t, b in tq._queue}


def _queued_for(sim, sub):
    ''' [(time, event)] queued for `sub` in the time queue, in time order. '''
    return [(t, e) for t, bucket in sorted(_buckets(sim.time_queue).items()) for s, e in bucket if s is sub]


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


def _kill(p, how, tag):
    ''' Terminate p: finish(tag) or fail(KeyError(tag)). '''
    if how == 'finish':
        p.finish(tag)
    else:
        p.fail(KeyError(tag))


class _Sink(ISubscriber):
    ''' A plain subscriber which records the events it gets. '''
    def __init__(self):
        self.got = []

    def send(self, event):
        self.got.append(event)


class _Base(unittest.TestCase):

    def assertWritten(self, p, how, tag):
        ''' _kill(p, how, tag) set the value or the exception. '''
        if how == 'finish':
            self.assertEqual(p.value, tag)
        else:
            self.assertIsInstance(p.exc, KeyError)
            self.assertEqual(p.exc.args, (tag,))

    def assertCondReset(self, p, old):
        ''' A new, empty condition stack replaced `old`. '''
        self.assertIsNot(p.meta.cond, old)
        self.assertIs(type(p.meta.cond), StackedCond)
        self.assertEqual(p.meta.cond.conds, [])


# ---------------------------------------------------------------------------
# is_created() / is_suspended(): the states a termination decides by
# ---------------------------------------------------------------------------

@types.coroutine
def _suspend():
    ''' Suspends the coroutine which awaits it, once. '''
    yield


def _states(x):
    return is_created(x), is_suspended(x), is_closed(x)


# _states() of a generator / coroutine in each of its states
CREATED = (True, False, False)
RUNNING = (False, False, False)
SUSPENDED = (False, True, False)
CLOSED = (False, False, True)


class TestGeneratorState(unittest.TestCase):

    def test1_states_of_a_generator_and_a_coroutine(self):
        ''' Created, running (seen from inside), suspended and closed - it returned, or it
        was closed before it ran any of its code: at most one of is_created(), is_suspended()
        and is_closed() holds, none while it runs. '''
        for style in STYLES:
            with self.subTest(style=style):
                inside = []

                def g():
                    inside.append(_states(subject))
                    yield
                    inside.append(_states(subject))

                async def c():
                    inside.append(_states(subject))
                    await _suspend()
                    inside.append(_states(subject))

                subject = g() if style == 'generator' else c()
                unstarted = g() if style == 'generator' else c()
                try:
                    self.assertEqual(_states(subject), CREATED)
                    subject.send(None)
                    self.assertEqual(inside, [RUNNING])
                    self.assertEqual(_states(subject), SUSPENDED)
                    with self.assertRaises(StopIteration):
                        subject.send(None)
                    self.assertEqual(inside, [RUNNING, RUNNING])
                    self.assertEqual(_states(subject), CLOSED)
                    self.assertEqual(_states(unstarted), CREATED)
                    unstarted.close()
                    self.assertEqual(_states(unstarted), CLOSED)
                finally:
                    subject.close()
                    unstarted.close()

    def test2_other_objects(self):
        ''' Anything but a generator or a coroutine object counts as neither created nor
        suspended: also the functions which make them, an async generator and an object
        which only looks like a generator. '''
        def g():
            yield

        async def c():
            pass

        async def ag():
            yield

        others = (('None', None), ('int', 0), ('object', object()), ('iterator', iter(())),
                  ('generator function', g), ('coroutine function', c), ('async generator', ag()),
                  ('look-alike', types.SimpleNamespace(gi_frame=None, cr_frame=None)))
        for name, obj in others:
            with self.subTest(obj=name):
                self.assertFalse(is_created(obj))
                self.assertFalse(is_suspended(obj))


# ---------------------------------------------------------------------------
# Killed while its generator waits: the first kill searches, a later one not
# ---------------------------------------------------------------------------

class TestKilledWhileSuspended(_Base):

    def test1_only_the_first_kill_searches(self):
        ''' The first finish() / fail() of a process whose generator waits removes everything
        queued for it: the timeout of its wait and the event other code queued. The generator
        is not resumed - it stays suspended - and a second finish() / fail() does not search
        the queues: it sets the value or exception and resets the condition stack again, and
        the event queued between the two kills is delivered later and ignored. '''
        for style in STYLES:
            for first in KILLS:
                for second in KILLS:
                    for tq in QUEUES:
                        with self.subTest(style=style, first=first, second=second, tq=tq.__name__):
                            sim = _sim(tq)
                            log = []

                            def g():
                                ev = yield from sim.gwait(100)
                                log.append(('woke', sim.time, ev))

                            async def c():
                                ev = await sim.wait(100)
                                log.append(('woke', sim.time, ev))

                            schedulable = g() if style == 'generator' else c()
                            try:
                                p = sim.schedule(0, schedulable)
                                sim.schedule_event(50, 'queued before', p)
                                sim.run(5)
                                cleanup = _count_cleanups(sim)
                                old = p.meta.cond
                                _kill(p, first, 'first')
                                cleanup.assert_called_once_with(p)
                                self.assertEqual(sim.time_queue.event_count(), 0)  # the timeout and 'queued before' went
                                self.assertWritten(p, first, 'first')
                                self.assertCondReset(p, old)
                                sim.schedule_event(2, 'between', p)  # due at 7
                                old = p.meta.cond
                                _kill(p, second, 'second')
                                cleanup.assert_called_once_with(p)  # not called again
                                self.assertEqual(_queued_for(sim, p), [(7, 'between')])
                                self.assertWritten(p, second, 'second')
                                self.assertCondReset(p, old)
                                kept = (p.value, p.exc)
                                self.assertEqual(sim.run(1000)[0], 7)  # 'between' came last: delivered and ignored
                                self.assertEqual((p.value, p.exc), kept)
                                self.assertEqual(log, [])
                                self.assertTrue(is_suspended(schedulable))  # frozen at its wait
                            finally:
                                schedulable.close()

    def test2_kill_inside_timeout_contexts(self):
        ''' The kill removes the exception entries of the sim.timeout() contexts the generator
        waits in as well: it never leaves them, so they never remove their entries
        themselves. run() ends at none of their deadlines. '''
        for style in STYLES:
            for how in KILLS:
                for tq in QUEUES:
                    with self.subTest(style=style, how=how, tq=tq.__name__):
                        sim = _sim(tq)
                        log = []

                        def g():
                            with sim.timeout(50):
                                with sim.timeout(80):
                                    yield from sim.gwait(100)
                            log.append('left the contexts')

                        async def c():
                            with sim.timeout(50):
                                with sim.timeout(80):
                                    await sim.wait(100)
                            log.append('left the contexts')

                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = sim.schedule(0, schedulable)
                            sim.run(5)
                            self.assertEqual([t for t, _ in _queued_for(sim, p)], [50, 80, 100])
                            cleanup = _count_cleanups(sim)
                            _kill(p, how, 'killed')
                            cleanup.assert_called_once_with(p)
                            self.assertEqual(sim.time_queue.event_count(), 0)
                            self.assertEqual(sim.run(1000)[0], 5)  # only the finish signal of p, at 5
                            self.assertEqual(log, [])
                            self.assertWritten(p, how, 'killed')
                        finally:
                            schedulable.close()


# ---------------------------------------------------------------------------
# Killed while its generator runs: not purged
# ---------------------------------------------------------------------------

class TestRunningKill(_Base):

    @staticmethod
    def _killer(sim, P, how, via, made):
        ''' A function which, called while the generator of P['p'] runs, terminates that
        process: the process itself (also through sim.pid), or another process which it
        calls with sim.send_object(); the generator of that one is appended to `made`. '''
        if via == 'itself':
            return lambda: _kill(P['p'], how, 'killed')
        if via == 'sim.pid':
            return lambda: _kill(sim.pid, how, 'killed')

        def k():
            yield from sim.gwait()  # woken by the call
            _kill(P['p'], how, 'killed')

        made.append(k())
        called = sim.schedule(0, made[-1])
        return lambda: sim.send_object(called, 'kill')

    def test1_no_search(self):
        ''' finish() / fail() while the generator runs - two frames down, inside a
        sim.timeout() context - does not search the queues, whether the process terminates
        itself or a process it called terminates it. The generator runs on: leaving the
        context removes the context's exception entry, and its return finishes the process
        again, with the return value. The event other code queued for the process is
        delivered later and ignored. '''
        for style in STYLES:
            for how in KILLS:
                for via in ('itself', 'sim.pid', 'a process it called'):
                    for tq in QUEUES:
                        with self.subTest(style=style, how=how, via=via, tq=tq.__name__):
                            sim = _sim(tq)
                            log, P, made = [], {}, []  # made: the generators / coroutines to close
                            kill = self._killer(sim, P, how, via, made)

                            def killed():
                                log.append(('killed', sim.time, P['p'].finished(), sim.time_queue.event_count()))

                            def inner():
                                yield from sim.gwait(1)
                                kill()
                                killed()

                            def g():
                                with sim.timeout(50):
                                    yield from inner()
                                log.append(('left', sim.time, sim.time_queue.event_count()))
                                return 'returned'

                            async def inner_c():
                                await sim.wait(1)
                                kill()
                                killed()

                            async def c():
                                with sim.timeout(50):
                                    await inner_c()
                                log.append(('left', sim.time, sim.time_queue.event_count()))
                                return 'returned'

                            made.append(g() if style == 'generator' else c())
                            try:
                                P['p'] = p = sim.schedule(0, made[-1])
                                sim.schedule_event(30, 'pending', p)
                                _forbid_cleanup(sim)
                                self.assertEqual(sim.run(10)[0], 1)
                                # killed: 'pending' (30) and the context's exception (50) are queued;
                                # left: the context removed its exception entry
                                self.assertEqual(log, [('killed', 1, True, 2), ('left', 1, 1)])
                                self.assertEqual(p.value, 'returned')
                                if how == 'fail':
                                    self.assertWritten(p, how, 'killed')
                                kept = (p.value, p.exc)
                                self.assertEqual(sim.run(1000)[0], 30)  # 'pending', delivered and ignored
                                self.assertEqual((p.value, p.exc), kept)
                                self.assertEqual(sim.time_queue.event_count(), 0)
                            finally:
                                for schedulable in made:
                                    schedulable.close()

    def test2_waits_after_the_kill_are_never_resumed(self):
        ''' The contract documented for a kill while the generator runs (DSProcess.finish()):
        the process is not purged, and as DSProcess.send() ignores every delivery once it is
        finished, a generator which goes on to wait is never resumed. The timeout of that
        wait and the exception entry of the sim.timeout() context it waits in stay queued, as
        does the event other code queued: all are delivered later and ignored, and run() ends
        at the context's deadline. '''
        for style in STYLES:
            for how in KILLS:
                for via in ('sim.pid', 'a process it called'):
                    for tq in QUEUES:
                        with self.subTest(style=style, how=how, via=via, tq=tq.__name__):
                            sim = _sim(tq)
                            log, P, made = [], {}, []  # made: the generators / coroutines to close
                            kill = self._killer(sim, P, how, via, made)

                            def g():
                                with sim.timeout(50):
                                    yield from sim.gwait(2)
                                    kill()
                                    log.append(('killed', sim.time))
                                    ev = yield from sim.gwait(5)  # its timeout at 7
                                    log.append(('resumed', sim.time, ev))
                                log.append(('left the context', sim.time))

                            async def c():
                                with sim.timeout(50):
                                    await sim.wait(2)
                                    kill()
                                    log.append(('killed', sim.time))
                                    ev = await sim.wait(5)
                                    log.append(('resumed', sim.time, ev))
                                log.append(('left the context', sim.time))

                            made.append(g() if style == 'generator' else c())
                            try:
                                P['p'] = p = sim.schedule(0, made[-1])
                                sim.schedule_event(30, 'pending', p)
                                _forbid_cleanup(sim)
                                sim.run(3)
                                self.assertEqual(log, [('killed', 2)])
                                self.assertTrue(p.finished())
                                if how == 'fail':
                                    self.assertWritten(p, how, 'killed')
                                times, events = zip(*_queued_for(sim, p))
                                self.assertEqual(times, (7, 30, 50))  # the wait's timeout, 'pending', the context's exception
                                self.assertEqual(events[:2], (None, 'pending'))
                                self.assertIsInstance(events[2], DSTimeoutContextError)
                                kept = (p.value, p.exc)
                                self.assertEqual(sim.run(1000)[0], 50)  # the context's exception came last
                                self.assertEqual(log, [('killed', 2)])
                                self.assertTrue(is_suspended(p.generator))  # still at its second wait
                                self.assertEqual((p.value, p.exc), kept)
                                self.assertEqual(sim.time_queue.event_count(), 0)
                            finally:
                                for schedulable in made:
                                    schedulable.close()

    def test3_agent_aborted_in_its_helpers(self):
        ''' A DSAgent aborted while it waits in one of its helpers: the helper catches the
        exception and aborts its own process again, which fails it while its generator
        runs. None of the terminations searches the queues; the agent ends in state
        'failed' and ignores the event left queued for it. '''
        def generator_helpers(agent, helper, full, empty):
            if helper == 'hold':
                yield from agent.hold(10)
            elif helper == 'passivate':
                yield from agent.passivate(10)
            elif helper == 'gwait':
                yield from agent.gwait(10)
            elif helper == 'genter':
                yield from agent.genter(full, 10)
            else:
                yield from agent.gpop(empty, 10)

        async def coroutine_helpers(agent, helper, full, empty):
            if helper == 'wait':
                await agent.wait(10)
            elif helper == 'enter':
                await agent.enter(full, 10)
            else:
                await agent.pop(empty, 10)

        for helper in ('hold', 'passivate', 'gwait', 'genter', 'gpop', 'wait', 'enter', 'pop'):
            for tq in QUEUES:
                with self.subTest(helper=helper, tq=tq.__name__):
                    sim = _sim(tq)
                    full = sim.container(capacity=1)
                    full.put_nowait('occupant')  # genter / enter wait for room
                    empty = sim.container()  # gpop / pop wait for an object
                    log = []

                    class GeneratorAgent(DSAgent):
                        def process(self):
                            log.append('started')
                            yield from generator_helpers(self, helper, full, empty)
                            log.append('resumed')

                    class CoroutineAgent(DSAgent):
                        async def process(self):
                            log.append('started')
                            await coroutine_helpers(self, helper, full, empty)
                            log.append('resumed')

                    agent = (CoroutineAgent if helper in ('wait', 'enter', 'pop') else GeneratorAgent)(sim=sim)
                    p = agent._scheduled_process
                    try:
                        sim.run(1)
                        self.assertEqual(agent.state, 'running')
                        sim.schedule_event(5, 'pending', p)  # due at 6
                        cleanup = _count_cleanups(sim)
                        with contextlib.redirect_stdout(io.StringIO()):  # the re-abort may report a cyclic signal
                            p.abort()
                        cleanup.assert_not_called()
                        self.assertEqual(agent.state, 'failed')
                        self.assertTrue(p.finished())
                        self.assertIsInstance(p.exc, DSAbortException)
                        exc = p.exc
                        self.assertEqual(_queued_for(sim, p), [(6, 'pending')])  # the wait's timeout went
                        self.assertEqual(sim.run(1000)[0], 6)  # 'pending', delivered and ignored
                        self.assertEqual(agent.state, 'failed')
                        self.assertIs(p.exc, exc)
                        self.assertEqual(log, ['started'])
                    finally:
                        p.generator.close()

    def test4_condition_stack_is_replaced(self):
        ''' The kill resets the condition stack, as every termination does: a new, empty stack
        takes its place, and what the running generator pushed - here inside
        sim.extend_cond() - is popped from the old one as it leaves. '''
        for style in STYLES:
            for how in KILLS:
                for tq in QUEUES:
                    with self.subTest(style=style, how=how, tq=tq.__name__):
                        sim = _sim(tq)
                        seen, extra = [], (lambda e: False)

                        def kill_myself():
                            me = sim.pid
                            old = me.meta.cond
                            held = list(old.conds)
                            _kill(me, how, 'myself')
                            seen.append((held, old, me.meta.cond, list(me.meta.cond.conds)))

                        def g():
                            yield from sim.gwait(1)
                            with sim.extend_cond(extra):
                                kill_myself()

                        async def c():
                            await sim.wait(1)
                            with sim.extend_cond(extra):
                                kill_myself()

                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = sim.schedule(0, schedulable)
                            sim.run(2)
                            held, old, new, new_conds = seen[0]
                            self.assertIn(extra, held)
                            self.assertIsNot(new, old)
                            self.assertIs(type(new), StackedCond)
                            self.assertEqual(new_conds, [])
                            self.assertNotIn(extra, old.conds)  # leaving extend_cond popped it from the old stack
                            self.assertTrue(p.finished())
                        finally:
                            schedulable.close()


# ---------------------------------------------------------------------------
# Terminated before it started
# ---------------------------------------------------------------------------

class TestBeforeStart(_Base):

    @staticmethod
    def _terminate(p, how):
        if how == 'abort':
            p.abort()
        else:
            _kill(p, how, 'early')

    def test1_only_the_start_up_entry_goes(self):
        ''' abort() / fail() / finish() before the start: no code of the process runs, and of
        what is queued only its start-up entry goes - from its time slot, the absolute time
        it was queued for (the clock moved before schedule()), where another entry stays.
        The queues are not searched: the event other code queued for the process is
        delivered later and ignored. The condition stack, which held the start-up sentinel,
        is reset. '''
        for how in ('abort', 'fail', 'finish'):
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(how=how, style=style, tq=tq.__name__):
                        sim = _sim(tq)
                        ran, sink = [], _Sink()

                        def g():
                            ran.append(sim.time)
                            yield from sim.gwait(1)

                        async def c():
                            ran.append(sim.time)
                            await sim.wait(1)

                        sim.run(2)  # nothing queued: the clock moves to 2
                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = sim.schedule(3, schedulable)  # its start-up entry at 5
                            sim.schedule_event(3, 'same slot', sink)
                            sim.schedule_event(4, 'pending', p)  # due at 6
                            old = p.meta.cond
                            self.assertEqual(old.conds, [_StartProcess])
                            _forbid_cleanup(sim)
                            self._terminate(p, how)
                            self.assertEqual(list(_buckets(sim.time_queue)[5]), [(sink, 'same slot')])
                            self.assertEqual(_queued_for(sim, p), [(6, 'pending')])
                            self.assertTrue(p.finished())
                            self.assertCondReset(p, old)
                            if how == 'abort':
                                self.assertIsInstance(p.exc, DSAbortException)
                            else:
                                self.assertWritten(p, how, 'early')
                            kept = (p.value, p.exc)
                            self.assertEqual(sim.run(1000)[0], 6)  # 'pending' came last: delivered and ignored
                            self.assertEqual(ran, [])
                            self.assertEqual(sink.got, ['same slot'])
                            self.assertEqual((p.value, p.exc), kept)
                            self.assertFalse(p.started())
                        finally:
                            schedulable.close()  # a DSProcess leaves it unstarted

    def test2_never_scheduled(self):
        ''' A process never scheduled is terminated without a search too: the event other
        code queued for it is delivered later and ignored, and it never runs. '''
        for how in ('abort', 'fail', 'finish'):
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(how=how, style=style, tq=tq.__name__):
                        sim = _sim(tq)
                        ran = []

                        def g():
                            ran.append(sim.time)
                            yield from sim.gwait(1)

                        async def c():
                            ran.append(sim.time)
                            await sim.wait(1)

                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = sim.process(schedulable)
                            sim.schedule_event(4, 'pending', p)
                            _forbid_cleanup(sim)
                            self._terminate(p, how)
                            self.assertEqual(_queued_for(sim, p), [(4, 'pending')])
                            kept = (p.value, p.exc)
                            self.assertEqual(sim.run(1000)[0], 4)  # delivered and ignored
                            self.assertEqual(ran, [])
                            self.assertTrue(p.finished())
                            self.assertFalse(p.started())
                            self.assertEqual((p.value, p.exc), kept)
                        finally:
                            schedulable.close()


if __name__ == '__main__':
    unittest.main()
