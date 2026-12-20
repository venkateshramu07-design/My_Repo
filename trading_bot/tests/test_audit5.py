"""Third review of 20 Dec (the reviewer's tests, unchanged), plus mine."""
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


# ---- mine ----
def test_only_explicit_refusals_count_as_failed():
    assert Engine._lost_reply(requests.exceptions.ChunkedEncodingError()) and Engine._lost_reply(ValueError("bad json"))
    assert Engine._lost_reply(ConnectionResetError()) and Engine._lost_reply(requests.exceptions.SSLError())
    from broker import BrokerError
    assert not Engine._lost_reply(BrokerError("Order X REJECTED: RMS")) and not Engine._lost_reply(RuntimeError("no"))


def test_order_intent_is_saved_before_sending_and_becomes_the_trade(monkeypatch):
    b = Bot(monkeypatch)
    seen = []
    real = b.broker.market_order

    def look(*a):
        seen.append([(t["status"], t["entry_ref"]) for t in b.store.trades_on("2026-11-27")])
        return real(*a)
    b.broker.market_order = look
    b.alert("AAA")
    assert seen[0][0][0] == "FAILED" and seen[0][0][1]          # on record (unconfirmed) while the order goes out
    rows = b.store.trades_on("2026-11-27")
    assert len(rows) == 1 and rows[0]["status"] == "OPEN" and rows[0]["entry_ref"] is None   # one record, the trade
