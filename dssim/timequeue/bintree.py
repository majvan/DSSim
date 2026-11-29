# Copyright 2020- majvan (majvan@gmail.com)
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
Queue of events and logic around it.
The queue class also maintains current absolute time.
'''
from typing import Deque, Dict, List, Optional, Tuple, Union
from heapq import heapify, heappop, heappush
from itertools import chain, repeat
from operator import indexOf, is_
from dssim.base import EventType, ISubscriber
from dssim.timequeue.base import (
    ITimeQueue, LazyBucket, _subscriber_of, cancel_in_bucket, compacted, drop_subscriber, locate_subscriber,
    remove_from_bucket,
)
from collections import deque

TimeType = float
ElementType = Tuple[ISubscriber, Union[EventType, ISubscriber]]

_deque_popleft = deque.popleft

# The key of a dropped bucket is searched for and removed from heaps up to
# this size (O(n) at C speed); larger heaps keep it as a stale key.
HEAP_SCAN_LIMIT = 64


class _VoidSubscriber:
    ''' Sentinel subscriber returned by get0() when the queue is empty. '''
    def send(self, event: EventType) -> None:
        raise RuntimeError('A void subscriber is never expected to be called.')

_void_subscriber = _VoidSubscriber()


class NowQueue(deque):
    ''' Special queue for "now-time" events.

    It does not hold event times and is used purely as FIFO for events
    scheduled at current simulation time.
    '''
    pass


class TQBinTree(ITimeQueue):
    ''' Maintains a queue of (time, deque(elements)) buckets sorted by time.

    Each bucket stores all events with the same timestamp in FIFO order:
        (time, deque([(subscriber, event), ...]))

    This lets same-time events be drained from the first bucket without a
    separate now-queue structure.
    '''
    def __init__(self) -> None:
        # Internal representation uses a min-heap of timestamps plus one FIFO
        # bucket (deque) per timestamp for O(log n) insertion of new times.
        self._heap: List[TimeType] = []
        self._buckets: Dict[TimeType, Deque[ElementType]] = {}

    @property
    def _queue(self) -> Deque[Tuple[TimeType, Deque[ElementType]]]:
        '''Compatibility view used by tests/debugging.

        Returns buckets sorted by time. Runtime code should use dedicated
        methods on TimeQueue instead of traversing this view directly.
        '''
        return deque((t, compacted(self._buckets[t])) for t in sorted(self._buckets))

    def add_element(self, time: float, element: ElementType) -> None:
        '''Add one non-zero-time (subscriber,event) element at absolute `time`.'''
        bucket = self._buckets.get(time)
        if bucket is not None:
            bucket.append(element)
            return
        self._buckets[time] = deque([element])
        heappush(self._heap, time)

    def get_first_time(self) -> TimeType:
        '''Return timestamp of the first bucket (expected deque is not empty).'''
        while self._heap and self._heap[0] not in self._buckets:
            heappop(self._heap)
        return self._heap[0]

    def pop_first_bucket(self) -> Deque[ElementType]:
        '''Pop and return the first bucket deque (expected deque is not empty).'''
        while self._heap:
            t = heappop(self._heap)
            bucket = self._buckets.pop(t, None)
            if bucket is not None:
                return bucket
        return deque()

    def insertleft(self, time: TimeType, events: Deque[ElementType]) -> None:
        '''Insert a prepared bucket at `time` preserving same-time FIFO order.'''
        if events:
            bucket = self._buckets.get(time)
            if bucket is not None:
                # Preserve already-scheduled order at this timestamp.
                bucket.extend(events)
            else:
                self._buckets[time] = events
                heappush(self._heap, time)

    def remove_element(self, time: TimeType, element: ElementType, identical: bool = False) -> bool:
        '''Remove one element queued at absolute `time` made of the same objects
        as `element` - with `identical`, `element` itself; return False if there
        is none.

        Only the bucket at `time` is searched (O(len(bucket)) at C speed).
        '''
        bucket = self._buckets.get(time)
        if bucket is None or not remove_from_bucket(bucket, element, identical):
            return False
        if not bucket:
            self._drop_bucket(time)
        return True

    def cancel_element(self, time: TimeType, element: ElementType) -> None:
        '''Remove `element`, the very object still queued at absolute `time`, in
        O(1) amortized: only its bucket is touched, and in the middle of a long
        bucket the element is cancelled lazily (see LazyBucket).
        '''
        bucket = self._buckets.get(time)
        if not bucket:
            return
        if bucket[0] is not element:
            kept = cancel_in_bucket(bucket, element)
            if kept is None:
                self._drop_bucket(time)
            elif kept is not bucket:
                self._buckets[time] = kept
            return
        # The earliest wait for this deadline - with distinct deadlines the only one.
        _deque_popleft(bucket)  # not LazyBucket.popleft: no compaction needed
        if bucket:
            if bucket.__class__ is LazyBucket and 2 * len(bucket.cancelled) >= len(bucket):
                bucket.compact()
                if not bucket:
                    self._drop_bucket(time)
            return
        # self._drop_bucket(time), inline
        buckets = self._buckets
        del buckets[time]
        if not buckets:
            self._heap.clear()
            return
        heap = self._heap
        if len(heap) <= HEAP_SCAN_LIMIT:
            if heap[0] == time:
                heappop(heap)
            else:
                try:
                    heap.remove(time)
                except ValueError:
                    pass
                else:
                    heapify(heap)
            while heap[0] not in buckets:
                heappop(heap)
            return
        while heap[0] not in buckets:
            heappop(heap)
        if len(heap) > 2 * len(buckets) + 64:
            self._heap = list(buckets)
            heapify(self._heap)

    def discard_element(self, time: TimeType, element: ElementType) -> bool:
        '''Remove `element`, the very object, if it is still queued at absolute
        `time`; return whether it was: remove_element(time, element, True) with
        remove_from_bucket() inlined. For the timeout of a gwait(0) woken by a
        value it is the last element of the bucket of the current time, mostly
        alone there.
        '''
        bucket = self._buckets.get(time)
        if not bucket:
            return False
        if bucket.__class__ is LazyBucket:
            bucket.compact()  # must not match an element cancelled already
            if not bucket:
                return False
        if bucket[-1] is element:
            bucket.pop()
            if not bucket:
                self._drop_bucket(time)
            return True
        try:
            i = indexOf(map(is_, bucket, repeat(element)), True)
        except ValueError:
            return False
        del bucket[i]  # not the last element: the bucket stays
        return True

    def _drop_bucket(self, time: TimeType) -> None:
        # An emptied bucket must go, otherwise run() would advance the clock to
        # its time. Its heap key could stay, as get_first_time() and
        # pop_first_bucket() skip keys without a bucket, but not harmlessly: a
        # stale key equal to the time of a bucket created later with another
        # numeric type (3.0 vs 3) passes for that bucket's key and gives sim.time
        # its type. So the key goes right away where that is cheap - on top of
        # the heap, or anywhere in a small heap. In a large heap it stays until
        # it surfaces or the heap is rebuilt (once stale keys outnumber the live
        # ones, as far-future deadlines may never surface); that is the edge left.
        buckets = self._buckets
        del buckets[time]
        if not buckets:
            # Nothing is queued any more: every key left in the heap is stale.
            self._heap.clear()
            return
        # The heap holds the keys of the buckets left, so the loops below stop
        # at one of them before it is empty.
        heap = self._heap
        if len(heap) <= HEAP_SCAN_LIMIT:
            # Removed and re-heapified at C speed: cheaper than a Python sift for
            # the few keys of a small heap, which never needs the rebuild below.
            if heap[0] == time:
                heappop(heap)
            else:
                try:
                    heap.remove(time)
                except ValueError:
                    pass
                else:
                    heapify(heap)
            while heap[0] not in buckets:
                heappop(heap)
            return
        while heap[0] not in buckets:
            heappop(heap)
        if len(heap) > 2 * len(buckets) + 64:
            self._heap = list(buckets)
            heapify(self._heap)

    def delete_sub(self, sub: ISubscriber) -> None:
        '''Delete all queued events targeted to the provided subscriber.

        sim.cleanup() calls it whenever a process or future terminates, when
        normally nothing is queued for it any more. So a look over all elements
        at C speed comes first - this keeps every termination O(n) in the number
        of queued events (tens of ns per event, more when they are spread over
        many buckets), the price of removing exactly what is queued for the
        subscriber without bookkeeping on the hot path. Only when it finds some
        are they located (at C speed too) and removed from their buckets,
        instead of rebuilding every bucket and the heap. An empty queue is not
        looked at at all (see _subscriber_of in timequeue/base.py for the look).
        '''
        buckets = self._buckets
        if not buckets or not any(map(is_, map(_subscriber_of, chain.from_iterable(buckets.values())), repeat(sub))):
            return
        keys = list(buckets)
        for i, positions in locate_subscriber(buckets.values, sub):
            if not drop_subscriber(buckets[keys[i]], positions, sub):
                self._drop_bucket(keys[i])

    def delete_val(self, val: ElementType) -> None:
        ''' Delete all the objects which have the provided value. '''
        new_buckets: Dict[TimeType, Deque[ElementType]] = {}
        for t, events in self._buckets.items():
            filtered = deque(e for e in compacted(events) if e != val)
            if filtered:
                new_buckets[t] = filtered
        self._buckets = new_buckets
        self._heap = sorted(new_buckets.keys())

    def event_count(self) -> int:
        '''Get number of queued events (not number of time buckets).'''
        return sum(len(compacted(events)) for events in self._buckets.values())

    def __bool__(self) -> bool:
        '''O(1) non-empty check used by the simulation hot path.'''
        return bool(self._buckets)
