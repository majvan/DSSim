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

from dssim.base import DSComponent, EventType, TimeType, ISubscriber, IFuture, is_closed, is_created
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
    '''Takes the place of the generator / coroutine of a terminated DSLiteProcess
    which runs no more code: it ended (returned or raised), or it never ran any of
    its code and was closed (see DSLiteProcess.finish()).

    Such a process is not cleaned up, so the events still queued for it are
    delivered. Sent into the ended generator, such an event would raise
    StopIteration again and finish the process once more with None; a coroutine
    would raise RuntimeError. This stand-in ignores it, and DSLiteProcess.send()
    stays free of a "finished?" check on every live event.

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
    def __init__(self, schedulable: Union[Generator, Coroutine], *args: Any, **kwargs: Any) -> None:
        self._schedulable = schedulable
        self._scheduled = False
        # False, then the time schedule() queued the start-up entry for, then True once
        # started (see send()): a process terminated before it started removes that entry
        # from its time slot. A started process holds no time object.
        self._started: Union[bool, TimeType] = False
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
            # sim.schedule_event(time, None, self) inlined: it saves a call on every spawn,
            # and the time the start-up entry is queued for is kept (see _retire()).
            sim = self.sim
            start = sim.time + time
            if self._started is False:  # not started already by an event sent to it
                self._started = start
            sim.time_queue.add_element(start, (self, None))
        return self

    def signal(self, event: EventType) -> None:
        self.sim.signal(event, self)

    def started(self) -> bool:
        return self._started is True

    def finished(self) -> bool:
        return self._finished

    def _retire(self) -> bool:
        ''' Put the stand-in in place of a generator / coroutine which has not ended
        but runs no more code, and return True: one which never ran any of its code
        is closed first (that runs none of it, and a coroutine closed so is not
        reported as never awaited), and the start-up entry its own schedule()
        queued, while still queued, is removed from its time slot (any other is
        delivered to the stand-in, a no-op); one replaced at an earlier termination
        stays replaced. One which is suspended or running is left in place: False.
        '''
        schedulable = self._schedulable
        if schedulable.__class__ is _Returned:
            return True
        if not is_created(schedulable):
            return False  # suspended or running
        schedulable.close()
        start = self._started
        if start is not True and start is not False:
            # Only its time slot is searched. An entry taken out for dispatch already is
            # left in now_queue and delivered to the stand-in, a no-op.
            self.sim.time_queue.remove_element(start, (self, None))
            self._started = False
        # True: a first event sent to it failed (e.g. not None) and it has not run since;
        # where its start-up entry is queued is not known, it is delivered to the stand-in.
        self._schedulable = _Returned(self)
        return True

    def finish(self, value: EventType) -> EventType:
        ''' Terminate the process with `value` (its return value when it returned).

        When the generator / coroutine runs no more code - it returned or raised
        (also after abort()), it never ran any of its code (it is closed now, and the
        start-up entry its own schedule() queued removed from its time slot), or the
        stand-in took its place at an earlier termination - the queues are not
        searched, so terminating stays O(1) however many events are pending. Its
        wait timeouts are gone already (a wait removes its own), and any other event
        still queued for it is delivered later and ignored: a stand-in takes the
        place of the generator / coroutine and keeps value and started() as they are
        (see DSSimulation.cleanup()). Every finish() while the generator is suspended
        or running - e.g. called by another process, also again - removes everything
        queued for the process, as fail() does then: an event queued before must not
        resume the generator, which events sent later still can (abort() does not: it
        ignores a terminated process).
        '''
        self._finished = True
        self.value = value
        if is_closed(self._schedulable):  # returned or raised: the common case first
            self._schedulable = _Returned(self)
        elif not self._retire():
            self.sim.cleanup(self)
        return value

    def fail(self, exc: Exception) -> Exception:
        ''' Terminate the process with the exception `exc`; what is still queued for
        it is left or removed as by finish(). '''
        self._finished = True
        self.exc = exc
        if is_closed(self._schedulable):
            self._schedulable = _Returned(self)
        elif not self._retire():
            self.sim.cleanup(self)
        return exc

    def abort(self, exc: Optional[Exception] = None) -> None:
        ''' Abort the process with `exc` (by default a DSAbortException). One which has
        run none of its code is failed at once. Any other one gets the exception queued
        (sim.signal()), to be raised at its wait when it is delivered. A terminated
        process ignores abort() - also one terminated before it started, and one whose
        generator / coroutine was left waiting or running at its termination, which
        abort() does not resume. '''
        if self._finished:
            return
        if exc is None:
            exc = DSAbortException(self)
        if not self.started() or is_created(self._schedulable):
            # It has not run any of its code - also when its generator / coroutine refused
            # a first event sent to it - so it waits at no yield / await the exception
            # could be raised at.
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
