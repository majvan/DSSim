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
Tests for the asyncio parity shim against the semantics of asyncio.

Future.cancel() fails the future with CancelledError, as asyncio cancels a future:
it is done and cancelled, result() and exception() raise the CancelledError, each
done callback runs once with the future and every coroutine awaiting it gets the
CancelledError raised. Task.cancel() raises the CancelledError inside the task's
coroutine (abort()). The CancelledError keeps the message given to cancel() as
asyncio's does. remove_done_callback() removes every registration of a callback and
returns how many it removed; of a done future it removes none and returns 0.
call_later() and call_at() call callback(*args) once, when the delay has passed - a
negative delay or a passed time in the current time step. await of a task gives the
result of its coroutine, or raises the exception the task failed with. gather() runs
each coroutine as a Task and returns the results in the order given; the first
exception - CancelledError of a cancelled awaitable - is raised to the awaiter at once,
or with return_exceptions=True returned in the list. run_until_complete() raises
RuntimeError when no event is left to run before the future is done.
'''
import itertools
import unittest

from dssim import TQBinTree, TQBisect
from dssim.base import DSComponentSingleton
from dssim.pubsub.parity.asyncio import DSAsyncSimulation, CancelledError, InvalidStateError
from dssim.pubsub.parity.asyncio import Task, current_task, gather

QUEUES = (TQBinTree, TQBisect)


def _close(*coroutines):
    ''' Close the coroutines a test made, also when a check failed before they ran to
    the end: no "coroutine was never awaited" warning. '''
    for coro in coroutines:
        coro.close()


def _running_loop(test, tq):
    ''' A new simulation which the module-level functions (gather(), current_task()) use
    until the test ends: get_running_loop() returns DSComponentSingleton.sim_singleton,
    the first simulation created. '''
    previous = DSComponentSingleton.sim_singleton
    sim = DSAsyncSimulation(timequeue=tq)
    DSComponentSingleton.sim_singleton = sim
    test.addCleanup(setattr, DSComponentSingleton, 'sim_singleton', previous)
    return sim


def _bound_runs(sim, limit=100):
    ''' Fail instead of looping forever: an AssertionError once run_until_complete()
    called sim.run() more than `limit` times. '''
    run, calls = sim.run, itertools.count(1)

    def bounded(*args, **kwargs):
        if next(calls) > limit:
            raise AssertionError(f'sim.run() called more than {limit} times')
        return run(*args, **kwargs)

    sim.run = bounded


# ---------------------------------------------------------------------------
# Future.cancel()
# ---------------------------------------------------------------------------

class TestFutureCancel(unittest.TestCase):

    def test1_cancel_a_pending_future(self):
        ''' cancel() of a pending future returns True. The future is done and cancelled,
        result() and exception() raise CancelledError - right away and after the run -
        and so does run_until_complete() of the future. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                fut = sim.create_future()
                self.assertTrue(fut.cancel())
                for _ in range(2):
                    self.assertTrue(fut.done())
                    self.assertTrue(fut.cancelled())
                    with self.assertRaises(CancelledError):
                        fut.result()
                    with self.assertRaises(CancelledError):
                        fut.exception()
                    sim.run(10)

                pending = sim.create_future()

                async def canceller():
                    await sim.sleep(1)
                    pending.cancel()

                coro = canceller()
                try:
                    sim.create_task(coro)
                    with self.assertRaises(CancelledError):
                        sim.run_until_complete(pending)
                finally:
                    _close(coro)
                self.assertEqual(sim.time, 11)

    def test2_done_callbacks_run_once_with_the_future(self):
        ''' Each done callback runs once, with the future, which is cancelled by then;
        an event queued for the future before is delivered later and ignored. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                fut = sim.create_future()
                calls = []
                fut.add_done_callback(lambda f: calls.append(('first', sim.time, f is fut, f.cancelled())))
                fut.add_done_callback(lambda f: calls.append(('second', sim.time, f is fut, f.cancelled())))
                sim.schedule_event(2, 'queued before', fut)
                sim.run(1)
                fut.cancel()
                sim.run(10)
                self.assertEqual(sorted(calls), [('first', 1, True, True), ('second', 1, True, True)])
                self.assertTrue(fut.cancelled())

    def test3_awaiting_coroutines_get_cancelled_error(self):
        ''' Every coroutine awaiting the future gets the CancelledError raised at its
        await, also one which awaits it after the cancel(). '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                fut = sim.create_future()
                got = []

                async def waiter(i):
                    try:
                        value = await fut
                    except CancelledError:
                        got.append((i, sim.time, 'raised'))
                    else:
                        got.append((i, sim.time, 'returned', value))

                coros = [waiter(0), waiter(1), waiter(2)]
                try:
                    sim.create_task(coros[0])
                    sim.create_task(coros[1])
                    sim.run(1)
                    fut.cancel()
                    sim.run(2)
                    sim.create_task(coros[2])
                    sim.run(10)
                finally:
                    _close(*coros)
                self.assertEqual(sorted(got), [(0, 1, 'raised'), (1, 1, 'raised'), (2, 2, 'raised')])

    def test4_a_cancelled_future_stays_cancelled(self):
        ''' A second cancel() returns False, and set_result() and set_exception() raise
        InvalidStateError: the future stays cancelled. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                fut = sim.create_future()
                self.assertTrue(fut.cancel())
                self.assertFalse(fut.cancel())
                with self.assertRaises(InvalidStateError):
                    fut.set_result('value')
                with self.assertRaises(InvalidStateError):
                    fut.set_exception(KeyError('k'))
                sim.run(10)
                self.assertTrue(fut.cancelled())
                with self.assertRaises(CancelledError):
                    fut.result()
                with self.assertRaises(CancelledError):
                    fut.exception()


# ---------------------------------------------------------------------------
# The message of cancel()
# ---------------------------------------------------------------------------

class TestCancelMessage(unittest.TestCase):

    def test1_future_keeps_the_message(self):
        ''' The CancelledError of cancel(msg) carries msg as asyncio's does - in its args
        and str() - from result(), exception() and an await; that of cancel() without a
        message has no args. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                fut, plain = sim.create_future(), sim.create_future()
                got = []

                async def waiter(f):
                    try:
                        await f
                    except CancelledError as e:
                        got.append((f is fut, e.args, str(e)))

                coros = [waiter(fut), waiter(plain)]
                try:
                    for coro in coros:
                        sim.create_task(coro)
                    sim.run(1)
                    fut.cancel('the message')
                    plain.cancel()
                    sim.run(10)
                finally:
                    _close(*coros)
                self.assertEqual(sorted(got), [(False, (), ''), (True, ('the message',), 'the message')])
                for method in (fut.result, fut.exception):
                    with self.assertRaises(CancelledError) as cm:
                        method()
                    self.assertEqual((cm.exception.args, str(cm.exception)), (('the message',), 'the message'))

    def test2_task_cancel(self):
        ''' Task.cancel(msg) raises the CancelledError, carrying msg, inside the task's
        coroutine. A task which lets it propagate is cancelled: result() and exception()
        raise CancelledError, and a coroutine awaiting the task gets it raised with msg.
        A task which catches it and returns is not cancelled: result() is its return
        value. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                seen = []

                async def propagates():
                    try:
                        await sim.sleep(10)
                    except CancelledError as e:
                        seen.append(('propagates', e.args))
                        raise

                async def catches():
                    try:
                        await sim.sleep(10)
                    except CancelledError as e:
                        seen.append(('catches', e.args))
                    return 'caught'

                async def awaits(task):
                    try:
                        await task
                    except CancelledError as e:
                        seen.append(('awaiter', e.args))

                coros = [propagates(), catches()]
                try:
                    t1, t2 = [sim.create_task(coro) for coro in coros]
                    coros.append(awaits(t1))
                    sim.create_task(coros[-1])
                    sim.run(1)
                    self.assertTrue(t1.cancel('stop'))
                    self.assertTrue(t2.cancel('stop'))
                    sim.run(20)
                finally:
                    _close(*coros)
                self.assertEqual(sorted(seen), [('awaiter', ('stop',)), ('catches', ('stop',)),
                                                ('propagates', ('stop',))])
                self.assertTrue(t1.cancelled())
                with self.assertRaises(CancelledError):
                    t1.result()
                with self.assertRaises(CancelledError):
                    t1.exception()
                self.assertFalse(t2.cancelled())
                self.assertEqual(t2.result(), 'caught')
                self.assertFalse(t1.cancel())
                self.assertFalse(t2.cancel())


# ---------------------------------------------------------------------------
# remove_done_callback()
# ---------------------------------------------------------------------------

class TestRemoveDoneCallback(unittest.TestCase):

    def test1_removes_every_registration(self):
        ''' remove_done_callback() removes every registration of the callback and returns
        how many it removed, 0 when there is none: the other callbacks run, and a
        coroutine awaiting the future or task is still woken. '''
        for kind in ('Future', 'Task'):
            for tq in QUEUES:
                with self.subTest(kind=kind, tq=tq.__name__):
                    sim = DSAsyncSimulation(timequeue=tq)
                    calls = []

                    async def finishes():
                        await sim.sleep(1)

                    async def waiter(aw):
                        await aw
                        calls.append(('woken', sim.time))

                    coros = [finishes()] if kind == 'Task' else []
                    try:
                        aw = sim.create_task(coros[0]) if kind == 'Task' else sim.create_future()
                        coros.append(waiter(aw))
                        sim.create_task(coros[-1])
                        removed = lambda f: calls.append(('removed', sim.time))
                        aw.add_done_callback(removed)
                        aw.add_done_callback(lambda f: calls.append(('kept', sim.time, f is aw)))
                        aw.add_done_callback(removed)
                        self.assertEqual(aw.remove_done_callback(removed), 2)
                        self.assertEqual(aw.remove_done_callback(removed), 0)
                        sim.run(1)
                        if kind == 'Future':
                            aw.set_result('v')
                        sim.run(10)
                    finally:
                        _close(*coros)
                    self.assertEqual(sorted(calls), [('kept', 1, True), ('woken', 1)])

    def test2_equal_callbacks(self):
        ''' Callbacks compare equal as in asyncio: a bound method, a new object at each
        access, is removed; so is a DSCallback given to add_done_callback() itself. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                fut = sim.create_future()
                calls = []

                class Owner:
                    def done(self, f):
                        calls.append('bound method')

                owner = Owner()
                dscallback = sim.callback(lambda f: calls.append('DSCallback'))
                fut.add_done_callback(owner.done)
                fut.add_done_callback(dscallback)
                fut.add_done_callback(lambda f: calls.append('kept'))
                self.assertEqual(fut.remove_done_callback(owner.done), 1)
                self.assertEqual(fut.remove_done_callback(dscallback), 1)
                fut.set_result('v')
                sim.run(10)
                self.assertEqual(calls, ['kept'])

    def test3_a_done_future_removes_none(self):
        ''' remove_done_callback() of a future or task which is done returns 0, as asyncio's:
        its callbacks are due already, and each runs once, with the future. '''
        for kind in ('Future', 'Task'):
            for tq in QUEUES:
                with self.subTest(kind=kind, tq=tq.__name__):
                    sim = DSAsyncSimulation(timequeue=tq)
                    calls = []

                    async def sleeper():
                        await sim.sleep(10)

                    coros = [sleeper()] if kind == 'Task' else []
                    try:
                        aw = sim.create_task(coros[0]) if kind == 'Task' else sim.create_future()
                        callback = lambda f: calls.append((sim.time, f is aw))
                        aw.add_done_callback(callback)
                        sim.run(1)
                        if kind == 'Future':
                            aw.set_result('v')
                        else:
                            aw.cancel()
                        self.assertTrue(aw.done())
                        self.assertEqual(aw.remove_done_callback(callback), 0)
                        sim.run(10)
                        self.assertEqual(aw.remove_done_callback(callback), 0)
                    finally:
                        _close(*coros)
                    self.assertEqual(calls, [(1, True)])


# ---------------------------------------------------------------------------
# call_later() and call_at()
# ---------------------------------------------------------------------------

class TestCallLater(unittest.TestCase):

    def test1_call_later(self):
        ''' call_later(delay, callback, *args) calls callback(*args) once, when the delay
        has passed - not at the call. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                calls = []
                sim.run(1)
                sim.call_later(2, lambda *args: calls.append((sim.time, args)), 'a', 'b')
                sim.call_later(3, lambda: calls.append((sim.time, 'no args')))
                self.assertEqual(calls, [])
                sim.run(10)
                self.assertEqual(calls, [(3, ('a', 'b')), (4, 'no args')])

    def test2_call_at(self):
        ''' call_at(when, callback, *args) calls callback(*args) once, at the absolute time
        when; a time which has passed calls it in the current time step. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                calls = []
                sim.run(1)
                sim.call_at(4, lambda *args: calls.append((sim.time, args)), 'at 4')
                sim.call_at(0.5, lambda *args: calls.append((sim.time, args)), 'passed')
                self.assertEqual(calls, [])
                sim.run(10)
                self.assertEqual(calls, [(1, ('passed',)), (4, ('at 4',))])

    def test3_negative_delay(self):
        ''' call_later() with a negative delay calls the callback in the current time step,
        as call_at() of a time which has passed: the time does not go back. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = DSAsyncSimulation(timequeue=tq)
                calls = []
                sim.run(5)
                sim.call_later(-2, lambda *args: calls.append((sim.time, args)), 'negative')
                sim.call_later(0, lambda *args: calls.append((sim.time, args)), 'zero')
                sim.run(10)
                self.assertEqual(calls, [(5, ('negative',)), (5, ('zero',))])


# ---------------------------------------------------------------------------
# await of a task
# ---------------------------------------------------------------------------

class TestAwaitTask(unittest.TestCase):

    def test1_await_gives_the_outcome(self):
        ''' await of a task gives what await of a Future gives: the result of the task's
        coroutine, or the exception the task failed with raised - CancelledError when it
        was cancelled - while the task runs and once it is done. '''
        for outcome in ('returns', 'fails', 'cancelled'):
            for tq in QUEUES:
                with self.subTest(outcome=outcome, tq=tq.__name__):
                    sim = DSAsyncSimulation(timequeue=tq)
                    got = []

                    async def child():
                        await sim.sleep(2)
                        return 'r'

                    async def awaiter(task):
                        for _ in range(2):  # while the task runs, then once it is done
                            try:
                                value = await task
                            except (KeyError, CancelledError) as e:
                                got.append(('raised', sim.time, type(e), e.args))
                            else:
                                got.append(('returned', sim.time, value))

                    coros = [child()]
                    try:
                        task = sim.create_task(coros[0])
                        coros.append(awaiter(task))
                        sim.create_task(coros[-1])
                        sim.run(1)
                        if outcome == 'fails':
                            task.abort(KeyError('k'))
                        elif outcome == 'cancelled':
                            task.cancel('m')
                        sim.run(10)
                    finally:
                        _close(*coros)
                    expected = {'returns': ('returned', 2, 'r'),
                                'fails': ('raised', 1, KeyError, ('k',)),
                                'cancelled': ('raised', 1, CancelledError, ('m',))}[outcome]
                    self.assertEqual(got, [expected, expected])


# ---------------------------------------------------------------------------
# gather()
# ---------------------------------------------------------------------------

class TestGather(unittest.TestCase):

    def test1_results_in_the_order_given(self):
        ''' gather() runs each coroutine as a Task, as ensure_future() does, and returns the
        results of its awaitables - coroutines, tasks and futures - in the order given, not
        in the order they finish, once the last one finishes. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _running_loop(self, tq)
                fut = sim.create_future()
                got = []

                async def child(delay, result):
                    got.append((result, isinstance(current_task(), Task)))
                    await sim.sleep(delay)
                    return result

                async def gatherer(*aws):
                    results = await gather(*aws)
                    got.append(('gathered', sim.time, results))

                coros = [child(3, 'slow'), child(1, 'task'), child(2, 'fast')]
                try:
                    task = sim.create_task(coros[1])
                    coros.append(gatherer(coros[0], task, fut, coros[2]))
                    sim.create_task(coros[-1])
                    sim.call_at(4, fut.set_result, 'future')
                    sim.run(10)
                finally:
                    _close(*coros)
                self.assertEqual(got, [('task', True), ('slow', True), ('fast', True),
                                       ('gathered', 4, ['slow', 'task', 'future', 'fast'])])

    def test2_the_first_exception_is_raised(self):
        ''' With return_exceptions=False the first exception of the awaitables - a cancelled
        future or task counts as one which raised CancelledError - is raised to the awaiter
        in the time step in which it happens, while the others are pending; they are not
        cancelled and run on. '''
        for how in ('Future.set_exception', 'Future.cancel', 'Task.cancel', 'Task.abort'):
            for tq in QUEUES:
                with self.subTest(how=how, tq=tq.__name__):
                    sim = _running_loop(self, tq)
                    fut, later = sim.create_future(), sim.create_future()
                    got = []

                    async def child(delay, result):
                        await sim.sleep(delay)
                        return result

                    async def gatherer(*aws):
                        try:
                            got.append(('returned', await gather(*aws)))
                        except (KeyError, CancelledError) as e:
                            got.append(('raised', sim.time, type(e), e.args))

                    coros = [child(5, 'slow'), child(10, 'other')]
                    try:
                        slow, other = [sim.create_task(coro) for coro in coros]
                        failing = other if how.startswith('Task') else fut
                        coros.append(gatherer(slow, failing, later))
                        sim.create_task(coros[-1])
                        sim.run(1)
                        if how == 'Future.set_exception':
                            fut.set_exception(KeyError('k'))
                        elif how == 'Future.cancel':
                            fut.cancel('m')
                        elif how == 'Task.cancel':
                            other.cancel('m')
                        else:
                            other.abort(KeyError('k'))
                        sim.call_at(2, later.set_exception, KeyError('later'))
                        sim.run(20)
                    finally:
                        _close(*coros)
                    error = KeyError if how in ('Future.set_exception', 'Task.abort') else CancelledError
                    self.assertEqual(got, [('raised', 1, error, ('k',) if error is KeyError else ('m',))])
                    self.assertEqual((slow.cancelled(), slow.result()), (False, 'slow'))
                    if failing is fut:
                        self.assertEqual((other.cancelled(), other.result()), (False, 'other'))

    def test3_first_in_time(self):
        ''' The exception raised is that of the awaitable which failed first, not of the
        first failed one in the order given. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _running_loop(self, tq)
                first, second = sim.create_future(), sim.create_future()
                got = []

                async def gatherer():
                    try:
                        await gather(first, second)
                    except KeyError as e:
                        got.append((sim.time, e.args))

                coro = gatherer()
                try:
                    sim.create_task(coro)
                    sim.run(1)
                    second.set_exception(KeyError('second'))
                    first.set_exception(KeyError('first'))
                    sim.run(10)
                finally:
                    _close(coro)
                self.assertEqual(got, [(1, ('second',))])

    def test4_return_exceptions(self):
        ''' With return_exceptions=True an exception is a result: once the last awaitable
        finishes, the list holds in the order given the exception of each one which failed -
        the CancelledError of one which was cancelled - and the result of each other. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _running_loop(self, tq)
                failed, cancelled, ok = sim.create_future(), sim.create_future(), sim.create_future()
                got = []

                async def sleeper():
                    await sim.sleep(10)

                async def gatherer(*aws):
                    results = await gather(*aws, return_exceptions=True)
                    got.append((sim.time, results))

                coros = [sleeper()]
                try:
                    task = sim.create_task(coros[0])
                    coros.append(gatherer(failed, cancelled, task, ok))
                    sim.create_task(coros[-1])
                    sim.run(1)
                    failed.set_exception(KeyError('k'))
                    cancelled.cancel('m')
                    task.cancel('t')
                    sim.call_at(2, ok.set_result, 'v')
                    sim.run(10)
                finally:
                    _close(*coros)
                self.assertEqual(got, [(2, [failed.exc, cancelled.exc, task.exc, 'v'])])
                results = got[0][1]
                self.assertEqual([(type(e), e.args) for e in results[:3]],
                                 [(KeyError, ('k',)), (CancelledError, ('m',)), (CancelledError, ('t',))])

    def test5_awaitables_done_already(self):
        ''' gather() of awaitables which are done returns at once, without waiting - no other
        task runs in between - also of none (an empty list); with return_exceptions=False it
        raises the exception of the first failed one in the order given. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _running_loop(self, tq)
                done, first, second = sim.create_future(), sim.create_future(), sim.create_future()
                done.set_result(1)
                first.set_exception(KeyError('first'))
                second.set_exception(KeyError('second'))
                got = []

                async def returns():
                    return 'task'

                async def gatherer():
                    got.append(await gather(done, task))
                    try:
                        await gather(done, first, second)
                    except KeyError as e:
                        got.append(e.args)
                    got.append(await gather(done, first, second, return_exceptions=True))
                    got.append(await gather())

                async def other():
                    got.append('other ran')

                coros = [returns(), gatherer(), other()]
                try:
                    task = sim.create_task(coros[0])
                    sim.run(1)
                    sim.create_task(coros[1])
                    sim.create_task(coros[2])
                    sim.run(10)
                finally:
                    _close(*coros)
                self.assertEqual(got, [[1, 'task'], ('first',), [1, first.exc, second.exc], [], 'other ran'])

    def test6_run_until_complete(self):
        ''' run_until_complete() of a coroutine which awaits gather() of a future cancelled
        meanwhile raises the CancelledError, or with return_exceptions=True returns it in
        the list, as asyncio does. '''
        for return_exceptions in (False, True):
            for tq in QUEUES:
                with self.subTest(return_exceptions=return_exceptions, tq=tq.__name__):
                    sim = _running_loop(self, tq)
                    _bound_runs(sim)
                    fut, ok = sim.create_future(), sim.create_future()

                    async def canceller():
                        await sim.sleep(1)
                        fut.cancel('gone')
                        ok.set_result('ok')

                    async def main():
                        return await gather(fut, ok, return_exceptions=return_exceptions)

                    coros = [canceller(), main()]
                    try:
                        sim.create_task(coros[0])
                        if return_exceptions:
                            self.assertEqual(sim.run_until_complete(coros[1]), [fut.exc, 'ok'])
                        else:
                            with self.assertRaises(CancelledError) as cm:
                                sim.run_until_complete(coros[1])
                            self.assertEqual(cm.exception.args, ('gone',))
                    finally:
                        _close(*coros)
                    self.assertEqual(sim.time, 1)

    def test7_a_none_event_is_no_finish_signal(self):
        ''' A None event - a timeout left queued by an earlier wait, which passes the
        conditions of any process - reaching the awaiter of gather() does not end it. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _running_loop(self, tq)
                fut = sim.create_future()
                got = []

                async def gatherer():
                    results = await gather(fut)
                    got.append((sim.time, results))

                coro = gatherer()
                try:
                    task = sim.create_task(coro)
                    sim.run(1)
                    sim.signal(None, task)
                    sim.call_at(2, fut.set_result, 'v')
                    sim.run(10)
                finally:
                    _close(coro)
                self.assertEqual(got, [(2, ['v'])])

    def test8_every_awaiter_of_a_future_is_told(self):
        ''' Every awaiter of a future is told when it finishes: two which gather() it and wait
        on afterwards, and one which awaits it. gather() observes the finish signal - it does
        not consume it, which the first awaiter which waits on would keep from the others. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _running_loop(self, tq)
                fut = sim.create_future()
                got = []

                async def gatherer(name):
                    results = await gather(fut)
                    got.append((name, sim.time, results))
                    await sim.sleep(1)

                async def awaiter():
                    value = await fut
                    got.append(('await', sim.time, value))

                coros = [gatherer('first'), gatherer('second'), awaiter()]
                try:
                    for coro in coros:
                        sim.create_task(coro)
                    sim.call_at(2, fut.set_result, 'v')
                    sim.run(10)
                finally:
                    _close(*coros)
                self.assertEqual(sorted(got), [('await', 2, 'v'), ('first', 2, ['v']), ('second', 2, ['v'])])

    def test9_an_awaiter_which_left_is_told_no_more(self):
        ''' An awaiter which left gather() - the first exception was raised to it - is told of
        its awaitables no more: the others run on, and their finish signals do not end its
        later waits. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _running_loop(self, tq)
                failing, slow = sim.create_future(), sim.create_future()
                got = []

                async def gatherer():
                    try:
                        await gather(failing, slow)
                    except KeyError as e:
                        got.append(('raised', sim.time, e.args))
                    event = await sim.wait(10)  # any event ends it, its timeout with None
                    got.append(('woken', sim.time, event))

                coro = gatherer()
                try:
                    sim.create_task(coro)
                    sim.call_at(1, failing.set_exception, KeyError('k'))
                    sim.call_at(3, slow.set_result, 's')
                    sim.run(20)
                finally:
                    _close(coro)
                self.assertEqual(got, [('raised', 1, ('k',)), ('woken', 11, None)])
                self.assertEqual(slow.result(), 's')


# ---------------------------------------------------------------------------
# run_until_complete()
# ---------------------------------------------------------------------------

class TestRunUntilComplete(unittest.TestCase):

    def test1_nothing_left_to_run(self):
        ''' run_until_complete() of a future which nothing finishes raises RuntimeError, as
        asyncio's when the loop stops, once no event is left to run - none, or only events
        at an infinite time - also of a coroutine which awaits such a future. '''
        for what in ('future', 'coroutine', 'infinite time'):
            for tq in QUEUES:
                with self.subTest(what=what, tq=tq.__name__):
                    sim = DSAsyncSimulation(timequeue=tq)
                    _bound_runs(sim)
                    fut = sim.create_future()
                    calls = []

                    async def waits():
                        await sim.sleep(1)
                        await fut

                    coro = waits()
                    try:
                        if what == 'infinite time':
                            sim.call_later(float('inf'), calls.append, 'never')
                        with self.assertRaises(RuntimeError) as cm:
                            sim.run_until_complete(coro if what == 'coroutine' else fut)
                    finally:
                        _close(coro)
                    self.assertEqual(str(cm.exception), 'Event loop stopped before Future completed.')
                    self.assertEqual(calls, [])
                    self.assertFalse(fut.done())


if __name__ == '__main__':
    unittest.main()
