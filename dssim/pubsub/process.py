# Copyright 2021- majvan (majvan@gmail.com)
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
This file implements process for simulation + functionality required in
the applications using processes.
'''
from __future__ import annotations
from typing import Any, List, Tuple, Union, Optional, Generator, Coroutine, Iterator, Callable, TypeVar, TYPE_CHECKING
from types import TracebackType
from contextlib import contextmanager
from functools import wraps
import inspect
from dssim.base import TimeType, EventType, EventRetType, SignalMixin, ISubscriber, is_closed, is_suspended
from dssim.pubsub.base import CondType, AlwaysFalse, AlwaysTrue, DSAbortException, DSTransferableCondition, SubscriberMetadata, TestObject
from dssim.pubsub.pubsub import DSSub, DSCallback, TrackEvent, DSPub
from dssim.pubsub.future import DSFuture


if TYPE_CHECKING:
    from dssim.simulation import DSSimulation, SchedulableType

DSProcessType = TypeVar('DSProcessType', bound='DSProcess')

# Singleton sentinel used as the scheduled event for process start-up.
# Using a shared object (instead of a per-process _ScheduleEvent instance) lets
# _Starter.send() remove it from the cond stack by identity regardless of its
# position — so user-pushed conditions between schedule() and start are safe.
_StartProcess = object()


class _ProcessAwaitable:
    '''Minimal awaitable used by SimProcessMixin._wait_for_event.'''
    def __init__(self, val: EventType = None) -> None:
        self.val = val

    def __await__(self) -> Generator[EventType, None, EventType]:
        retval = yield self.val
        return retval


class DSProcess(DSFuture, SignalMixin):
    ''' Typical task used in the simulations.
    This class "extends" generator / coroutine for additional info.
    The best practise is to use DSProcess instead of generators.

    Boot sequence (first activation):
    1) schedule():
       - creates _Starter
       - pushes _StartProcess sentinel into condition stack
       - binds process send-path to _send_scheduled_start
       - schedules one event for _Starter
    2) _Starter.send():
       - on the delivery of its event, drops process._starter (nothing is
         left to remove when the process terminates)
       - triggers sim.send_object(process, _StartProcess)
    3) _send_scheduled_start():
       - transitions process state to started
       - performs first generator kick: generator.send(None)
       - rebinds send-path to _send_started
    4) subsequent events:
       - _send_started() performs condition check and then generator.send(event)
    '''
    class _Starter(DSSub):
        ''' One-shot bootstrap subscriber for DSProcess.
        Scheduled in place of the process itself so DSProcess.send() can be
        branch-free: no "first call?" check on every event delivered to the process.
        '''
        # Where the start-up event is queued (set by DSProcess.schedule(); a class
        # default, so creating a starter costs no store): a process terminating
        # before its start-up removes exactly that entry instead of scanning the
        # time queue.
        queued_at: Optional[TimeType] = None

        def __init__(self, process: 'DSProcess') -> None:
            self._process = process
            super().__init__(sim=process.sim, cond=AlwaysTrue)

        def send(self, event: EventType) -> EventRetType:
            '''Execute one-shot bootstrap from scheduled _StartProcess event.

            The event payload is ignored intentionally. Bootstrap always
            primes the generator with None to satisfy Python generator rules.
            '''
            p = self._process
            if event is _StartProcess:
                # Our queued entry was delivered: the process no longer refers to its
                # starter, so its termination has nothing to remove. A manual kick
                # (send(None)) leaves the entry queued and the reference in place.
                p._starter = None
            if p._started:
                return None  # already initialized — no-op (idempotent guard)
            # Important: do NOT call p.generator.send(None) directly here.
            # _Starter.send() runs with sim.pid == _Starter. If we
            # prime the process generator directly and it calls sim.gwait(), the
            # timeout/event waiter would be registered for _Starter (wrong pid)
            # instead of for DSProcess. Routing through sim.send_object(p, _StartProcess)
            # switches pid context to the process and then restores it safely.
            return p.sim.send_object(p, _StartProcess)

    class _Restore(ISubscriber):
        ''' Puts back the value of a process terminated while its generator runs (see
        finish()): send() stores what the generator yields as it runs on. Queued at the
        head of now_queue, ahead of the finish signal of the process, it is delivered by
        run() right after the delivery in which the generator runs, before any other
        queued event. Left in now_queue - that delivery ran outside run(), or an
        exception left run() - it is delivered when run() goes on, after the events the
        time queue holds for that time, and still ahead of the finish signal. '''
        def __init__(self, process: 'DSProcess', value: EventType) -> None:
            self.process = process
            self.value = value  # a finish() by other code in the meantime updates it

        def send(self, event: EventType) -> None:
            process = self.process
            process._restore = None
            process.value = self.value

    # The pending _Restore of a process terminated while its generator runs (a class
    # default: other processes cost no store).
    _restore: Optional[_Restore] = None

    def __init__(self, generator: Union[Generator, Coroutine], *args: Any, **kwargs: Any) -> None:
        ''' Initializes DSProcess. The input has to be a generator function. '''
        self.generator = generator
        self._scheduled = False
        self._started = False
        self._finished = False
        self._starter = None
        self._send_impl = self._send_not_started
        # One-time validation that the generator / coroutine has not been started yet.
        # Uses inspect here intentionally — this path is cold (called once at construction).
        if inspect.iscoroutine(generator):
            if inspect.getcoroutinestate(generator) != inspect.CORO_CREATED:
                raise ValueError('The DSProcess can be used only on non-started generators / coroutines')
        elif inspect.isgenerator(generator):
            if inspect.getgeneratorstate(generator) != inspect.GEN_CREATED:
                raise ValueError('The DSProcess can be used only on non-started generators / coroutines')
        else:
            raise ValueError(f'The assigned code {generator} to the process is not a generator, neither a coroutine.')
        super().__init__(*args, **kwargs)

    def create_metadata(self, **kwargs: Any) -> SubscriberMetadata:
        self.meta = SubscriberMetadata()
        return self.meta

    @TrackEvent
    def send(self, event: EventType) -> EventRetType:
        '''Pushes an event to the task and gets new state.

        Post-check routing: DSProcess evaluates its stacked conditions in send().
        '''
        if self._finished:
            return False
        return self._send_impl(event)

    def _mark_started(self, add_timeout_cond: bool) -> None:
        '''Finalize transition from "scheduled" to "running" process state.

        Removes startup sentinel, optionally adds timeout sentinel, and swaps
        dispatch implementation to the steady-state path.
        '''
        self._started = True
        conds = self.get_cond()
        stack = getattr(conds, 'conds', None)
        if stack is not None:
            try:
                if _StartProcess in stack:
                    stack.remove(_StartProcess)
            except TypeError:
                # Test doubles may replace cond stack with a bare Mock.
                pass
        if add_timeout_cond:
            conds.push(None)
        self._send_impl = self._send_started

    def _send_not_started(self, event: EventType) -> EventRetType:
        '''Fallback startup path for direct manual send(None) before schedule().'''
        if event is not None:
            raise TypeError("can't send non-None value to a just-started generator")
        self._mark_started(add_timeout_cond=True)
        return self._send_started(None)

    def _send_scheduled_start(self, event: EventType) -> EventRetType:
        '''Bootstrap path used after schedule().

        Any first payload is intentionally ignored. A scheduled process must be
        primed with generator.send(None); startup-triggering events are dropped.
        '''
        self._mark_started(add_timeout_cond=True)
        self.value = self.generator.send(None)
        return self.value

    def _send_started(self, event: EventType) -> EventRetType:
        '''Steady-state send path after bootstrap has completed.'''
        conds = self.get_cond()
        if conds.conds:
            signaled, event = conds.check(event)
            if not signaled:
                return False
        self.value = self.generator.send(event)
        return self.value

    def gwait(self, timeout: TimeType = float('inf'), cond: CondType = AlwaysTrue, val: EventRetType = True) -> Generator[EventType, EventType, EventType]:
        ''' Wait for an event for max. timeout time, accepting only events where cond is True.
        When cond is a DSFuture (or DSProcess), automatically subscribes to its finish endpoint
        so the caller wakes up when the future completes.
        '''
        if isinstance(cond, DSFuture):
            if cond.finished():
                if cond.exc is not None:
                    raise cond.exc
                return cond
            with self.sim.observe_pre(cond):
                conds = self.meta.cond  # capture ref: termination replaces self.meta.cond (reset_cond())
                conds.push(cond)
                try:
                    event = yield from self.sim._gwait_for_event(timeout, val)
                finally:
                    conds.pop()
            if cond.exc is not None:
                raise cond.exc
            if hasattr(cond, 'cond_value'):
                return cond.cond_value()
            return event
        conds = self.meta.cond  # capture ref: termination replaces self.meta.cond (reset_cond()), so finally must use the original
        conds.push(cond)
        try:
            event = yield from self.sim._gwait_for_event(timeout, val)
        finally:
            conds.pop()
        if hasattr(cond, 'cond_value'):
            event = cond.cond_value()
        return event

    async def wait(self, timeout: TimeType = float('inf'), cond: CondType = AlwaysTrue, val: EventRetType = True) -> EventType:
        ''' Async variant of gwait.
        When cond is a DSFuture (or DSProcess), automatically subscribes to its finish endpoint.
        '''
        if isinstance(cond, DSFuture):
            if cond.finished():
                if cond.exc is not None:
                    raise cond.exc
                return cond
            with self.sim.observe_pre(cond):
                conds = self.meta.cond  # capture ref: termination replaces self.meta.cond (reset_cond())
                conds.push(cond)
                try:
                    event = await self.sim._wait_for_event(timeout, val)
                finally:
                    conds.pop()
            if cond.exc is not None:
                raise cond.exc
            if hasattr(cond, 'cond_value'):
                return cond.cond_value()
            return event
        conds = self.meta.cond  # capture ref: termination replaces self.meta.cond (reset_cond()), so finally must use the original
        conds.push(cond)
        try:
            event = await self.sim._wait_for_event(timeout, val)
        finally:
            conds.pop()
        if hasattr(cond, 'cond_value'):
            event = cond.cond_value()
        return event

    def gsleep(self, timeout: TimeType = float('inf'), val: EventRetType = True) -> Generator[EventType, EventType, EventType]:
        '''Sleep for up to timeout while ignoring non-exception events.'''
        retval = yield from self.gwait(timeout=timeout, cond=AlwaysFalse, val=val)
        return retval

    async def sleep(self, timeout: TimeType = float('inf'), val: EventRetType = True) -> EventType:
        '''Async sleep variant; ignores non-exception events until timeout.'''
        return await self.wait(timeout=timeout, cond=AlwaysFalse, val=val)

    def check_and_gwait(self, timeout: TimeType = float('inf'), cond: CondType = AlwaysFalse, val: EventRetType = True) -> Generator[EventType, EventType, EventType]:
        ''' Pre-check cond before waiting; return immediately if already satisfied. '''
        conds = self.meta.cond  # capture ref: termination replaces self.meta.cond (reset_cond())
        conds.push(cond)
        try:
            signaled, event = conds.check(TestObject)
            if not signaled:
                event = yield from self.sim._gwait_for_event(timeout, val)
            else:
                event = conds.cond_value()
        finally:
            conds.pop()
        return event

    async def check_and_wait(self, timeout: TimeType = float('inf'), cond: CondType = AlwaysFalse, val: EventRetType = True) -> EventType:
        ''' Async variant of check_and_gwait. '''
        conds = self.meta.cond  # capture ref: termination replaces self.meta.cond (reset_cond())
        conds.push(cond)
        try:
            signaled, event = conds.check(TestObject)
            if not signaled:
                event = await self.sim._wait_for_event(timeout, val)
            else:
                event = conds.cond_value()
        finally:
            conds.pop()
        return event

    def schedule(self: DSProcessType, time: Optional[TimeType] = 0) -> DSProcess:
        ''' This api is to schedule the process '''
        if not self._scheduled:
            self._scheduled = True
            # _Starter handles the first-kick initialization so send() stays branch-free
            self._starter = self._Starter(self)
            # Guard: push _StartProcess sentinel onto the cond stack to reject
            # spurious events delivered to the process before it actually starts
            self.get_cond().push(_StartProcess)
            # Bind scheduled bootstrap path; after first kick _mark_started()
            # rebinds to the steady-state _send_started path.
            self._send_impl = self._send_scheduled_start
            self.sim.schedule_event(time, _StartProcess, self._starter)
            self._starter.queued_at = self.sim.time + time  # as schedule_event() computes it
        return self

    def abort(self, exc: Optional[Exception] = None) -> None:
        ''' Aborts the process with `exc` (by default a DSAbortException).

        If the process has not yet started (still sitting in the time queue),
        fail() removes the starter entry from the queue and marks the process
        as failed — no generator code ever runs.  If the process has started and
        is not finished, sim.send_object() sends the exception into its generator.
        An exception which propagates out of the generator then - the one sent, or
        one it raised as it handled it - fails the process once, and abort() does
        not raise it; a BaseException which is not an Exception (e.g. a
        KeyboardInterrupt) propagates out of abort(), which fails nothing with it.
        sim.send_object() fails the process with a ValueError itself -
        one raised out of the generator, or the one it gets when the generator runs
        and cannot be resumed (a process it called aborts it) - and abort() does not
        fail it again. A process which started and is finished ignores abort(), as a
        finished future does.

        If the generator terminated its process as it handled the exception - it
        called finish() or fail(), or a process it called did - that termination
        stays (see finish()), and abort() drops an exception which propagates out
        of the generator after it: it neither fails the process with it nor raises
        it to its caller, which did not cause it (e.g. the abort, re-raised by a
        handler which finished the process first).

        The exception ends the waits and timeout contexts it propagates through,
        which remove what they queued (a context around a handler which catches it
        stays). When the process terminates then - the exception propagated, or it
        caught it and returned - the queues are not searched (see finish()).
        '''
        if not self.started():
            if exc is None:
                exc = DSAbortException(self)
            self.fail(exc)
        elif not self._finished:
            if exc is None:
                exc = DSAbortException(self)
            try:
                self.sim.send_object(self, exc)
            except Exception as e:
                # Unless sim.send_object() failed it (a ValueError), or it terminated while
                # its generator ran (see finish()): that termination stays.
                if not self._finished:
                    self.fail(e)

    def started(self) -> bool:
        return self._started

    def finished(self) -> bool:
        ''' The finished evaluation cannot be the same as with the Futures because a process
        changes its value / exc more times during its runtime.
        '''
        return self._finished

    def _cleanup_starter(self) -> None:
        starter = self._starter
        if starter is not None:
            # Its start-up event was not delivered (abort before start-up, manual kick):
            # the entry may still be in its bucket. Like the former delete_sub(starter),
            # an entry already popped into now_queue is left there (its delivery is a no-op).
            self._starter = None
            if starter.queued_at is not None:
                self.sim.time_queue.remove_element(starter.queued_at, (starter, _StartProcess))

    def finish(self, value: EventType) -> EventType:
        ''' Terminate the process with `value` (its return value when it returned).

        Only a first termination which finds the generator / coroutine waiting at a
        yield / await - finish() or fail() called by another process - removes
        everything queued for the process (a look at every queued event at C speed,
        and a second pass when it finds some): the waits and timeout contexts it
        waits in did not remove what they queued.
        Otherwise the queues are not searched, so terminating stays O(1) however many
        events are pending: the generator returned or raised (also after abort()),
        never started (its start-up entry goes here, from its time slot), runs (it
        terminated itself, or a process it called synchronously terminated it: it
        runs on, and its waits and timeout contexts remove their entries only as far
        as it runs on, as once it waits again it is never resumed), or the process was
        terminated before. Any other event still queued for it is delivered later and ignored
        (see send() and DSSimulation.cleanup()).

        A generator which runs on after the termination changes the process no more. A
        finish() or fail() made while it runs on (sim.pid is the process) is ignored: one
        of its own, or the finish() for its return or the fail() for a ValueError raised
        out of it, which send_object() makes. abort() does not fail it either with an
        exception which propagates out of the generator it resumed: it drops it (see
        abort()). What it yields - send() stores it as value - is put back by an entry
        which the termination queues at the head of now_queue: run() handles it right
        after the delivery in which the generator runs, before any other queued event, so
        before the finish signal reaches the waiters. Only code which runs on in that
        delivery after the yield - e.g. the process which resumed it with
        sim.send_object() or abort() - sees the yielded value (if that delivery ran
        outside run(), or an exception left run(), until run() goes on and has handled
        the events the time queue holds for that time). finish() and fail() called by
        other code still write, as for a DSFuture (see DSFuture.finish()).
        '''
        if self._finished:
            if self.sim.pid is self:
                return value  # its generator runs on after the termination (see above)
            suspended = False
            if self._restore is not None:
                self._restore.value = value  # put back this value instead
        elif is_closed(self.generator):
            suspended = False
        elif is_suspended(self.generator):
            suspended = True
        else:
            suspended = False
            if self._started:  # its generator runs: what it yields next becomes value
                self._restore = restore = self._Restore(self, value)
                self.sim.now_queue.appendleft((restore, None))
        self._finished = True
        self.value = value
        self._cleanup_starter()
        if suspended:
            self.sim.cleanup(self)
        else:
            self.reset_cond()  # all that sim.cleanup() does besides purging the queues
        # The last event is the process itself. This enables to wait for a process as an asyncio's Future
        self._finish_tx.signal(self)
        return value

    def fail(self, exc: Exception) -> Exception:
        ''' Terminate the process with the exception `exc`; what is still queued for
        it is left or removed, and a generator which runs on after the termination
        changes the process no more, as with finish(). '''
        if self._finished:
            if self.sim.pid is self:
                return exc  # its generator runs on after the termination (see finish())
            suspended = False
        elif is_closed(self.generator):
            suspended = False
        elif is_suspended(self.generator):
            suspended = True
        else:
            suspended = False
            if self._started:  # its generator runs: what it yields next becomes value
                self._restore = restore = self._Restore(self, self.value)
                self.sim.now_queue.appendleft((restore, None))
        self._finished = True
        self.exc = exc
        self._cleanup_starter()
        if suspended:
            self.sim.cleanup(self)
        else:
            self.reset_cond()
        self._finish_tx.signal(self)
        return exc


# In the following, self is in fact of type DSSimulation, but PyLance makes troubles with variable types
class SimProcessMixin:
    def _gwait_for_event(self: Any, timeout: TimeType, val: EventRetType = None) -> Generator[EventType, EventType, EventType]:
        '''Core generator wait helper used by DSProcess gwait/check_and_gwait paths.'''
        # timeout is relative simulation time (or +inf); time_queue stores absolute times.
        if timeout != float('inf'):
            time = self.time + timeout
            if time != float('inf'):
                # Schedule the timeout to the time queue. Keep the queued tuple: an early
                # wake-up removes exactly it from its bucket.
                timeout_entry = (self.pid, None)
                self.time_queue.add_element(time, timeout_entry)
                event: EventType = True
                try:
                    # Pass value to the feeder and wait for next event.
                    event = yield val
                    # Convert exception signal to a real exception.
                    if isinstance(event, Exception):
                        raise event
                finally:
                    # A None event ends the wait like its timeout and leaves the timeout queued:
                    # telling a None before the deadline apart would cost a time comparison on
                    # every timeout which fires.
                    if event is not None:
                        # If we terminated before timeout and the timeout event is on time queue- remove it.
                        if time > self.time:  # before the deadline: O(1) amortized
                            self.time_queue.cancel_element(time, timeout_entry)
                        else:
                            self._cancel_timeout(time, timeout_entry)
                return event
        # No timeout: nothing is scheduled, so nothing has to be removed afterwards.
        event = yield val
        # Convert exception signal to a real exception.
        if isinstance(event, Exception):
            raise event
        return event

    async def _wait_for_event(self: Any, timeout: TimeType, val: EventRetType = None) -> EventType:
        '''Core async wait helper used by DSProcess wait/check_and_wait paths.'''
        # timeout is relative simulation time (or +inf); time_queue stores absolute times.
        if timeout != float('inf'):
            time = self.time + timeout
            if time != float('inf'):
                # Schedule the timeout to the time queue. Keep the queued tuple: an early
                # wake-up removes exactly it from its bucket.
                timeout_entry = (self.pid, None)
                self.time_queue.add_element(time, timeout_entry)
                event: EventType = True
                try:
                    # Pass value to the feeder and wait for next event.
                    event = await _ProcessAwaitable(val)
                    # Convert exception signal to a real exception.
                    if isinstance(event, Exception):
                        raise event
                finally:
                    # A None event leaves the timeout queued (see _gwait_for_event()).
                    if event is not None:
                        # If we terminated before timeout and the timeout event is on time queue- remove it.
                        if time > self.time:  # before the deadline: O(1) amortized
                            self.time_queue.cancel_element(time, timeout_entry)
                        else:
                            self._cancel_timeout(time, timeout_entry)
                return event
        # No timeout: nothing is scheduled, so nothing has to be removed afterwards.
        event = await _ProcessAwaitable(val)
        # Convert exception signal to a real exception.
        if isinstance(event, Exception):
            raise event
        return event

    def schedule(self: Any, time: TimeType, schedulable: 'SchedulableType') -> 'SchedulableType':
        ''' Schedules generators, coroutines, and callables.
        Falls back to super().schedule() (SimScheduleMixin) for plain ISubscriber.
        '''
        if inspect.iscoroutine(schedulable) or inspect.isgenerator(schedulable):
            # Already-instantiated generator/coroutine
            process = DSProcess(schedulable, sim=self)
            process.schedule(time)
            return process
        elif isinstance(schedulable, DSProcess):
            # DSProcess uses its own schedule() which sets up the _Starter bootstrap
            schedulable.schedule(time)
            return schedulable
        elif isinstance(schedulable, ISubscriber):
            # Plain ISubscriber — deliver a None event at the scheduled time
            self.schedule_event(time, None, schedulable)
            return schedulable
        elif callable(schedulable):
            # Plain callable — wrap as a one-shot callback subscriber
            callback = DSCallback(schedulable, sim=self)
            self.schedule_event(time, None, callback)
            return callback
        raise ValueError(f'The provided schedulable {schedulable} is not supported.')

    def process(self: Any, *args: Any, **kwargs: Any) -> DSProcess:
        sim: DSSimulation = kwargs.pop('sim', self)
        if sim is not self:
            raise ValueError('The parameter sim in process() method should be set to the same simulation instance.')
        return DSProcess(*args, **kwargs, sim=sim)

    def gwait(self: Any, timeout: TimeType = float('inf'), cond: CondType = AlwaysTrue, val: EventRetType = True) -> Generator[EventType, EventType, EventType]:
        ''' Wait for an event from publisher for max. timeout time. The criteria which events to be
        accepted is given by cond. An accepted event returns from the wait function. An event which
        causes cond to be False is ignored and the function is waiting.
        '''
        retval = yield from self.pid.gwait(timeout, cond, val)
        return retval

    def check_and_gwait(self: Any, timeout: TimeType = float('inf'), cond: CondType = AlwaysFalse, val: EventRetType = True) -> Generator[EventType, EventType, EventType]:
        retval = yield from self.pid.check_and_gwait(timeout, cond, val)
        return retval

    async def wait(self: Any, timeout: TimeType = float('inf'), cond: CondType = AlwaysTrue, val: EventRetType = True) -> EventType:
        ''' Wait for an event from publisher for max. timeout time. The criteria which events to be
        accepted is given by cond. An accepted event returns from the wait function. An event which
        causes cond to be False is ignored and the function is waiting.
        '''
        retval = await self.pid.wait(timeout, cond, val)
        return retval

    async def check_and_wait(self: Any, timeout: TimeType = float('inf'), cond: CondType = AlwaysFalse, val: EventRetType = True) -> EventType:
        retval = await self.pid.check_and_wait(timeout, cond, val)
        return retval

    def gsleep(self: Any, timeout: TimeType = float('inf'), val: EventRetType = True) -> Generator[EventType, EventType, EventType]:
        retval = yield from self.pid.gsleep(timeout, val)
        return retval

    async def sleep(self: Any, timeout: TimeType = float('inf'), val: EventRetType = True) -> EventType:
        return await self.pid.sleep(timeout, val)

    def observe_pre(self: Any, *components: Union[DSFuture, DSPub], **policy_params: Any) -> DSSubscriberContextManager:
        return DSSubscriberContextManager(self.pid, DSPub.Phase.PRE, components, **policy_params)

    def consume(self: Any, *components: Union[DSFuture, DSPub], **policy_params: Any) -> DSSubscriberContextManager:
        return DSSubscriberContextManager(self.pid, DSPub.Phase.CONSUME, components, **policy_params)

    def observe_consumed(self: Any, *components: Union[DSFuture, DSPub], **policy_params: Any) -> DSSubscriberContextManager:
        return DSSubscriberContextManager(self.pid, DSPub.Phase.POST_HIT, components, **policy_params)

    def observe_unconsumed(self: Any, *components: Union[DSFuture, DSPub], **policy_params: Any) -> DSSubscriberContextManager:
        return DSSubscriberContextManager(self.pid, DSPub.Phase.POST_MISS, components, **policy_params)

    @contextmanager
    def extend_cond(self: Any, cond: CondType) -> Iterator:
        conds = self.pid.meta.cond
        conds.push(cond)
        try:
            yield
        finally:
            conds.pop()

    @contextmanager
    def timeout(self: Any, time: TimeType) -> Iterator:
        exc = DSTimeoutContextError()
        cm = DSTimeoutContext(time, sim=self, exc=exc)
        try:
            yield cm
        except DSTimeoutContextError as e:
            if cm.exc is not e:
                raise
            cm.set_interrupted()
        finally:
            cm.cleanup()

    @contextmanager
    def interruptible(self: Any, cond: CondType = AlwaysFalse) -> Iterator:
        cm = DSInterruptibleContext(cond, sim=self)
        with self.extend_cond(cm.cond):
            try:
                yield cm
            except DSInterruptibleContextError as e:
                cm.set_interrupted(e.value)



class DSTimeoutContextError(Exception):
    pass


class DSInterruptibleContextError(Exception):
    def __init__(self, value: EventType, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.value = value


class DSSubscriberContextManager:
    def __init__(self, process: DSProcess, queue_id: DSPub.Phase, components: Tuple[Union[DSFuture, DSPub], ...], **kwargs: Any) -> None:
        self.process = process
        eps = set()
        for c in components:
            if isinstance(c, DSFuture):
                eps |= set(c.get_eps())
            else:  # component is DSPub
                eps.add(c)
        Phase = DSPub.Phase
        self.pre = eps if queue_id == Phase.PRE else set()
        self.consume = eps if queue_id == Phase.CONSUME else set()
        self.postp = eps if queue_id == Phase.POST_HIT else set()
        self.postn = eps if queue_id == Phase.POST_MISS else set()
        self.kwargs = kwargs

    def __enter__(self) -> "DSSubscriberContextManager":
        ''' Connects publisher endpoint with new subscriptions '''
        Phase = DSPub.Phase
        for publisher in self.pre:
            publisher.add_subscriber(self.process, Phase.PRE, **self.kwargs)
        for publisher in self.consume:
            publisher.add_subscriber(self.process, Phase.CONSUME, **self.kwargs)
        for publisher in self.postp:
            publisher.add_subscriber(self.process, Phase.POST_HIT, **self.kwargs)
        for publisher in self.postn:
            publisher.add_subscriber(self.process, Phase.POST_MISS, **self.kwargs)
        return self

    def __exit__(self, exc_type: Optional[type[Exception]], exc_value: Exception, tb: TracebackType) -> None:
        Phase = DSPub.Phase
        for publisher in self.pre:
            publisher.remove_subscriber(self.process, Phase.PRE, **self.kwargs)
        for publisher in self.consume:
            publisher.remove_subscriber(self.process, Phase.CONSUME, **self.kwargs)
        for publisher in self.postp:
            publisher.remove_subscriber(self.process, Phase.POST_HIT, **self.kwargs)
        for publisher in self.postn:
            publisher.remove_subscriber(self.process, Phase.POST_MISS, **self.kwargs)

    def __add__(self, other: "DSSubscriberContextManager") -> "DSSubscriberContextManager":
        self.pre = self.pre | other.pre
        self.consume = self.consume | other.consume
        self.postp = self.postp | other.postp
        self.postn = self.postn | other.postn
        return self


class DSTimeoutContext:
    # The exception entry queued and not removed yet - the very (process, exc) tuple
    # in the time queue - and its absolute time _at. Normally the only one; those
    # queued by further processes (by their reschedule()) are kept in _others.
    _entry: Optional[Tuple[ISubscriber, EventType]] = None
    _at: TimeType
    _others: Optional[List[Tuple[TimeType, Tuple[ISubscriber, EventType]]]] = None
    _interrupted = False  # set by set_interrupted()

    def __init__(self, time: Optional[TimeType], exc: DSTimeoutContextError = DSTimeoutContextError(), *, sim: DSSimulation) -> None:
        self.sim = sim
        self.time = time
        self.exc = exc
        if time is not None:
            # What sim.schedule_event(time, exc) does; it does not return the tuple it queues.
            at = sim.time + time
            self._entry = entry = (sim.pid, exc)
            self._at = at
            sim.time_queue.add_element(at, entry)

    def _schedule(self, time: TimeType) -> None:
        sim = self.sim
        at = sim.time + time
        entry = (sim.pid, self.exc)
        if self._entry is None:
            self._entry = entry
            self._at = at
        elif self._others is None:  # the entry of another process is still queued
            self._others = [(at, entry)]
        else:
            self._others.append((at, entry))
        sim.time_queue.add_element(at, entry)

    def reschedule(self, time: TimeType) -> None:
        self.cleanup()
        self.time = time
        self._schedule(time)

    def cleanup(self) -> None:
        ''' Remove the exception entries this context queued for the running process.

        As the former sweep of the whole queue for (sim.pid, exc) did, it removes the
        entries of the process running cleanup() and leaves those queued for other
        processes (by their reschedule()). Each goes as the very tuple queued, from
        its own bucket, as a wait removes its timeout. An equal entry queued by other
        code stays queued in its place: that of another context sharing the exception
        object (e.g. the enclosing one of nested contexts created with the default
        exc, whose timeout the sweep lost) or a copy of exc sent to the process.
        '''
        if self.time is not None:
            entry = self._entry
            if entry is not None:
                sim = self.sim
                if entry[0] is sim.pid:
                    at = self._at
                    if at > sim.time:  # before the deadline: O(1) amortized
                        sim.time_queue.cancel_element(at, entry)
                    else:
                        sim._cancel_timeout(at, entry)
                    self._entry = None
                elif not self._at >= sim.time:  # dispatched already
                    self._entry = None
            if self._others is not None:
                self._cleanup_others()

    def _cleanup_others(self) -> None:
        sim = self.sim
        pid, now = sim.pid, sim.time
        kept = []
        for at, entry in self._others:
            if entry[0] is pid:
                if at > now:
                    sim.time_queue.cancel_element(at, entry)
                else:
                    sim._cancel_timeout(at, entry)
            elif at >= now:  # an earlier deadline has been dispatched already
                kept.append((at, entry))
        self._others = kept or None

    def set_interrupted(self) -> None:
        self._interrupted = True

    def interrupted(self) -> bool:
        return self._interrupted


class DSInterruptibleContext:
    def __init__(self, cond: CondType, *, sim: DSSimulation) -> None:
        self.sim = sim
        self.value: EventType = None
        self.cond = DSTransferableCondition(cond, transfer=lambda e: DSInterruptibleContextError(e))
        self._interrupted: bool = False

    def set_interrupted(self, value: EventType):
        self._interrupted = True
        self.value = value

    def interrupted(self) -> bool:
        return self._interrupted
