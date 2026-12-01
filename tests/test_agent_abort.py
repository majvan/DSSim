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
Tests for aborting an agent while it waits in one of its helpers.

A helper runs in the agent's own process. The exception of abort() which ends its
wait propagates out of it (a container helper of DSAgent emits its *_abort action
first), and the helper does not abort the process again: the process ends as a
bare process waiting in the wrapped call would. An uncaught abort fails a DSAgent
once, with that exception - one finish signal, one 'failed' state event, no report
of a cyclic signal - and process() which catches it carries on. A DSLiteAgent gets
no second exception queued: caught, the abort does not reach its next wait;
uncaught, it leaves nothing queued for the process. The same holds for the legacy
QueueMixin and ContainerMixin helpers.
'''
import contextlib
import io
import unittest
from unittest.mock import Mock, patch

from dssim import DSAgent, DSSimulation, LiteLayer2, PubSubLayer2, TQBinTree, TQBisect, DSAbortException
from dssim.lite.agent import DSLiteAgent
from dssim.pubsub.components.container import ContainerMixin
from dssim.pubsub.components.queue import QueueMixin

QUEUES = (TQBinTree, TQBisect)
HELPERS = ('hold', 'passivate', 'gwait', 'genter', 'gpop', 'wait', 'enter', 'pop')
ASYNC_HELPERS = ('wait', 'enter', 'pop')
ABORT_ACTIONS = {'genter': 'genter_abort', 'gpop': 'gpop_abort', 'enter': 'enter_abort', 'pop': 'pop_abort'}


def _sim(layer, tq):
    return DSSimulation(layer2=layer, timequeue=tq)


def _armed_report():
    ''' The report of a cyclic signal ("generator already executing") is printed once per
    interpreter; arm it again, so that any such signal prints its report here. A coroutine
    raises "coroutine already executing", which prints none: the tests count fail() too. '''
    return patch('dssim.simulation._exiting', False)


def _finish_signals(sim, p):
    ''' The times at which the finish endpoint of process `p` signals from now on. '''
    times = []
    for ep in p.get_eps():
        ep.add_subscriber(sim.callback(lambda e: times.append(sim.time)), ep.Phase.PRE)
    return times


def _state_events(sim, agent):
    ''' The state events on the agent's tx_changed from now on: (reason, state, exc). '''
    seen = []

    def record(e):
        if e['change_type'] == 'state':
            seen.append((e['reason'], e['state'], e.get('details', {}).get('exc')))

    agent.tx_changed.add_subscriber(sim.callback(record), agent.tx_changed.Phase.PRE)
    return seen


def _action_events(sim, agent):
    ''' The reasons of the action events on the agent's tx_changed from now on. '''
    seen = []

    def record(e):
        if e['change_type'] == 'action':
            seen.append(e['reason'])

    agent.tx_changed.add_subscriber(sim.callback(record), agent.tx_changed.Phase.PRE)
    return seen


def _agent(sim, helper, catch, log):
    ''' A DSAgent whose process waits 10 in `helper`: genter() / enter() into a full
    container, gpop() / pop() from an empty one. If `catch`, process() catches the abort,
    waits 5 more and returns 'done'. '''
    full = sim.container(capacity=1)
    full.put_nowait('occupant')
    empty = sim.container()

    def waits(agent):
        if helper in ('genter', 'enter'):
            return getattr(agent, helper)(full, 10)
        if helper in ('gpop', 'pop'):
            return getattr(agent, helper)(empty, 10)
        return getattr(agent, helper)(10)

    class GeneratorAgent(DSAgent):
        def process(self):
            log.append(('started', sim.time))
            try:
                yield from waits(self)
            except DSAbortException as exc:
                if not catch:
                    raise
                log.append(('caught', sim.time, exc))
                yield from self.hold(5)
                log.append(('resumed', sim.time))
                return 'done'
            log.append(('not aborted', sim.time))

    class CoroutineAgent(DSAgent):
        async def process(self):
            log.append(('started', sim.time))
            try:
                await waits(self)
            except DSAbortException as exc:
                if not catch:
                    raise
                log.append(('caught', sim.time, exc))
                await self.wait(5)
                log.append(('resumed', sim.time))
                return 'done'
            log.append(('not aborted', sim.time))

    return (CoroutineAgent if helper in ASYNC_HELPERS else GeneratorAgent)(sim=sim)


# ---------------------------------------------------------------------------
# DSAgent
# ---------------------------------------------------------------------------

class TestAgentAbortedInAHelper(unittest.TestCase):

    def test1_uncaught_abort_fails_the_agent_once(self):
        ''' One fail() with the exception of abort(), one finish signal, one 'failed' state
        event; a container helper emits its *_abort action once. Nothing is printed. '''
        for helper in HELPERS:
            for tq in QUEUES:
                with self.subTest(helper=helper, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    log = []
                    agent = _agent(sim, helper, catch=False, log=log)
                    p = agent._scheduled_process
                    try:
                        sim.run(1)
                        self.assertEqual(agent.state, 'running')
                        signals = _finish_signals(sim, p)
                        states, actions = _state_events(sim, agent), _action_events(sim, agent)
                        p.fail = Mock(wraps=p.fail)
                        exc = DSAbortException()
                        with _armed_report(), contextlib.redirect_stdout(io.StringIO()) as out:
                            p.abort(exc)
                            sim.run(3)
                        self.assertEqual(out.getvalue(), '')  # no report of a cyclic signal
                        p.fail.assert_called_once_with(exc)
                        self.assertIs(p.exc, exc)
                        self.assertTrue(p.finished())
                        self.assertEqual(signals, [1])
                        self.assertEqual(states, [('process_fail', 'failed', repr(exc))])
                        self.assertEqual(actions, [ABORT_ACTIONS[helper]] if helper in ABORT_ACTIONS else [])
                        self.assertEqual(agent.state, 'failed')
                        self.assertEqual(log, [('started', 0)])
                        self.assertEqual(sim.time_queue.event_count(), 0)  # the wait's timeout went
                    finally:
                        p.generator.close()

    def test2_caught_abort_lets_the_agent_carry_on(self):
        ''' As a bare process does (see test_return_without_cleanup.py): process() catches
        the exception which propagated out of the helper, waits again and returns. The
        process is terminated once, by its return. '''
        for helper in HELPERS:
            for tq in QUEUES:
                with self.subTest(helper=helper, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    log = []
                    agent = _agent(sim, helper, catch=True, log=log)
                    p = agent._scheduled_process
                    try:
                        sim.run(1)
                        signals = _finish_signals(sim, p)
                        states = _state_events(sim, agent)
                        p.fail = Mock(wraps=p.fail)
                        exc = DSAbortException()
                        with _armed_report(), contextlib.redirect_stdout(io.StringIO()) as out:
                            p.abort(exc)
                            sim.run(100)
                        self.assertEqual(out.getvalue(), '')
                        self.assertEqual(log, [('started', 0), ('caught', 1, exc), ('resumed', 6)])
                        p.fail.assert_not_called()
                        self.assertEqual((p.value, p.exc, p.finished()), ('done', None, True))
                        self.assertEqual(signals, [6])
                        self.assertEqual(states, [('process_finish', 'finished', None)])
                        self.assertEqual(agent.state, 'finished')
                    finally:
                        p.generator.close()

    def test3_abort_from_another_process(self):
        ''' The usual way: another process aborts the agent while the agent waits. The agent
        fails once; the aborting process runs on. '''
        for helper in HELPERS:
            for tq in QUEUES:
                with self.subTest(helper=helper, tq=tq.__name__):
                    sim = _sim(PubSubLayer2, tq)
                    log = []
                    agent = _agent(sim, helper, catch=False, log=log)
                    p = agent._scheduled_process

                    def aborter():
                        yield from sim.gwait(2)
                        p.abort()
                        log.append(('aborter runs on', sim.time))
                        yield from sim.gwait(1)
                        log.append(('aborter done', sim.time))

                    other = aborter()
                    try:
                        sim.schedule(0, other)
                        signals = _finish_signals(sim, p)
                        states = _state_events(sim, agent)
                        p.fail = Mock(wraps=p.fail)
                        with _armed_report(), contextlib.redirect_stdout(io.StringIO()) as out:
                            sim.run(100)
                        self.assertEqual(out.getvalue(), '')
                        self.assertEqual(log, [('started', 0), ('aborter runs on', 2), ('aborter done', 3)])
                        self.assertEqual(p.fail.call_count, 1)
                        self.assertIsInstance(p.exc, DSAbortException)
                        self.assertEqual(signals, [2])
                        self.assertEqual([s[:2] for s in states], [('process_start', 'running'), ('process_fail', 'failed')])
                    finally:
                        other.close()
                        p.generator.close()

    def test4_child_process_aborted_in_an_agent_helper(self):
        ''' A process other than the agent's own - a child which the agent's process
        scheduled - waits in the agent's hold(), and the agent's process aborts it: only
        the child ends. The helper does not abort the agent's process (it did, through a
        "generator already executing" ValueError, even with a check that the helper runs
        in another process than the agent's own). '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                log, procs = [], {}

                class Parent(DSAgent):
                    def watcher(self):
                        yield from self.hold(10)

                    def process(self):
                        procs['child'] = sim.schedule(0, self.watcher())
                        yield from self.hold(2)
                        procs['child'].abort()
                        log.append(('child aborted', sim.time, type(procs['child'].exc).__name__))
                        yield from self.hold(3)
                        return 'ok'

                agent = Parent(sim=sim)
                p = agent._scheduled_process
                try:
                    p.fail = Mock(wraps=p.fail)
                    with _armed_report(), contextlib.redirect_stdout(io.StringIO()) as out:
                        sim.run(100)
                    self.assertEqual(out.getvalue(), '')
                    p.fail.assert_not_called()
                    self.assertEqual((p.value, agent.state), ('ok', 'finished'))
                    self.assertEqual(log, [('child aborted', 2, 'DSAbortException')])
                finally:
                    p.generator.close()
                    if 'child' in procs:
                        procs['child'].generator.close()


# ---------------------------------------------------------------------------
# DSLiteAgent
# ---------------------------------------------------------------------------

def _lite_agent(sim, helper, catch, log):
    ''' A DSLiteAgent whose process waits in `helper`: gwait(10) / wait(10), gpop() from
    an empty queue or genter() into a full one. If `catch`, process() catches the abort,
    waits 5 more and returns 'done'. '''
    queue = sim.queue(capacity=1)
    if helper == 'genter':
        queue.put_nowait('occupant')

    def waits(agent):
        if helper == 'genter':
            return agent.genter(queue, 'item')
        if helper == 'gpop':
            return agent.gpop(queue)
        return getattr(agent, helper)(10)

    class GeneratorAgent(DSLiteAgent):
        def process(self):
            log.append(('started', sim.time))
            try:
                yield from waits(self)
            except DSAbortException as exc:
                if not catch:
                    raise
                log.append(('caught', sim.time, exc))
                yield from self.gwait(5)
                log.append(('resumed', sim.time))
                return 'done'

    class CoroutineAgent(DSLiteAgent):
        async def process(self):
            log.append(('started', sim.time))
            try:
                await waits(self)
            except DSAbortException as exc:
                if not catch:
                    raise
                log.append(('caught', sim.time, exc))
                await self.wait(5)
                log.append(('resumed', sim.time))
                return 'done'

    return (CoroutineAgent if helper == 'wait' else GeneratorAgent)(sim=sim).scheduled_process


class TestLiteAgentAbortedInAHelper(unittest.TestCase):
    LITE_HELPERS = ('gwait', 'wait', 'gpop', 'genter')

    def test1_caught_abort_does_not_reach_the_next_wait(self):
        ''' DSLiteProcess.abort() of a running process queues its exception; a helper which
        aborted the process again would queue a second one for its next wait. '''
        for helper in self.LITE_HELPERS:
            for tq in QUEUES:
                with self.subTest(helper=helper, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    log = []
                    p = _lite_agent(sim, helper, catch=True, log=log)
                    schedulable = p._schedulable
                    try:
                        sim.run(1)
                        exc = DSAbortException()
                        p.abort(exc)
                        try:
                            sim.run(100)
                        except DSAbortException as again:
                            self.fail(f'a second abort reached the process: {again!r}')
                        self.assertEqual(log, [('started', 0), ('caught', 1, exc), ('resumed', 6)])
                        self.assertEqual((p.value, p.exc, p.finished()), ('done', None, True))
                    finally:
                        schedulable.close()

    def test2_uncaught_abort_leaves_nothing_queued(self):
        ''' The exception propagates out of the process and out of run(), without a fail():
        as for a bare DSLiteProcess, the process is not finished, and nothing is left
        queued for it which would finish it (or raise RuntimeError from its coroutine). '''
        for helper in self.LITE_HELPERS:
            for tq in QUEUES:
                with self.subTest(helper=helper, tq=tq.__name__):
                    sim = _sim(LiteLayer2, tq)
                    log = []
                    p = _lite_agent(sim, helper, catch=False, log=log)
                    schedulable = p._schedulable
                    try:
                        sim.run(1)
                        exc = DSAbortException()
                        p.abort(exc)
                        with self.assertRaises(DSAbortException) as raised:
                            sim.run(100)
                        self.assertIs(raised.exception, exc)
                        self.assertFalse(p.finished())
                        n = sim.num_events
                        self.assertEqual(sim.run(100), (1, n))  # no event left for it
                        self.assertFalse(p.finished())
                        self.assertEqual(log, [('started', 0)])
                    finally:
                        schedulable.close()


# ---------------------------------------------------------------------------
# The legacy helpers of components/queue.py and components/container.py
# ---------------------------------------------------------------------------

class TestLegacyMixinsAborted(unittest.TestCase):

    def test1_abort_propagates_out_of_the_legacy_helpers(self):
        ''' QueueMixin and ContainerMixin, mixed in ahead of DSAgent's own helpers: the abort
        fails the process once, with its exception (not an UnboundLocalError of the helper). '''
        components = (
            (QueueMixin, lambda sim: sim.queue(capacity=1), lambda sim: sim.queue()),
            (ContainerMixin, lambda sim: sim.container(capacity=1), lambda sim: sim.container()),
        )
        for mixin, make_full, make_empty in components:
            for helper in ('genter', 'gpop', 'enter', 'pop'):
                for tq in QUEUES:
                    with self.subTest(mixin=mixin.__name__, helper=helper, tq=tq.__name__):
                        sim = _sim(PubSubLayer2, tq)
                        full, empty = make_full(sim), make_empty(sim)
                        full.put_nowait('occupant')
                        target = full if helper in ('genter', 'enter') else empty

                        class GeneratorAgent(mixin, DSAgent):
                            scheduled_process = property(lambda self: self._scheduled_process)

                            def process(self):
                                yield from getattr(self, helper)(target, 10)

                        class CoroutineAgent(mixin, DSAgent):
                            scheduled_process = property(lambda self: self._scheduled_process)

                            async def process(self):
                                await getattr(self, helper)(target, 10)

                        agent = (CoroutineAgent if helper in ASYNC_HELPERS else GeneratorAgent)(sim=sim)
                        p = agent._scheduled_process
                        try:
                            sim.run(1)
                            p.fail = Mock(wraps=p.fail)
                            exc = DSAbortException()
                            with _armed_report(), contextlib.redirect_stdout(io.StringIO()) as out:
                                p.abort(exc)
                                sim.run(3)
                            self.assertEqual(out.getvalue(), '')
                            p.fail.assert_called_once_with(exc)
                            self.assertIs(p.exc, exc)
                            self.assertEqual(agent.state, 'failed')
                        finally:
                            p.generator.close()


if __name__ == '__main__':
    unittest.main()
