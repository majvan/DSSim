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
The light asyncio api implementation for dssim.
'''
import inspect
from dssim import DSSimulation, DSAbortException
from dssim import DSFuture, DSProcess, DSCallback
from dssim.pubsub import DSPub
# other imports
from dssim.pubsub.process import DSTimeoutContext
from dssim.pubsub.cond import DSCircuit, DSFilter
from contextlib import asynccontextmanager


class CancelledError(DSAbortException):
    def __init__(self, msg=None):
        super().__init__(None, msg=msg)
        if msg is not None:
            self.args = (msg,)  # as asyncio's CancelledError(msg): str() is the message


class InvalidStateError(Exception):
    pass


class Timeout(DSTimeoutContext):
    def expired(self):
        return self.interrupted()


class DSAsyncSimulation(DSSimulation):
    ''' Following is a mixin for asyncio event loop'''
    def run_forever(self):
        retval = self.run()
        return retval

    def run_until_complete(self, future):
        if inspect.iscoroutine(future):
            future = Task(future, sim=self)  # create a DSProcess, Task
            future.schedule(0)
        # The loop is required because we wait for event 'process' which is produced by the process finish().
        # However, other components may use the process as an event for inter-process communication
        while not future.finished():
            retval = self.run(future=future)
            # run() returns at an event equal to the future or, when no event is left before
            # the infinite time, sets the time to it: then nothing can run any more
            if self.time == float('inf') and not future.finished():
                raise RuntimeError('Event loop stopped before Future completed.')
        return future.result()

    def stop(self):
        return

    def is_running(self):
        return False
    
    def is_closed(self):
        return False
    
    def close(self):
        return False
    
    def call_later(self, delay, callback, *args, context=None):
        cb = DSCallback(lambda event: callback(*args), sim=self)
        self.schedule(max(0, delay), cb)
    
    def call_at(self, time, callback, *args, context=None):
        cb = DSCallback(lambda event: callback(*args), sim=self)
        self.schedule(max(0, time - self.time), cb)

    def create_task(self, coro):
        return Task(coro, sim=self).schedule(0)

    def create_future(self):
        return Future(sim=self)


class FutureAsyncMixin:
    ''' Extends a class with a asyncio's Future interface '''
    def result(self):
        if not self.finished():
            raise InvalidStateError()
        if self.exc is None:
            return self.value
        else:
            raise self.exc

    def done(self):
        return self.finished()

    def cancelled(self):
        return isinstance(self.exc, CancelledError)

    def add_done_callback(self, callback, * , context=None):
        if isinstance(callback, DSCallback):
            self._finish_tx.add_subscriber(callback, phase=DSPub.Phase.PRE)
        elif callable(callback):
            self._finish_tx.add_subscriber(DSCallback(callback, sim=self.sim), phase=DSPub.Phase.PRE)
        else:
            raise ValueError(f'Callback {callback} shall be a DSCallback or a callable')

    def remove_done_callback(self, callback):
        ''' Remove every registration of callback by add_done_callback() - compared with
        ==, as asyncio does - and return how many were removed. A done future removes
        none and returns 0, as asyncio's: its callbacks are due already. '''
        if self.finished():
            return 0
        phase = DSPub.Phase.PRE  # where add_done_callback() subscribes
        removed = 0
        for subscriber, refs in self._finish_tx.subs[phase]:
            wrapped = isinstance(subscriber, DSCallback) and subscriber.forward_method == callback
            if subscriber is callback or wrapped:
                for _ in range(refs):
                    self._finish_tx.remove_subscriber(subscriber, phase)
                removed += refs
        return removed

    def cancel(self, msg=None):
        if self.finished():
            return False
        self.abort(CancelledError(msg))
        return True
    
    def exception(self):
        if not self.finished():
            raise InvalidStateError()
        elif isinstance(self.exc, CancelledError):
            raise self.exc
        else:
            return self.exc
        
    def get_loop(self):
        return self.sim  


class Future(DSFuture, FutureAsyncMixin):
    def set_result(self, result):
        if self.finished():
            raise InvalidStateError()
        self.finish(result)

    def set_exception(self, exc):
        if self.finished():
            raise InvalidStateError()
        self.fail(exc)

    def cancel(self, msg=None):
        ''' Cancel the future as asyncio does: fail it with CancelledError, which result(),
        exception() and every await raise. The cancel() of the mixin, which a Task keeps,
        calls abort(): a Task gets the CancelledError raised inside its coroutine, but
        a DSFuture would finish with it as its value. '''
        if self.finished():
            return False
        self.fail(CancelledError(msg))
        return True

    def __await__(self):
        yield from super().__await__()
        return self.value


class Task(DSProcess, FutureAsyncMixin):
    ''' Following is an implementation of asyncio Task'''

    def __await__(self):
        ''' Return the result of the coroutine, as await of a Future does (DSFuture.__await__
        returns the task, which woke the awaiter, or None when the task was done). Its wait
        is inlined: a yield from DSFuture.__await__() costs a generator on every await. '''
        if not self.finished():
            yield from self.sim.gwait(cond=self)
        if self.exc is not None:
            raise self.exc
        return self.value

    def get_coro(self):
        return self.scheduled_generator

    def set_name(self, value):
        self.name = value

    def get_name(self):
        return self.name


class TaskGroup:
    def __init__(self):
        self.tasks = []
    
    async def __aenter__(self):
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        retval = await gather(*self.tasks)
        return retval
    
    def create_task(self, coro):
        task = create_task(coro)
        self.tasks.append(task)
        return task

def set_current_loop(simulation):
    DSAsyncSimulation.sim_singleton = simulation

def get_current_loop():
    if DSSimulation.sim_singleton is None:
        set_current_loop(DSAsyncSimulation())
    return DSSimulation.sim_singleton

def get_running_loop():
    return DSSimulation.sim_singleton

def get_event_loop():
    return get_current_loop()


async def gather(*coros_or_futures, return_exceptions=False):
    ''' Await the tasks and futures given - also a DSProcess or a DSFuture, but not a filter
    or a circuit - and the coroutines, each run as a Task (ensure_future()), and return
    their results in the order given, as asyncio.gather() does. With return_exceptions=False
    the first exception - a cancelled task or future raises its CancelledError - is raised
    as soon as it happens, and the others are not cancelled. With True, the exceptions are
    results in the list. '''
    loop = get_running_loop()
    futures = [ensure_future(c, loop=loop) for c in coros_or_futures]
    if not return_exceptions:
        for future in futures:  # those done already, in the order given
            if future.finished() and future.exc is not None:
                raise future.exc
    # A future or process signals its finish endpoint with itself: the identity tells which
    pending = {id(future): future for future in futures if not future.finished()}
    with loop.observe_pre(*pending.values()):
        while pending:
            event = await loop.wait(cond=lambda e: id(e) in pending)
            # Not found for a None event (a timeout left queued by an earlier wait), which
            # passes the conditions of any process
            future = pending.pop(id(event), None)
            if future is not None and future.exc is not None and not return_exceptions:
                raise future.exc
    if return_exceptions:
        return [future.value if future.exc is None else future.exc for future in futures]
    return [future.value for future in futures]

async def sleep(delay, result=None):
    loop = get_running_loop()
    await loop.sleep(delay)
    return result

async def wait_for(aw, timeout):
    async with _timeout(timeout) as cm:
        retval = await aw
    if cm.interrupted():
        raise TimeoutError()
    return retval

ALL_COMPLETED = 1
async def wait(aws, *, timeout=None, return_when=ALL_COMPLETED):
    loop = get_running_loop()
    filters = [DSFilter(c, sim=loop) for c in aws if inspect.iscoroutine(c)]
    if return_when == ALL_COMPLETED:
        f = DSCircuit(all, filters)
    else:
        f = DSCircuit(any, filters)
    wait_timeout = float('inf') if timeout is None else timeout
    retval = await f.wait(wait_timeout)
    return [retval[f] for f in filters]  # values have to be sorted by input order


@asynccontextmanager
async def timeout(delay):
    loop = get_running_loop()
    exc = TimeoutError()
    cm = Timeout(delay, sim=loop, exc=exc)
    try:
        yield cm
    except TimeoutError as e:
        if cm.exc is not e:
            raise
        cm.set_interrupted()
    finally:
        cm.cleanup()
_timeout = timeout

@asynccontextmanager
async def timeout_at(when):
    loop = get_running_loop()
    async with timeout(max(0, when - loop.time)) as cm:
        yield cm

def run(coro_or_future):
    loop = get_current_loop()
    retval = loop.run_until_complete(coro_or_future)
    return retval

def create_task(coro):
    loop = get_running_loop()
    return loop.create_task(coro)

def current_task():
    loop = get_running_loop()
    return loop.pid

def isfuture(obj):
    return isinstance(obj, DSFuture)

def ensure_future(obj, *, loop=None):
    async def wait_for_obj(obj):
        retval = await obj
        return retval
    
    if isinstance(obj, DSFuture):
        return obj
    loop = loop or get_running_loop()
    if inspect.iscoroutine(obj):
        return loop.create_task(obj)
    if inspect.isawaitable(obj):
        return loop.create_task(wait_for_obj(obj))
    raise TypeError(f'Parameter {obj}: an awaitable expected.')
