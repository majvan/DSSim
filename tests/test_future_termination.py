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
Tests for a finished DSFuture, which ignores what is delivered to it.

finish() and fail() of a DSFuture do not search the queues, so what is still
queued for it is delivered later (see test_return_without_cleanup.py). Once
finished - also with None (finished() compares no value), also by fail() - the
future ignores every delivery, while an explicit finish() or fail() still sets a
new value or exception and signals the finish endpoint again.

DSFuture.send() is left as it is (the TrackEvent wrapper, hot path) and calls
finish(), which tells a delivery from an explicit call. A call is a delivery when
sim.pid is the future (the run loop, sim.send_object(), a publisher of a future
which is not direct-send), whatever subclass or wrapper of send() or finish() it
passes through, or when DSFuture.send() calls finish() itself (a direct call of
send(), a direct-send publisher, another simulation); fail() goes by sim.pid
only. Any other call is explicit: one by other code, also by a caller without a
Python frame, and a direct call of send() which reaches finish() through a
subclass's send() or an overridden or wrapped finish(). abort() of a finished
future returns at once.

A circuit or a filter handles every event delivered to it in its own send(), and
its finish() and fail() write whenever called; its finished() is its signaled
state.
'''
import _thread
import functools
import gc
import inspect
import sys
import unittest
import weakref
from unittest import mock

from dssim import DSSimulation, LiteLayer2, PubSubLayer2, TQBinTree, TQBisect, DSAbortException, DSFuture, DSPub
from dssim.pubsub import DSTrackableEvent
from dssim.pubsub.pubsub import TrackEvent
from dssim.pubsub.parity.asyncio import DSAsyncSimulation, InvalidStateError

QUEUES = (TQBinTree, TQBisect)
LAYERS = (('pubsub', PubSubLayer2), ('lite', LiteLayer2))


def _sim(layer, tq):
    return DSSimulation(layer2=layer, timequeue=tq)


def _endpoint_log(sim, fut):
    ''' Record (time, value, type name of exc) of `fut` each time its finish endpoint
    signals. The callback is direct-send: the endpoint calls it as it delivers. '''
    log = []
    (ep,) = fut.get_eps()
    ep.add_subscriber(sim.callback(lambda e: log.append((sim.time, fut.value, type(fut.exc).__name__))),
                      DSPub.Phase.PRE)
    return log


def _close(*schedulables):
    ''' Close the generators / coroutines a test made, also when a check failed before
    they ran to the end: no "coroutine was never awaited" warning. '''
    for schedulable in schedulables:
        schedulable.close()


class _DirectSend(DSFuture):
    ''' A publisher delivers to it by calling its send() directly, not through
    sim.send_object(); abort() calls its send() directly too. '''
    supports_direct_send = True


class _SendOverride(DSFuture):
    ''' Overrides send() and calls super().send(). '''
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen = []

    def send(self, event):
        self.seen.append(event)
        return super().send(event)


class _SendCallsFinish(DSFuture):
    ''' Overrides send() and calls finish() itself. '''
    def send(self, event):
        self.finish(event)
        return event


class _FinishOverride(DSFuture):
    ''' Overrides finish() and calls super().finish(). '''
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen = []

    def finish(self, value):
        self.seen.append(value)
        return super().finish(value)


class _FailOnException(DSFuture):
    ''' Its send() fails it with an exception delivered to it. '''
    def send(self, event):
        if isinstance(event, Exception):
            return self.fail(event)
        return super().send(event)


class _RaisesValueError(DSFuture):
    ''' Its send() raises ValueError, with which sim.send_object() fails it. '''
    def send(self, event):
        raise ValueError(event)


class _Tapped(DSFuture):
    ''' Publishes each delivery to its tap first: a DSCallback subscribed to the tap is
    direct-send, so it runs inside the future's own delivery. '''
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tap = DSPub(sim=self.sim)

    def send(self, event):
        self.tap.send(event)
        return super().send(event)


class _Uncomparable:
    ''' Stands in for a numpy array: comparing it raises (an array compares elementwise,
    and the truth value of the result is ambiguous). '''
    def __eq__(self, other):
        raise ValueError('The truth value of an array with more than one element is ambiguous')

    __hash__ = object.__hash__


# ---------------------------------------------------------------------------
# A None result finishes a future
# ---------------------------------------------------------------------------

class TestNoneResult(unittest.TestCase):

    def test1_waits_on_it_return_at_once(self):
        ''' A future finished with None is finished: its gwait(), wait(), check_and_gwait(),
        check_and_wait() and await - and sim.wait() with it as the condition - return at
        once; its finish endpoint signals once. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                log = _endpoint_log(sim, fut)
                fut.finish(None)
                self.assertTrue(fut.finished())
                got = []

                def g():
                    got.append(('gwait', sim.time, (yield from fut.gwait(5)) is fut))
                    got.append(('check_and_gwait', sim.time, (yield from fut.check_and_gwait(5)) is fut))

                async def c():
                    got.append(('wait', sim.time, (await fut.wait(5)) is fut))
                    got.append(('check_and_wait', sim.time, (await fut.check_and_wait(5)) is fut))
                    got.append(('sim.wait', sim.time, (await sim.wait(5, cond=fut)) is fut))
                    got.append(('await', sim.time, await fut))

                procs = g(), c()
                try:
                    for p in procs:
                        sim.schedule(1, p)
                    sim.run(100)
                finally:
                    _close(*procs)
                self.assertEqual(got, [('gwait', 1, True), ('check_and_gwait', 1, True), ('wait', 1, True),
                                       ('check_and_wait', 1, True), ('sim.wait', 1, True), ('await', 1, None)])
                self.assertIsNone(fut.value)
                self.assertEqual(log, [(0, None, 'NoneType')])

    def test2_asyncio_set_result_none(self):
        ''' The asyncio parity Future finished by set_result(None) is done: result() is
        None, a second set_result() / set_exception() raises InvalidStateError, cancel()
        does nothing, the event queued before is ignored and each done callback runs once. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                fut = sim.create_future()
                calls = []
                fut.add_done_callback(lambda f: calls.append(('first', sim.time, f is fut, f.result())))
                fut.add_done_callback(lambda f: calls.append(('second', sim.time, f is fut, f.result())))
                sim.schedule_event(2, 'queued before', fut)
                fut.set_result(None)
                self.assertTrue(fut.done())
                self.assertIsNone(fut.result())
                self.assertIsNone(fut.exception())
                with self.assertRaises(InvalidStateError):
                    fut.set_result('again')
                with self.assertRaises(InvalidStateError):
                    fut.set_exception(KeyError('k'))
                self.assertFalse(fut.cancel())
                self.assertFalse(fut.cancelled())
                sim.run(100)
                self.assertEqual(sorted(calls), [('first', 0, True, None), ('second', 0, True, None)])
                self.assertTrue(fut.done())
                self.assertIsNone(fut.result())

    def test3_filter_on_a_future_finished_with_none(self):
        ''' A filter whose condition is a future reads its finished(): the future finished
        with None signals it, with None as the value. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                flt = sim.filter(fut)
                log = []

                def waiter():
                    ev = yield from flt.gwait(5)
                    log.append(('woken', sim.time, ev, flt.finished()))

                def finisher():
                    yield from sim.gwait(1)
                    fut.finish(None)

                procs = waiter(), finisher()
                try:
                    for p in procs:
                        sim.schedule(0, p)
                    sim.run(100)
                finally:
                    _close(*procs)
                self.assertEqual(log, [('woken', 1, None, True)])  # not its timeout at 5


# ---------------------------------------------------------------------------
# A finished future ignores deliveries, whichever route they take
# ---------------------------------------------------------------------------

class TestDeliveriesAreIgnored(unittest.TestCase):

    def test1_send_object_and_direct_send(self):
        ''' sim.send_object() (sim.pid is the future) and a direct call of send() (finish()
        is called by DSFuture.send() itself) deliver: ignored. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                log = _endpoint_log(sim, fut)
                fut.finish('v')
                sim.send_object(fut, 'by send_object')
                self.assertEqual(fut.value, 'v')
                fut.send('by a direct send')
                self.assertEqual(fut.value, 'v')
                sim.run(100)
                self.assertEqual(log, [(0, 'v', 'NoneType')])

    def test2_publisher_sends_directly(self):
        ''' A DSPub / DSLitePub calls send() of a direct-send subscriber itself, without
        sim.send_object(): ignored, in both layers. '''
        for lname, layer in LAYERS:
            for tq in QUEUES:
                with self.subTest(layer=lname, tq=tq.__name__):
                    sim = _sim(layer, tq)
                    pub = sim.publisher()
                    fut = _DirectSend(sim=sim)
                    log = _endpoint_log(sim, fut)
                    if lname == 'pubsub':
                        pub.add_subscriber(fut, DSPub.Phase.PRE)
                    else:
                        pub.add_subscriber(fut)
                    fut.finish('v')
                    sim.signal('published', pub)
                    sim.schedule_event(1, 'published later', pub)
                    sim.run(100)
                    self.assertEqual(fut.value, 'v')
                    self.assertEqual(log, [(0, 'v', 'NoneType')])

    def test3_another_simulation_delivers(self):
        ''' A delivery by another simulation - its send_object() or its run loop - is
        ignored: sim.pid of the future's own simulation is not the future then, but
        finish() is called by DSFuture.send(). '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim, other = _sim(PubSubLayer2, tq), _sim(PubSubLayer2, tq)
                fut = sim.future()
                log = _endpoint_log(sim, fut)
                fut.finish('v')
                other.send_object(fut, 'sent by another simulation')
                other.schedule_event(1, 'queued in another simulation', fut)
                self.assertEqual(other.run(100), (1, 1))
                sim.run(100)
                self.assertEqual(fut.value, 'v')
                self.assertEqual(log, [(0, 'v', 'NoneType')])

    def test4_abort_does_nothing(self):
        ''' abort() of a finished or failed future - also one finished with None, and also
        a direct-send one - leaves it as it is, and its endpoint does not signal again. '''
        for cls in (DSFuture, _DirectSend):
            for state in ('finished', 'finished with None', 'failed'):
                for tq in QUEUES:
                    with self.subTest(cls=cls.__name__, state=state, tq=tq.__name__):
                        sim = _sim(PubSubLayer2, tq)
                        fut = cls(sim=sim)
                        log = _endpoint_log(sim, fut)
                        if state == 'failed':
                            fut.fail(KeyError('k'))
                        else:
                            fut.finish('v' if state == 'finished' else None)
                        expected = (fut.value, fut.exc)
                        fut.abort()
                        fut.abort(ValueError('custom'))
                        sim.run(100)
                        self.assertIs(fut.value, expected[0])
                        self.assertIs(fut.exc, expected[1])
                        self.assertTrue(fut.finished())
                        self.assertEqual(len(log), 1)  # from the finish() / fail()

    def test5_abort_of_a_pending_future(self):
        ''' abort() of a future which has not finished still finishes it: its value is the
        exception. '''
        for cls in (DSFuture, _DirectSend):
            for tq in QUEUES:
                with self.subTest(cls=cls.__name__, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    fut = cls(sim=sim)
                    log = _endpoint_log(sim, fut)
                    fut.abort()
                    self.assertTrue(fut.finished())
                    self.assertIsInstance(fut.value, DSAbortException)
                    sim.run(100)
                    self.assertEqual(len(log), 1)

    def test6_abort_of_a_finished_future_returns_at_once(self):
        ''' abort() of a finished future delivers nothing, so none of its code runs: also a
        subclass whose send() raises (abort() would fail it with that exception), or a
        direct-send one whose finish() is overridden (abort() would call its send()
        directly, which counts as explicit), stays as it is. '''
        class Raising(DSFuture):
            def send(self, event):
                raise KeyError(event)

        class DirectSendMetered(_DirectSend):
            def finish(self, value):
                return super().finish(value)

        for cls in (Raising, DirectSendMetered):
            for tq in QUEUES:
                with self.subTest(cls=cls.__name__, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    fut = cls(sim=sim)
                    log = _endpoint_log(sim, fut)
                    fut.finish('v')
                    fut.abort()
                    sim.run(100)
                    self.assertEqual((fut.value, fut.exc), ('v', None))
                    self.assertEqual(log, [(0, 'v', 'NoneType')])

    def test7_abort_ended_by_stop_iteration(self):
        ''' abort() of a pending future whose send() raises StopIteration - as one which
        runs a generator does when the generator returns - finishes it with the value of
        the StopIteration, not with the StopIteration: for a direct-send future, to whose
        send() abort() delivers itself, as for one sim.send_object() delivers to. '''
        class Returning(DSFuture):
            def send(self, event):
                raise StopIteration('returned')

        class DirectReturning(_DirectSend):
            def send(self, event):
                raise StopIteration('returned')

        for cls in (Returning, DirectReturning):
            for tq in QUEUES:
                with self.subTest(cls=cls.__name__, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    fut = cls(sim=sim)
                    log = _endpoint_log(sim, fut)
                    fut.abort()
                    sim.run(100)
                    self.assertEqual((fut.value, fut.exc), ('returned', None))
                    self.assertEqual(log, [(0, 'returned', 'NoneType')])


# ---------------------------------------------------------------------------
# DSFuture.send() is left as it is
# ---------------------------------------------------------------------------

class TestSend(unittest.TestCase):

    def test1_signature_of_the_track_event_wrapper(self):
        ''' DSFuture.send() is the TrackEvent wrapper and nothing more (hot path): no
        functools.wraps, so its signature stays the wrapper's, (self, event, *args, **kwargs),
        as before. '''
        P = inspect.Parameter
        sig = inspect.signature(DSFuture.send)
        self.assertEqual([(p.name, p.kind) for p in sig.parameters.values()],
                         [('self', P.POSITIONAL_OR_KEYWORD), ('event', P.POSITIONAL_OR_KEYWORD),
                          ('args', P.VAR_POSITIONAL), ('kwargs', P.VAR_KEYWORD)])
        wrapper = TrackEvent(lambda self, event: event)
        self.assertIs(DSFuture.send.__code__, wrapper.__code__)
        self.assertEqual(sig, inspect.signature(wrapper))
        self.assertFalse(hasattr(DSFuture.send, '__wrapped__'))

    def test2_finished_future_still_consumes(self):
        ''' A finished future subscribed in a CONSUME tier still consumes what is published
        to it (its send() returns the event): the consumer behind it gets nothing. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                pub = sim.publisher()
                fut = sim.future()
                fut.finish('v')
                behind = []
                pub.add_subscriber(fut, DSPub.Phase.CONSUME)
                pub.add_subscriber(sim.callback(behind.append), DSPub.Phase.CONSUME)
                pub.signal('published')
                sim.run(100)
                self.assertEqual(behind, [])

    def test3_trackable_event_lists_the_future(self):
        ''' A DSTrackableEvent left queued for a finished future lists it when delivered:
        send() runs as ever, only finish() ignores the delivery. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                event = DSTrackableEvent('left')
                sim.schedule_event(2, event, fut)
                fut.finish('v')
                sim.run(100)
                self.assertEqual(event.publishers, [fut])
                self.assertEqual(fut.value, 'v')


# ---------------------------------------------------------------------------
# Subclasses and wrappers of send() and finish()
# ---------------------------------------------------------------------------

class TestSubclassesAndWrappers(unittest.TestCase):

    # The deliveries after the first one are sent once it finished the future: a cleanup
    # by finish(), as DSSim did before, would not have removed them either.

    def test1_subclass_overriding_send_is_guarded(self):
        ''' The override sees every delivery; super().send() ignores those after the first,
        also when send() is called directly. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = _SendOverride(sim=sim)
                log = _endpoint_log(sim, fut)
                sim.signal('first', fut)
                sim.run(1)
                sim.signal('second', fut)
                sim.run(2)
                fut.send('direct')
                sim.run(3)
                self.assertEqual(fut.seen, ['first', 'second', 'direct'])
                self.assertEqual(fut.value, 'first')
                self.assertEqual(log, [(0, 'first', 'NoneType')])

    def test2_subclass_send_calling_finish(self):
        ''' A subclass's send() which calls finish() itself: a delivery by the simulation is
        ignored (sim.pid is the future), a direct call of send() counts as explicit and
        writes, as documented. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = _SendCallsFinish(sim=sim)
                log = _endpoint_log(sim, fut)
                sim.signal('first', fut)
                sim.run(1)
                sim.signal('second', fut)
                sim.run(2)
                self.assertEqual(fut.value, 'first')
                fut.send('direct')
                self.assertEqual(fut.value, 'direct')
                sim.run(3)
                self.assertEqual(log, [(0, 'first', 'NoneType'), (2, 'direct', 'NoneType')])

    def test3_subclass_overriding_finish_is_called_for_every_delivery(self):
        ''' The override is called for every delivery, but super().finish() ignores those
        the simulation makes after the first (sim.pid is the future). A direct call of
        send() reaches super().finish() through the override: it counts as explicit and
        writes, as documented. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = _FinishOverride(sim=sim)
                log = _endpoint_log(sim, fut)
                sim.signal('first', fut)
                sim.run(1)
                sim.signal('second', fut)
                sim.run(2)
                self.assertEqual(fut.value, 'first')
                fut.send('direct')
                sim.run(3)
                self.assertEqual(fut.seen, ['first', 'second', 'direct'])
                self.assertEqual(fut.value, 'direct')
                self.assertEqual(log, [(0, 'first', 'NoneType'), (2, 'direct', 'NoneType')])

    def test4_subclass_overriding_finish_keeps_the_reply(self):
        ''' The deadline which raced the reply stays queued; delivered to a future whose
        finish() is overridden (e.g. to meter it), it is ignored: the reply stands. '''
        class Metered(DSFuture):
            def finish(self, value):
                return super().finish(value)

        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = Metered(sim=sim)
                log = _endpoint_log(sim, fut)
                sim.schedule_event(10, 'TIMEOUT', fut)
                sim.schedule_event(3, 'reply', fut)
                sim.run()
                self.assertEqual(fut.value, 'reply')
                self.assertEqual(log, [(3, 'reply', 'NoneType')])

    def test5_finish_wrapped_at_class_level(self):
        ''' DSFuture.finish wrapped for every future - by a functools.wraps decorator, or by
        mock.patch.object(autospec=True) - is called for every delivery; those the
        simulation makes after the first are still ignored (sim.pid is the future), and
        abort() of the finished future does not reach it. A direct call of send() reaches
        the original finish() through the wrapper: it counts as explicit and writes, as
        documented. '''
        original = DSFuture.finish
        decorated = []

        @functools.wraps(original)
        def metered(self, value):
            decorated.append(value)
            return original(self, value)

        wrappings = (
            ('functools.wraps', lambda: mock.patch.object(DSFuture, 'finish', metered)),
            ('autospec', lambda: mock.patch.object(DSFuture, 'finish', autospec=True, side_effect=original)),
        )
        for how, wrap in wrappings:
            for tq in QUEUES:
                with self.subTest(how=how, tq=tq.__name__):
                    decorated.clear()
                    with wrap() as wrapper:
                        sim = _sim(PubSubLayer2, tq)
                        fut = sim.future()
                        log = _endpoint_log(sim, fut)
                        sim.signal('first', fut)
                        sim.run(1)
                        sim.signal('second', fut)
                        sim.run(2)
                        fut.abort()  # returns at once: the future finished
                        sim.run(3)
                        self.assertEqual(fut.value, 'first')
                        self.assertEqual(log, [(0, 'first', 'NoneType')])
                        fut.send('direct')
                        sim.run(4)
                        self.assertEqual(fut.value, 'direct')
                        self.assertEqual(log, [(0, 'first', 'NoneType'), (3, 'direct', 'NoneType')])
                        if how == 'autospec':
                            self.assertTrue(all(c.args[0] is fut for c in wrapper.call_args_list))
                            calls = [c.args[1] for c in wrapper.call_args_list]
                        else:
                            calls = list(decorated)
                    self.assertIs(DSFuture.finish, original)  # unwrapped again
                    self.assertEqual(calls, ['first', 'second', 'direct'])


# ---------------------------------------------------------------------------
# Explicit calls and calls inside the future's own delivery
# ---------------------------------------------------------------------------

class TestExplicitCalls(unittest.TestCase):

    def test1_finish_inside_the_futures_own_delivery_is_ignored(self):
        ''' A DSCallback which runs inside a delivery to the finished future (sim.pid is
        the future) calls finish(): taken for that delivery, it is ignored like the
        delivery itself. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = _Tapped(sim=sim)
                log = _endpoint_log(sim, fut)
                ran = []

                def correcting(event):
                    if event == 'correct':
                        ran.append(sim.pid is fut)
                        fut.finish('corrected')

                fut.tap.add_subscriber(sim.callback(correcting), DSPub.Phase.PRE)
                fut.finish('first')
                sim.schedule_event(1, 'correct', fut)
                sim.schedule_event(2, 'other', fut)
                sim.run(100)
                self.assertEqual(ran, [True])
                self.assertEqual(fut.value, 'first')
                self.assertEqual(log, [(0, 'first', 'NoneType')])

    def test2_fail_inside_the_futures_own_delivery_is_ignored(self):
        ''' fail() reached in a delivery to a finished future - a subclass's send() fails it
        with the exception delivered, or sim.send_object() fails it with the ValueError its
        send() raised - is ignored: sim.pid is the future. fail() by other code still sets
        the exception and signals the endpoint again. '''
        for tq in QUEUES:
            with self.subTest(route='send() calls fail()', tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = _FailOnException(sim=sim)
                log = _endpoint_log(sim, fut)
                fut.finish('v')
                sim.schedule_event(1, KeyError('delivered'), fut)
                sim.run(100)
                fut.abort()  # returns at once: the future finished
                self.assertEqual((fut.value, fut.exc), ('v', None))
                explicit = KeyError('explicit')
                fut.fail(explicit)
                self.assertIs(fut.exc, explicit)
                sim.schedule_event(1, KeyError('delivered after'), fut)
                sim.run(200)
                self.assertIs(fut.exc, explicit)
                self.assertEqual(log, [(0, 'v', 'NoneType'), (100, 'v', 'KeyError')])
            with self.subTest(route='send() raises ValueError', tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = _RaisesValueError(sim=sim)
                log = _endpoint_log(sim, fut)
                fut.finish('v')
                sim.run(1)
                with self.assertRaises(ValueError):
                    sim.send_object(fut, 'delivered')  # the ValueError still propagates
                self.assertEqual((fut.value, fut.exc), ('v', None))
                explicit = KeyError('explicit')
                fut.fail(explicit)
                self.assertIs(fut.exc, explicit)
                sim.run(100)
                self.assertEqual(log, [(0, 'v', 'NoneType'), (1, 'v', 'KeyError')])

    def test2b_fail_inside_the_own_delivery_of_a_pending_future(self):
        ''' fail() reached in a delivery to a future which has not finished fails it, as
        before: only a finished future ignores it, though sim.pid is the future either way.
        The routes of test2: its send() fails it with the exception the run loop or abort()
        delivers, or sim.send_object() fails it with the ValueError its send() raised. '''
        for route in ('the run loop', 'abort()', 'sim.send_object()'):
            for tq in QUEUES:
                with self.subTest(route=route, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    if route == 'sim.send_object()':
                        fut = _RaisesValueError(sim=sim)
                        log = _endpoint_log(sim, fut)
                        with self.assertRaises(ValueError) as raised:
                            sim.send_object(fut, 'delivered')  # the ValueError still propagates
                        exc, at = raised.exception, 0
                    else:
                        fut = _FailOnException(sim=sim)
                        log = _endpoint_log(sim, fut)
                        if route == 'abort()':
                            fut.abort()  # delivers its exception through sim.send_object()
                            exc, at = fut.exc, 0
                            self.assertIsInstance(exc, DSAbortException)
                        else:
                            exc, at = KeyError('delivered'), 1
                            sim.schedule_event(1, exc, fut)
                    sim.run(100)
                    self.assertTrue(fut.finished())
                    self.assertIs(fut.exc, exc)
                    self.assertIsNone(fut.value)
                    self.assertEqual(log, [(at, None, type(exc).__name__)])

    def test3_finish_by_a_caller_without_a_python_frame(self):
        ''' finish() of a finished future called directly by C code - here the bootstrap of
        a thread - has no caller frame: no error (no "call stack is not deep enough"), and
        the call counts as explicit. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                log = _endpoint_log(sim, fut)
                fut.finish('first')
                sim.run(1)
                returned = _thread.allocate_lock()
                returned.acquire()
                errors = []
                (ep,) = fut.get_eps()
                signal = ep.signal

                def signal_and_release(event):  # signaling the endpoint is the last thing finish() does
                    signal(event)
                    returned.release()

                def unraisable(info):  # what the thread's function raised
                    errors.append(info.exc_value)
                    returned.release()

                ep.signal = signal_and_release
                with mock.patch.object(sys, 'unraisablehook', unraisable):
                    _thread.start_new_thread(fut.finish, ('x',))
                    self.assertTrue(returned.acquire(timeout=10), 'finish() returned without signaling')
                self.assertEqual(errors, [])
                self.assertEqual(fut.value, 'x')
                sim.run(2)
                self.assertEqual(log, [(0, 'first', 'NoneType'), (1, 'x', 'NoneType')])


# ---------------------------------------------------------------------------
# A value which cannot be compared
# ---------------------------------------------------------------------------

class TestUncomparableValue(unittest.TestCase):

    def test1_value_is_never_compared(self):
        ''' A future finished with a value which cannot be compared (e.g. a numpy array):
        neither the delivery which follows nor abort(), finished(), gwait() and wait()
        compare it. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                value = _Uncomparable()
                log = []
                sim.schedule_event(2, 'queued before', fut)

                def waiting():  # waits before the finish: the finish signal wakes it
                    ev = yield from fut.gwait(10)
                    log.append(('woken', sim.time, ev is fut))

                def finisher():
                    yield from sim.gwait(1)
                    fut.finish(value)

                def late():  # comes after the finish: returns at once
                    yield from sim.gwait(3)
                    ev = yield from fut.gwait(10)
                    log.append(('gwait', sim.time, ev is fut))
                    ev = yield from sim.gwait(10, cond=fut)
                    log.append(('sim.gwait', sim.time, ev is fut))

                async def late_coroutine():
                    await sim.wait(3)
                    ev = await fut.wait(10)
                    log.append(('wait', sim.time, ev is fut))

                procs = waiting(), finisher(), late(), late_coroutine()
                try:
                    for p in procs:
                        sim.schedule(0, p)
                    sim.run(100)
                finally:
                    _close(*procs)
                self.assertCountEqual(log, [('woken', 1, True), ('gwait', 3, True), ('sim.gwait', 3, True),
                                            ('wait', 3, True)])
                fut.abort()
                self.assertIs(fut.value, value)
                self.assertIsNone(fut.exc)
                self.assertTrue(fut.finished())


# ---------------------------------------------------------------------------
# References: finishing drops the condition, an event left queued keeps the future
# ---------------------------------------------------------------------------

class TestReferences(unittest.TestCase):

    def setUp(self):
        self._gc_enabled = gc.isenabled()
        gc.disable()

    def tearDown(self):
        if self._gc_enabled:
            gc.enable()

    @staticmethod
    def _makers():
        for kind in ('DSFuture', 'asyncio Future'):
            for how in ('finish', 'fail'):
                for tq in QUEUES:
                    if kind == 'DSFuture':
                        sim = _sim(PubSubLayer2, tq)
                        make = sim.future
                    else:
                        sim = DSAsyncSimulation(timequeue=tq)
                        make = sim.create_future
                    yield kind, how, tq, sim, make

    def test1_freed_by_reference_counting(self):
        ''' finish() / fail() drop the future's condition, which references the future: with
        nothing queued for it, a finished future is freed as soon as nothing references it,
        without the cyclic garbage collector. '''
        for kind, how, tq, sim, make in self._makers():
            with self.subTest(kind=kind, how=how, tq=tq.__name__):
                fut = make()
                ref = weakref.ref(fut)
                fut.finish('v') if how == 'finish' else fut.fail(KeyError('k'))
                sim.run(100)  # delivers the finish signal, which references the future
                del fut
                self.assertIsNone(ref())

    def test2_event_left_queued_keeps_it_until_delivered(self):
        ''' An event left queued for a finished future keeps it referenced until it is
        delivered; ignored, it leaves nothing behind. '''
        for kind, how, tq, sim, make in self._makers():
            with self.subTest(kind=kind, how=how, tq=tq.__name__):
                fut = make()
                ref = weakref.ref(fut)
                sim.schedule_event(5, 'left', fut)
                fut.finish('v') if how == 'finish' else fut.fail(KeyError('k'))
                sim.run(2)
                del fut
                self.assertIsNotNone(ref())
                self.assertEqual(sim.time_queue.event_count(), 1)  # 'left'
                sim.run(100)
                self.assertIsNone(ref())


# ---------------------------------------------------------------------------
# Circuits and filters handle every delivery, and their finish() / fail() write
# ---------------------------------------------------------------------------

class TestCircuitsAndFilters(unittest.TestCase):

    def test1_circuit_finished_while_its_notify_is_queued_fires_later(self):
        ''' An explicit finish() of a circuit whose deferred re-evaluation is queued leaves
        that entry queued: delivered, it clears the pending state, so the circuit fires when
        a filter matches later. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                pub = sim.publisher()
                fa = sim.filter(lambda e: e == 'a', eps=[pub])
                fb = sim.filter(lambda e: e == 'b', eps=[pub])
                c = fa | fb
                log = []

                def waiter():
                    ev = yield from c.gwait(10)
                    log.append(('woken', sim.time, ev))

                def driver():
                    sim.send_object(pub, 'noise')  # no filter matches; the circuit's re-evaluation is queued
                    c.finish('forced')
                    yield from sim.gwait(1)
                    pub.signal('a')

                procs = waiter(), driver()
                try:
                    for p in procs:
                        sim.schedule(0, p)
                    sim.run(100)
                finally:
                    _close(*procs)
                self.assertEqual(log, [('woken', 1, {fa: 'a'})])  # not its timeout at 10
                self.assertTrue(c.finished())

    def test2_circuit_evaluates_deliveries_after_finish(self):
        ''' A circuit evaluates what is delivered to it also after an explicit finish(); its
        finished() is its signaled state. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fa = sim.filter(lambda e: e == 'a')
                fb = sim.filter(lambda e: e == 'b')
                c = fa | fb
                c.finish('forced')
                self.assertFalse(c.finished())
                sim.signal('a', c)
                sim.run(100)
                self.assertTrue(c.finished())
                self.assertEqual(c.value, {fa: 'a'})

    def test3_filter_fail_leaves_a_queued_event_which_it_evaluates(self):
        ''' DSFilter.fail() does not search the queues: the filter evaluates the event left
        queued for it, matches, latches and signals its endpoint. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                flt = sim.filter(lambda e: e == 'hit')
                log = []
                (ep,) = flt.get_eps()
                ep.add_subscriber(sim.callback(lambda e: log.append((sim.time, flt.finished(), flt.value))),
                                  DSPub.Phase.PRE)
                sim.schedule_event(2, 'hit', flt)
                flt.fail(KeyError('k'))
                sim.run(100)
                self.assertEqual(log, [(0, False, None), (2, True, 'hit')])
                self.assertTrue(flt.finished())
                self.assertEqual(flt.value, 'hit')

    def test4_fail_in_its_own_delivery_writes_every_time(self):
        ''' A filter or a circuit is not done for good once it failed (its finished() is its
        signaled state): fail() reached in its own delivery - sim.send_object() fails it with
        the ValueError its condition raised - sets the exception and signals the endpoint
        each time, also after an earlier fail(). '''
        def bad(event):
            raise ValueError(event)

        for kind in ('filter', 'circuit'):
            for tq in QUEUES:
                with self.subTest(kind=kind, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    flt = sim.filter(bad)
                    target = flt if kind == 'filter' else flt | sim.filter(lambda e: False)
                    signaled = []
                    (ep,) = target.get_eps()
                    ep.add_subscriber(sim.callback(lambda e: signaled.append(str(target.exc))),
                                      DSPub.Phase.PRE)
                    for n in (1, 2):
                        with self.assertRaises(ValueError):  # the ValueError still propagates
                            sim.send_object(target, f'bad event #{n}')
                        self.assertEqual(str(target.exc), f'bad event #{n}')
                        sim.run(100 * n)
                    self.assertEqual(signaled, ['bad event #1', 'bad event #2'])

    def test5_circuit_finish_in_its_own_delivery_writes_every_time(self):
        ''' The same for the finish() a circuit inherits from DSFuture: reached in its own
        delivery - sim.send_object() finishes it with the value of the StopIteration its
        condition raised - it sets the value and signals the endpoint each time. '''
        def stop(event):
            raise StopIteration(event)

        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                c = sim.filter(stop) | sim.filter(lambda e: False)
                signaled = []
                (ep,) = c.get_eps()
                ep.add_subscriber(sim.callback(lambda e: signaled.append(c.value)), DSPub.Phase.PRE)
                for n in (1, 2):
                    sim.send_object(c, f'#{n}')
                    self.assertEqual(c.value, f'#{n}')
                    sim.run(100 * n)
                self.assertEqual(signaled, ['#1', '#2'])

    def test6_abort_of_a_failed_filter_or_circuit_delivers(self):
        ''' abort() of a filter or a circuit which failed before still delivers its
        exception, which the filter or the circuit evaluates: here it matches. '''
        aborted = lambda e: isinstance(e, DSAbortException)
        for kind in ('filter', 'circuit'):
            for tq in QUEUES:
                with self.subTest(kind=kind, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    flt = sim.filter(aborted)
                    target = flt if kind == 'filter' else flt | sim.filter(lambda e: False)
                    target.fail(KeyError('k'))
                    self.assertFalse(target.finished())
                    target.abort()
                    sim.run(100)
                    self.assertTrue(target.finished())
                    value = target.value if kind == 'filter' else target.value[flt]
                    self.assertIsInstance(value, DSAbortException)


if __name__ == '__main__':
    unittest.main()
