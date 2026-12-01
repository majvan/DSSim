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
Tests for the waiters of the lite components: DSLiteQueue, DSLiteResource,
DSLiteUnitResource and DSLitePriorityResource.

A get or put which has to wait registers the waiting process with the component,
which hands the item (the unit, the slot) over to the first registered waiter by
sending it into the process. An exception which ends the wait - abort(), the
exception of a timeout context, a preemption, another exception sent to the
process, or its generator / coroutine being closed - withdraws exactly that
registration on its way out, at once. A registration left behind made the
component hand the next item to a process which no longer waited for it: a
terminated process ignored it and a live one took it as an unrelated wake-up, so
the item was lost and the waiters behind it never got it.

The timeout of a resource's get / put withdraws its waiter as well, and wakes it
with 0. A resource serves its waiters in order: one at the head which asks for more
than is available holds up those behind it until it is served or withdrawn.
'''
import unittest

from dssim import (DSSimulation, LiteLayer2, PubSubLayer2, TQBinTree, TQBisect, DSAbortException,
                   DSLiteAgent, DSLiteResource, DSLiteUnitResource, DSLitePriorityResource)
from dssim.lite import DSLiteQueue

QUEUES = (TQBinTree, TQBisect)
RESOURCES = (DSLiteResource, DSLiteUnitResource, DSLitePriorityResource)
MULTI_UNIT = (DSLiteResource, DSLitePriorityResource)  # their gets / puts ask for any amount


def _sim(layer, tq):
    return DSSimulation(layer2=layer, timequeue=tq)


def _close(made):
    ''' Close the generators / coroutines a test created (a no-op for those which ended). '''
    for schedulable in made:
        schedulable.close()


def _end_wait(test, sim, how, process, schedulable):
    ''' End the wait of `process` running `schedulable` at the current time and run on to 2:
    abort() (its exception propagates out of run() when 'uncaught', and run() is resumed), an
    exception other code sends it (e.g. a deadline), or close its generator / coroutine. '''
    if how == 'exception':
        sim.signal(KeyError('deadline'), process)
    elif how == 'close':
        schedulable.close()
    else:
        process.abort()
    if how == 'abort uncaught':
        with test.assertRaises(DSAbortException):
            sim.run(2)
    sim.run(2)


def _ended(how):
    ''' What the waiter logs when the exception reaches it at 1 (a closed one logs nothing). '''
    if how == 'close':
        return []
    return [('ended', 1, 'KeyError' if how == 'exception' else 'DSAbortException')]


# ---------------------------------------------------------------------------
# DSLiteQueue: getters
# ---------------------------------------------------------------------------

class TestQueueGetter(unittest.TestCase):

    def test1_aborted_agent(self):
        ''' An agent waiting in gpop() of an empty queue is aborted and returns. The item put
        later goes to the consumer waiting behind it, not to the agent's ended process. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)
                queue = sim.queue(capacity=1)
                got = []

                class A(DSLiteAgent):
                    def process(self):
                        try:
                            yield from self.gpop(queue)
                        except DSAbortException:
                            return 'aborted'

                def consumer():
                    got.append((yield from queue.gget()))

                a = A(sim=sim)
                made = [a.scheduled_process._schedulable, consumer()]
                try:
                    sim.schedule(0, made[1])
                    sim.run(1)
                    registered = list(queue._getters)
                    a.scheduled_process.abort()
                    sim.run(2)
                    withdrawn = list(queue._getters)
                    queue.put_nowait('x')
                    sim.run(10)
                    self.assertEqual(got, ['x'])
                    self.assertEqual(a.scheduled_process.value, 'aborted')
                    self.assertEqual(registered, [a.scheduled_process, made[1]])
                    self.assertEqual(withdrawn, [made[1]])
                    self.assertEqual((list(queue._getters), len(queue)), ([], 0))
                finally:
                    _close(made)

    def test2_process(self):
        ''' A DSLiteProcess waiting in gget() catches the exception of abort() and waits
        elsewhere, lets it propagate, catches an exception other code sent it, or its
        generator is closed. The item put later goes to the consumer behind it; the process
        neither gets it nor is woken by it. '''
        for how in ('abort', 'abort uncaught', 'exception', 'close'):
            for tq in QUEUES:
                with self.subTest(how=how, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    queue = sim.queue()
                    log = []

                    def getter():
                        try:
                            item = yield from queue.gget()
                            log.append(('got', sim.time, item))
                        except (DSAbortException, KeyError) as exc:
                            log.append(('ended', sim.time, type(exc).__name__))
                            if how == 'abort uncaught':
                                raise
                            event = yield from sim.gwait(100)
                            log.append(('woke', sim.time, event))

                    def consumer():
                        item = yield from queue.gget()
                        log.append(('consumer got', sim.time, item))

                    made = [getter(), consumer()]
                    try:
                        p = sim.process(made[0]).schedule(0)
                        sim.schedule(0, made[1])
                        sim.run(1)
                        _end_wait(self, sim, how, p, made[0])
                        withdrawn = list(queue._getters)
                        queue.put_nowait('x')
                        sim.run(10)
                        self.assertEqual(log, _ended(how) + [('consumer got', 2, 'x')])
                        self.assertEqual(withdrawn, [made[1]])
                        self.assertEqual((list(queue._getters), len(queue)), ([], 0))
                    finally:
                        _close(made)

    def test3_timeout_context(self):
        ''' DSLiteQueue in a PubSubLayer2 simulation: the exception of a sim.timeout() context
        ends the wait in gget(). The item put later goes to the consumer behind it. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                queue = DSLiteQueue(sim=sim)
                log = []

                def impatient():
                    with sim.timeout(1) as cm:
                        item = yield from queue.gget()
                        log.append(('got', sim.time, item))
                    log.append(('gave up', sim.time, cm.interrupted()))
                    event = yield from sim.gwait(100)
                    log.append(('woke', sim.time, event))

                def consumer():
                    item = yield from queue.gget()
                    log.append(('consumer got', sim.time, item))

                made = [impatient(), consumer()]
                try:
                    for schedulable in made:
                        sim.schedule(0, schedulable)
                    sim.run(2)
                    waiting = len(queue._getters)
                    queue.put_nowait('x')
                    sim.run(10)
                    self.assertEqual(log, [('gave up', 1, True), ('consumer got', 2, 'x')])
                    self.assertEqual(waiting, 1)
                    self.assertEqual((list(queue._getters), len(queue)), ([], 0))
                finally:
                    _close(made)

    def test4_same_time_step(self):
        ''' The queue hands an item over by sending it into the waiting getter, so the getter
        has it before anything else runs: the exception of abort() and the item reach it in
        the order they were queued in the time step. Aborted first, the getter is withdrawn
        and the item goes to the next one; the item first, the getter has it and the exception
        ends its next wait. The item is neither lost nor handed over twice. '''
        for order in ('abort first', 'item first'):
            for tq in QUEUES:
                with self.subTest(order=order, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    queue = sim.queue()
                    log = []

                    def getter(name):
                        try:
                            item = yield from queue.gget()
                            log.append((name, 'got', item))
                            yield from sim.gwait(100)
                        except DSAbortException:
                            log.append((name, 'aborted'))

                    made = [getter('g1'), getter('g2')]
                    try:
                        p1, p2 = (sim.process(schedulable).schedule(0) for schedulable in made)
                        sim.run(1)
                        if order == 'abort first':
                            p1.abort()
                            queue.put_nowait('x')
                        else:
                            queue.put_nowait('x')
                            p1.abort()
                        sim.run(10)
                        if order == 'abort first':
                            self.assertEqual(log, [('g1', 'aborted'), ('g2', 'got', 'x')])
                            self.assertEqual(list(queue._getters), [])
                        else:
                            self.assertEqual(log, [('g1', 'got', 'x'), ('g1', 'aborted')])
                            self.assertEqual(list(queue._getters), [p2])
                        self.assertEqual(len(queue), 0)
                    finally:
                        _close(made)

    def test5_preempted(self):
        ''' A process holding a unit of a preemptive priority resource waits in gget(); a
        request of a higher priority preempts it, which ends the wait. The item put later goes
        to the consumer behind it. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)
                queue = sim.queue()
                machine = sim.priority_resource(amount=1, capacity=1, preemptive=True)
                log = []

                def victim():
                    yield from machine.gget(priority=5)
                    try:
                        item = yield from queue.gget()
                        log.append(('got', sim.time, item))
                    except machine.Preempted:
                        log.append(('preempted', sim.time))
                        event = yield from sim.gwait(100)
                        log.append(('woke', sim.time, event))

                def urgent():
                    yield from sim.gwait(1)
                    yield from machine.gget(priority=1)
                    log.append(('urgent', sim.time))

                def consumer():
                    item = yield from queue.gget()
                    log.append(('consumer got', sim.time, item))

                made = [victim(), urgent(), consumer()]
                try:
                    for schedulable in made:
                        sim.schedule(0, schedulable)
                    sim.run(2)
                    queue.put_nowait('x')
                    sim.run(10)
                    self.assertEqual(log, [('urgent', 1), ('preempted', 1), ('consumer got', 2, 'x')])
                    self.assertEqual((list(queue._getters), len(queue)), ([], 0))
                finally:
                    _close(made)

    def test6_withdrawn_from_the_right(self):
        ''' A getter registers the process itself, so the registration of the wait which ended
        is the latest one of the process, and it is withdrawn from the right. An earlier one
        stays in its place: here that of a get which an unrelated event woke (it returned the
        event as the item and stays registered, a limitation of the unconditional lite wait). '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)
                queue = sim.queue()
                log = []

                def getter():
                    log.append(('woken by', (yield from queue.gget())))
                    yield from sim.gwait(2)  # until 3; the other getter registers at 2
                    try:
                        yield from queue.gget()
                    except DSAbortException:
                        log.append(('ended', sim.time))

                def other():
                    yield from sim.gwait(2)
                    yield from queue.gget()

                made = [getter(), other()]
                try:
                    g, o = (sim.schedule(0, schedulable) for schedulable in made)
                    sim.run(1)
                    sim.signal('poke', g)
                    sim.run(4)
                    registered = list(queue._getters)
                    sim.signal(DSAbortException(), g)
                    sim.run(5)
                    self.assertEqual(log, [('woken by', 'poke'), ('ended', 4)])
                    self.assertEqual(registered, [g, o, g])
                    self.assertEqual(list(queue._getters), [g, o])
                finally:
                    _close(made)


# ---------------------------------------------------------------------------
# DSLiteQueue: putters
# ---------------------------------------------------------------------------

class TestQueuePutter(unittest.TestCase):

    def test1_process(self):
        ''' A putter waiting for a slot of a full queue: an agent in genter() which is aborted,
        or a DSLiteProcess which catches the exception of abort() and waits elsewhere, lets it
        propagate, catches an exception other code sent it, or whose generator is closed. Its
        item is not put: the slot opened later goes to the putter waiting behind it. '''
        for how in ('agent', 'abort', 'abort uncaught', 'exception', 'close'):
            for tq in QUEUES:
                with self.subTest(how=how, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    queue = sim.queue(capacity=1)
                    queue.put_nowait('first')
                    log = []

                    class Agent(DSLiteAgent):
                        def process(self):
                            try:
                                yield from self.genter(queue, 'withdrawn')
                                log.append(('put', sim.time))
                            except DSAbortException:
                                log.append(('ended', sim.time, 'DSAbortException'))
                                return 'aborted'

                    def putter():
                        try:
                            yield from queue.gput('withdrawn')
                            log.append(('put', sim.time))
                        except (DSAbortException, KeyError) as exc:
                            log.append(('ended', sim.time, type(exc).__name__))
                            if how == 'abort uncaught':
                                raise
                            event = yield from sim.gwait(100)
                            log.append(('woke', sim.time, event))

                    def other():
                        yield from queue.gput('other')
                        log.append(('other put', sim.time))

                    if how == 'agent':
                        p = Agent(sim=sim).scheduled_process
                        made = [p._schedulable, other()]
                    else:
                        made = [putter(), other()]
                        p = sim.process(made[0]).schedule(0)
                    try:
                        sim.schedule(0, made[1])
                        sim.run(1)
                        registered = [item for _, item in queue._putters]
                        _end_wait(self, sim, 'abort' if how == 'agent' else how, p, made[0])
                        withdrawn = [item for _, item in queue._putters]
                        taken = [queue.get_nowait()]  # opens the slot
                        sim.run(10)
                        taken.append(queue.get_nowait())
                        self.assertEqual(taken, ['first', 'other'])
                        self.assertEqual(log, _ended(how) + [('other put', 2)])
                        self.assertEqual((registered, withdrawn), (['withdrawn', 'other'], ['other']))
                        self.assertEqual((list(queue._putters), len(queue)), ([], 0))
                    finally:
                        _close(made)

    def test2_timeout_context(self):
        ''' DSLiteQueue in a PubSubLayer2 simulation: the exception of a sim.timeout() context
        ends the wait in gput(). Its item is not put; the slot goes to the putter behind it. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                queue = DSLiteQueue(capacity=1, sim=sim)
                queue.put_nowait('first')
                log = []

                def impatient():
                    with sim.timeout(1) as cm:
                        yield from queue.gput('withdrawn')
                        log.append(('put', sim.time))
                    log.append(('gave up', sim.time, cm.interrupted()))
                    event = yield from sim.gwait(100)
                    log.append(('woke', sim.time, event))

                def other():
                    yield from queue.gput('other')
                    log.append(('other put', sim.time))

                made = [impatient(), other()]
                try:
                    for schedulable in made:
                        sim.schedule(0, schedulable)
                    sim.run(2)
                    withdrawn = [item for _, item in queue._putters]
                    taken = [queue.get_nowait()]
                    sim.run(10)
                    taken.append(queue.get_nowait())
                    self.assertEqual(taken, ['first', 'other'])
                    self.assertEqual(log, [('gave up', 1, True), ('other put', 2)])
                    self.assertEqual(withdrawn, ['other'])
                    self.assertEqual((list(queue._putters), len(queue)), ([], 0))
                finally:
                    _close(made)

    def test3_withdrawn_by_identity(self):
        ''' A putter registers the (process, item) pair it queues, and exactly that pair is
        withdrawn, found by identity: comparing the pairs with == compares the items when the
        processes are the same, which can raise (as for numpy arrays). Here they are: a putter
        which an unrelated event woke returns as if it had put its item, and its first pair
        stays registered (a limitation of the unconditional lite wait) when it puts again. '''

        class Item:
            def __eq__(self, other):
                raise TypeError('the truth value of the comparison is ambiguous')
            __hash__ = object.__hash__

        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)
                queue = sim.queue(capacity=1)
                queue.put_nowait('first')
                stale, withdrawn = Item(), Item()
                log = []

                def putter():
                    yield from queue.gput(stale)  # woken by 'poke', not by a slot
                    try:
                        yield from queue.gput(withdrawn)
                    except DSAbortException:
                        log.append(('ended', sim.time))
                        yield from sim.gwait(100)

                made = [putter()]
                try:
                    p = sim.process(made[0]).schedule(0)
                    sim.run(1)
                    sim.signal('poke', p)
                    sim.run(2)
                    registered = [id(item) for _, item in queue._putters]
                    p.abort()
                    sim.run(3)
                    self.assertEqual(log, [('ended', 2)])
                    self.assertEqual(registered, [id(stale), id(withdrawn)])
                    self.assertEqual([id(item) for _, item in queue._putters], [id(stale)])
                finally:
                    _close(made)

    def test4_same_time_step(self):
        ''' The queue puts the item of the first waiting putter into the buffer and wakes it
        before anything else runs. Aborted first, the putter is withdrawn and its item is not
        put; the slot first, its item is put once and the exception ends its next wait. '''
        for order in ('abort first', 'slot first'):
            for tq in QUEUES:
                with self.subTest(order=order, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    queue = sim.queue(capacity=1)
                    queue.put_nowait('first')
                    log = []

                    def putter(name):
                        try:
                            yield from queue.gput(name)
                            log.append((name, 'put'))
                            yield from sim.gwait(100)
                        except DSAbortException:
                            log.append((name, 'aborted'))

                    made = [putter('p1'), putter('p2')]
                    try:
                        p1, p2 = (sim.process(schedulable).schedule(0) for schedulable in made)
                        sim.run(1)
                        if order == 'abort first':
                            p1.abort()
                            taken = queue.get_nowait()
                        else:
                            taken = queue.get_nowait()
                            p1.abort()
                        sim.run(10)
                        self.assertEqual(taken, 'first')
                        if order == 'abort first':
                            self.assertEqual(log, [('p1', 'aborted'), ('p2', 'put')])
                            self.assertEqual((list(queue), list(queue._putters)), (['p2'], []))
                        else:
                            self.assertEqual(log, [('p1', 'put'), ('p1', 'aborted')])
                            self.assertEqual((list(queue), list(queue._putters)), (['p1'], [(p2, 'p2')]))
                    finally:
                        _close(made)


# ---------------------------------------------------------------------------
# DSLiteResource, DSLiteUnitResource, DSLitePriorityResource
# ---------------------------------------------------------------------------

def _resource(sim, cls, op):
    ''' A resource on which `op` ('get' or 'put') of one unit waits. '''
    if op == 'get':
        return cls(amount=0, capacity=2, sim=sim)
    return cls(amount=1, capacity=1, sim=sim)


def _release(resource, op):
    ''' Make one unit available to the waiters of `op`. '''
    return resource.put_nowait() if op == 'get' else resource.get_nowait()


def _release_n(resource, op, amount):
    ''' Make `amount` units available to the waiters of `op`. '''
    return resource.put_n_nowait(amount) if op == 'get' else resource.get_n_nowait(amount)


def _waiters(resource, op):
    return len(resource._getters if op == 'get' else resource._putters)


def _resource_kinds(styles=('generator', 'coroutine'), classes=RESOURCES):
    for cls in classes:
        for op in ('get', 'put'):
            for style in styles:
                for tq in QUEUES:
                    yield cls, op, style, tq


class TestResources(unittest.TestCase):

    def test1_ended_wait(self):
        ''' A process waiting in gget() of an empty resource or in gput() of a full one (in
        get() / put() of a coroutine) catches the exception of abort() and waits elsewhere,
        lets it propagate, or its generator / coroutine is closed. The unit released later
        goes to the waiter behind it; the process neither gets it nor is woken by it. '''
        for how in ('abort', 'abort uncaught', 'close'):
            for cls, op, style, tq in _resource_kinds():
                with self.subTest(how=how, resource=cls.__name__, op=op, style=style, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    res = _resource(sim, cls, op)
                    log = []

                    def victim_g():
                        try:
                            yield from (res.gget() if op == 'get' else res.gput())
                        except DSAbortException as exc:
                            log.append(('ended', sim.time, type(exc).__name__))
                            if how == 'abort uncaught':
                                raise
                            event = yield from sim.gwait(100)
                            log.append(('woke', sim.time, event))

                    async def victim_c():
                        try:
                            await (res.get() if op == 'get' else res.put())
                        except DSAbortException as exc:
                            log.append(('ended', sim.time, type(exc).__name__))
                            if how == 'abort uncaught':
                                raise
                            event = await sim.wait(100)
                            log.append(('woke', sim.time, event))

                    def other():
                        got = yield from (res.gget() if op == 'get' else res.gput())
                        log.append(('other', sim.time, got))

                    made = [victim_g() if style == 'generator' else victim_c(), other()]
                    try:
                        victim = sim.process(made[0]).schedule(0)
                        sim.schedule(0, made[1])
                        sim.run(1)
                        registered = _waiters(res, op)
                        _end_wait(self, sim, how, victim, made[0])
                        withdrawn = _waiters(res, op)
                        _release(res, op)
                        sim.run(10)
                        self.assertEqual(log, _ended(how) + [('other', 2, 1)])
                        self.assertEqual(res.amount, 0 if op == 'get' else 1)
                        self.assertEqual((registered, withdrawn, _waiters(res, op)), (2, 1, 0))
                    finally:
                        _close(made)

    def test2_timeout_of_an_aborted_wait(self):
        ''' gget(timeout=...) / gput(timeout=...) (get() / put() of a coroutine) queue a
        timeout which wakes the waiter with 0. The exception of abort() withdraws the waiter at
        once, and its timeout does not wake the process, which waits elsewhere then. '''
        for cls, op, style, tq in _resource_kinds():
            with self.subTest(resource=cls.__name__, op=op, style=style, tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)
                res = _resource(sim, cls, op)
                log = []

                def victim_g():
                    try:
                        yield from (res.gget(timeout=5) if op == 'get' else res.gput(timeout=5))
                    except DSAbortException:
                        log.append(('aborted', sim.time))
                        event = yield from sim.gwait(100)
                        log.append(('woke', sim.time, event))

                async def victim_c():
                    try:
                        await (res.get(timeout=5) if op == 'get' else res.put(timeout=5))
                    except DSAbortException:
                        log.append(('aborted', sim.time))
                        event = await sim.wait(100)
                        log.append(('woke', sim.time, event))

                made = [victim_g() if style == 'generator' else victim_c()]
                try:
                    victim = sim.process(made[0]).schedule(0)
                    sim.run(1)
                    victim.abort()
                    sim.run(2)
                    withdrawn = _waiters(res, op)
                    sim.run(20)
                    self.assertEqual(log, [('aborted', 1)])
                    self.assertEqual(withdrawn, 0)
                    self.assertEqual(res.amount, 0 if op == 'get' else 1)
                finally:
                    _close(made)

    def test3_timeout_context(self):
        ''' The lite resources in a PubSubLayer2 simulation: the exception of a sim.timeout()
        context ends the wait. The unit released later goes to the waiter behind it. '''
        for cls, op, style, tq in _resource_kinds():
            with self.subTest(resource=cls.__name__, op=op, style=style, tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                res = _resource(sim, cls, op)
                log = []

                def impatient_g():
                    with sim.timeout(1) as cm:
                        yield from (res.gget() if op == 'get' else res.gput())
                        log.append(('got', sim.time))
                    log.append(('gave up', sim.time, cm.interrupted()))
                    event = yield from sim.gwait(100)
                    log.append(('woke', sim.time, event))

                async def impatient_c():
                    with sim.timeout(1) as cm:
                        await (res.get() if op == 'get' else res.put())
                        log.append(('got', sim.time))
                    log.append(('gave up', sim.time, cm.interrupted()))
                    event = await sim.wait(100)
                    log.append(('woke', sim.time, event))

                def other():
                    got = yield from (res.gget() if op == 'get' else res.gput())
                    log.append(('other', sim.time, got))

                made = [impatient_g() if style == 'generator' else impatient_c(), other()]
                try:
                    for schedulable in made:
                        sim.schedule(0, schedulable)
                    sim.run(2)
                    withdrawn = _waiters(res, op)
                    _release(res, op)
                    sim.run(10)
                    self.assertEqual(log, [('gave up', 1, True), ('other', 2, 1)])
                    self.assertEqual(res.amount, 0 if op == 'get' else 1)
                    self.assertEqual((withdrawn, _waiters(res, op)), (1, 0))
                finally:
                    _close(made)

    def test4_same_time_step(self):
        ''' A resource hands a unit over by sending it into the waiting process, which has it
        before anything else runs. Aborted first, the waiter is withdrawn and the unit goes to
        the next one; the unit first, the waiter has it and the exception ends its next wait.
        The unit is neither lost nor handed over twice. '''
        for order in ('abort first', 'unit first'):
            for cls, op, _, tq in _resource_kinds(styles=('generator',)):
                with self.subTest(order=order, resource=cls.__name__, op=op, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    res = _resource(sim, cls, op)
                    log = []

                    def waiter(name):
                        try:
                            got = yield from (res.gget() if op == 'get' else res.gput())
                            log.append((name, 'got', got))
                            yield from sim.gwait(100)
                        except DSAbortException:
                            log.append((name, 'aborted'))

                    made = [waiter('w1'), waiter('w2')]
                    try:
                        w1, _ = (sim.process(schedulable).schedule(0) for schedulable in made)
                        sim.run(1)
                        if order == 'abort first':
                            w1.abort()
                            _release(res, op)
                        else:
                            _release(res, op)
                            w1.abort()
                        sim.run(10)
                        if order == 'abort first':
                            self.assertEqual(log, [('w1', 'aborted'), ('w2', 'got', 1)])
                            self.assertEqual(_waiters(res, op), 0)
                        else:
                            self.assertEqual(log, [('w1', 'got', 1), ('w1', 'aborted')])
                            self.assertEqual(_waiters(res, op), 1)
                        self.assertEqual(res.amount, 0 if op == 'get' else 1)
                    finally:
                        _close(made)

    def test5_withdrawn_head(self):
        ''' A resource serves its waiters in order, so one at the head which asks for more than is
        available holds up those behind it. Withdrawn by an exception, it holds them up no more:
        what is available goes to them at once, not at a later put / get. '''
        for how in ('abort', 'close'):
            for cls in (DSLiteResource, DSLitePriorityResource):
                for op in ('get', 'put'):
                    for tq in QUEUES:
                        with self.subTest(how=how, resource=cls.__name__, op=op, tq=tq.__name__):
                            sim = _sim(LiteLayer2, tq)
                            res = cls(amount=0 if op == 'get' else 10, capacity=10, sim=sim)
                            log = []

                            def big():
                                try:
                                    yield from (res.gget_n(amount=5) if op == 'get' else res.gput_n(amount=5))
                                except DSAbortException:
                                    log.append(('big ended', sim.time))

                            def small():
                                got = yield from (res.gget_n(amount=1) if op == 'get' else res.gput_n(amount=1))
                                log.append(('small', sim.time, got))

                            made = [big(), small()]
                            try:
                                p = sim.process(made[0]).schedule(0)
                                sim.schedule(0, made[1])
                                sim.run(1)
                                if op == 'get':
                                    res.put_n_nowait(3)  # 3 available: the head asks for 5
                                else:
                                    res.get_n_nowait(3)  # 3 free: the head puts 5
                                sim.run(2)
                                held_up = list(log)
                                if how == 'abort':
                                    p.abort()
                                else:
                                    made[0].close()
                                sim.run(10)
                                self.assertEqual(held_up, [])
                                self.assertEqual(log, ([('big ended', 2)] if how == 'abort' else []) + [('small', 2, 1)])
                                self.assertEqual(res.amount, 2 if op == 'get' else 8)
                                self.assertEqual((len(res._getters), len(res._putters)), (0, 0))
                            finally:
                                _close(made)

    def test6_timed_out_head(self):
        ''' The timeout of the waiter at the head withdraws it as an exception does and wakes it
        with 0, once. It holds up those behind it no more: what is available goes to them at once,
        not at a later put / get, and each of them is woken once. '''
        for cls, op, style, tq in _resource_kinds(classes=MULTI_UNIT):
            with self.subTest(resource=cls.__name__, op=op, style=style, tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)
                res = cls(amount=0 if op == 'get' else 10, capacity=10, sim=sim)
                log = []

                def waiter_g(name, **kw):
                    got = yield from (res.gget_n(**kw) if op == 'get' else res.gput_n(**kw))
                    log.append((name, sim.time, got))
                    event = yield from sim.gwait(100)  # logs a second wake-up
                    log.append((name, 'woke', sim.time, event))

                async def waiter_c(name, **kw):
                    got = await (res.get_n(**kw) if op == 'get' else res.put_n(**kw))
                    log.append((name, sim.time, got))
                    event = await sim.wait(100)
                    log.append((name, 'woke', sim.time, event))

                waiter = waiter_g if style == 'generator' else waiter_c
                made = [waiter('big', amount=5, timeout=2), waiter('small', amount=1)]
                try:
                    sim.process(made[0]).schedule(0)
                    sim.schedule(0, made[1])
                    sim.run(1)
                    _release_n(res, op, 3)  # 3 available / free: the head asks for 5
                    sim.run(2)
                    held_up = list(log)
                    sim.run(10)
                    self.assertEqual(held_up, [])
                    self.assertEqual(log, [('big', 2, 0), ('small', 2, 1)])
                    self.assertEqual(res.amount, 2 if op == 'get' else 8)
                    self.assertEqual((len(res._getters), len(res._putters)), (0, 0))
                finally:
                    _close(made)

    def test7_timeout_and_dispatch_in_one_time_step(self):
        ''' The timeout of the waiter at the head (5 units) fires in the time step of a dispatch
        which a release of 3 or 8 units requested, all at 2. A timeout queued in an earlier step
        fires ahead of the dispatch: it wakes the waiter with 0, and the dispatch serves only the
        waiter behind (1 unit). A timeout of 0 queued in the step fires after the dispatch. When
        8 are released, the dispatch serves both waiters, and the timeout neither wakes the first
        one again nor withdraws anyone. When 3, the first one holds up the dispatch; its timeout
        wakes it with 0 and requests another dispatch, which serves the waiter behind. Either way
        each waiter is woken once. '''
        for order in ('timeout first', 'dispatch first'):
            for released in (3, 8):
                for cls, op, _, tq in _resource_kinds(styles=('generator',), classes=MULTI_UNIT):
                    with self.subTest(order=order, released=released, resource=cls.__name__, op=op, tq=tq.__name__):
                        sim = _sim(LiteLayer2, tq)
                        res = cls(amount=0 if op == 'get' else 10, capacity=10, sim=sim)
                        start, timeout = (0, 2) if order == 'timeout first' else (2, 0)
                        log = []

                        def waiter(name, **kw):
                            got = yield from (res.gget_n(**kw) if op == 'get' else res.gput_n(**kw))
                            log.append((name, sim.time, got))
                            event = yield from sim.gwait(100)  # logs a second wake-up
                            log.append((name, 'woke', sim.time, event))

                        def releaser():
                            # Wakes at 2: ahead of a timeout queued at 0 (it runs first at 0),
                            # behind the waiters which start at 2.
                            yield from sim.gwait(2)
                            _release_n(res, op, released)

                        made = [releaser(), waiter('big', amount=5, timeout=timeout), waiter('small', amount=1)]
                        try:
                            sim.schedule(0, made[0])
                            sim.process(made[1]).schedule(start)
                            sim.schedule(start, made[2])
                            sim.run(10)
                            big = 5 if (order, released) == ('dispatch first', 8) else 0
                            self.assertEqual(log, [('big', 2, big), ('small', 2, 1)])
                            self.assertEqual(res.amount, released - 1 - big if op == 'get' else 10 - released + 1 + big)
                            self.assertEqual((len(res._getters), len(res._putters)), (0, 0))
                        finally:
                            _close(made)

    def test8_timed_out_waiter_which_raises(self):
        ''' The timeout withdraws its waiter before it wakes it with 0: a waiter which then
        raises - the exception propagates out of run() - leaves no registration behind, and
        what becomes available goes to the waiter behind it. '''
        for layer in (LiteLayer2, PubSubLayer2):
            for cls, op, style, tq in _resource_kinds(classes=MULTI_UNIT):
                with self.subTest(layer=layer[0].__name__, resource=cls.__name__, op=op, style=style, tq=tq.__name__):
                    sim = _sim(layer, tq)
                    res = cls(amount=0 if op == 'get' else 10, capacity=10, sim=sim)
                    log = []

                    def waiter_g(name, **kw):
                        got = yield from (res.gget_n(**kw) if op == 'get' else res.gput_n(**kw))
                        log.append((name, sim.time, got))
                        if 'timeout' in kw:
                            raise KeyError(name)

                    async def waiter_c(name, **kw):
                        got = await (res.get_n(**kw) if op == 'get' else res.put_n(**kw))
                        log.append((name, sim.time, got))
                        if 'timeout' in kw:
                            raise KeyError(name)

                    waiter = waiter_g if style == 'generator' else waiter_c
                    made = [waiter('timed out', amount=1, timeout=2), waiter('behind', amount=1)]
                    try:
                        sim.schedule(0, sim.process(made[0]) if layer is LiteLayer2 else made[0])
                        sim.schedule(0, made[1])
                        with self.assertRaises(KeyError):
                            sim.run(3)
                        sim.run(3)
                        _release_n(res, op, 1)
                        sim.run(10)
                        self.assertEqual(log, [('timed out', 2, 0), ('behind', 3, 1)])
                        self.assertEqual((len(res._getters), len(res._putters)), (0, 0))
                    finally:
                        _close(made)


if __name__ == '__main__':
    unittest.main()
