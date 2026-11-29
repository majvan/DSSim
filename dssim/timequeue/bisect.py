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
from typing import Deque, Optional, Tuple, Union
from bisect import bisect_left, bisect_right
from itertools import chain, repeat
from operator import indexOf, is_, itemgetter
from dssim.base import EventType, ISubscriber
from dssim.timequeue.base import (
    ITimeQueue, LazyBucket, _subscriber_of, cancel_in_bucket, compacted, drop_subscriber, locate_subscriber,
    remove_from_bucket,
)
from collections import deque

TimeType = float
ElementType = Tuple[ISubscriber, Union[EventType, ISubscriber]]

_time_of = itemgetter(0)
_events_of = itemgetter(1)
_deque_popleft = deque.popleft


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


class TQBisect(ITimeQueue):
    ''' Maintains a queue of (time, deque(elements)) buckets sorted by time.

    Each bucket stores all events with the same timestamp in FIFO order:
        (time, deque([(subscriber, event), ...]))

    This lets same-time events be drained from the first bucket without a
    separate now-queue structure.
    '''
    def __init__(self) -> None:
        self._queue: Deque[Tuple[TimeType, Deque[ElementType]]] = deque()

    def add_element(self, time: float, element: ElementType) -> None:
        '''Add one non-zero-time (subscriber,event) element at absolute `time`.'''
        if not self._queue:
            self._queue.append((time, deque([element])))
            return

        if time > self._queue[-1][0]:
            self._queue.append((time, deque([element])))
            return

        if time == self._queue[-1][0]:
            self._queue[-1][1].append(element)
            return

        i = bisect_right(self._queue, time, key=lambda x: x[0])
        if i > 0 and self._queue[i - 1][0] == time:
            self._queue[i - 1][1].append(element)
        else:
            self._queue.insert(i, (time, deque([element])))

    def get_first_time(self) -> TimeType:
        '''Return timestamp of the first bucket (expected deque is not empty).'''
        return self._queue[0][0]

    def pop_first_bucket(self) -> Deque[ElementType]:
        '''Pop and return the first bucket deque (expected deque is not empty).'''
        return self._queue.popleft()[1]

    def insertleft(self, time: TimeType, events: Deque[ElementType]) -> None:
        '''Insert a prepared bucket at `time` preserving same-time FIFO order.'''
        if events:
            if not self._queue:
                self._queue.appendleft((time, events))
                return
            first_time, first_events = self._queue[0]
            if first_time == time:
                # Preserve already-scheduled order at this timestamp.
                first_events.extend(events)
                return
            if first_time > time:
                self._queue.appendleft((time, events))
                return
            # Defensive fallback: keep time ordering if called with a later time.
            i = bisect_right(self._queue, time, key=lambda x: x[0])
            if i > 0 and self._queue[i - 1][0] == time:
                self._queue[i - 1][1].extend(events)
            else:
                self._queue.insert(i, (time, events))

    def _find(self, time: TimeType) -> int:
        '''Index of the bucket at `time`, -1 if there is none. Costs what add_element()
        costs; the last bucket is checked first (long deadlines are typically the latest).'''
        queue = self._queue
        i = len(queue) - 1
        if i < 0 or queue[i][0] == time:
            return i
        i = bisect_left(queue, time, key=_time_of)
        if i == len(queue) or queue[i][0] != time:
            return -1
        return i

    def remove_element(self, time: TimeType, element: ElementType, identical: bool = False) -> bool:
        '''Remove one element queued at absolute `time` made of the same objects
        as `element` - with `identical`, `element` itself; return False if there
        is none.

        Only the bucket at `time` is searched (O(len(bucket)) at C speed).
        '''
        i = self._find(time)
        if i < 0:
            return False
        bucket = self._queue[i][1]
        if not remove_from_bucket(bucket, element, identical):
            return False
        if not bucket:
            # An empty bucket must go, otherwise run() would advance the clock to its time.
            del self._queue[i]
        return True

    def cancel_element(self, time: TimeType, element: ElementType) -> None:
        '''Remove `element`, the very object still queued at absolute `time`, in
        O(1) amortized once its bucket is found; in the middle of a long bucket
        the element is cancelled lazily (see LazyBucket).
        '''
        queue = self._queue
        if queue and queue[-1][0] == time:  # as _find(): long deadlines are typically the latest
            i = -1
        else:
            i = bisect_left(queue, time, key=_time_of)
            if i == len(queue) or queue[i][0] != time:
                return
        t, bucket = queue[i]
        if bucket[0] is element:
            # The earliest wait for this deadline - with distinct deadlines the only one.
            _deque_popleft(bucket)  # not LazyBucket.popleft: no compaction needed
            if not bucket:
                # An empty bucket must go, otherwise run() would advance the clock to its time.
                del queue[i]
            elif bucket.__class__ is LazyBucket and 2 * len(bucket.cancelled) >= len(bucket):
                bucket.compact()
                if not bucket:
                    del queue[i]
            return
        kept = cancel_in_bucket(bucket, element)
        if kept is None:
            del queue[i]
        elif kept is not bucket:
            queue[i] = (t, kept)  # keeps the bucket's own time object

    def discard_element(self, time: TimeType, element: ElementType) -> bool:
        '''Remove `element`, the very object, if it is still queued at absolute
        `time`; return whether it was: remove_element(time, element, True) with
        remove_from_bucket() inlined for the bucket of the current time - the
        first one. For the timeout of a gwait(0) woken by a value it is the last
        element of that bucket, mostly alone there.
        '''
        queue = self._queue
        if not queue:
            return False
        t, bucket = queue[0]
        if t != time:
            # Only later buckets: none at `time`. An earlier one: times in the past.
            return False if t > time else self.remove_element(time, element, True)
        if bucket.__class__ is LazyBucket:
            bucket.compact()  # must not match an element cancelled already
        if not bucket:
            return False
        if bucket[-1] is element:
            bucket.pop()
            if not bucket:
                del queue[0]  # an empty bucket must go, otherwise run() would advance the clock to its time
            return True
        try:
            i = indexOf(map(is_, bucket, repeat(element)), True)
        except ValueError:
            return False
        del bucket[i]  # not the last element: the bucket stays
        return True

    def delete_sub(self, sub: ISubscriber) -> None:
        '''Delete all queued events targeted to the provided subscriber.

        sim.cleanup() calls it whenever a process or future terminates, when
        normally nothing is queued for it any more. So a look over all elements
        at C speed comes first - this keeps every termination O(n) in the number
        of queued events, the price of removing exactly what is queued for the
        subscriber without bookkeeping on the hot path (see TQBinTree.delete_sub()).
        Only when it finds some are they located (at C speed too) and removed
        from their buckets, instead of rebuilding the whole queue. An empty queue
        is not looked at at all (see _subscriber_of in timequeue/base.py for the look).
        '''
        queue = self._queue
        if not queue or not any(map(is_, map(_subscriber_of, chain.from_iterable(map(_events_of, queue))), repeat(sub))):
            return
        # From the last bucket backwards: deleting an emptied one keeps the indices before it.
        for i, positions in reversed(locate_subscriber(lambda: map(_events_of, queue), sub)):
            if not drop_subscriber(queue[i][1], positions, sub):
                del queue[i]

    def delete_val(self, val: ElementType) -> None:
        ''' Delete all the objects which have the provided value. '''
        new_queue: Deque[Tuple[TimeType, Deque[ElementType]]] = deque()
        for t, events in self._queue:
            filtered = deque(e for e in compacted(events) if e != val)
            if filtered:
                new_queue.append((t, filtered))
        self._queue = new_queue

    def event_count(self) -> int:
        '''Get number of queued events (not number of time buckets).'''
        return sum(len(compacted(events)) for _, events in self._queue)

    def __bool__(self) -> bool:
        '''O(1) non-empty check used by the simulation hot path.'''
        return bool(self._queue)
