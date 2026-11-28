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
from dssim import DSSimulation


def f(*args, **kwargs):
    return sim.filter(*args, **kwargs)


def return_apologize_after_10():
    yield from sim.gsleep(10)
    return {'apologize': 'sorry'}

def waiting_for_table_service():
    t0, t1, t2 = sim.schedule_event(4, {'tool': 'knife'}), sim.schedule_event(6, {'tool': 'fork'}), sim.schedule_event(4, {'tool': 'spoon'})
    cond = f({'food': 'ham'}) & f({'food': 'eggs'}) & f({'drink': 'tea'}) & f({'tool': 'fork'}) & f({'tool': 'knife'}) | \
        f({'food': 'yogurt'}) & f({'food': 'muesli'}) & (f({'drink': 'milk'}) | f({'drink': 'juice'})) & f({'tool': 'spoon'})
    # print(cond)  # here you can printout the condition
    ret = yield from cond.gwait(30)
    assert tuple(ret.values()) == ({'food': 'yogurt'}, {'food': 'muesli'}, {'drink': 'milk'}, {'tool': 'spoon'})
    if ret is not None:
        ret = {'service': 'good'}
    return ret
    
def demo_filtering():
    time = sim.time
    t0 = sim.schedule_event(3, {'greeting': 'hello'})
    t1 = sim.schedule_event(4, {'greeting': 'I dont like you'})
    t2 = sim.schedule_event(5, {'greeting': 'world'})
    # The following OR is a bit artificial (or-ing 2 same structures), but it will be constructed. See
    # the next case for explanation why we constructed it.
    ret = yield from (-f(t1) | (f(t0) & f(t2)) | (f(t2) & f(t0))).gwait(6)
    assert sim.time == time + 5

    time = sim.time
    t0 = sim.schedule_event(3, {'greeting': 'hello'})
    t1 = sim.schedule_event(4, {'greeting': 'I dont like you'})
    t2 = sim.schedule_event(5, {'greeting': 'world'})
    ret = yield from (-f(t1) & (f(t0) & f(t2)) | (f(t2) & f(t0))).gwait(6)
    assert sim.time == time + 5

    # Test compounded expressions in the resetter
    time = sim.time
    t0 = sim.schedule_event(3, {'greeting': 'hello'})
    t1 = sim.schedule_event(4, {'greeting': 'I dont like you'})
    t2 = sim.schedule_event(5, {'greeting': 'world'})
    t3 = sim.schedule_event(6, {'greeting': 'Neither I like you'})
    t4 = sim.schedule_event(7, {'greeting': '!'})
    t5 = sim.schedule_event(8, {'greeting': 'hello'})
    t6 = sim.schedule_event(9, {'greeting': 'world'})
    ret = yield from (-(f(t1) & f(t3)) & f(t0) & f(t2) & f(t4)).gwait(10)
    assert sim.time == time + 9

    time = sim.time
    t0 = sim.schedule_event(3, {'greeting': 'hello'})
    t1 = sim.schedule_event(4, {'greeting': 'world'})
    t2 = sim.schedule_event(5, {'greeting': 'I dont like you'})
    t3 = sim.schedule_event(6, {'greeting': '!'})
    t4 = sim.schedule_event(7, {'greeting': 'hello'})
    t5 = sim.schedule_event(8, {'greeting': 'world'})
    t6 = sim.schedule_event(9, {'greeting': 'Neither I like you'})
    ret = yield from (-(f(t6) | f(t2)) & f(t0) & f(t1) & f(t3)).gwait(10)
    assert sim.time == time + 8
    sim.cleanup()

    time = sim.time
    t1, t2 = sim.schedule_event(1, {'value': 'ham'}), sim.schedule_event(2, {'value': 'eggs'})
    ret = yield from (f(t1) & f(t2)).gwait()
    assert tuple(ret.values()) == ({'value': 'ham'}, {'value': 'eggs'})
    assert sim.time == time + 2
    print(ret)
    
    time = sim.time
    t1, t2 = sim.schedule_event(1, {'value': 'ham'}), sim.schedule_event(2, {'value': 'eggs'})
    ret = yield from (f(t1) | f(t2)).gwait()
    assert tuple(ret.values()) == ({'value': 'ham'},)
    assert sim.time == time + 1
    print(ret)
    sim.cleanup()

    time = sim.time
    t1, t2, t3 = [sim.schedule_event(i, i + 1) for i in range(3)]
    ret = yield from (f(t1) & f(t2) | f(t3)).gwait()
    assert tuple(ret.values()) == (1, 2)  # after t1 and t2 it should finish, so the last is t2
    assert sim.time == time + 1
    print(ret)  
    sim.cleanup()

    time = sim.time
    t1, t2, t3 = sim.schedule_event(3, {'value': 'ham'}), sim.schedule_event(1, {'value': 'ham'}), sim.schedule_event(2, {'value': 'eggs'})
    ret = yield from (f(t1) & f(t2) | f(t3)).gwait()
    assert tuple(ret.values()) == ({'value': 'ham'}, {'value': 'ham'})  # the first event {'value': 'ham'} satisfies both f(t1) and f(t2) filters, hence it finishes after 1 second
    assert sim.time == time + 1
    print(ret)
    sim.cleanup()

    time = sim.time
    t1, t2 = sim.schedule_event(1, {'food': 'ham'}), sim.schedule_event(2, {'food': 'eggs'}),
    t3, = sim.schedule_event(3, {'drink': 'tea'}),
    t4, t5 = sim.schedule_event(4, {'tool': 'knife'}), sim.schedule_event(6, {'tool': 'fork'}), 
    ret = yield from (f(lambda e:'food' in e) & f(t4) & f(t5) | f(lambda e:'drink' in e)).gwait()
    assert tuple(ret.values()) == ({'drink': 'tea'},)  # waiting for either food with tools or a drink - first we are satisfied with the drink
    assert sim.time == time + 3
    print(ret)
    sim.cleanup()

    time = sim.time
    t0 = sim.schedule_event(10, {'apologize': 'sorry'})
    # With endpoint-driven filters there is no implicit event forwarding into nested
    # processes, so food/drink events must be routed explicitly to the table-service process.
    table_service = sim.schedule(0, waiting_for_table_service())
    t1, t2 = sim.schedule_event(3, {'food': 'ham'}, table_service), sim.schedule_event(1, {'food': 'eggs'}, table_service), 
    t3, t4 = sim.schedule_event(5, {'food': 'yogurt'}, table_service), sim.schedule_event(2, {'food': 'muesli'}, table_service),
    t5, t6, t7 = sim.schedule_event(7, {'drink': 'tea'}, table_service), sim.schedule_event(6, {'drink': 'juice'}, table_service), sim.schedule_event(3, {'drink': 'milk'}, table_service),
    ret = yield from (f(table_service, sim=sim) | f(t0)).gwait()
    # We were served with yogurt + muesli + milk + spoon in table service; but the waiting_for_table_service returns only one event
    assert tuple(ret.values()) == ({'service': 'good'},)
    assert sim.time == time + 5
    print(ret)
    sim.cleanup()

    # Test case: A generator "return_greetings_after_10" is going to send event after we return from wait. We should not be affected.
    time = sim.time
    t0 = sim.schedule_event(3, {'greeting': 'hello'})
    ret = yield from (f(t0) | f(return_apologize_after_10(), sim=sim)).gwait()
    assert tuple(ret.values()) == ({'greeting': 'hello'},)
    assert sim.time == time + 3
    ret = yield from sim.gwait(30, cond=lambda e:True)
    assert ret is None
    assert sim.time == time + 33

    time = sim.time
    # The following timeout events from particular filters will not be forwarded to this process unless we subscribe for it.
    # c.gwait() will subscribe for these events via the DSFuture branch.
    c = f(sim.gsleep(2), signal_timeout=True, sim=sim) & f(sim.gsleep(6), signal_timeout=True, sim=sim) | f(sim.gsleep(4), signal_timeout=True, sim=sim) & f(sim.gsleep(5), signal_timeout=True, sim=sim)
    ret = yield from c.gwait()
    assert sim.time == time + 5  # wait for (2 and 6) or (1 and 5) => signal at 1 then 5 makes this true
    assert tuple(ret.values()) == (None, None)


if __name__ == '__main__':
    sim = DSSimulation()
    proc = sim.schedule(0, demo_filtering())
    retval = sim.run()
    assert retval[0] == 79
    assert retval[1] == 76  # incl. fork, juice and tea, left queued when table_service returned (delivered, ignored)
