# Copyright 2023- majvan (majvan@gmail.com)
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
This file implements future class (see the paradigm in async programming).
'''
import sys
from typing import Any, Set, Optional, Generator, TYPE_CHECKING
from dssim.base import TimeType, EventType, EventRetType, SignalMixin, IFuture
from dssim.pubsub.base import DSAbortException, SubscriberMetadata
from dssim.pubsub.pubsub import DSCondSub, DSPub, TrackEvent


if TYPE_CHECKING:
    from dssim.simulation import DSSimulation


class DSFuture(DSCondSub, SignalMixin, IFuture):
    ''' Typical future which can be used in the simulations.
    A future can be 'signaled', i.e. finished.
    '''
    # Futures/processes keep simulator-owned dispatch semantics for completion
    # and failure paths (StopIteration/exception handling).
    supports_direct_send: bool = False
    # Set by finish() and fail(): a None result finishes the future too.
    _done: bool = False
    # Once done, a delivery changes the future no more (see finish()). A circuit and a
    # filter clear it: their finished() is their signaled state, which reset() re-arms.
    _done_ignores_deliveries: bool = True

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # We store the latest value or excpetion. Useful to check the status after finish.
        self.value: Any = None
        self.exc: Optional[Exception] = None
        self._finish_tx = DSPub(name=self.name+'.future', sim=self.sim)
    
    def create_metadata(self, **kwargs) -> SubscriberMetadata:
        self.meta = SubscriberMetadata()
        self.meta.cond.push(self)  # sending to self => signaling the end of future
        return self.meta

    def get_eps(self) -> Set[DSPub]:
        return {self._finish_tx,}

    def finished(self) -> bool:
        return self._done

    def abort(self, exc: Optional[Exception] = None) -> None:
        ''' Aborts an awaitable with an exception. A finished future ignores it, as it
        ignores every delivery (see finish()). '''
        if self._done and self._done_ignores_deliveries:
            return
        if exc is None:
            exc = DSAbortException(self)
        try:
            if self.supports_direct_send:
                self.send(exc)
            else:
                self.sim.send_object(self, exc)
        except StopIteration as e:  # a direct send() returned (sim.send_object() handles its own)
            self.finish(e.value)
        except Exception as e:
            self.fail(e)

    def __await__(self) -> Generator[EventType, EventType, EventType]:
        retval = None
        if not self.finished():
            retval = yield from self.sim.gwait(cond=self)
        if self.exc is not None:
            raise self.exc
        return retval

    def gwait(self, timeout: TimeType = float('inf'), val: EventRetType = True) -> Generator[EventType, EventType, EventType]:
        if self.finished():
            if self.exc is not None:
                raise self.exc
            return self
        retval = yield from self.sim.gwait(timeout=timeout, cond=self, val=val)
        if self.exc is not None:
            raise self.exc
        return retval

    async def wait(self, timeout: TimeType = float('inf'), val: EventRetType = True) -> EventType:
        if self.finished():
            if self.exc is not None:
                raise self.exc
            return self
        retval = await self.sim.wait(timeout=timeout, cond=self, val=val)
        if self.exc is not None:
            raise self.exc
        return retval

    def check_and_gwait(self, timeout: TimeType = float('inf'), val: EventRetType = True) -> Generator[EventType, EventType, EventType]:
        if self.finished():
            if self.exc is not None:
                raise self.exc
            return self
        with self.sim.observe_pre(self):
            retval = yield from self.sim.check_and_gwait(timeout=timeout, cond=self, val=val)
        if self.exc is not None:
            raise self.exc
        return retval

    async def check_and_wait(self, timeout: TimeType = float('inf'), val: EventRetType = True) -> EventType:
        if self.finished():
            if self.exc is not None:
                raise self.exc
            return self
        with self.sim.observe_pre(self):
            retval = await self.sim.check_and_wait(timeout=timeout, cond=self, val=val)
        if self.exc is not None:
            raise self.exc
        return retval

    def finish(self, value: EventType) -> EventType:
        ''' Finish the future with `value` and signal its finish endpoint.

        The queues are not searched for events still queued for the future, so
        finishing stays O(1) however many events are pending. Such an event is
        delivered later and ignored: once the future is finished - also with None,
        also by fail() - a delivery changes it no more, and the value or exception
        it finished with stays; abort() does nothing then. A delivery is told from
        an explicit call by the subscriber the simulation delivers to (sim.pid),
        whatever subclass or wrapper of send() or finish() it passes through: the
        run loop and sim.send_object() deliver so, and a publisher too while
        supports_direct_send stays False (the default; with True it calls send()
        directly). A direct call of send() is told by its caller: DSFuture.send()
        calling DSFuture.finish() itself. A direct call of send() which reaches
        finish() otherwise - a subclass's send() calls it, or finish() is overridden
        or wrapped - counts as explicit. An explicit finish() or fail() still sets a
        new value or exception and signals the endpoint again; neither clears the
        other, so after fail() an explicit finish() leaves the exception, which
        waiters still get.
        '''
        if self._done and self._done_ignores_deliveries:
            # send() calls finish() for every delivery and is left as it is (hot path), so
            # a delivery is told from an explicit call here: by the subscriber the
            # simulation delivers to, or by the caller.
            if self.sim.pid is self:
                return value
            caller = sys._getframe().f_back  # None for a caller without a Python frame
            if caller is not None and caller.f_code is _SEND_CODE:
                return value
        self.value = value
        self._done = True
        self.reset_cond()  # what sim.cleanup() did besides searching the queues
        self._finish_tx.signal(self)
        return value

    def fail(self, exc: Exception) -> Exception:
        ''' Fail the future with `exc` and signal its finish endpoint; the queues
        are not searched, and a delivery to a finished future changes it no more
        (see finish()). '''
        if self._done and self._done_ignores_deliveries and self.sim.pid is self:
            return exc
        self.exc = exc
        self._done = True
        self.reset_cond()
        self._finish_tx.signal(self)
        return exc

    @TrackEvent
    def send(self, event: EventType) -> EventType:
        self.finish(event)
        return event


_SEND_CODE = DSFuture.send.__closure__[DSFuture.send.__code__.co_freevars.index('fcn')].cell_contents.__code__
# ^ the send() which TrackEvent wraps: the caller by which finish() tells a direct delivery


# In the following, self is in fact of type DSSimulation, but PyLance makes troubles with variable types
class SimFutureMixin:
    def future(self: Any, *args: Any, **kwargs: Any) -> DSFuture:
        sim: DSSimulation = kwargs.pop('sim', self)
        if sim is not self:
            raise ValueError('The parameter sim in process() method should be set to the same simulation instance.')
        return DSFuture(*args, **kwargs, sim=sim)
