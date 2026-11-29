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
Lite process wrapper for LiteLayer2.

DSLiteProcess is a minimal schedulable wrapper around a generator/coroutine.
It intentionally avoids DSProcess/pubsub condition stack machinery.
'''
from __future__ import annotations

import inspect
import weakref
from typing import Any, Optional, Union, Generator, Coroutine, TYPE_CHECKING

from dssim.base import DSComponent, EventType, TimeType, ISubscriber, IFuture, is_closed
from dssim.pubsub.base import DSAbortException

if TYPE_CHECKING:
    from dssim.simulation import DSSimulation


class _Awaitable:
    def __init__(self, val: EventType = None) -> None:
        self.val = val

    def __await__(self) -> Generator[EventType, None, EventType]:
        retval = yield self.val
        return retval


class SimLiteWaitMixin:
    ''' Basic gwait/wait/sleep mixin for LiteLayer2 simulations.

    Provides lightweight wait primitives that work purely at the simulation
    layer — no conditions, no pubsub, no DSProcess.

    SimProcessMixin (when present in DSSimulation's MRO before this class)
    overrides these with full condition-aware versions.
    '''

    def gwait(self: "DSSimulation", timeout: TimeType = float('inf')) -> "Generator[EventType, EventType, EventType]":
        ''' Wait for up to *timeout* time units.
        Returns the first event delivered to the caller, or None on timeout.
        '''
        # Fast path for the common LiteLayer2 pattern: unbounded wait.
        # This avoids timeout bookkeeping and one extra call frame per wakeup.
        if timeout == float('inf'):
            event = yield None
            if isinstance(event, Exception):
                raise event
            return event
        # Finite timeout: inline _gwait_for_event to avoid an extra generator frame.
        abs_time = self.time + timeout
        # Keep the queued tuple: an early wake-up removes exactly it from its bucket.
        timeout_entry = (self.pid, None)
        self.time_queue.add_element(abs_time, timeout_entry)
        event: EventType = True
        try:
            event = yield None
            if isinstance(event, Exception):
                raise event
        finally:
            # A None event ends the wait like its timeout and leaves the timeout queued:
            # telling a None before the deadline apart would cost a time comparison on
            # every timeout which fires.
            if event is not None:
                if abs_time > self.time:  # before the deadline: O(1) amortized
                    self.time_queue.cancel_element(abs_time, timeout_entry)
                else:
                    self._cancel_timeout(abs_time, timeout_entry)
        return event

    async def wait(self: "DSSimulation", timeout: TimeType = float('inf')) -> EventType:
        ''' Async variant of gwait.
        Returns the first event delivered to the caller, or None on timeout.
        '''
        # Fast path for the common LiteLayer2 pattern: unbounded wait.
        # This avoids timeout bookkeeping and one extra call frame per wakeup.
        if timeout == float('inf'):
            event = await _Awaitable(None)
            if isinstance(event, Exception):
                raise event
            return event
        # Finite timeout: inline _wait_for_event to avoid an extra coroutine frame.
        abs_time = self.time + timeout
        # Keep the queued tuple: an early wake-up removes exactly it from its bucket.
        timeout_entry = (self.pid, None)
        self.time_queue.add_element(abs_time, timeout_entry)
        event: EventType = True
        try:
            event = await _Awaitable(None)
            if isinstance(event, Exception):
                raise event
        finally:
            # A None event leaves the timeout queued (see gwait()).
            if event is not None:
                if abs_time > self.time:  # before the deadline: O(1) amortized
                    self.time_queue.cancel_element(abs_time, timeout_entry)
                else:
                    self._cancel_timeout(abs_time, timeout_entry)
        return event

    def gsleep(self: "DSSimulation", timeout: TimeType = float('inf')) -> "Generator[EventType, EventType, EventType]":
        '''Sleep for up to *timeout* while ignoring non-exception events.'''
        if timeout == float('inf'):
            while True:
                _ = yield from self.gwait(float('inf'))
        end_time = self.time + timeout
        while True:
            remaining = end_time - self.time
            if remaining <= 0:
                return None
            event = yield from self.gwait(remaining)
            if event is None:
                return None

    async def sleep(self: "DSSimulation", timeout: TimeType = float('inf')) -> EventType:
        '''Async sleep variant; ignores non-exception events until timeout.'''
        if timeout == float('inf'):
            while True:
                _ = await self.wait(float('inf'))
        end_time = self.time + timeout
        while True:
            remaining = end_time - self.time
            if remaining <= 0:
                return None
            event = await self.wait(remaining)
            if event is None:
                return None


class _Returned:
    '''Takes the place of the generator / coroutine of a DSLiteProcess which returned.

    Such a process is not cleaned up (see DSLiteProcess.finish()), so the events
    still queued for it are delivered. Sent into the ended generator, such an event
    would raise StopIteration again and finish the process once more with None; a
    coroutine would raise RuntimeError. This stand-in ignores it, and
    DSLiteProcess.send() stays free of a "finished?" check on every live event.

    The process is referenced weakly: a strong reference would make every process
    which returned a reference cycle (process -> stand-in -> process), which only
    the cyclic garbage collector frees.
    '''
    __slots__ = ('_process', '_started', '_schedulable')

    def __init__(self, process: 'DSLiteProcess') -> None:
        self._process = weakref.ref(process)
        self._started = process._started
        self._schedulable = process._schedulable  # the ended generator / coroutine

    def send(self, event: EventType) -> EventType:
        process = self._process()
        if process is None:  # only when called on its own, with the process gone
            return None
        process._started = self._started  # undo what DSLiteProcess.send() has just set
        return process.value  # what DSLiteProcess.send() stores back: the value stays


class DSLiteProcess(DSComponent, ISubscriber, IFuture):
    '''A lightweight process object for LiteLayer2.

    The wrapped generator/coroutine is scheduled as an ISubscriber and receives
    events via ``send(event)``.
    '''
    # Set by abort() and by DSSimulation.send_object() when an exception propagated out
    # of send(): the process did not end by returning, so its termination which follows
    # removes everything still queued for it (see finish()).
    _cleanup_on_finish = False

    def __init__(self, schedulable: Union[Generator, Coroutine], *args: Any, **kwargs: Any) -> None:
        self._schedulable = schedulable
        self._scheduled = False
        self._started = False
        self._finished = False
        self.value: EventType = None
        self.exc: Optional[Exception] = None
        if inspect.iscoroutine(schedulable):
            if inspect.getcoroutinestate(schedulable) != inspect.CORO_CREATED:
                raise ValueError('The DSLiteProcess can be used only on non-started generators / coroutines')
        elif inspect.isgenerator(schedulable):
            if inspect.getgeneratorstate(schedulable) != inspect.GEN_CREATED:
                raise ValueError('The DSLiteProcess can be used only on non-started generators / coroutines')
        else:
            raise ValueError(f'The assigned code {schedulable} is not a generator, neither a coroutine.')
        super().__init__(*args, **kwargs)

    def send(self, event: EventType) -> EventType:
        self._started = True
        self.value = self._schedulable.send(event)
        return self.value

    def schedule(self, time: TimeType = 0) -> "DSLiteProcess":
        if not self._scheduled:
            self._scheduled = True
            self.sim.schedule_event(time, None, self)
        return self

    def signal(self, event: EventType) -> None:
        self.sim.signal(event, self)

    def started(self) -> bool:
        return self._started

    def finished(self) -> bool:
        return self._finished

    def finish(self, value: EventType) -> EventType:
        ''' Terminate the process with `value` (its return value when it returned).

        A process which returned normally - its generator / coroutine has ended,
        it was not aborted, no exception propagated out of it and it was not
        finished before - is not cleaned up: the queues are not searched, so
        terminating stays O(1) however many events are pending. Its wait timeouts
        are gone already (a wait removes its own), but any other event still queued
        for it is delivered later and ignored: the ended generator / coroutine is
        replaced by a stand-in which keeps value and started() as they are (see
        DSSimulation.cleanup()). Any other finish() - while the generator is still
        suspended or running (e.g. called by another process, which leaves the
        generator to be resumed by later events), after abort(), for a generator
        which died of an exception (see DSSimulation.send_object()), or again -
        removes everything queued for the process, as fail() always does.
        '''
        returned = not self._finished and not self._cleanup_on_finish and is_closed(self._schedulable)
        self._finished = True
        self.value = value
        if returned:
            self._schedulable = _Returned(self)
        else:
            self.sim.cleanup(self)
        return value

    def fail(self, exc: Exception) -> Exception:
        ''' Terminate the process with the exception `exc`; everything still queued
        for it is removed. '''
        self._finished = True
        self.exc = exc
        self.sim.cleanup(self)
        return exc

    def abort(self, exc: Optional[Exception] = None) -> None:
        if exc is None:
            exc = DSAbortException(self)
        self._cleanup_on_finish = True  # its termination removes what is still queued for it (see finish())
        if not self.started():
            self.fail(exc)
            return
        self.signal(exc)


class SimLiteProcessMixin:
    '''Lite schedule/process helpers.

    ``sim.schedule()`` stays lightweight and schedules raw generators /
    coroutines directly (via SimScheduleMixin).
    Use ``sim.process(...)`` when a DSLiteProcess object is required.
    '''

    def schedule(self: "DSSimulation", time: TimeType, schedulable: Any) -> Any:
        if isinstance(schedulable, DSLiteProcess):
            schedulable.schedule(time)
            return schedulable
        return super().schedule(time, schedulable)

    def process(self: Any, *args: Any, **kwargs: Any) -> DSLiteProcess:
        sim: "DSSimulation" = kwargs.pop('sim', self)
        if sim is not self:
            raise ValueError('The parameter sim in process() method should be set to the same simulation instance.')
        return DSLiteProcess(*args, **kwargs, sim=sim)
