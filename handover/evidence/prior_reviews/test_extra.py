from test_engine import Bot,DAY
from engine import Engine

def test_visible_fill(monkeypatch):
    b=Bot(monkeypatch)
    monkeypatch.setattr('engine.time.sleep',lambda _:None)
    real=b.broker.market_order
    def lost(*a):
        real(*a)
        raise TimeoutError('reply lost')
    b.broker.market_order=lost
    b.broker.resolve_reference=lambda r:None
    b.alert('AAA')
    b.tick()
    print(b.broker.positions,len(b.broker.stops),[(t['status'],t.get('entry_ref')) for t in b.store.trades_on(DAY)])
    assert b.active and b.broker.stops

def test_zero_then_fill(monkeypatch):
    b=Bot(monkeypatch)
    monkeypatch.setattr('engine.time.sleep',lambda _:None)
    real=b.broker.market_order
    def lost(*a):
        real(*a)
        raise TimeoutError('reply lost')
    b.broker.market_order=lost
    b.broker.resolve_reference=lambda r:None
    b.broker.net_position=lambda s:0
    b.alert('AAA')
    del b.broker.net_position
    b.broker.market_order=real
    b.tick()
    b.at('11:05')
    b.alert('AAA')
    print(b.broker.positions,b.sides,len(b.broker.stops))
    assert len(b.sides)==1 and b.active

def test_restart_stale(monkeypatch):
    b=Bot(monkeypatch,max_open_trades=2,daily_loss_limit=5000)
    b.broker.ltp=lambda s:1000
    b.alert('AAA')
    b.at('11:30')
    b.broker.ltp=lambda s:None if s=='AAA' else 1000
    e=Engine(b.app.engine.cfg,b.broker,b.store)
    print(e.handle_alert(dict(stocks="AAA,BBB",trigger_prices="1000,1000",scan_name="Short scan")))
    assert len(b.store.active_trades())==1

def test_unresolved_stop_on_panic(monkeypatch):
    b=Bot(monkeypatch)
    real=b.broker.stop_loss_order
    def lost(*a,**kw):
        real(*a,**kw)
        raise TimeoutError('reply lost')
    b.broker.stop_loss_order=lost
    b.broker.resolve_reference=lambda ref:None
    b.alert("AAA")
    b.app.engine.panic()
    print(b.broker.positions,b.broker.stops,b.active)
    assert b.active or not any(s['status']=='OPEN' for s in b.broker.stops.values())
