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
Interface for simulation time-queue implementations.
'''

from abc import ABC, abstractmethod
from bisect import bisect_right
from collections import deque
from itertools import accumulate, chain, compress, count, islice, repeat
from operator import indexOf, is_, is_not, itemgetter
from typing import Callable, Deque, Dict, Iterable, List, Optional, Tuple, Union

from dssim.base import EventType, ISubscriber

TimeType = float
ElementType = Tuple[ISubscriber, Union[EventType, ISubscriber]]

# Buckets up to this length are searched when an element is removed from
# their middle; longer ones cancel it lazily (see LazyBucket).
SCAN_LIMIT = 32

# Up to this many elements of one subscriber are deleted from a bucket one by
# one (each O(len) at C speed); for more the bucket is filtered once.
_DELETE_LIMIT = 4

# Up to this many cancelled elements are searched for and deleted one by one
# when a LazyBucket is compacted; for more the bucket is rebuilt.
_FEW_CANCELLED = 2

# The subscriber of a queued (subscriber, event) element. Whether any of the
# `elements` is addressed to `sub` is asked, where needed, by
#     any(map(is_, map(_subscriber_of, elements), repeat(sub)))
# written out at each use: a helper's Python call costs more instructions.
# It compares by identity, like the filters which remove such elements (so no
# __eq__ is called), and runs at C speed: the queues are searched further and
# edited only when it answers True. A lazily cancelled element counts (see
# drop_subscriber()).
_subscriber_of = itemgetter(0)
_deque_popleft = deque.popleft


class LazyBucket(deque):
    '''A bucket some of whose elements were cancelled but are still stored.

    Removing an element from the middle of a deque costs O(len). When many
    waits share one deadline and are woken in random order that adds up to
    O(n^2). A long bucket therefore only records such an element in
    `cancelled` (by identity, see cancel()) and drops it when compacting:
    when the bucket is consumed (first popleft()) or when cancelled elements
    make up half of it, so each cancellation is O(1) amortized and at least
    half of the stored elements are live. Ordinary buckets stay plain deques,
    so the time queue's hot path is not affected.

    The run loop drains a popped bucket with popleft(): the cancelled elements
    must be gone before the first of them is dispatched. Only that first call
    runs Python code: it compacts the bucket and turns it into a
    _CompactedBucket, which pops the rest with deque's own popleft.
    '''
    __slots__ = ('cancelled',)

    def __init__(self, iterable: Iterable[ElementType] = ()) -> None:
        super().__init__(iterable)
        self.cancelled: Dict[int, ElementType] = {}  # id -> element, keeps the ids valid

    def cancel(self, element: ElementType) -> None:
        '''Record `element`, stored in the bucket, as cancelled.'''
        if self.__class__ is not LazyBucket:
            # A _CompactedBucket put back into a time queue (run(future=...) leaves the
            # rest of a bucket in now_queue) has to compact again before its next popleft.
            self.__class__ = LazyBucket
        self.cancelled[id(element)] = element

    def compact(self) -> None:
        '''Drop the cancelled elements, keeping the order of the rest.'''
        cancelled = self.cancelled
        if cancelled:
            if len(cancelled) <= _FEW_CANCELLED:
                for e in cancelled.values():  # a search at C speed is cheaper than a rebuild
                    while remove_identical(self, e):
                        pass
            else:
                kept = [e for e in self if id(e) not in cancelled]
                self.clear()
                self.extend(kept)
            cancelled.clear()

    def popleft(self) -> ElementType:
        # The first popleft() of a drain: from now on deque's own (see _CompactedBucket).
        self.compact()
        self.__class__ = _CompactedBucket
        return _deque_popleft(self)


class _CompactedBucket(LazyBucket):
    '''A LazyBucket without cancelled elements whose popleft is deque's own: the
    rest of a drained bucket is popped without a Python call per event.'''
    __slots__ = ()
    popleft = deque.popleft


def compacted(bucket: Deque[ElementType]) -> Deque[ElementType]:
    '''Return `bucket` without its lazily cancelled elements (for cold paths).'''
    if bucket.__class__ is LazyBucket:
        bucket.compact()
    return bucket


def locate_subscriber(buckets: Callable[[], Iterable[Deque[ElementType]]],
                      sub: ISubscriber) -> List[Tuple[int, List[int]]]:
    '''Where the elements addressed to `sub` are: [(i, positions)] for the i-th
    bucket of `buckets()` (called twice, it gives the same buckets in the same
    order), with the positions of sub's elements in that bucket, ascending.

    One pass over all elements and one over the bucket lengths, both at C
    speed; Python code runs only per element found.
    '''
    found = compress(count(), map(is_, map(_subscriber_of, chain.from_iterable(buckets())), repeat(sub)))
    ends = list(accumulate(map(len, buckets())))
    located: List[Tuple[int, List[int]]] = []
    for p in found:
        i = bisect_right(ends, p)
        local = p - ends[i - 1] if i else p
        if located and located[-1][0] == i:
            located[-1][1].append(local)
        else:
            located.append((i, [local]))
    return located


def drop_subscriber(bucket: Deque[ElementType], positions: List[int], sub: ISubscriber) -> bool:
    '''Remove the live elements addressed to `sub` from `bucket`, in place; they
    are among the elements at `positions` (see locate_subscriber()). Return
    whether anything live is left in the bucket.

    The bucket is edited in place, as the bucket of the current time may also
    be the simulation's now_queue. In a bucket with lazily cancelled elements
    sub's live elements are cancelled lazily too, and the cancelled ones are
    no reason to edit it at all: a process woken before a shared deadline
    which then terminates leaves just such an element behind.
    '''
    if bucket.__class__ is LazyBucket and bucket.cancelled:
        cancelled = bucket.cancelled
        live = [e for e in map(bucket.__getitem__, positions) if id(e) not in cancelled]
        for e in live:
            bucket.cancel(e)
        if live and 2 * len(cancelled) >= len(bucket):
            bucket.compact()
    elif len(positions) <= _DELETE_LIMIT:
        for i in reversed(positions):
            del bucket[i]
    else:
        kept = list(compress(bucket, map(is_not, map(_subscriber_of, bucket), repeat(sub))))
        bucket.clear()
        bucket.extend(kept)
    return bool(bucket)


def remove_identical(bucket: Deque[ElementType], element: ElementType) -> bool:
    '''Remove the very object `element` from `bucket`; return False if it is not there.

    Searched by identity at C speed; an equal element queued before it (e.g. a
    (pid, None) sent by the user next to a timeout) keeps its place.
    '''
    if not bucket:
        return False  # e.g. the drained now_queue after the exception of a timeout context
    if bucket[-1] is element:
        bucket.pop()
        return True
    try:
        i = indexOf(map(is_, bucket, repeat(element)), True)
    except ValueError:
        return False
    del bucket[i]
    return True


def remove_same(bucket: Deque[ElementType], element: ElementType) -> bool:
    '''Remove the first element of `bucket` made of the same subscriber and event
    objects as `element`; return False if there is none.

    For an entry rebuilt from its parts (e.g. the start-up entry of a process).
    Searched by identity at C speed, so no __eq__ of queued objects is called.
    '''
    sub, event = element
    start = 0
    while True:
        try:
            i = start + indexOf(map(is_, map(_subscriber_of, islice(bucket, start, None)), repeat(sub)), True)
        except ValueError:
            return False
        if bucket[i][1] is event:
            del bucket[i]
            return True
        start = i + 1


def remove_from_bucket(bucket: Deque[ElementType], element: ElementType, identical: bool = False) -> bool:
    '''Remove `element` from `bucket` - the very object with `identical`, else
    one made of the same objects (see remove_same()); return False if there is none.'''
    compacted(bucket)  # must not match an element cancelled already
    if identical:
        return remove_identical(bucket, element)
    return remove_same(bucket, element)


def cancel_in_bucket(bucket: Deque[ElementType], element: ElementType) -> Optional[Deque[ElementType]]:
    '''Remove `element` - the very object queued, still in `bucket` - in O(1) amortized.

    The caller has found that `element` is not bucket[0]: the backends pop the
    first element themselves (see TQBinTree.cancel_element()), as that is the
    usual case and, with distinct deadlines, often the only element of its bucket.

    Returns the bucket to keep: None when nothing live is left in it, or a new
    LazyBucket which replaces a long plain one.
    '''
    if bucket[-1] is element:
        bucket.pop()
    elif isinstance(bucket, LazyBucket):  # also a _CompactedBucket
        bucket.cancel(element)
    elif len(bucket) <= SCAN_LIMIT:
        remove_identical(bucket, element)
        return bucket  # the elements around it are left
    else:
        bucket = LazyBucket(bucket)  # O(len) once
        bucket.cancel(element)
    if bucket.__class__ is LazyBucket and 2 * len(bucket.cancelled) >= len(bucket):
        bucket.compact()
    return bucket if bucket else None


class ITimeQueue(ABC):
    '''Interface implemented by simulation time-queue backends.'''

    @abstractmethod
    def add_element(self, time: TimeType, element: ElementType) -> None:
        pass

    @abstractmethod
    def get_first_time(self) -> TimeType:
        pass

    @abstractmethod
    def pop_first_bucket(self) -> Deque[ElementType]:
        pass

    @abstractmethod
    def insertleft(self, time: TimeType, events: Deque[ElementType]) -> None:
        pass

    @abstractmethod
    def delete_sub(self, sub: ISubscriber) -> None:
        pass

    @abstractmethod
    def delete_val(self, val: ElementType) -> None:
        pass

    def remove_element(self, time: TimeType, element: ElementType, identical: bool = False) -> bool:
        '''Remove one element queued at absolute `time` which is made of the same
        subscriber and event objects as `element` - with `identical`, `element`
        itself; return whether one was removed.

        The simulation uses it for entries which it queued itself and which went
        stale (the start-up event of a process terminated before it started), so it
        knows their time. Backends should search only the bucket at `time`, by
        identity. This fallback keeps other backends working through the O(n)
        delete_val(), which removes every element equal to `element`.
        '''
        count = self.event_count()
        self.delete_val(element)
        return self.event_count() < count

    def cancel_element(self, time: TimeType, element: ElementType) -> None:
        '''Remove `element`, the very object queued at absolute `time` and still
        queued there: the timeout of a wait woken before its deadline, or the
        exception of a timeout context left before its deadline.

        Backends should make it O(1) amortized, even in the middle of a long
        bucket (see LazyBucket).
        '''
        self.remove_element(time, element, True)

    def discard_element(self, time: TimeType, element: ElementType) -> bool:
        '''Remove `element`, the very object, if it is still queued at absolute
        `time`; return whether it was - what remove_element(time, element, True)
        does.

        The timeout of a wait woken in the time step of its deadline (e.g. a
        gwait(0) woken by a value) goes this way, as does the exception of a
        timeout context left in that step: it is in the bucket of the current
        time, or that bucket was popped for dispatch already. Backends should
        make it cheap for that bucket.
        '''
        return self.remove_element(time, element, True)

    @abstractmethod
    def event_count(self) -> int:
        pass

    @abstractmethod
    def __bool__(self) -> bool:
        pass
