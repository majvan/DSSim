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
itself, or a process it called synchronously terminates it. A process terminated
while its generator runs is not purged: once it waits again it is never resumed,
and what its waits and sim.timeout() contexts queued stays queued, to be delivered
later and ignored. The value or exception of that termination stays as the
generator runs on: what it yields is put back after the delivery in which it ran,
and a finish() or fail() made while it runs on - its return, a ValueError raised
out of it, a call of its own - is ignored. abort() does not fail it either with an
exception which propagates out of it after the termination: abort() drops it. A
process which abort() finds waiting is failed once with what propagates out of its
generator, and abort() of a finished process delivers nothing. Processes which
return or raise, also after abort(), are covered by test_return_without_cleanup.py.
'''
import types
import unittest
from unittest.mock import Mock, patch

from dssim import DSAgent, DSCallback, DSFilter, DSPub, DSSimulation, PubSubLayer2, TQBinTree, TQBisect, DSAbortException, DSTimeoutContextError
from dssim.base import ISubscriber, is_closed, is_created, is_suspended
from dssim.pubsub.base import StackedCond
from dssim.pubsub.parity.asyncio import DSAsyncSimulation
from dssim.pubsub.process import DSProcess, _StartProcess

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


def _finish_signals(sim, p):
    ''' [(time, value, exc)] which a subscriber of p's finish endpoint reads each time the
    endpoint is signaled. '''
    got = []
    ep, = p.get_eps()
    ep.add_subscriber(DSCallback(lambda e: got.append((sim.time, p.value, p.exc)), sim=sim), DSPub.Phase.PRE)
    return got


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
        context removes the context's exception entry, and its return changes the process
        no more. The event other code queued for the process is delivered later and
        ignored. '''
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
                                self.assertWritten(p, how, 'killed')  # not the return value
                                if how == 'fail':
                                    self.assertIs(p.value, True)  # yielded by its wait, before the kill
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
                                self.assertWritten(p, how, 'killed')  # not what its second wait yielded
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
        ''' A DSAgent aborted while it waits in one of its helpers: the exception propagates
        out of the helper, which does not abort the process again, and the process fails
        once its generator ended. The termination does not search the queues; the agent
        ends in state 'failed' and ignores the event left queued for it. '''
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

    @staticmethod
    def _kept(how):
        ''' (value, exc args) of a process killed by _kill(p, how, 'killed') after its wait
        yielded 'before'. '''
        return ('killed', None) if how == 'finish' else ('before', ('killed',))

    def assertKept(self, p, expected):
        value, exc_args = expected
        self.assertEqual(p.value, value)
        if exc_args is None:
            self.assertIsNone(p.exc)
        else:
            self.assertIsInstance(p.exc, KeyError)
            self.assertEqual(p.exc.args, exc_args)

    def test5_the_kill_stays_as_the_generator_runs_on(self):
        ''' The value or exception of a kill while the generator runs stays as it runs on,
        whether it waits again or returns: what it yields is put back before the next event
        is handled, and its return finishes the process no more. The finish endpoint is
        signaled once. A process due at the same time behind it reads the value of the kill,
        and so do the processes which wait for it (gwait(cond=p) / await p) and a DSFilter on
        it, which the signal wakes; on a fail() the waiters get the exception and the filter
        does not fire. '''
        for style in STYLES:
            for how in KILLS:
                for via in ('itself', 'sim.pid', 'a process it called'):
                    for after in ('waits again', 'returns'):
                        for tq in QUEUES:
                            with self.subTest(style=style, how=how, via=via, after=after, tq=tq.__name__):
                                sim = _sim(tq)
                                log, P, made = {}, {}, []  # made: the generators / coroutines to close
                                kill = self._killer(sim, P, how, via, made)

                                def g():
                                    yield from sim.gwait(1, val='before')
                                    kill()
                                    if after == 'waits again':
                                        yield from sim.gwait(5, val='yielded')
                                    return 'returned'

                                async def c():
                                    await sim.wait(1, val='before')
                                    kill()
                                    if after == 'waits again':
                                        await sim.wait(5, val='yielded')
                                    return 'returned'

                                def same_time():
                                    yield from sim.gwait(1)
                                    log['same time'] = (sim.time, P['p'].value)

                                def joiner():
                                    try:
                                        yield from sim.gwait(cond=P['p'])
                                        log['gwait(cond=p)'] = (sim.time, P['p'].value)
                                    except KeyError as e:
                                        log['gwait(cond=p)'] = (sim.time, e.args)

                                async def awaiter():
                                    try:
                                        await P['p']
                                        log['await p'] = (sim.time, P['p'].value)
                                    except KeyError as e:
                                        log['await p'] = (sim.time, e.args)

                                def filtered(f):
                                    ev = yield from f.gwait()
                                    log['filter'] = (sim.time, ev)

                                made.append(g() if style == 'generator' else c())
                                try:
                                    P['p'] = p = sim.schedule(0, made[-1])
                                    for watcher in (same_time, joiner, awaiter, lambda: filtered(DSFilter(p, sim=sim))):
                                        made.append(watcher())
                                        sim.schedule(0, made[-1])
                                    signals = _finish_signals(sim, p)
                                    sim.run(10)
                                    kept = self._kept(how)
                                    self.assertKept(p, kept)
                                    self.assertEqual(signals, [(1, p.value, p.exc)])
                                    self.assertEqual(log['same time'], (1, kept[0]))
                                    if how == 'finish':
                                        self.assertEqual(log['gwait(cond=p)'], (1, 'killed'))
                                        self.assertEqual(log['await p'], (1, 'killed'))
                                        self.assertEqual(log['filter'], (1, 'killed'))
                                    else:
                                        self.assertEqual(log['gwait(cond=p)'], (1, ('killed',)))
                                        self.assertEqual(log['await p'], (1, ('killed',)))
                                        self.assertNotIn('filter', log)
                                finally:
                                    for schedulable in made:
                                        schedulable.close()

    def test6_calls_made_while_it_runs_on(self):
        ''' After a kill while the generator runs, a finish() or fail() made while it runs on
        (sim.pid is the process) is ignored: one of its own, or the fail() which
        send_object() makes for a ValueError raised out of it, which still propagates. Other
        code still writes, as for a DSFuture, and signals the finish endpoint again: a
        process the generator calls after the kill, the process which resumed the generator
        (the value put back is then the one it wrote) and code outside the run. Neither call
        clears what the other set. '''
        for style in STYLES:
            for first in KILLS:
                for second in KILLS:
                    for by in ('itself', 'a ValueError', 'a process it calls', 'the process which resumed it', 'code outside the run'):
                        for tq in QUEUES:
                            with self.subTest(style=style, first=first, second=second, by=by, tq=tq.__name__):
                                sim = _sim(tq)
                                log, P, made = [], {}, []

                                def ran_on():
                                    ''' What the generator does after its kill, before it waits again. '''
                                    if by == 'itself':
                                        _kill(sim.pid, second, 'own')
                                    elif by == 'a ValueError':
                                        raise ValueError('late')
                                    elif by == 'a process it calls':
                                        sim.send_object(P['q'], 'go')

                                def g():
                                    yield from sim.gwait(val='before')
                                    _kill(sim.pid, first, 'killed')
                                    ran_on()
                                    yield from sim.gwait(5, val='yielded')

                                async def c():
                                    await sim.wait(val='before')
                                    _kill(sim.pid, first, 'killed')
                                    ran_on()
                                    await sim.wait(5, val='yielded')

                                def called():
                                    yield from sim.gwait()
                                    _kill(P['p'], second, 'other')

                                def resumer():
                                    yield from sim.gwait(1)
                                    try:
                                        sim.send_object(P['p'], 'go')
                                    except ValueError as e:
                                        log.append(('raised', e.args))
                                    if by == 'the process which resumed it':
                                        _kill(P['p'], second, 'other')

                                made.append(g() if style == 'generator' else c())
                                try:
                                    P['p'] = p = sim.schedule(0, made[-1])
                                    for name, other in (('q', called), ('r', resumer)):
                                        made.append(other())
                                        P[name] = sim.schedule(0, made[-1])
                                    signals = _finish_signals(sim, p)
                                    sim.run(2)
                                    if by == 'code outside the run':
                                        _kill(p, second, 'other')
                                    sim.run(10)
                                    value, exc_args = self._kept(first)
                                    if by in ('a process it calls', 'the process which resumed it', 'code outside the run'):
                                        if second == 'finish':
                                            value = 'other'
                                        else:
                                            exc_args = ('other',)
                                    self.assertKept(p, (value, exc_args))
                                    self.assertEqual(len(signals), 1 if by in ('itself', 'a ValueError') else 2)
                                    self.assertEqual(log, [('raised', ('late',))] if by == 'a ValueError' else [])
                                finally:
                                    for schedulable in made:
                                        schedulable.close()

    def test7_agent_state_stays(self):
        ''' A DSAgent whose process is terminated while its generator runs keeps the state of
        that termination, 'finished' or 'failed', with one state change for it: the return
        of the generator, a ValueError raised out of it and its own later finish() / fail()
        change neither the state nor the process. '''
        for style in STYLES:
            for first in KILLS:
                for then in ('returns', 'calls finish()', 'calls fail()', 'raises ValueError'):
                    for tq in QUEUES:
                        with self.subTest(style=style, first=first, then=then, tq=tq.__name__):
                            sim = _sim(tq)
                            changes = []

                            def ran_on(agent):
                                if then == 'calls finish()':
                                    agent._scheduled_process.finish('own')
                                elif then == 'calls fail()':
                                    agent._scheduled_process.fail(KeyError('own'))
                                elif then == 'raises ValueError':
                                    raise ValueError('late')

                            class GeneratorAgent(DSAgent):
                                def process(self):
                                    yield from self.sim.gwait(1, val='before')
                                    _kill(self._scheduled_process, first, 'killed')
                                    ran_on(self)
                                    return 'returned'

                            class CoroutineAgent(DSAgent):
                                async def process(self):
                                    await self.sim.wait(1, val='before')
                                    _kill(self._scheduled_process, first, 'killed')
                                    ran_on(self)
                                    return 'returned'

                            agent = (GeneratorAgent if style == 'generator' else CoroutineAgent)(sim=sim)
                            p = agent._scheduled_process
                            try:
                                agent.tx_changed.add_subscriber(DSCallback(
                                    lambda e: changes.append((e['prev_state'], e['state'])) if e['change_type'] == 'state' else None,
                                    sim=sim), DSPub.Phase.PRE)
                                if then == 'raises ValueError':
                                    with self.assertRaises(ValueError):
                                        sim.run(10)
                                sim.run(10)
                                state = 'finished' if first == 'finish' else 'failed'
                                self.assertEqual(agent.state, state)
                                self.assertEqual(changes, [('scheduled', 'running'), ('running', state)])
                                self.assertKept(p, self._kept(first))
                            finally:
                                p.generator.close()

    def test8_asyncio_task(self):
        ''' An asyncio parity Task terminated while its coroutine runs: its done callback runs
        once and reads the value or exception of that termination, which result() returns
        or raises, and run_until_complete() too. '''
        for how in KILLS:
            for after in ('waits again', 'returns'):
                for until in ('run()', 'run_until_complete()'):
                    for tq in QUEUES:
                        with self.subTest(how=how, after=after, until=until, tq=tq.__name__):
                            sim = DSAsyncSimulation(timequeue=tq)
                            done = []

                            async def c():
                                await sim.sleep(1)
                                _kill(sim.pid, how, 'killed')
                                if after == 'waits again':
                                    await sim.sleep(5)
                                return 'returned'

                            coro = c()
                            try:
                                t = sim.create_task(coro)
                                t.add_done_callback(lambda e: done.append((sim.time, t.value, t.exc)))
                                if until == 'run()':
                                    sim.run(10)
                                    self.assertEqual(done, [(1, t.value, t.exc)])
                                    run = t.result
                                else:
                                    run = lambda: sim.run_until_complete(t)
                                if how == 'finish':
                                    self.assertEqual(run(), 'killed')
                                else:
                                    with self.assertRaises(KeyError):
                                        run()
                                self.assertFalse(t.cancelled())
                            finally:
                                coro.close()

    def test9_put_back_when_the_delivery_ends(self):
        ''' What the generator yields after the kill is value only until the delivery in which
        it ran ends. The process which resumed it with sim.send_object() gets the yielded value
        from the call and reads it as value until it waits, then the value of the kill.
        Resumed outside run(), the process has its value put back when run() goes on. '''
        for style in STYLES:
            for how in KILLS:
                for where in ('in a process', 'outside run()'):
                    for tq in QUEUES:
                        with self.subTest(style=style, how=how, where=where, tq=tq.__name__):
                            sim = _sim(tq)
                            seen, P = [], {}

                            def g():
                                yield from sim.gwait(val='before')
                                _kill(sim.pid, how, 'killed')
                                yield from sim.gwait(5, val='yielded')

                            async def c():
                                await sim.wait(val='before')
                                _kill(sim.pid, how, 'killed')
                                await sim.wait(5, val='yielded')

                            def resumer():
                                yield from sim.gwait(1)
                                seen.append(('resumed', sim.send_object(P['p'], 'go'), P['p'].value))
                                yield from sim.gwait(0)
                                seen.append(('then', P['p'].value))

                            made = [g() if style == 'generator' else c()]
                            try:
                                P['p'] = p = sim.schedule(0, made[0])
                                kept = self._kept(how)
                                if where == 'in a process':
                                    made.append(resumer())
                                    sim.schedule(0, made[-1])
                                    sim.run(10)
                                    self.assertEqual(seen, [('resumed', 'yielded', 'yielded'), ('then', kept[0])])
                                else:
                                    sim.run(1)
                                    self.assertEqual(sim.send_object(p, 'go'), 'yielded')
                                    self.assertEqual(p.value, 'yielded')
                                    sim.run(2)
                                    self.assertEqual(sim.time, 2)
                                self.assertKept(p, kept)
                            finally:
                                for schedulable in made:
                                    schedulable.close()

    def test10_aborted_by_another_process(self):
        ''' Another process aborts the process, and the generator catches the abort and, as
        it handles it, terminates its process - itself, or a process it calls does - so
        while it runs. Then it re-raises the abort, raises another exception, returns or
        waits again: the termination stays, as when an event resumed the generator - its
        value or exception, one finish signal, for a DSAgent its state with one state
        change, for an asyncio Task its result (the Task is not cancelled). abort() - here
        also Task.cancel() - returns to the aborting process: an exception which propagates
        out of the generator after the termination is dropped, abort() neither fails the
        process with it nor raises it. A later abort() of the process does nothing. '''
        for kind in ('DSProcess', 'DSAgent', 'Task'):
            for style in STYLES:
                for how in KILLS:
                    for via in ('itself', 'a process it called'):
                        for then in ('re-raises the abort', 'raises KeyError', 'raises ValueError', 'returns', 'waits again'):
                            for tq in QUEUES:
                                with self.subTest(kind=kind, style=style, how=how, via=via, then=then, tq=tq.__name__):
                                    sim = DSAsyncSimulation(timequeue=tq) if kind == 'Task' else _sim(tq)
                                    log, changes, P, made = [], [], {}, []  # made: the generators / coroutines to close
                                    kill = self._killer(sim, P, how, via, made)

                                    def ran_on():
                                        ''' What the generator does after the kill, in its handler of the abort. '''
                                        if then == 're-raises the abort':
                                            raise
                                        if then == 'raises KeyError':
                                            raise KeyError('late')
                                        if then == 'raises ValueError':
                                            raise ValueError('late')

                                    def g():
                                        try:
                                            yield from sim.gwait(10, val='before')
                                        except DSAbortException:
                                            kill()
                                            ran_on()
                                            if then == 'waits again':
                                                yield from sim.gwait(5, val='yielded')
                                        return 'returned'

                                    async def c():
                                        try:
                                            await sim.wait(10, val='before')
                                        except DSAbortException:
                                            kill()
                                            ran_on()
                                            if then == 'waits again':
                                                await sim.wait(5, val='yielded')
                                        return 'returned'

                                    class GeneratorAgent(DSAgent):
                                        def process(self):
                                            return (yield from g())

                                    class CoroutineAgent(DSAgent):
                                        async def process(self):
                                            return await c()

                                    def aborter():
                                        yield from sim.gwait(1)
                                        log.append(('cancel()', p.cancel()) if kind == 'Task' else ('abort()', p.abort()))
                                        yield from sim.gwait(1)
                                        log.append(('aborter runs on', sim.time))

                                    try:
                                        if kind == 'DSAgent':
                                            agent = (GeneratorAgent if style == 'generator' else CoroutineAgent)(sim=sim)
                                            P['p'] = p = agent._scheduled_process
                                            made.append(p.generator)
                                            agent.tx_changed.add_subscriber(DSCallback(
                                                lambda e: changes.append((e['prev_state'], e['state'])) if e['change_type'] == 'state' else None,
                                                sim=sim), DSPub.Phase.PRE)
                                        else:
                                            made.append(g() if style == 'generator' else c())
                                            P['p'] = p = sim.create_task(made[-1]) if kind == 'Task' else sim.schedule(0, made[-1])
                                        made.append(aborter())
                                        sim.schedule(0, made[-1])
                                        signals = _finish_signals(sim, p)
                                        sim.run(20)
                                        kept = self._kept(how)
                                        self.assertKept(p, kept)
                                        self.assertEqual(signals, [(1, p.value, p.exc)])
                                        self.assertEqual(log, [('cancel()', True) if kind == 'Task' else ('abort()', None), ('aborter runs on', 2)])
                                        if kind == 'DSAgent':
                                            state = 'finished' if how == 'finish' else 'failed'
                                            self.assertEqual(agent.state, state)
                                            self.assertEqual(changes, [('scheduled', 'running'), ('running', state)])
                                        if kind == 'Task':
                                            self.assertFalse(p.cancelled())
                                        p.abort()  # finished: nothing is delivered, nothing changes
                                        sim.run(30)
                                        self.assertKept(p, kept)
                                        self.assertEqual(len(signals), 1)
                                        self.assertEqual(len(changes), 2 if kind == 'DSAgent' else 0)
                                    finally:
                                        for schedulable in made:
                                            schedulable.close()

    def test11_abort_fails_a_live_process_once(self):
        ''' abort() fails a process which it finds waiting once, with the exception which
        propagates out of the generator: the abort itself, uncaught (here re-raised), or an
        exception the generator raises as it handles the abort. sim.send_object() fails the
        process with a ValueError already, as for any delivery, and abort() does not fail it
        again: one fail() call and one finish signal for each exception, and for a DSAgent
        one state change. abort() returns to the aborting process. '''
        for kind in ('DSProcess', 'DSAgent'):
            for style in STYLES:
                for raised in ('the abort', 'a KeyError', 'a ValueError'):
                    for tq in QUEUES:
                        with self.subTest(kind=kind, style=style, raised=raised, tq=tq.__name__):
                            sim = _sim(tq)
                            log, changes, made = [], [], []  # made: the generators / coroutines to close
                            abort = DSAbortException()

                            def handle():
                                ''' The handler of the abort in the generator. '''
                                if raised == 'the abort':
                                    raise
                                raise (KeyError if raised == 'a KeyError' else ValueError)('late')

                            def g():
                                try:
                                    yield from sim.gwait(10, val='before')
                                except DSAbortException:
                                    handle()

                            async def c():
                                try:
                                    await sim.wait(10, val='before')
                                except DSAbortException:
                                    handle()

                            class GeneratorAgent(DSAgent):
                                def process(self):
                                    yield from g()

                            class CoroutineAgent(DSAgent):
                                async def process(self):
                                    await c()

                            def aborter():
                                yield from sim.gwait(1)
                                log.append(('abort()', p.abort(abort)))
                                yield from sim.gwait(1)
                                log.append(('aborter runs on', sim.time))

                            try:
                                if kind == 'DSAgent':
                                    agent = (GeneratorAgent if style == 'generator' else CoroutineAgent)(sim=sim)
                                    p = agent._scheduled_process
                                    made.append(p.generator)
                                    agent.tx_changed.add_subscriber(DSCallback(
                                        lambda e: changes.append((e['prev_state'], e['state'])) if e['change_type'] == 'state' else None,
                                        sim=sim), DSPub.Phase.PRE)
                                else:
                                    made.append(g() if style == 'generator' else c())
                                    p = sim.schedule(0, made[-1])
                                made.append(aborter())
                                sim.schedule(0, made[-1])
                                p.fail = Mock(wraps=p.fail)
                                signals = _finish_signals(sim, p)
                                sim.run(20)
                                if raised == 'the abort':
                                    self.assertIs(p.exc, abort)
                                else:
                                    self.assertIs(type(p.exc), KeyError if raised == 'a KeyError' else ValueError)
                                    self.assertEqual(p.exc.args, ('late',))
                                p.fail.assert_called_once_with(p.exc)
                                self.assertEqual(signals, [(1, 'before', p.exc)])
                                self.assertEqual(log, [('abort()', None), ('aborter runs on', 2)])
                                if kind == 'DSAgent':
                                    self.assertEqual(agent.state, 'failed')
                                    self.assertEqual(changes, [('scheduled', 'running'), ('running', 'failed')])
                            finally:
                                for schedulable in made:
                                    schedulable.close()

    def test12_aborted_by_a_process_it_called(self):
        ''' A process which the generator called synchronously aborts the process. The
        generator runs, so sim.send_object() cannot resume it ("generator / coroutine
        already executing") and fails the process with that ValueError - a termination
        while the generator runs. abort() does not fail it again and returns: one fail()
        call, one finish signal. The generator runs on and changes the process no more. '''
        for style in STYLES:
            for tq in QUEUES:
                with self.subTest(style=style, tq=tq.__name__):
                    sim = _sim(tq)
                    log, P, made = [], {}, []  # made: the generators / coroutines to close

                    def aborter():
                        yield from sim.gwait()  # woken by the call
                        log.append(('abort()', P['p'].abort()))

                    def g():
                        yield from sim.gwait(1, val='before')
                        sim.send_object(P['a'], 'go')
                        log.append(('runs on', sim.pid.finished()))
                        yield from sim.gwait(5, val='yielded')

                    async def c():
                        await sim.wait(1, val='before')
                        sim.send_object(P['a'], 'go')
                        log.append(('runs on', sim.pid.finished()))
                        await sim.wait(5, val='yielded')

                    try:
                        made.append(g() if style == 'generator' else c())
                        P['p'] = p = sim.schedule(0, made[-1])
                        made.append(aborter())
                        P['a'] = sim.schedule(0, made[-1])
                        p.fail = Mock(wraps=p.fail)
                        signals = _finish_signals(sim, p)
                        with patch('dssim.simulation._exiting', True):  # no report of the cyclic signal
                            sim.run(20)
                        self.assertIs(type(p.exc), ValueError)
                        self.assertEqual(str(p.exc), f'{style} already executing')
                        p.fail.assert_called_once_with(p.exc)
                        self.assertEqual(signals, [(1, 'before', p.exc)])
                        self.assertEqual(log, [('abort()', None), ('runs on', True)])
                    finally:
                        for schedulable in made:
                            schedulable.close()

    def test13_abort_of_a_finished_process_delivers_nothing(self):
        ''' abort() of a process which started and is finished delivers nothing, as for a
        finished future, so none of its code runs: the send() of a process which raises
        for an exception delivered once it finished (abort() would fail it with that
        exception) is not called, the process stays as it is and its finish endpoint does
        not signal again - however it finished, also while its generator ran. '''
        delivered = []

        class Raising(DSProcess):
            def send(self, event):
                if self._finished and isinstance(event, Exception):
                    delivered.append(event)
                    raise KeyError('delivered')
                return super().send(event)

        for ended in ('returned', 'finish()', 'fail()', 'abort()', 'killed while it runs'):
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(ended=ended, style=style, tq=tq.__name__):
                        sim = _sim(tq)
                        delivered.clear()

                        def g():
                            yield from sim.gwait(1, val='before')
                            if ended == 'killed while it runs':
                                sim.pid.finish('killed')
                            elif ended != 'returned':
                                yield from sim.gwait(10, val='waits')
                            return 'returned'

                        async def c():
                            await sim.wait(1, val='before')
                            if ended == 'killed while it runs':
                                sim.pid.finish('killed')
                            elif ended != 'returned':
                                await sim.wait(10, val='waits')
                            return 'returned'

                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = Raising(schedulable, sim=sim).schedule(0)
                            signals = _finish_signals(sim, p)
                            sim.run(2)
                            if ended == 'finish()':
                                p.finish('finished')
                            elif ended == 'fail()':
                                p.fail(KeyError('failed'))
                            elif ended == 'abort()':
                                p.abort()
                            self.assertTrue(p.finished())
                            kept = (p.value, p.exc)
                            p.abort()
                            p.abort(ValueError('custom'))
                            sim.run(100)
                            self.assertEqual(delivered, [])
                            self.assertEqual((p.value, p.exc), kept)
                            self.assertEqual(len(signals), 1)
                        finally:
                            schedulable.close()

    def test14_a_base_exception_propagates_out_of_abort(self):
        ''' A BaseException which is not an Exception - here a KeyboardInterrupt which the
        handler of the abort raises - propagates out of abort() to its caller, as out of
        sim.run(): abort() neither fails the process with it nor drops it, and the process
        is left unfinished, with no finish signal. '''
        for style in STYLES:
            for tq in QUEUES:
                with self.subTest(style=style, tq=tq.__name__):
                    sim = _sim(tq)

                    def g():
                        try:
                            yield from sim.gwait(10, val='before')
                        except DSAbortException:
                            raise KeyboardInterrupt('handler')

                    async def c():
                        try:
                            await sim.wait(10, val='before')
                        except DSAbortException:
                            raise KeyboardInterrupt('handler')

                    schedulable = g() if style == 'generator' else c()
                    try:
                        p = sim.schedule(0, schedulable)
                        p.fail = Mock(wraps=p.fail)
                        signals = _finish_signals(sim, p)
                        sim.run(1)
                        with self.assertRaises(KeyboardInterrupt) as cm:
                            p.abort()
                        self.assertEqual(cm.exception.args, ('handler',))
                        sim.run(20)
                        p.fail.assert_not_called()
                        self.assertEqual((p.finished(), p.exc, signals), (False, None, []))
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
