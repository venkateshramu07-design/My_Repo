from test_engine import Bot
from engine import Engine
import requests
import pytest

def test_hidden_stop_after_retry(monkeypatch):
    b=Bot(monkeypatch)
    e=b.app.engine
    real=b.broker.stop_loss_order
    def lost(*args,**kw):
        real(*args,**kw)
        raise TimeoutError('accepted')
    b.broker.stop_loss_order=lost
    b.broker.resolve_reference=lambda ref:None
    b.alert('AAA')
    b.broker.stop_loss_order=real
    now=[10000.]
    monkeypatch.setattr('engine.time.monotonic',lambda:now[0])
    for n in [0,61,122]:
        now[0]=10000.+n
        b.tick()
    del b.broker.resolve_reference
    now[0]+=61
    b.tick()
    print(b.broker.stops)
    assert sum(s['status']=='OPEN' for s in b.broker.stops.values())==1

@pytest.mark.parametrize('error',[requests.exceptions.ChunkedEncodingError,TimeoutError])
def test_broken_response(monkeypatch,error):
    b=Bot(monkeypatch)
    monkeypatch.setattr('engine.time.sleep',lambda _:None)
    real=b.broker.market_order
    def lost(*args):
        real(*args)
        raise error('response interrupted')
    b.broker.market_order=lost
    b.broker.resolve_reference=lambda ref:None
    b.broker.net_position=lambda s:0
    b.alert('AAA')
    b.broker.market_order=real
    del b.broker.net_position
    del b.broker.resolve_reference
    b.tick()
    b.at('11:05')
    b.alert('AAA')
    print(b.sides,b.broker.stops)
    assert len(b.sides)==1 and b.active and b.active['sl_order_id']

def test_crash_after_submission(monkeypatch):
    b=Bot(monkeypatch)
    real=b.broker.market_order
    class SimulatedCrash(BaseException):pass
    def crash(*args):
        real(*args)
        raise SimulatedCrash()
    b.broker.market_order=crash
    with pytest.raises(SimulatedCrash):
        b.alert('AAA')
    b.broker.market_order=real
    e=Engine(b.app.engine.cfg,b.broker,b.store)
    e.tick()
    print(b.broker.positions,b.active,b.broker.stops,e._unconfirmed_entries())
    assert b.active or e._unconfirmed_entries()
