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
Tests for terminating a DSLiteProcess.

What finish(), fail() and abort() leave queued for the process depends on the
state of its generator / coroutine:

- just created, none of its code ran yet (before the start of the process, or
  after the generator refused the first event delivered to it): it is closed, so
  none of its code runs and a coroutine is not reported as never awaited. Its
  start-up entry is removed from its time slot when its own schedule() queued it
  and no event reached the process since. Nothing else is searched;
- ended (it returned or raised, also after abort()), or replaced at an earlier
  termination: nothing is searched;
- waiting at a yield / await (also when other code advanced it), or running:
  everything queued for the process is removed (sim.cleanup()) at every such
  termination, as an event queued before must not resume the generator. Events
  sent later still resume it.

In the first two cases a stand-in takes the place of the generator / coroutine:
the events left queued for the process are delivered to it later and ignored.
started() turns True once an event is delivered to the process, also one its
generator refuses; a termination leaves it as it is.

Returning, raising and the explicit sim.cleanup() are pinned for both process
kinds in test_return_without_cleanup.py and test_stale_entries.py. Every
sim.run() here is bounded, so a purge which went missing fails instead of
hanging.
'''
import inspect
import unittest
from fractions import Fraction
from unittest.mock import Mock, call

from dssim import DSSimulation, LiteLayer2, PubSubLayer2, TQBinTree, TQBisect, DSAbortException
from dssim import DSLiteAgent, DSLiteProcess

QUEUES = (TQBinTree, TQBisect)
STYLES = ('generator', 'coroutine')
KILLS = ('finish', 'fail', 'abort')
# (name, sim.time when schedule() is called, its delay t): the start-up entry is due at
# their sum, e.g. 0.1 + 0.2 == 0.30000000000000004, which is neither 0.3 nor t.
TIMES = (('zero', 1, 0), ('int', 1, 2), ('float', 0.1, 0.2), ('Fraction', Fraction(1, 3), Fraction(1, 3)))


def _sim(layer, tq):
    return DSSimulation(layer2=layer, timequeue=tq)


def _buckets(tq):
    ''' {time: bucket object} of either backend. '''
    if isinstance(tq, TQBinTree):
        return dict(tq._buckets)
    return {t: b for t, b in tq._queue}


def _forbid_cleanup(sim):
    ''' Make every search of the queues for a terminated process fail loudly. '''
    sim.cleanup = Mock(side_effect=AssertionError('sim.cleanup() searched the queues'))
    sim.time_queue.delete_sub = Mock(side_effect=AssertionError('delete_sub() searched the time queue'))
    sim.time_queue.delete_val = Mock(side_effect=AssertionError('delete_val() searched the time queue'))


def _count_cleanups(sim):
    ''' Let sim.cleanup() run, recording its calls. '''
    cleanup = Mock(wraps=sim.cleanup)
    sim.cleanup = cleanup
    return cleanup


def _state(schedulable):
    ''' inspect's state of a generator or a coroutine, without the GEN_ / CORO_ prefix. '''
    if inspect.isgenerator(schedulable):
        return inspect.getgeneratorstate(schedulable)[len('GEN_'):]
    return inspect.getcoroutinestate(schedulable)[len('CORO_'):]


def _kill(process, how):
    if how == 'finish':
        process.finish('finished')
    elif how == 'fail':
        process.fail(KeyError('failed'))
    else:
        process.abort()


def _assert_killed(test, process, how):
    ''' The outcome of _kill(process, how). '''
    test.assertTrue(process.finished())
    if how == 'finish':
        test.assertEqual((process.value, process.exc), ('finished', None))
    else:
        test.assertIsNone(process.value)
        test.assertIsInstance(process.exc, KeyError if how == 'fail' else DSAbortException)


class _Sub:
    ''' A plain subscriber which records the events delivered to it. '''
    def __init__(self):
        self.got = []

    def send(self, event):
        self.got.append(event)
        return event


class _Yield:
    ''' Awaited, it yields `value` to whoever drives the coroutine (as a plain yield does
    in a generator) and returns what is sent in. '''
    def __init__(self, value):
        self.value = value

    def __await__(self):
        return (yield self.value)


# ---------------------------------------------------------------------------
# Terminated before its start
# ---------------------------------------------------------------------------

class TestKillBeforeStart(unittest.TestCase):

    def test1_closed_without_running_any_code(self):
        ''' finish(), fail() and abort() close the generator / coroutine: none of its code
        runs, not even its finally block, and a coroutine closed so is not reported as
        never awaited. The start-up entry goes; the queues are not searched. '''
        for how in KILLS:
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(how=how, style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        ran = []

                        def g():
                            try:
                                ran.append('ran')
                                yield from sim.gwait(1)
                            finally:
                                ran.append('finally')

                        async def c():
                            try:
                                ran.append('ran')
                                await sim.wait(1)
                            finally:
                                ran.append('finally')

                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = sim.process(schedulable).schedule(2)
                            _forbid_cleanup(sim)
                            _kill(p, how)
                            self.assertEqual(_state(schedulable), 'CLOSED')
                            self.assertEqual(ran, [])
                            _assert_killed(self, p, how)
                            self.assertIs(p.started(), False)
                            self.assertEqual(sim.time_queue.event_count(), 0)  # the start-up entry went
                            self.assertEqual(sim.run(100), (0, 0))  # nothing was left to deliver
                        finally:
                            schedulable.close()

    def test2_neither_later_events_nor_schedule_start_it(self):
        ''' What is delivered after the termination reaches the stand-in, so the process
        never starts: a None, and the start-up entry which schedule() queues when it is
        called only after the termination. '''
        for scheduled in (True, False):
            for how in KILLS:
                for style in STYLES:
                    for tq in QUEUES:
                        with self.subTest(scheduled=scheduled, how=how, style=style, tq=tq.__name__):
                            sim = _sim(LiteLayer2, tq)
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
                                if scheduled:
                                    p.schedule(2)
                                _kill(p, how)
                                sim.signal(None, p)
                                sim.schedule_event(1, None, p)
                                p.schedule(3)  # a no-op once scheduled, else it queues a start-up entry at 3
                                # The None at 0 and at 1, and the start-up entry at 3 when the process
                                # was not scheduled before.
                                self.assertEqual(sim.run(100), (1, 2) if scheduled else (3, 3))
                                self.assertEqual(ran, [])
                                self.assertIs(p.started(), False)
                                _assert_killed(self, p, how)
                            finally:
                                schedulable.close()

    def test3_only_its_start_up_entry_goes(self):
        ''' Only the start-up entry goes, from its own time slot: sim.time + t of
        schedule(t), also at a float or a Fraction time; a second schedule() changes
        nothing. The other entries of that slot stay - another process' start-up entry,
        and an entry equal to the removed one which other code queued - and no other slot
        is touched. What is left for the process is delivered to the stand-in. '''
        for kind, now, delay in TIMES:
            for how in KILLS:
                for style in STYLES:
                    for tq in QUEUES:
                        with self.subTest(time=kind, how=how, style=style, tq=tq.__name__):
                            sim = _sim(LiteLayer2, tq)
                            other = _Sub()
                            ran = []

                            def g(name):
                                ran.append((name, sim.time))
                                yield from sim.gwait()

                            async def c(name):
                                ran.append((name, sim.time))
                                await sim.wait()

                            schedulables = [g(n) if style == 'generator' else c(n) for n in ('p', 'q')]
                            try:
                                sim.run(now)  # nothing is queued: only the clock moves
                                p, q = (sim.process(s) for s in schedulables)
                                start, far = now + delay, now + (delay + 1)
                                sim.schedule_event(delay, 'before', p)  # other code, into the same slot
                                p.schedule(delay)
                                q.schedule(delay)
                                sim.schedule_event(delay, 'x', other)
                                sim.schedule_event(delay, None, p)  # equal to p's start-up entry
                                p.schedule(delay + 1)
                                sim.schedule_event(delay + 1, 'far', p)
                                entries = list(_buckets(sim.time_queue)[start])
                                self.assertEqual(entries, [(p, 'before'), (p, None), (q, None), (other, 'x'), (p, None)])
                                far_bucket = _buckets(sim.time_queue)[far]
                                far_entries = list(far_bucket)
                                _forbid_cleanup(sim)
                                _kill(p, how)
                                left = list(_buckets(sim.time_queue)[start])
                                self.assertEqual(left, [(p, 'before'), (q, None), (other, 'x'), (p, None)])
                                for i, j in ((0, 0), (1, 2), (2, 3)):
                                    self.assertIs(left[i], entries[j])
                                self.assertIs(_buckets(sim.time_queue)[far], far_bucket)
                                self.assertEqual(list(far_bucket), far_entries)
                                # At `start` 'before' and the None reach the stand-in, q starts and 'x'
                                # reaches `other`; at `far` 'far' reaches the stand-in.
                                self.assertEqual(sim.run(now + 100), (far, 5))
                                self.assertEqual(ran, [('q', start)])
                                self.assertEqual(other.got, ['x'])
                                self.assertIs(p.started(), False)
                                _assert_killed(self, p, how)
                            finally:
                                for s in schedulables:
                                    s.close()

    def test4_terminated_again(self):
        ''' A process terminated before its start is terminated again without a search:
        finish() sets the value and fail() the exception, while abort() does nothing - a
        terminated process ignores it, as one which started and finished does. '''
        for lname, layer in (('lite', LiteLayer2), ('pubsub', PubSubLayer2)):
            for first in KILLS:
                for second in KILLS:
                    for style in STYLES:
                        for tq in QUEUES:
                            with self.subTest(layer=lname, first=first, second=second, style=style, tq=tq.__name__):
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
                                    if lname == 'lite':
                                        p = sim.process(schedulable).schedule(2)
                                    else:
                                        p = sim.schedule(2, schedulable)
                                    _kill(p, first)
                                    value, exc = p.value, p.exc
                                    _forbid_cleanup(sim)
                                    if second == 'finish':
                                        value = 'again'
                                        p.finish(value)
                                    elif second == 'fail':
                                        exc = KeyError('again')
                                        p.fail(exc)
                                    else:
                                        fail = p.fail = Mock(wraps=p.fail)
                                        p.abort()
                                        fail.assert_not_called()
                                    self.assertEqual(p.value, value)
                                    self.assertIs(p.exc, exc)
                                    sim.run(100)
                                    self.assertEqual(ran, [])
                                    self.assertTrue(p.finished())
                                    self.assertIs(p.started(), False)
                                    self.assertEqual(p.value, value)
                                    self.assertIs(p.exc, exc)
                                finally:
                                    schedulable.close()  # a DSProcess leaves it as it is

    def test5_start_up_entry_queued_by_other_code(self):
        ''' A start-up entry which the process' own schedule() did not queue - the None a
        PubSub sim.schedule() queues for any subscriber, or one of sim.schedule_event() -
        is not looked for: the process terminated before its start is closed all the same,
        and the entry stays queued, delivered later to the stand-in. '''
        for source in ('PubSub sim.schedule()', 'sim.schedule_event()'):
            for how in KILLS:
                for style in STYLES:
                    for tq in QUEUES:
                        with self.subTest(source=source, how=how, style=style, tq=tq.__name__):
                            ran = []

                            def g():
                                ran.append('ran')
                                yield None

                            async def c():
                                ran.append('ran')

                            schedulable = g() if style == 'generator' else c()
                            try:
                                if source == 'PubSub sim.schedule()':
                                    sim = _sim(PubSubLayer2, tq)
                                    p = DSLiteProcess(schedulable, sim=sim)
                                    self.assertIs(sim.schedule(3, p), p)
                                else:
                                    sim = _sim(LiteLayer2, tq)
                                    p = sim.process(schedulable)
                                    sim.schedule_event(3, None, p)
                                _forbid_cleanup(sim)
                                _kill(p, how)
                                self.assertEqual(_state(schedulable), 'CLOSED')
                                self.assertEqual(sim.time_queue.event_count(), 1)
                                self.assertEqual(sim.run(100), (3, 1))  # the start-up entry, to the stand-in
                                self.assertEqual(ran, [])
                                self.assertIs(p.started(), False)
                                _assert_killed(self, p, how)
                            finally:
                                schedulable.close()

    def test6_start_up_entry_due_at_time_zero(self):
        ''' At time 0 - also 0.0 and Fraction(0), which compare equal to False - as at any
        other time: terminated before its start, a process removes the start-up entry its
        own schedule() queued for 0, while the one other code queued for 0 for a process
        not scheduled by its own schedule() is not looked for: it stays queued and reaches
        the stand-in. '''
        for zero in (0, 0.0, Fraction(0)):
            for own in (True, False):
                for how in KILLS:
                    for style in STYLES:
                        for tq in QUEUES:
                            with self.subTest(zero=zero, own=own, how=how, style=style, tq=tq.__name__):
                                sim = _sim(LiteLayer2, tq)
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
                                    if own:
                                        p.schedule(zero)
                                    else:
                                        sim.schedule_event(zero, None, p)
                                    _forbid_cleanup(sim)
                                    _kill(p, how)
                                    self.assertEqual(_state(schedulable), 'CLOSED')
                                    if own:
                                        self.assertEqual(sim.time_queue.event_count(), 0)  # the start-up entry went
                                        self.assertEqual(sim.run(100), (0, 0))
                                    else:
                                        self.assertEqual(sim.time_queue.event_count(), 1)
                                        self.assertEqual(sim.run(100), (0, 1))  # the entry, to the stand-in
                                    self.assertEqual(ran, [])
                                    self.assertIs(p.started(), False)
                                    _assert_killed(self, p, how)
                                finally:
                                    schedulable.close()


# ---------------------------------------------------------------------------
# Terminated after its generator refused the first event
# ---------------------------------------------------------------------------

class TestKillAfterARefusedFirstEvent(unittest.TestCase):

    def test1_closed_without_a_search(self):
        ''' A value other than None delivered before the start-up entry makes the process
        started, but its just-created generator / coroutine refuses it (TypeError out of
        run()) and stays just created. A termination then closes it and puts the stand-in
        in place without a search; abort() fails the process at once, as its exception
        would be refused as well. started() stays True. The start-up entry, which the
        process no longer looks for, and the event other code queued are delivered to the
        stand-in. '''
        for how in KILLS:
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(how=how, style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        ran = []

                        def g():
                            ran.append(sim.time)
                            yield from sim.gwait(10)

                        async def c():
                            ran.append(sim.time)
                            await sim.wait(10)

                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = sim.process(schedulable).schedule(3)
                            sim.signal('early', p)
                            with self.assertRaisesRegex(TypeError, "can't send non-None value to a just-started"):
                                sim.run(1)
                            self.assertIs(p.started(), True)
                            self.assertEqual(_state(schedulable), 'CREATED')
                            sim.schedule_event(5, 'pending', p)
                            _forbid_cleanup(sim)
                            _kill(p, how)
                            _assert_killed(self, p, how)  # abort(): at once, not when its exception is delivered
                            self.assertEqual(_state(schedulable), 'CLOSED')
                            self.assertEqual(sim.time_queue.event_count(), 2)
                            # After 'early' at 0, the start-up entry at 3 and 'pending' at 5 reach the
                            # stand-in: no TypeError.
                            self.assertEqual(sim.run(100), (5, 3))
                            self.assertEqual(ran, [])
                            self.assertIs(p.started(), True)
                            _assert_killed(self, p, how)
                        finally:
                            schedulable.close()


# ---------------------------------------------------------------------------
# The start-up entry and started()
# ---------------------------------------------------------------------------

class TestStartUp(unittest.TestCase):

    def test1_started_once_the_start_up_entry_is_delivered(self):
        ''' schedule(t) queues the start-up entry for sim.time + t, also for t = 0, a float
        and a Fraction; a second schedule() queues nothing. started() is False until the
        entry is delivered and True from then on, also once the process returned. '''
        for kind, now, delay in TIMES:
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(time=kind, style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        log = []

                        def g():
                            log.append(sim.time)
                            yield from sim.gwait(1)
                            return 'done'

                        async def c():
                            log.append(sim.time)
                            await sim.wait(1)
                            return 'done'

                        schedulable = g() if style == 'generator' else c()
                        try:
                            sim.run(now)  # nothing is queued: only the clock moves
                            p = sim.process(schedulable)
                            self.assertIs(p.started(), False)
                            p.schedule(delay)
                            p.schedule(delay + 5)
                            self.assertEqual(sim.time_queue.event_count(), 1)
                            self.assertEqual(sim.time_queue.get_first_time(), now + delay)
                            self.assertIs(p.started(), False)
                            sim.run(now + delay)  # `until` is not reached: the entry stays queued
                            self.assertEqual(log, [])
                            self.assertIs(p.started(), False)
                            sim.run(now + delay + 0.5)
                            self.assertEqual(log, [now + delay])
                            self.assertIs(p.started(), True)
                            sim.run(now + 100)  # it returns at now + delay + 1
                            self.assertEqual(p.value, 'done')
                            self.assertIs(p.started(), True)
                        finally:
                            schedulable.close()

    def test2_started_before_its_schedule_stays_started(self):
        ''' A process which an event started before its schedule() - sent directly, or
        delivered by the simulation - stays started when schedule() queues its start-up
        entry. Its generator waits, so a termination removes everything queued for the
        process, the start-up entry with it. '''
        for how in ('direct send', 'event'):
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(how=how, style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        log = []

                        def g():
                            log.append(('start', sim.time))
                            ev = yield 'started'  # a plain yield: a direct send() has no pid
                            log.append(('resumed', ev))

                        async def c():
                            log.append(('start', sim.time))
                            ev = await _Yield('started')
                            log.append(('resumed', ev))

                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = sim.process(schedulable)
                            if how == 'direct send':
                                self.assertEqual(p.send(None), 'started')
                            else:
                                sim.signal(None, p)
                                self.assertEqual(sim.run(1), (0, 1))  # the None at 0 starts it
                            self.assertIs(p.started(), True)
                            p.schedule(2)
                            self.assertIs(p.started(), True)
                            self.assertEqual(sim.time_queue.event_count(), 1)  # the start-up entry
                            cleanup = _count_cleanups(sim)
                            p.fail(KeyError('k'))
                            cleanup.assert_called_once_with(p)
                            self.assertEqual(sim.time_queue.event_count(), 0)
                            num_events = sim.num_events
                            sim.run(100)
                            self.assertEqual(sim.num_events, num_events)  # nothing was left to deliver
                            self.assertEqual(log, [('start', 0)])
                            self.assertEqual(p.value, 'started')
                        finally:
                            schedulable.close()


# ---------------------------------------------------------------------------
# Terminated while the generator waits or runs: searched every time
# ---------------------------------------------------------------------------

class TestKillWhileWaitingOrRunning(unittest.TestCase):

    def test1_every_kill_by_another_process_searches(self):
        ''' Each termination while the generator waits removes what is queued for the
        process, also a second one (a DSProcess searches at the first one only). An event
        sent afterwards still resumes the generator; its return is no search. '''
        for first, second in (('finish', 'fail'), ('fail', 'finish')):
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(first=first, style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        log, P = [], {}

                        def g():
                            ev = yield from sim.gwait(1000)
                            log.append(('woke', sim.time, ev))
                            return 'returned'

                        async def c():
                            ev = await sim.wait(1000)
                            log.append(('woke', sim.time, ev))
                            return 'returned'

                        def note():
                            log.append(('killed', sim.time, sim.time_queue.event_count(), P['cleanup'].call_count))

                        def killer():
                            yield from sim.gwait(5)
                            _kill(P['p'], first)  # 'queued before' and the timeout at 1000 go
                            note()
                            sim.schedule_event(3, 'between', P['p'])
                            yield from sim.gwait(1)
                            _kill(P['p'], second)  # 'between' goes
                            note()
                            yield from sim.gwait(4)
                            sim.signal('poke', P['p'])

                        schedulable = g() if style == 'generator' else c()
                        try:
                            P['p'] = sim.process(schedulable).schedule(0)
                            sim.schedule(0, killer())
                            sim.schedule_event(7, 'queued before', P['p'])
                            P['cleanup'] = _count_cleanups(sim)
                            # The two start-ups at 0, the killer's timeouts at 5, 6 and 10, 'poke' at 10.
                            self.assertEqual(sim.run(100), (10, 6))
                            self.assertEqual(log, [('killed', 5, 0, 1), ('killed', 6, 0, 2), ('woke', 10, 'poke')])
                            self.assertEqual(P['cleanup'].call_args_list, [call(P['p']), call(P['p'])])
                            self.assertEqual(P['p'].value, 'returned')
                            self.assertIsInstance(P['p'].exc, KeyError)
                        finally:
                            schedulable.close()

    def test2_every_kill_by_itself_while_running_searches(self):
        ''' A process which terminates itself while its generator runs removes what is
        queued for it, each time (a DSProcess does not search then). What it queues
        afterwards, here the timeout of its next wait, resumes it; its return is no
        search. '''
        for first, second in (('finish', 'fail'), ('fail', 'finish')):
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(first=first, style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        log, P = [], {}

                        def note():
                            log.append(('killed itself', sim.time, sim.time_queue.event_count(), P['cleanup'].call_count))

                        def g():
                            yield from sim.gwait(2)
                            _kill(P['p'], first)  # 'queued before' goes
                            note()
                            sim.schedule_event(1, 'between', P['p'])
                            _kill(P['p'], second)  # 'between' goes
                            note()
                            ev = yield from sim.gwait(3)
                            log.append(('resumed', sim.time, ev))
                            return 'end'

                        async def c():
                            await sim.wait(2)
                            _kill(P['p'], first)
                            note()
                            sim.schedule_event(1, 'between', P['p'])
                            _kill(P['p'], second)
                            note()
                            ev = await sim.wait(3)
                            log.append(('resumed', sim.time, ev))
                            return 'end'

                        schedulable = g() if style == 'generator' else c()
                        try:
                            P['p'] = sim.process(schedulable).schedule(0)
                            sim.schedule_event(4, 'queued before', P['p'])
                            P['cleanup'] = _count_cleanups(sim)
                            # The start-up at 0, the timeouts at 2 and 5.
                            self.assertEqual(sim.run(100), (5, 3))
                            self.assertEqual(log, [('killed itself', 2, 0, 1), ('killed itself', 2, 0, 2),
                                                   ('resumed', 5, None)])
                            self.assertEqual(P['cleanup'].call_args_list, [call(P['p']), call(P['p'])])
                            self.assertEqual(P['p'].value, 'end')
                        finally:
                            schedulable.close()

    def test3_advanced_by_other_code_before_its_start(self):
        ''' A generator / coroutine which other code advanced, not through the process,
        waits at a yield / await: terminated before the process' start-up, the process is
        searched for, and the generator is not closed. Its finally block runs only when
        its owner closes it. '''
        for how in KILLS:
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(how=how, style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        log = []

                        def g():
                            try:
                                log.append('ran')
                                ev = yield 'advanced'
                                log.append(('resumed', ev))
                            finally:
                                log.append('finally')

                        async def c():
                            try:
                                log.append('ran')
                                ev = await _Yield('advanced')
                                log.append(('resumed', ev))
                            finally:
                                log.append('finally')

                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = sim.process(schedulable).schedule(3)
                            sim.schedule_event(5, 'pending', p)
                            self.assertEqual(schedulable.send(None), 'advanced')
                            cleanup = _count_cleanups(sim)
                            _kill(p, how)
                            cleanup.assert_called_once_with(p)
                            self.assertEqual(sim.time_queue.event_count(), 0)  # the start-up entry and 'pending' went
                            self.assertEqual(_state(schedulable), 'SUSPENDED')
                            self.assertIs(p.started(), False)
                            _assert_killed(self, p, how)
                            self.assertEqual(sim.run(100), (0, 0))  # nothing resumes it
                            self.assertEqual(log, ['ran'])
                            schedulable.close()  # its owner closes it
                            self.assertEqual(log, ['ran', 'finally'])
                        finally:
                            schedulable.close()

    def test4_return_after_a_kill_while_waiting(self):
        ''' Terminated while it waited (a search), then resumed by an event sent later, the
        process returns: that termination is no search, and the stand-in keeps the return
        value against the events left for the process. '''
        for style in STYLES:
            for tq in QUEUES:
                with self.subTest(style=style, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)

                    def g():
                        yield from sim.gwait(1000)
                        return 'returned'

                    async def c():
                        await sim.wait(1000)
                        return 'returned'

                    schedulable = g() if style == 'generator' else c()
                    try:
                        p = sim.process(schedulable).schedule(0)
                        self.assertEqual(sim.run(1), (0, 1))  # the start-up at 0
                        cleanup = _count_cleanups(sim)
                        p.finish('killed')
                        cleanup.assert_called_once_with(p)
                        sim.signal('poke', p)
                        sim.schedule_event(5, 'left', p)  # at 6
                        _forbid_cleanup(sim)
                        # 'poke' at 1 (it returns), 'left' at 6 to the stand-in.
                        self.assertEqual(sim.run(100), (6, 3))
                        self.assertEqual((p.value, p.exc, p.started(), p.finished()), ('returned', None, True, True))
                    finally:
                        schedulable.close()


# ---------------------------------------------------------------------------
# abort() while the generator waits
# ---------------------------------------------------------------------------

def _agent_process(sim, helper, catch):
    ''' The process of a DSLiteAgent which waits in `helper`: gwait(), wait(), gpop() of
    an empty queue or genter() into a full one. The exception of abort() propagates out of
    the helper, which does not abort the process again; the process returns 'aborted' if
    `catch`. '''
    queue = sim.queue(capacity=1)
    if helper == 'genter':
        queue.put_nowait('full')  # genter() waits for a slot

    class Agent(DSLiteAgent):
        if helper == 'wait':
            async def process(self):
                try:
                    await self.wait(10)
                except DSAbortException:
                    if not catch:
                        raise
                    return 'aborted'
        else:
            def process(self):
                try:
                    if helper == 'gwait':
                        yield from self.gwait(10)
                    elif helper == 'gpop':
                        yield from self.gpop(queue)
                    else:
                        yield from self.genter(queue, 'item')
                except DSAbortException:
                    if not catch:
                        raise
                    return 'aborted'

    return Agent(sim=sim).scheduled_process


class TestAbortWhileWaiting(unittest.TestCase):

    def test1_uncaught_abort_is_no_termination_yet(self):
        ''' The exception of abort() propagated out of the process and out of run() without
        a fail(): the process is not finished. The next event finishes an ended generator
        with None, without a search, and the later one reaches the stand-in. An ended
        coroutine raises RuntimeError for every later event, as a raw coroutine which
        raised does. '''
        for style in STYLES:
            for tq in QUEUES:
                with self.subTest(style=style, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)

                    def g():
                        yield from sim.gwait(10)

                    async def c():
                        await sim.wait(10)

                    schedulable = g() if style == 'generator' else c()
                    try:
                        p = sim.process(schedulable).schedule(0)
                        self.assertEqual(sim.run(1), (0, 1))
                        sim.schedule_event(5, 'pending', p)  # at 6
                        sim.schedule_event(7, 'later', p)  # at 8
                        _forbid_cleanup(sim)
                        p.abort()
                        with self.assertRaises(DSAbortException):
                            sim.run(100)  # the exception at 1
                        self.assertEqual(_state(schedulable), 'CLOSED')
                        self.assertFalse(p.finished())
                        self.assertIsNone(p.exc)
                        if style == 'generator':
                            # 'pending' at 6 finishes it, 'later' at 8 reaches the stand-in.
                            self.assertEqual(sim.run(100), (8, 4))
                            self.assertEqual((p.value, p.exc, p.finished()), (None, None, True))
                        else:
                            for t in (6, 8):
                                with self.assertRaisesRegex(RuntimeError, 'cannot reuse already awaited coroutine'):
                                    sim.run(100)
                                self.assertEqual(sim.time, t)
                                self.assertFalse(p.finished())
                    finally:
                        schedulable.close()

    def test2_caught_through_a_lite_agent_helper(self):
        ''' The exception propagates out of a DSLiteAgent helper, which signals no second
        one; the process catches it and returns. No search: the event other code queued is
        delivered to the stand-in. '''
        for helper in ('gwait', 'wait', 'gpop', 'genter'):
            for tq in QUEUES:
                with self.subTest(helper=helper, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    p = _agent_process(sim, helper, catch=True)
                    schedulable = p._schedulable
                    try:
                        self.assertEqual(sim.run(1), (0, 1))  # the start-up at 0
                        sim.schedule_event(5, 'pending', p)  # at 6
                        _forbid_cleanup(sim)
                        p.abort()
                        # At 1 the exception (it returns), 'pending' at 6.
                        self.assertEqual(sim.run(100), (6, 3))
                        self.assertEqual((p.value, p.exc, p.started(), p.finished()), ('aborted', None, True, True))
                        sim.signal('late', p)
                        self.assertEqual(sim.run(200), (100, 4))  # 'late' at 100, to the stand-in
                        self.assertEqual(p.value, 'aborted')
                    finally:
                        schedulable.close()

    def test3_uncaught_through_a_lite_agent_helper(self):
        ''' The exception propagates out of run(), as from a bare process (test1): the helper
        leaves no second exception queued. The next event finishes an ended generator with
        None without a search, while an ended coroutine raises RuntimeError for it. '''
        for helper in ('gwait', 'wait'):
            for tq in QUEUES:
                with self.subTest(helper=helper, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    p = _agent_process(sim, helper, catch=False)
                    schedulable = p._schedulable
                    try:
                        self.assertEqual(sim.run(1), (0, 1))  # the start-up at 0
                        sim.schedule_event(5, 'pending', p)  # at 6
                        _forbid_cleanup(sim)
                        p.abort()
                        with self.assertRaises(DSAbortException):
                            sim.run(100)  # the exception at 1
                        self.assertFalse(p.finished())
                        if helper == 'gwait':
                            # 'pending' at 6 finishes it.
                            self.assertEqual(sim.run(100), (6, 3))
                            self.assertEqual((p.value, p.exc, p.finished()), (None, None, True))
                        else:
                            with self.assertRaisesRegex(RuntimeError, 'cannot reuse already awaited coroutine'):
                                sim.run(100)
                            self.assertEqual(sim.time, 6)  # 'pending': nothing else was left for it at 1
                            self.assertFalse(p.finished())
                    finally:
                        schedulable.close()


# ---------------------------------------------------------------------------
# abort() of a terminated process
# ---------------------------------------------------------------------------

class TestAbortOfATerminatedProcess(unittest.TestCase):

    def test1_its_generator_is_not_resumed(self):
        ''' abort() of a DSLiteProcess terminated while its generator waits - finish() or
        fail() called by other code - or runs - it finished itself - does nothing: nothing
        is queued for the process, its generator is not resumed (its handler does not run
        and run() raises nothing), and value and exc stay. '''
        for how in ('finish', 'fail', 'finished itself'):
            for style in STYLES:
                for tq in QUEUES:
                    with self.subTest(how=how, style=style, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        log = []

                        def g():
                            if how == 'finished itself':
                                sim.pid.finish('itself')
                            try:
                                yield from sim.gwait(10)
                            except DSAbortException:
                                log.append(('caught', sim.time))
                                return 'caught'
                            log.append(('woke', sim.time))

                        async def c():
                            if how == 'finished itself':
                                sim.pid.finish('itself')
                            try:
                                await sim.wait(10)
                            except DSAbortException:
                                log.append(('caught', sim.time))
                                return 'caught'
                            log.append(('woke', sim.time))

                        schedulable = g() if style == 'generator' else c()
                        try:
                            p = sim.process(schedulable).schedule(0)
                            sim.run(1)
                            if how == 'finish':
                                p.finish('finished')
                            elif how == 'fail':
                                p.fail(KeyError('failed'))
                            self.assertTrue(p.finished())
                            kept = (p.value, p.exc)
                            p.abort()
                            p.abort(KeyError('custom'))
                            self.assertEqual(len(sim.now_queue), 0)
                            sim.run(5)  # before the timeout of the wait (due at 10)
                            self.assertEqual(log, [])
                            self.assertEqual((p.value, p.exc), kept)
                        finally:
                            schedulable.close()

    def test2_a_returned_process_gets_no_event(self):
        ''' abort() of a DSLiteProcess which returned queues nothing for the stand-in. '''
        for style in STYLES:
            for tq in QUEUES:
                with self.subTest(style=style, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)

                    def g():
                        if False:
                            yield
                        return 'ret'

                    async def c():
                        return 'ret'

                    schedulable = g() if style == 'generator' else c()
                    p = sim.process(schedulable).schedule(0)
                    sim.run(1)
                    self.assertEqual((p.finished(), p.value), (True, 'ret'))
                    n = sim.num_events
                    p.abort()
                    self.assertEqual(len(sim.now_queue), 0)
                    sim.run(5)
                    self.assertEqual(sim.num_events, n)
                    self.assertEqual((p.value, p.exc), ('ret', None))


if __name__ == '__main__':
    unittest.main()
