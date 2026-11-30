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
Tests for removing stale entries from the queues without rebuilding them.

A wait woken before its deadline removes exactly its own timeout entry from
its bucket, and a subscriber which is cleaned up (a process terminated while
its generator is suspended, or by an explicit sim.cleanup()) first checks at C
speed whether anything is queued for it at all. The results must stay those of
the former whole-queue rebuilds. A process which returns, one ended by an
exception or by abort(), and a future finishing are not cleaned up at all, see
test_return_without_cleanup.py.
'''
import random
import unittest
from collections import deque
from unittest.mock import Mock

from dssim import DSSimulation, LiteLayer2, PubSubLayer2, TQBinTree, TQBisect, DSAbortException
from dssim.pubsub.cond import DSFilter
from dssim.pubsub.process import DSProcess, DSTimeoutContext, DSTimeoutContextError
from dssim.timequeue.base import ITimeQueue, LazyBucket, SCAN_LIMIT
from dssim.timequeue.bintree import HEAP_SCAN_LIMIT

QUEUES = (TQBinTree, TQBisect)
LAYERS = (('pubsub', PubSubLayer2), ('lite', LiteLayer2))


def _combos():
    for lname, layer in LAYERS:
        for tq in QUEUES:
            yield lname, layer, tq


def _sim(layer, tq):
    return DSSimulation(layer2=layer, timequeue=tq)


def _spawn(sim, gen, time=0):
    ''' Schedule a generator / coroutine as a process of the simulation's layer. '''
    if isinstance(sim, PubSubLayer2[0]):
        return sim.schedule(time, gen)
    return sim.process(gen).schedule(time)


def _buckets(tq):
    ''' {time: bucket object} of either backend, compacting nothing. '''
    if isinstance(tq, TQBinTree):
        return dict(tq._buckets)
    return {t: b for t, b in tq._queue}


def _drain(bucket):
    ''' Elements of a popped bucket, taken the way the run loop takes them. '''
    out = []
    while bucket:
        out.append(bucket.popleft())
    return out


def _forbid_full_scans(tq):
    ''' Make the whole-queue rebuilds fail loudly. '''
    tq.delete_val = Mock(side_effect=AssertionError('delete_val() rebuilds the whole queue'))
    tq.delete_sub = Mock(side_effect=AssertionError('delete_sub() rebuilds the whole queue'))


class _Sub:
    ''' A plain subscriber. '''
    def __init__(self, name):
        self.name = name

    def send(self, event):
        return event

    def __repr__(self):
        return self.name


class _EqualToAll(_Sub):
    ''' A subscriber which compares equal to anything: removal must go by identity. '''
    def __eq__(self, other):
        return True

    __hash__ = _Sub.__hash__


class _RaisingEq(_Sub):
    ''' A subscriber which must never be compared: the former whole-queue
    filters compared subscribers by identity only. '''
    def __eq__(self, other):
        raise TypeError(f'{self.name} compared')

    __hash__ = _Sub.__hash__


class _Call(_Sub):
    ''' A subscriber which runs a function when it gets an event. '''
    def __init__(self, name, fn):
        super().__init__(name)
        self.fn = fn

    def send(self, event):
        return self.fn()


class _ListQueue(ITimeQueue):
    ''' A third-party style backend which implements only the abstract methods. '''
    def __init__(self):
        self._items = []  # (time, seq, element)
        self._seq = 0

    def add_element(self, time, element):
        self._seq += 1
        self._items.append((time, self._seq, element))

    def get_first_time(self):
        return min(self._items, key=lambda x: (x[0], x[1]))[0]

    def pop_first_bucket(self):
        t = self.get_first_time()
        bucket = deque(e for tt, _, e in sorted(self._items, key=lambda x: (x[0], x[1])) if tt == t)
        self._items = [x for x in self._items if x[0] != t]
        return bucket

    def insertleft(self, time, events):
        for e in events:
            self.add_element(time, e)

    def delete_sub(self, sub):
        self._items = [x for x in self._items if x[2][0] is not sub]

    def delete_val(self, val):
        self._items = [x for x in self._items if x[2] != val]

    def event_count(self):
        return len(self._items)

    def __bool__(self):
        return bool(self._items)


# ---------------------------------------------------------------------------
# Time queue: removing one element from its bucket
# ---------------------------------------------------------------------------

class TestRemoveElement(unittest.TestCase):
    ''' ITimeQueue.remove_element() / cancel_element() on both backends. '''

    def test1_either_end_and_middle(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                a, b, c, d = ('a', None), ('b', None), ('c', None), ('d', None)
                for e in (a, b, c, d):
                    tq.add_element(5, e)
                self.assertTrue(tq.remove_element(5, a))  # head
                self.assertTrue(tq.remove_element(5, d))  # tail
                self.assertTrue(tq.remove_element(5, ('b', None)))  # middle, an equal copy
                self.assertEqual(list(_buckets(tq)[5]), [c])
                self.assertEqual(tq.event_count(), 1)

    def test2_identical_ignores_equal_copies(self):
        ''' identical=True removes the very object; an equal one queued before it keeps its place. '''
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                p = _Sub('p')
                user, timeout = (p, None), (p, None)
                for e in (user, ('q', 1), timeout, ('r', 2)):
                    tq.add_element(5, e)
                self.assertFalse(tq.remove_element(5, (p, None), identical=True))
                self.assertTrue(tq.remove_element(5, timeout, identical=True))
                bucket = list(_buckets(tq)[5])
                self.assertEqual(bucket, [user, ('q', 1), ('r', 2)])
                self.assertIs(bucket[0], user)

    def test3_missing_element_or_time(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                tq.add_element(5, ('a', None))
                self.assertFalse(tq.remove_element(5, ('x', None)))
                self.assertFalse(tq.remove_element(4, ('a', None)))
                self.assertFalse(tq.remove_element(6, ('a', None)))
                self.assertEqual(tq.event_count(), 1)
                self.assertFalse(tq_cls().remove_element(5, ('a', None)))

    def test4_emptied_bucket_disappears(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                early, late = ('early', None), ('late', None)
                tq.add_element(1, early)
                tq.add_element(9, late)
                tq.cancel_element(1, early)
                self.assertEqual(tq.get_first_time(), 9)
                self.assertTrue(tq.remove_element(9, late))
                self.assertFalse(tq)
                self.assertEqual(tq.event_count(), 0)
                tq.add_element(1, early)  # the time can be reused afterwards
                self.assertEqual(tq.get_first_time(), 1)
                self.assertEqual(list(tq.pop_first_bucket()), [early])
                self.assertFalse(tq)

    def test5_cancel_in_long_bucket_is_lazy_but_exact(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                n = 4 * SCAN_LIMIT
                elements = [(i, None) for i in range(n)]
                for e in elements:
                    tq.add_element(7, e)
                tq.add_element(9, ('later', None))
                cancelled = random.Random(3).sample(elements[1:-1], n // 3)  # never at the bucket ends
                for e in cancelled:
                    tq.cancel_element(7, e)
                self.assertIsInstance(_buckets(tq)[7], LazyBucket)
                live = [e for e in elements if e not in cancelled]
                self.assertEqual(tq.get_first_time(), 7)
                # Popped right away: the run loop's popleft() drops the cancelled elements.
                self.assertEqual(_drain(tq.pop_first_bucket()), live)  # FIFO order of the rest kept
                self.assertEqual(tq.get_first_time(), 9)
                self.assertEqual(tq.event_count(), 1)

    def test5b_event_count_ignores_cancelled_elements(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                elements = [(i, None) for i in range(4 * SCAN_LIMIT)]
                for e in elements:
                    tq.add_element(7, e)
                for e in elements[1:-1:4]:
                    tq.cancel_element(7, e)
                self.assertEqual(tq.event_count(), len(elements) - len(elements[1:-1:4]))
                expected = [e for i, e in enumerate(elements) if not (0 < i < len(elements) - 1 and i % 4 == 1)]
                self.assertEqual(_drain(tq.pop_first_bucket()), expected)

    def test6_bucket_of_cancelled_elements_disappears(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                elements = [(i, None) for i in range(4 * SCAN_LIMIT)]
                for e in elements:
                    tq.add_element(7, e)
                tq.add_element(9, ('later', None))
                order = elements[:]
                random.Random(5).shuffle(order)
                for e in order:
                    tq.cancel_element(7, e)
                self.assertEqual(tq.get_first_time(), 9)
                self.assertEqual(tq.event_count(), 1)

    def test7_removal_skips_a_cancelled_equal_element(self):
        ''' A process cancelled one wait lazily and waits again on the same deadline. '''
        for tq_cls in QUEUES:
            for identical in (False, True):
                with self.subTest(tq=tq_cls.__name__, identical=identical):
                    tq = tq_cls()
                    p = _Sub('p')
                    first, second = (p, None), (p, None)  # equal, but distinct objects
                    tq.add_element(7, ('a', None))
                    tq.add_element(7, first)
                    for i in range(2 * SCAN_LIMIT):
                        tq.add_element(7, (i, None))
                    tq.cancel_element(7, first)
                    tq.add_element(7, second)
                    tq.add_element(7, ('z', None))
                    self.assertTrue(tq.remove_element(7, second if identical else (p, None), identical))
                    self.assertFalse(tq.remove_element(7, first, True))
                    self.assertTrue(all(e[0] is not p for e in _drain(tq.pop_first_bucket())))

    def test8_fallbacks_of_other_backends(self):
        ''' A backend with only the abstract methods gets working remove/cancel. '''
        tq = _ListQueue()
        a, b = ('a', None), ('b', None)
        tq.add_element(5, a)
        tq.add_element(5, b)
        self.assertTrue(tq.remove_element(5, ('a', None)))
        self.assertFalse(tq.remove_element(5, ('x', None)))
        tq.cancel_element(5, b)
        self.assertFalse(tq)

    def test9_lazy_bucket_drains_at_the_speed_of_a_deque(self):
        ''' Only the first popleft() of a bucket with cancelled elements is a Python call:
        it compacts the bucket and leaves deque's own popleft for the rest. '''
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                elements = [(i, None) for i in range(4 * SCAN_LIMIT)]
                for e in elements:
                    tq.add_element(7, e)
                tq.cancel_element(7, elements[5])
                bucket = tq.pop_first_bucket()
                self.assertIsInstance(bucket, LazyBucket)
                self.assertEqual(bucket.popleft(), elements[0])
                self.assertEqual(type(bucket.popleft).__name__, 'builtin_function_or_method')
                self.assertEqual(bucket.popleft(), elements[1])
                # Put back (as run(future=...) leaves it) and cancelled again: armed again.
                tq.insertleft(7, bucket)
                tq.cancel_element(7, elements[9])
                self.assertIs(_buckets(tq)[7], bucket)
                self.assertNotEqual(type(bucket.popleft).__name__, 'builtin_function_or_method')
                expected = [e for e in elements[2:] if e is not elements[5] and e is not elements[9]]
                self.assertEqual(_drain(tq.pop_first_bucket()), expected)

    def test10_discard_element(self):
        ''' discard_element() removes the very object, as remove_element(identical=True); the
        timeout of a gwait(0) woken by a value is usually the last element of the bucket of
        the current time. '''
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                p = _Sub('p')
                a, b, timeout, later = ('a', None), ('b', None), (p, None), ('later', None)
                for e in (a, b, timeout):
                    tq.add_element(5, e)
                tq.add_element(9, later)
                self.assertFalse(tq.discard_element(5, (p, None)))  # an equal copy is not the element
                self.assertTrue(tq.discard_element(5, timeout))  # the last element of the bucket
                self.assertTrue(tq.discard_element(5, a))  # not the last one
                self.assertEqual(list(_buckets(tq)[5]), [b])
                self.assertFalse(tq.discard_element(5, a))  # removed already
                self.assertFalse(tq.discard_element(1, b))  # no bucket at that time: before all
                self.assertFalse(tq.discard_element(7, b))  # ... between two buckets
                self.assertTrue(tq.discard_element(9, later))  # a later bucket (TQBisect: the fallback)
                self.assertEqual(tq.get_first_time(), 5)
                self.assertTrue(tq.discard_element(5, b))  # the emptied bucket goes
                self.assertFalse(tq)
                self.assertEqual(tq.event_count(), 0)
                tq.add_element(5, a)  # the time can be reused afterwards
                self.assertEqual(list(tq.pop_first_bucket()), [a])

    def test10b_discard_element_empties_the_first_bucket(self):
        ''' The bucket emptied by discard_element() goes, with its key, while later buckets
        are queued: the time reused afterwards keeps its own numeric type (see TestHeapKeys). '''
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                timeout, later, v = (_Sub('p'), None), ('later', None), ('v', None)
                self.assertFalse(tq.discard_element(5, timeout))  # an empty queue
                tq.add_element(5.0, timeout)  # e.g. the timeout of a gwait(0.0) at the time 5
                tq.add_element(9, later)
                self.assertTrue(tq.discard_element(5.0, timeout))
                self.assertEqual(list(_buckets(tq)), [9])
                tq.add_element(5, v)
                self.assertEqual(repr(tq.get_first_time()), '5')
                self.assertEqual(list(tq.pop_first_bucket()), [v])
                self.assertEqual(list(tq.pop_first_bucket()), [later])
                self.assertFalse(tq)

    def test11_discard_element_skips_a_cancelled_element(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                elements = [(i, None) for i in range(4 * SCAN_LIMIT)]
                for e in elements:
                    tq.add_element(7, e)
                tq.cancel_element(7, elements[5])  # in the middle of a long bucket: cancelled lazily
                self.assertIsInstance(_buckets(tq)[7], LazyBucket)
                self.assertFalse(tq.discard_element(7, elements[5]))
                self.assertTrue(tq.discard_element(7, elements[-1]))
                self.assertTrue(tq.discard_element(7, elements[3]))
                expected = [e for i, e in enumerate(elements[:-1]) if i not in (3, 5)]
                self.assertEqual(tq.event_count(), len(expected))
                self.assertEqual(_drain(tq.pop_first_bucket()), expected)

    def test11b_discard_element_skips_a_cancelled_last_element(self):
        ''' The elements behind a lazily cancelled one went: it is the last one stored. '''
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                elements = [(i, None) for i in range(4 * SCAN_LIMIT)]
                for e in elements:
                    tq.add_element(7, e)
                tq.cancel_element(7, elements[-2])  # in the middle of a long bucket: cancelled lazily
                tq.cancel_element(7, elements[-1])  # the last one: popped
                bucket = _buckets(tq)[7]
                self.assertIsInstance(bucket, LazyBucket)
                self.assertIs(bucket[-1], elements[-2])  # stored, but cancelled
                self.assertFalse(tq.discard_element(7, elements[-2]))
                self.assertEqual(tq.event_count(), len(elements) - 2)
                self.assertEqual(_drain(tq.pop_first_bucket()), elements[:-2])

    def test12_discard_element_fallback_of_other_backends(self):
        ''' A backend with only the abstract methods gets discard_element() with the results
        of remove_element() (see test12b for a backend's own remove_element()). '''
        tq = _ListQueue()
        a, b = ('a', None), ('b', None)
        tq.add_element(5, a)
        tq.add_element(5, b)
        self.assertTrue(tq.discard_element(5, b))
        self.assertFalse(tq.discard_element(5, b))
        self.assertEqual(tq.event_count(), 1)

    def test12b_discard_element_fallback_keeps_the_very_object(self):
        ''' The fallback goes through the backend's own remove_element(identical=True): an
        equal (p, None) queued before the timeout keeps its place. '''
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                p = _Sub('p')
                user, timeout = (p, None), (p, None)
                tq.add_element(5, user)
                tq.add_element(5, timeout)
                self.assertFalse(ITimeQueue.discard_element(tq, 5, (p, None)))
                self.assertTrue(ITimeQueue.discard_element(tq, 5, timeout))
                bucket = list(_buckets(tq)[5])
                self.assertEqual(len(bucket), 1)
                self.assertIs(bucket[0], user)


# ---------------------------------------------------------------------------
# Time queue: delete_sub() looks before it rebuilds
# ---------------------------------------------------------------------------

class TestDeleteSub(unittest.TestCase):

    def _queue(self, tq_cls):
        tq = tq_cls()
        a, b = _Sub('a'), _Sub('b')
        for t, e in ((1, (a, 1)), (2, (a, 2)), (2, (b, 2)), (3, (b, 3))):
            tq.add_element(t, e)
        return tq, a, b

    def test1_no_rebuild_when_nothing_is_queued_for_the_subscriber(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq, a, b = self._queue(tq_cls)
                before = _buckets(tq)
                outer = tq._queue if tq_cls is TQBisect else tq._heap
                tq.delete_sub(_Sub('c'))
                after = _buckets(tq)
                self.assertEqual(list(after), list(before))
                for t in before:
                    self.assertIs(after[t], before[t])
                self.assertIs(tq._queue if tq_cls is TQBisect else tq._heap, outer)

    def test2_rebuilds_only_the_buckets_holding_its_events(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq, a, b = self._queue(tq_cls)
                untouched = _buckets(tq)[3]
                tq.delete_sub(a)
                after = _buckets(tq)
                self.assertEqual(sorted(after), [2, 3])
                self.assertEqual(list(after[2]), [(b, 2)])
                self.assertIs(after[3], untouched)
                if tq_cls is TQBinTree:
                    self.assertEqual(sorted(tq._heap), [2, 3])  # no stale key left in a small heap
                self.assertEqual([tq.get_first_time(), tq.event_count()], [2, 2])

    def test3_filters_by_identity(self):
        ''' A subscriber comparing equal to everything does not drag other events along,
        and one which must not be compared is not. '''
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                x, y, z = _EqualToAll('x'), _EqualToAll('y'), _RaisingEq('z')
                tq.add_element(1, (z, 0))
                tq.add_element(1, (x, 1))
                tq.add_element(1, (y, 2))
                tq.add_element(2, (y, 3))
                tq.add_element(2, (z, 4))
                tq.delete_sub(_EqualToAll('w'))
                self.assertEqual(tq.event_count(), 5)
                tq.delete_sub(x)
                self.assertEqual([e[1] for b in _buckets(tq).values() for e in b], [0, 2, 3, 4])
                self.assertTrue(tq.remove_element(2, (z, 4)))
                self.assertFalse(tq.remove_element(1, (y, 3)))
                tq.delete_sub(z)
                self.assertEqual([e[1] for b in _buckets(tq).values() for e in b], [2, 3])

    def test4_never_resurrects_cancelled_elements(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                a, b = _Sub('a'), _Sub('b')
                elements = [(a if i % 2 else b, i) for i in range(4 * SCAN_LIMIT)]
                for e in elements:
                    tq.add_element(7, e)
                cancelled = elements[1:-1:3]  # middle elements of both subscribers
                for e in cancelled:
                    tq.cancel_element(7, e)
                self.assertIsInstance(_buckets(tq)[7], LazyBucket)
                tq.delete_sub(a)
                expected = [e for e in elements if e[0] is b and e not in cancelled]
                self.assertEqual(tq.event_count(), len(expected))
                self.assertEqual(_drain(tq.pop_first_bucket()), expected)

    def test5_delete_val_never_resurrects_cancelled_elements(self):
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                elements = [(i % 5, 'x') for i in range(4 * SCAN_LIMIT)]  # equal, but distinct objects
                for e in elements:
                    tq.add_element(7, e)
                cancelled = {id(e) for e in elements[1:-1:4]}
                for e in elements[1:-1:4]:
                    tq.cancel_element(7, e)
                tq.delete_val((0, 'x'))
                expected = [id(e) for e in elements if e[0] != 0 and id(e) not in cancelled]
                self.assertEqual([id(e) for e in _drain(tq.pop_first_bucket())], expected)

    def test6_cancelled_elements_are_no_reason_to_edit_a_bucket(self):
        ''' A process woken before a shared deadline and terminating right after leaves only
        its cancelled timeout in the long bucket: the bucket must stay as it is (rebuilding
        it on every such termination made shared deadlines O(n^2) again). '''
        for tq_cls in QUEUES:
            with self.subTest(tq=tq_cls.__name__):
                tq = tq_cls()
                subs = [_Sub(f's{i}') for i in range(4 * SCAN_LIMIT)]
                elements = [(s, None) for s in subs]
                for e in elements:
                    tq.add_element(7, e)
                gone = elements[SCAN_LIMIT]
                tq.cancel_element(7, gone)  # in the middle of a long bucket: cancelled lazily
                bucket = _buckets(tq)[7]
                self.assertIsInstance(bucket, LazyBucket)
                stored = list(bucket)
                tq.delete_sub(gone[0])
                self.assertIs(_buckets(tq)[7], bucket)
                self.assertEqual(list(bucket), stored)
                self.assertEqual(list(bucket.cancelled.values()), [gone])
                # A live element of a bucket with cancelled ones is cancelled lazily as well.
                tq.delete_sub(subs[1])
                self.assertIs(_buckets(tq)[7], bucket)
                expected = [e for e in elements if e is not gone and e[0] is not subs[1]]
                self.assertEqual(tq.event_count(), len(expected))
                self.assertEqual(_drain(tq.pop_first_bucket()), expected)

    def test7_buckets_are_edited_in_place(self):
        ''' The bucket of the current time may be the simulation's now_queue as well. '''
        for tq_cls in QUEUES:
            for count in (1, 3, 9):  # deleted one by one, or filtered at once
                with self.subTest(tq=tq_cls.__name__, count=count):
                    tq = tq_cls()
                    a, b = _Sub('a'), _Sub('b')
                    mixed = [(a if i % 3 == 1 and i < 3 * count else b, i) for i in range(3 * count + 2)]
                    for e in mixed:
                        tq.add_element(5, e)
                    tq.add_element(6, (a, 'only'))
                    tq.add_element(8, (b, 'last'))
                    bucket, outer = _buckets(tq)[5], tq._queue if tq_cls is TQBisect else tq._buckets
                    tq.delete_sub(a)
                    self.assertIs(_buckets(tq)[5], bucket)
                    self.assertIs(tq._queue if tq_cls is TQBisect else tq._buckets, outer)
                    self.assertEqual(list(bucket), [e for e in mixed if e[0] is b])
                    self.assertEqual(sorted(_buckets(tq)), [5, 8])  # the emptied bucket went
                    self.assertEqual([tq.get_first_time(), tq.event_count()], [5, len(bucket) + 1])


# ---------------------------------------------------------------------------
# TQBinTree: keys of dropped buckets
# ---------------------------------------------------------------------------

class TestHeapKeys(unittest.TestCase):

    def test1_heap_stays_bounded(self):
        # In a small heap a dropped bucket's key goes right away; a large one keeps
        # it as a stale key until stale keys outnumber the live ones.
        for n in (10, 2 * HEAP_SCAN_LIMIT):
            with self.subTest(live=n):
                tq = TQBinTree()
                live = [(i, None) for i in range(n)]
                for i, e in enumerate(live):
                    tq.add_element(1e9 + i, e)
                peak = 0
                for i in range(10_000):
                    e = ('cancelled', i)
                    tq.add_element(2e9 + i, e)
                    peak = max(peak, len(tq._heap))
                    tq.cancel_element(2e9 + i, e)
                self.assertEqual(len(tq._buckets), n)
                if n > HEAP_SCAN_LIMIT:
                    self.assertEqual(peak, 2 * n + 64 + 1)  # stale keys up to the rebuild
                else:
                    self.assertEqual(peak, n + 1)  # each dropped key went at once
                self.assertLessEqual(len(tq._heap), 2 * n + 64 + 1)
                self.assertEqual([tq.pop_first_bucket()[0] for _ in range(n)], live)
                self.assertFalse(tq)

    def test2_dropped_key_does_not_pass_for_a_later_bucket(self):
        ''' A cancelled deadline must not lend its numeric type to a later bucket of equal time. '''
        for fillers in ((), (1, 2, 5, 7), tuple(range(10, 10 + HEAP_SCAN_LIMIT - 2))):
            with self.subTest(fillers=len(fillers)):
                tq = TQBinTree()
                for t in fillers:
                    tq.add_element(t, ('filler', t))
                e = ('w', None)
                tq.add_element(3.0, e)  # float key: on top, inside, or at the end of the heap
                tq.cancel_element(3.0, e)
                tq.add_element(3, ('v', None))
                times = []
                while tq:
                    times.append(tq.get_first_time())
                    tq.pop_first_bucket()
                self.assertEqual(times, sorted(fillers + (3,)))
                self.assertEqual({type(t) for t in times}, {int})


# ---------------------------------------------------------------------------
# Time queue against a reference model
# ---------------------------------------------------------------------------

class _ModelQueue:
    ''' Reference with the semantics of the former whole-queue rebuilds: a bucket keeps
    the time object of the element which created it until it is emptied. '''
    def __init__(self):
        self.buckets = {}  # value -> [time object, elements]

    def add(self, t, e):
        if t in self.buckets:
            self.buckets[t][1].append(e)
        else:
            self.buckets[t] = [t, [e]]

    def _prune(self, t):
        if not self.buckets[t][1]:
            del self.buckets[t]

    def remove(self, t, e, identical):
        ''' Return the removed element, None if there is none. '''
        if t not in self.buckets:
            return None
        els = self.buckets[t][1]
        i = next((i for i, x in enumerate(els) if x is e), None)
        if i is None and not identical:
            i = next((i for i, x in enumerate(els) if x[0] is e[0] and x[1] is e[1]), None)
        if i is None:
            return None
        removed = els.pop(i)
        self._prune(t)
        return removed

    def delete(self, keep):
        ''' Return the removed elements. '''
        removed = []
        for t in list(self.buckets):
            removed += [e for e in self.buckets[t][1] if not keep(e)]
            self.buckets[t][1] = [e for e in self.buckets[t][1] if keep(e)]
            self._prune(t)
        return removed

    def pop(self):
        return self.buckets.pop(min(self.buckets))

    def count(self):
        return sum(len(els) for _, els in self.buckets.values())


class TestAgainstModel(unittest.TestCase):

    def test1_random_operations(self):
        subs = [_Sub(f's{i}') for i in range(4)]
        # few times -> long buckets; ints and floats of equal value mixed
        times = [1, 1.0, 2, 2.5, 3, 3.0, 7, 7.0, 1e9]
        for tq_cls in QUEUES:
            for seed in range(30):
                with self.subTest(tq=tq_cls.__name__, seed=seed):
                    self._run(tq_cls(), _ModelQueue(), random.Random(seed), subs, times)

    def test2_random_operations_with_discard_element(self):
        ''' test1's operations, with discard_element() in place of remove_element(identical=True). '''
        subs = [_Sub(f's{i}') for i in range(4)]
        times = [1, 1.0, 2, 2.5, 3, 3.0, 7, 7.0, 1e9]
        for tq_cls in QUEUES:
            for seed in range(30):
                with self.subTest(tq=tq_cls.__name__, seed=seed):
                    self._run(tq_cls(), _ModelQueue(), random.Random(seed), subs, times, discard=True)

    def _check_pop(self, tq, model):
        key, els = model.pop()
        first = tq.get_first_time()
        self.assertEqual((first, type(first)), (key, type(key)))
        got = _drain(tq.pop_first_bucket())
        self.assertEqual([id(e) for e in got], [id(e) for e in els])
        return key, got

    def _run(self, tq, model, rng, subs, times, discard=False):
        live = {}  # id -> (time, element): added, neither removed nor popped
        for _ in range(400):
            op = rng.random()
            if op < 0.40 or not live:
                for _ in range(rng.choice((1, 1, 1, 2 * SCAN_LIMIT))):  # a burst makes a LazyBucket
                    t = rng.choice(times)
                    e = (rng.choice(subs), rng.choice((None, 'x', 1)))
                    tq.add_element(t, e)
                    model.add(t, e)
                    live[id(e)] = (t, e)
            elif op < 0.65:
                t, e = live.pop(rng.choice(list(live)))
                tq.cancel_element(t, e)
                self.assertIs(model.remove(t, e, True), e)
            elif op < 0.75:
                t, e = live[rng.choice(list(live))]
                identical = rng.random() < 0.5
                probe = e if identical else (e[0], e[1])
                removed = model.remove(t, probe, identical)
                if discard and identical:
                    self.assertEqual(tq.discard_element(t, probe), removed is not None)
                else:
                    self.assertEqual(tq.remove_element(t, probe, identical), removed is not None)
                if removed is not None:
                    del live[id(removed)]
            elif op < 0.80:
                sub = rng.choice(subs)
                tq.delete_sub(sub)
                for e in model.delete(lambda x: x[0] is not sub):
                    del live[id(e)]
            elif op < 0.83:
                val = (rng.choice(subs), rng.choice((None, 'x', 1)))
                tq.delete_val(val)
                for e in model.delete(lambda x: x != val):
                    del live[id(e)]
            else:
                key, got = self._check_pop(tq, model)
                for e in got:
                    del live[id(e)]
                if got and rng.random() < 0.5:
                    # the run loop puts back what run(future=...) left in now_queue
                    rest = deque(got[len(got) // 2:])
                    tq.insertleft(key, rest)
                    for e in rest:
                        model.add(key, e)
                        live[id(e)] = (key, e)
            if rng.random() < 0.2:  # it compacts: often, pops must cope with cancelled elements
                self.assertEqual(tq.event_count(), model.count())
            self.assertEqual(bool(tq), bool(model.buckets))
        while model.buckets:
            self._check_pop(tq, model)
        self.assertFalse(tq)


# ---------------------------------------------------------------------------
# Simulation: timeouts of waits woken before their deadline
# ---------------------------------------------------------------------------

class TestCancelledTimeouts(unittest.TestCase):

    def test1_early_wake_does_not_rebuild_the_queue(self):
        ''' Waiters woken early again and again: each removes only its own timeout. '''
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                _forbid_full_scans(sim.time_queue)
                woke = []

                def worker():
                    while True:
                        woke.append((yield from sim.gwait(100)))

                procs = [_spawn(sim, worker()) for _ in range(50)]

                def driver():
                    for k in range(3):
                        yield from sim.gwait(1)
                        for p in procs:
                            sim.signal(k, p)
                    yield from sim.gwait()

                _spawn(sim, driver())
                retval = sim.run(10)
                self.assertEqual(sorted(woke), [0] * 50 + [1] * 50 + [2] * 50)
                # The cancelled timeouts neither advanced the clock nor counted as events.
                self.assertEqual(retval, (3, 50 * 3 + 51 + 3))
                self.assertEqual(sim.time_queue.event_count(), 50)  # the timeouts at 103

    def test2_shared_deadline_random_wake_order(self):
        ''' All waits share one deadline (a long bucket) and are woken in random order. '''
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                _forbid_full_scans(sim.time_queue)
                n, rounds, deadline = 6 * SCAN_LIMIT, 4, 1000
                woke = []

                def worker(i):
                    for _ in range(rounds):
                        ev = yield from sim.gwait(deadline - sim.time)
                        woke.append((sim.time, ev, i))
                    yield from sim.gwait()

                procs = [_spawn(sim, worker(i)) for i in range(n)]
                rng = random.Random(11)
                counts = []

                def driver():
                    for k in range(rounds):
                        yield from sim.gwait(1)
                        order = list(range(n))
                        rng.shuffle(order)
                        for i in order:
                            sim.signal(k, procs[i])
                        counts.append(sim.time_queue.event_count())  # the n timeouts of the woken waits
                    yield from sim.gwait()

                _spawn(sim, driver())
                retval = sim.run()
                self.assertEqual(counts, [n] * rounds)
                self.assertEqual(len(woke), n * rounds)
                self.assertTrue(all(ev == t - 1 for t, ev, _ in woke))  # no timeout delivered
                self.assertEqual(retval[0], rounds)  # the clock never reached the cancelled deadline
                self.assertEqual(sim.time_queue.event_count(), 0)

    def test3_wake_in_the_time_step_of_the_deadline(self):
        ''' The deadline bucket is already popped for dispatch when the wake-up comes. '''
        for lname, layer, tq in _combos():
            for style in ('generator', 'coroutine'):
                with self.subTest(layer=lname, tq=tq.__name__, style=style):
                    sim = _sim(layer, tq)
                    log = []
                    procs = {}

                    def waker():
                        yield from sim.gwait(5)  # queued before p's timeout in the bucket of time 5
                        sim.send_object(procs['p'], 'hello')

                    def gen():
                        for timeout in (5, 10):
                            ev = yield from sim.gwait(timeout)
                            log.append((sim.time, ev))

                    async def coro():
                        for timeout in (5, 10):
                            ev = await sim.wait(timeout)
                            log.append((sim.time, ev))

                    _spawn(sim, waker())
                    procs['p'] = _spawn(sim, gen() if style == 'generator' else coro())
                    sim.run()
                    # The stale timeout of the first wait must not time out the second one.
                    self.assertEqual(log, [(5, 'hello'), (15, None)])

    def test3b_equal_entry_keeps_its_place(self):
        ''' The very timeout entry goes from now_queue: an equal (p, None) the user
        queued before it keeps its place in front of other events. '''
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                log, procs = [], {}

                def p():
                    for timeout in (5, 10, 10):
                        ev = yield from sim.gwait(timeout)
                        log.append(('p', sim.time, ev))

                def r():
                    ev = yield from sim.gwait()
                    log.append(('r', sim.time, ev))

                # The bucket of time 5 gets: wake-up, user's None for p, 'x' for r, p's timeout.
                sim.schedule_event(5, 'go', _Call('waker', lambda: sim.send_object(procs['p'], 'hello')))
                procs['p'] = _spawn(sim, p())
                sim.schedule_event(5, None, procs['p'])
                sim.schedule_event(5, 'x', _spawn(sim, r()))
                sim.run()
                self.assertEqual(log, [('p', 5, 'hello'), ('p', 5, None), ('r', 5, 'x'), ('p', 15, None)])

    def test3c_wake_in_the_time_step_of_a_deadline_in_the_past(self):
        ''' A negative timeout (accepted, see test_process_mixin.py): the deadline is in the
        past, and a wake-up in the same time step still removes the timeout from there. '''
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                log, procs = [], {}

                def waker():
                    yield from sim.gwait(5)
                    sim.send_object(procs['p'], 'hello')

                def p():
                    yield from sim.gwait(5)  # woken at 5 ahead of the waker
                    ev = yield from sim.gwait(-1)  # the deadline 4 is in the past
                    log.append((sim.time, ev))
                    ev = yield from sim.gwait(10)
                    log.append((sim.time, ev))

                procs['p'] = _spawn(sim, p())
                _spawn(sim, waker())
                sim.run()
                self.assertEqual(log, [(5, 'hello'), (15, None)])  # not (4, None): no stale timeout

    def test4_none_before_the_deadline_ends_the_wait_like_its_timeout(self):
        ''' A wait woken by a None cannot tell it from its timeout and leaves the timeout
        queued: telling them apart would cost a time comparison on every timeout which
        fires. The entry left queued times out the next wait early. '''
        for lname, layer, tq in _combos():
            for style in ('generator', 'coroutine'):
                with self.subTest(layer=lname, tq=tq.__name__, style=style):
                    sim = _sim(layer, tq)
                    log = []

                    def gen():
                        for timeout in (10, 20):
                            ev = yield from sim.gwait(timeout)
                            log.append((sim.time, ev))

                    async def coro():
                        for timeout in (10, 20):
                            ev = await sim.wait(timeout)
                            log.append((sim.time, ev))

                    p = _spawn(sim, gen() if style == 'generator' else coro())
                    sim.schedule_event(2, None, p)  # e.g. a None payload sent by a publisher
                    retval = sim.run()
                    self.assertEqual(log, [(2, None), (10, None)])
                    self.assertEqual(retval[0], 22)  # the second wait's timeout, left queued too

    def test5_pulsed_filter_forwarding_a_none(self):
        ''' As test4: a None payload forwarded by a PULSED filter ends the wait like its timeout. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                pub = sim.publisher(name='pub')
                f = DSFilter(cond=lambda e: True, sigtype=DSFilter.SignalType.PULSED, eps=[pub],
                             one_shot=False, sim=sim)
                log = []

                def p():
                    ev = yield from f.gwait(10)  # the filter forwards the None payload
                    log.append((sim.time, ev))
                    ev = yield from sim.gwait(20)
                    log.append((sim.time, ev))

                def driver():
                    yield from sim.gwait(2)
                    pub.signal(None)

                sim.schedule(0, p())
                sim.schedule(0, driver())
                sim.run()
                self.assertEqual(log, [(2, None), (10, None)])

    def test6_lazy_bucket_never_dispatches_cancelled_timeouts(self):
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                n = 4 * SCAN_LIMIT
                timed_out, woken, late, kinds = [], [], [], []

                def worker(i):
                    ev = yield from sim.gwait(20)  # all share the bucket of time 20
                    (timed_out if ev is None else woken).append((i, sim.time))
                    if ev is not None:
                        late.append((i, sim.time, (yield from sim.gwait())))

                procs = [_spawn(sim, worker(i)) for i in range(n)]

                def driver():
                    yield from sim.gwait(1)
                    for i in range(1, n - 1, 3):
                        sim.signal('early', procs[i])
                    yield from sim.gwait(0)
                    kinds.append(type(_buckets(sim.time_queue)[20]))
                    yield from sim.gwait()

                _spawn(sim, driver())
                sim.run()
                self.assertEqual(kinds, [LazyBucket])
                self.assertEqual(woken, [(i, 1) for i in range(1, n - 1, 3)])
                self.assertEqual(timed_out, [(i, 20) for i in range(n) if i % 3 != 1 or i == n - 1])
                self.assertEqual(late, [])  # no cancelled timeout reached a woken worker

    def test7_cancelled_deadline_keeps_the_clock_type(self):
        ''' A dropped float deadline must not turn a later int time of equal value into a float. '''
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                seen = []

                def p():
                    yield from sim.gwait(3.0)  # the bucket of time 3.0 (a float) is emptied at 1

                def q():
                    yield from sim.gwait(1)
                    yield from sim.gwait(2)  # time 3 (an int)
                    seen.append(repr(sim.time))

                P = _spawn(sim, p())
                sim.schedule_event(1, 'wake', P)
                sim.schedule_event(2, 'tick', _Sub('sink'))  # keeps the key 3.0 off the heap top
                _spawn(sim, q())
                retval = sim.run()
                self.assertEqual(seen, ['3'])
                self.assertEqual(repr(retval[0]), '3')


# ---------------------------------------------------------------------------
# Simulation: termination keeps its semantics and rebuilds nothing needlessly
# ---------------------------------------------------------------------------

class TestTermination(unittest.TestCase):

    def test1_terminations_rebuild_no_bucket(self):
        ''' Returning processes, aborted processes and finishing futures do not search the
        queues, so no bucket is rebuilt. '''
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                cleanup = Mock(wraps=sim.cleanup)
                sim.cleanup = cleanup
                buckets = []

                def bystander():
                    yield from sim.gwait(1000)

                def worker(i):
                    try:
                        yield from sim.gwait(i + 1)
                    except DSAbortException:
                        pass
                    return i

                def probe():
                    yield from sim.gwait(0.5)
                    buckets.append(_buckets(sim.time_queue)[1000])
                    yield from sim.gwait(50)
                    buckets.append(_buckets(sim.time_queue)[1000])

                _spawn(sim, bystander())
                procs = [_spawn(sim, worker(i)) for i in range(40)]
                futures = [sim.future() for _ in range(40)] if lname == 'pubsub' else []
                for i, fut in enumerate(futures):
                    sim.schedule_event(i + 1, i, fut)

                def killer():
                    yield from sim.gwait(0.75)
                    for p in procs[::2]:
                        p.abort()

                _spawn(sim, killer())
                _spawn(sim, probe())
                sim.run(100)
                self.assertEqual([p.value for p in procs], list(range(40)))
                self.assertTrue(all(p.finished() for p in procs))
                self.assertEqual([f.value for f in futures], list(range(len(futures))))
                cleanup.assert_not_called()
                self.assertIs(buckets[0], buckets[1])  # 80 or 120 terminations, never rebuilt

    def test1b_termination_after_an_early_wake_from_a_shared_deadline(self):
        ''' Each worker leaves its lazily cancelled timeout in the shared deadline's bucket
        when it terminates: none of the terminations edits that bucket. Neither workers
        which return nor aborted ones search the queues. '''
        for how in ('return', 'abort'):
            for lname, layer, tq in _combos():
                with self.subTest(how=how, layer=lname, tq=tq.__name__):
                    sim = _sim(layer, tq)
                    n, deadline = 4 * SCAN_LIMIT, 1000
                    seen = []

                    def bystander():
                        yield from sim.gwait(deadline)

                    def worker(i):
                        try:
                            ev = yield from sim.gwait(deadline)
                        except DSAbortException:
                            ev = i
                        seen.append(_buckets(sim.time_queue)[deadline])
                        return ev

                    _spawn(sim, bystander())
                    procs = [_spawn(sim, worker(i)) for i in range(n)]

                    def driver():
                        yield from sim.gwait(1)
                        order = list(range(n))
                        random.Random(5).shuffle(order)
                        for i in order:
                            if how == 'return':
                                sim.signal(i, procs[i])
                            else:
                                procs[i].abort()
                        yield from sim.gwait(1)
                        seen.append(_buckets(sim.time_queue)[deadline])

                    _spawn(sim, driver())
                    drop = Mock(wraps=sim.time_queue.delete_sub)
                    sim.time_queue.delete_sub = drop
                    sim.run(10)
                    self.assertEqual([p.value for p in procs], list(range(n)))
                    drop.assert_not_called()  # nor is the driver's return
                    lazy = [b for b in seen if b.__class__ is LazyBucket]
                    self.assertTrue(lazy)
                    self.assertTrue(all(b is lazy[0] for b in lazy))  # n terminations, never rebuilt
                    self.assertEqual(sim.time_queue.event_count(), 1)  # the bystander's timeout

    def test2_events_for_a_failed_process_are_purged(self):
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                P = {}

                def p():
                    while True:
                        yield from sim.gwait(100)

                sim.schedule_event(1, 'kill', _Call('killer', lambda: P['p'].fail(KeyError('k'))))
                P['p'] = _spawn(sim, p())
                sim.schedule_event(1, 'same time', P['p'])  # in now_queue when p fails
                sim.schedule_event(3, 'later', P['p'])
                sim.schedule_event(30, 'far', P['p'])
                retval = sim.run(1000)  # bounded: a purge which went missing must fail, not hang
                self.assertEqual(retval[0], 1)
                self.assertIsInstance(P['p'].exc, KeyError)
                self.assertEqual(sim.time_queue.event_count(), 0)

    def test3_late_events_for_raw_generator_and_coroutine(self):
        ''' Left queued when they return (they are not cleaned up): delivered and ignored. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(LiteLayer2, tq)
                ran = []

                def gen():
                    yield from sim.gwait(1)
                    ran.append(('gen', sim.time))

                async def coro():
                    await sim.wait(2)
                    ran.append(('coro', sim.time))

                g, c = sim.schedule(0, gen()), sim.schedule(0, coro())
                for t, sub in ((5, g), (6, c)):
                    sim.schedule_event(t, 'late', sub)
                retval = sim.run()  # must not raise "cannot reuse already awaited coroutine"
                self.assertEqual(ran, [('gen', 1), ('coro', 2)])
                self.assertEqual(retval, (6, 6))

    def test4_future_finished_with_none(self):
        ''' A None result finishes the future; the deliveries after it are ignored. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                fut = sim.future()
                log = []

                def watcher():
                    with sim.observe_pre(fut):
                        for _ in range(4):
                            ev = yield from sim.gwait(20, cond=lambda e: e is fut)
                            log.append((sim.time, ev is fut, fut.value))

                sim.schedule(0, watcher())
                sim.schedule_event(1, None, fut)
                sim.schedule_event(2, 'second', fut)
                sim.schedule_event(3, 'third', fut)
                retval = sim.run()
                self.assertEqual(log, [(1, True, None), (21, False, None), (41, False, None), (61, False, None)])
                self.assertEqual(retval, (61, 9))  # 'second' and 'third' delivered and ignored
                self.assertTrue(fut.finished())
                self.assertIsNone(fut.value)

    def test5_abort_leaves_pending_events(self):
        ''' The queues are not searched: the pending event is delivered later and ignored. '''
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)

                def proc():
                    try:
                        yield from sim.gwait(10)
                    except DSAbortException:
                        return 'aborted'

                p = _spawn(sim, proc())
                sim.run(1)
                sim.schedule_event(5, 'pending', p)
                _forbid_full_scans(sim.time_queue)
                p.abort()
                sim.run(2)
                self.assertEqual(p.value, 'aborted')
                self.assertEqual(sim.time_queue.event_count(), 1)
                self.assertEqual(sim.run()[0], 6)
                self.assertEqual(p.value, 'aborted')

    def test6_finish_before_start_removes_the_start_event(self):
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                delete_sub = Mock(wraps=sim.time_queue.delete_sub)
                sim.time_queue.delete_sub = delete_sub
                ran = []

                def proc():
                    ran.append(sim.time)
                    yield from sim.gwait(1)

                p = _spawn(sim, proc(), 3)
                starter = getattr(p, '_starter', None)
                p.fail(ValueError('never started'))
                self.assertEqual(sim.time_queue.event_count(), 0)
                self.assertNotIn(((starter,),), [c[:1] for c in delete_sub.call_args_list] if starter else [])
                sim.run()
                self.assertEqual(ran, [])
                self.assertFalse(p.started())

    def test7_killed_while_the_start_event_is_in_now_queue(self):
        ''' A start event already popped for dispatch is delivered, as a no-op. '''
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                P, log = {}, []

                def p(name):
                    log.append(name)
                    yield from sim.gwait(3)

                def killer():
                    P['a'].fail(KeyError('k'))
                    P['b'].finish('early')
                    P['c'].abort()
                    yield from sim.gwait(1)

                _spawn(sim, killer())
                for name in 'abc':
                    P[name] = _spawn(sim, p(name))
                self.assertEqual(sim.run(), (1, 9) if lname == 'pubsub' else (1, 5))
                self.assertEqual(log, [])

    def test8_manually_kicked_process(self):
        ''' A start-up done by hand leaves the start event queued; finishing removes it. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)

                def gen():
                    yield from sim.gwait(1)

                p = DSProcess(gen(), sim=sim).schedule(3)
                p._starter.send(None)
                self.assertEqual(sim.run(), (1, 2))
                self.assertTrue(p.finished())
                self.assertEqual(sim.time_queue.event_count(), 0)


# ---------------------------------------------------------------------------
# DSTimeoutContext
# ---------------------------------------------------------------------------

class TestTimeoutContext(unittest.TestCase):

    def test1_cleanup_looks_into_its_bucket_only(self):
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                _forbid_full_scans(sim.time_queue)
                seen = []

                def proc():
                    with sim.timeout(50) as outer:
                        with sim.timeout(20) as inner:
                            seen.append((yield from sim.gwait(5)))
                        seen.append(sim.time_queue.event_count())  # only the entry of the inner context is gone
                    seen.append(sim.time_queue.event_count())
                    seen.append((outer.interrupted(), inner.interrupted()))
                    yield from sim.gwait()

                sim.schedule(0, proc())
                retval = sim.run()
                self.assertEqual(seen, [None, 1, 0, (False, False)])
                self.assertEqual(retval[0], 5)

    def test2_nested_contexts_sharing_the_default_exception(self):
        ''' The inner context's cleanup must not remove the outer timeout as well. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                log = []

                def proc():
                    outer = DSTimeoutContext(10, sim=sim)  # both use the default exception object
                    try:
                        inner = DSTimeoutContext(5, sim=sim)
                        yield from sim.gwait(2)
                        inner.cleanup()
                        yield from sim.gwait(100)
                        log.append(('not interrupted', sim.time))
                    except DSTimeoutContextError:
                        log.append(('interrupted', sim.time))
                    finally:
                        outer.cleanup()

                sim.schedule(0, proc())
                sim.run()
                self.assertEqual(log, [('interrupted', 10)])

    def test2b_nested_contexts_sharing_the_default_exception_keep_their_order(self):
        ''' The inner context's cleanup removes its own entry, not the equal one of the
        outer context: the outer exception keeps its place in the shared time step,
        ahead of an event queued after it. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                log = []

                def proc():
                    outer = DSTimeoutContext(10, sim=sim)  # both use the default exception object
                    try:
                        yield from sim.gwait(3)
                        inner = DSTimeoutContext(7, sim=sim)  # the outer deadline too
                        yield from sim.gwait(2)
                        inner.cleanup()
                        yield from sim.gwait(100)
                    except DSTimeoutContextError:
                        log.append(('interrupted', sim.time))
                    finally:
                        outer.cleanup()

                def other():
                    yield from sim.gwait(1)
                    yield from sim.gwait(9)  # due at 10, queued between the two contexts' entries
                    log.append(('other woken', sim.time))

                sim.schedule(0, proc())
                sim.schedule(0, other())
                sim.run()
                self.assertEqual(log, [('interrupted', 10), ('other woken', 10)])

    def test3_exit_in_the_time_step_of_the_deadline(self):
        ''' The context's exception must not escape after the block it guarded. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                log = []

                def proc():
                    with sim.timeout(5) as cm:
                        ev = yield from sim.gwait(100)
                        log.append(('in', sim.time, ev))
                    log.append(('exit', sim.time, cm.interrupted()))
                    ev = yield from sim.gwait(10)
                    log.append(('after', sim.time, ev))

                p = sim.process(proc())
                sim.schedule_event(5, 'wake', p)  # queued before the context's exception
                p.schedule(0)
                retval = sim.run()
                self.assertEqual(log, [('in', 5, 'wake'), ('exit', 5, False), ('after', 15, None)])
                self.assertEqual(retval[0], 15)

    def test3b_copy_of_the_exception_sent_in_the_time_step_of_the_deadline(self):
        ''' A copy of cm.exc sent by other code reaches the process, also in the time
        step in which the context's own exception ended the block, whichever process
        was scheduled first: the context removes only the entry it queued. '''
        for tq in QUEUES:
            for sender_first in (True, False):
                with self.subTest(tq=tq.__name__, sender_first=sender_first):
                    sim = _sim(PubSubLayer2, tq)
                    log, cms = [], []

                    def worker():
                        with sim.timeout(5) as cm:
                            cms.append(cm)
                            yield from sim.gwait(100)
                        log.append(('exit', sim.time, cm.interrupted()))
                        try:
                            ev = yield from sim.gwait(10)
                            log.append(('after', sim.time, ev))
                        except DSTimeoutContextError as e:
                            log.append(('copy', sim.time, e is cm.exc))

                    def sender():
                        yield from sim.gwait(5)
                        sim.signal(cms[0].exc, w)

                    w = sim.process(worker())
                    s = sim.process(sender())
                    for p in ((s, w) if sender_first else (w, s)):
                        p.schedule(0)
                    sim.run()
                    self.assertEqual(log, [('exit', 5, True), ('copy', 5, True)])

    def test4_reschedule_from_another_process(self):
        ''' As before, cleanup() removes the entry of the process running it. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                sim = _sim(PubSubLayer2, tq)
                log, cms = [], []

                def a():
                    try:
                        with sim.timeout(10) as cm:
                            cms.append(cm)
                            yield from sim.gwait(100)
                    except DSTimeoutContextError:
                        log.append(('a interrupted', sim.time))
                    log.append(('a exit', sim.time))
                    ev = yield from sim.gwait(100)
                    log.append(('a2', sim.time, ev))

                def b():
                    yield from sim.gwait(2)
                    cms[0].reschedule(5)
                    try:
                        yield from sim.gwait(100)
                    except DSTimeoutContextError:
                        log.append(('b interrupted', sim.time))

                sim.schedule(0, a())
                sim.schedule(0, b())
                self.assertEqual(sim.run(), (110, 8))
                self.assertEqual(log, [('b interrupted', 7), ('a exit', 10), ('a2', 110, None)])

    def _rescheduled_by_another_process(self, tq, owner_reschedules):
        sim = _sim(PubSubLayer2, tq)
        log, cms, procs = [], [], {}

        def a():
            try:
                with sim.timeout(10) as cm:
                    cms.append(cm)
                    ev = yield from sim.gwait(100)
                    log.append(('a in', sim.time, ev))
                    if owner_reschedules:
                        cm.reschedule(20)  # its own entry at 10 goes, b's at 7 stays
                        ev = yield from sim.gwait(100)
                        log.append(('a in', sim.time, ev))
                log.append(('a exit', sim.time, cm.interrupted()))
            except DSTimeoutContextError:
                log.append(('a raised', sim.time))
            ev = yield from sim.gwait(50)
            log.append(('a after', sim.time, ev))

        def b():
            yield from sim.gwait(2)
            cms[0].reschedule(5)  # queues (b, exc) at 7
            if owner_reschedules:
                try:
                    yield from sim.gwait(100)
                except DSTimeoutContextError:
                    log.append(('b interrupted', sim.time))
            # else b returns: (b, exc) at 7 is left queued, delivered to it and ignored

        def c():
            yield from sim.gwait(3)
            sim.signal('wake', procs['a'])

        procs['a'] = sim.schedule(0, a())
        sim.schedule(0, b())
        sim.schedule(0, c())
        return log, sim.run()

    def test5_owner_leaves_after_a_reschedule_from_another_process(self):
        ''' The owner's own entry is still queued at 10 and has to go when it leaves at 3. '''
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                log, retval = self._rescheduled_by_another_process(tq, owner_reschedules=False)
                self.assertEqual(log, [('a in', 3, 'wake'), ('a exit', 3, False), ('a after', 53, None)])
                self.assertEqual(retval, (53, 11))  # incl. b's (b, exc) at 7, b having returned

    def test6_owner_reschedules_after_another_process(self):
        for tq in QUEUES:
            with self.subTest(tq=tq.__name__):
                log, retval = self._rescheduled_by_another_process(tq, owner_reschedules=True)
                self.assertEqual(log, [('a in', 3, 'wake'), ('b interrupted', 7), ('a exit', 23, True),
                                       ('a after', 73, None)])
                self.assertEqual(retval, (73, 12))


# ---------------------------------------------------------------------------
# Queued objects are never compared
# ---------------------------------------------------------------------------

class TestNoComparisons(unittest.TestCase):

    def test1_subscriber_which_must_not_be_compared(self):
        ''' Early wakes, terminations, start-up removal and timeout contexts look for
        their entries by identity, among events of a subscriber which must not be compared. '''
        for lname, layer, tq in _combos():
            with self.subTest(layer=lname, tq=tq.__name__):
                sim = _sim(layer, tq)
                z = _RaisingEq('z')
                for t in (0, 1, 2, 3, 4, 5, 10, 20, 50):
                    sim.schedule_event(t, ('for z', t), z)  # z in every bucket, ahead of the rest
                log = []

                def waiter():
                    for _ in range(3):
                        ev = yield from sim.gwait(10)
                        log.append(('waiter', sim.time, ev))
                    return 'waiter'

                def short():
                    yield from sim.gwait(2)
                    sim.signal(('now', 2), z)  # in now_queue when we finish
                    return 'short'

                def guarded():
                    with sim.timeout(5):
                        ev = yield from sim.gwait(1)
                    log.append(('guarded', sim.time, ev))

                w = _spawn(sim, waiter())
                procs = [w, _spawn(sim, short())]
                if lname == 'pubsub':
                    procs.append(_spawn(sim, guarded()))
                late = _spawn(sim, waiter(), 4)
                for t in (1, 3, 20):
                    sim.schedule_event(t, ('kick', t), w)

                def killer():
                    yield from sim.gwait(3)
                    late.abort()  # before its start-up at 4

                _spawn(sim, killer())
                retval = sim.run()
                self.assertEqual([x for x in log if x[0] == 'waiter'],
                                 [('waiter', 1, ('kick', 1)), ('waiter', 3, ('kick', 3)), ('waiter', 13, None)])
                self.assertEqual([x for x in log if x[0] == 'guarded'], [('guarded', 1, None)] if lname == 'pubsub' else [])
                self.assertEqual(retval[0], 50)
                self.assertTrue(late.finished() and not late.started())


# ---------------------------------------------------------------------------
# A backend with only the abstract methods
# ---------------------------------------------------------------------------

class TestOtherBackend(unittest.TestCase):

    def _scenario(self, tq):
        sim = _sim(PubSubLayer2, tq)
        log = []
        procs = {}

        def waker():
            yield from sim.gwait(5)
            sim.send_object(procs['p'], 'hello')  # in the time step of p's deadline

        def p():
            for timeout in (5, 10, 10):
                ev = yield from sim.gwait(timeout)
                log.append(('p', sim.time, ev))
            with sim.timeout(3):
                ev = yield from sim.gwait(1)
                log.append(('p', sim.time, ev))
            return 'p done'

        def q():
            for _ in range(3):
                ev = yield from sim.gwait(100)
                log.append(('q', sim.time, ev))

        sim.schedule(0, waker())
        procs['p'] = sim.schedule(0, p())
        procs['q'] = sim.schedule(0, q())
        for t in (2, 4, 60):
            sim.schedule_event(t, ('kick', t), procs['q'])
        sim.schedule_event(50, 'late', procs['p'])  # delivered to p, which returned at 26, and ignored
        return log, sim.run(), procs['p'].value

    def test1_same_results_as_the_builtin_backends(self):
        expected = self._scenario(TQBinTree)
        log, retval, value = expected
        self.assertEqual([x for x in log if x[0] == 'p'],
                         [('p', 5, 'hello'), ('p', 15, None), ('p', 25, None), ('p', 26, None)])
        self.assertEqual((retval[0], value), (60, 'p done'))  # q's last kick
        self.assertEqual(self._scenario(TQBisect), expected)
        self.assertEqual(self._scenario(_ListQueue), expected)


if __name__ == '__main__':
    unittest.main()
