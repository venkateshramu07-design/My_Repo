"""Second review of 20 Dec (the reviewer's 4 tests, unchanged), plus mine."""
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


# ---- mine ----
def test_clear_groww_refusal_does_not_pause_entries(monkeypatch):
    b = Bot(monkeypatch)
    monkeypatch.setattr('engine.time.sleep', lambda _: None)
    b.broker.market_order = lambda *a: (_ for _ in ()).throw(RuntimeError("RMS: not allowed intraday"))
    assert "entry failed" in b.alert("AAA")
    assert not b.app.engine._unconfirmed_entries()


def test_which_errors_mean_the_reply_was_lost():
    import requests

    class GrowwAPIException(Exception):
        def __init__(self, msg, code):
            super().__init__(msg)
            self.code = code

    class GrowwAPITimeoutException(GrowwAPIException):
        pass
    lost = Engine._lost_reply
    assert lost(TimeoutError()) and lost(requests.ConnectionError()) and lost(requests.ReadTimeout())
    assert lost(GrowwAPITimeoutException("t", "504")) and lost(GrowwAPIException("server", "503"))
    assert lost(RuntimeError("No order id in Groww response: {}"))
    assert not lost(GrowwAPIException("RMS: margin exceeded", "GA001")) and not lost(RuntimeError("rejected"))


def test_lost_stop_that_shows_up_after_the_exit_is_cancelled(monkeypatch):
    b = Bot(monkeypatch)
    real = b.broker.stop_loss_order

    def lost(*a, **kw):
        real(*a, **kw)
        raise TimeoutError('reply lost')
    b.broker.stop_loss_order = lost
    b.broker.resolve_reference = lambda ref: None       # Groww's lookup doesn't find it yet
    b.alert("AAA")
    e = b.app.engine
    e.STOP_LOOKUP_GRACE_SECONDS = 0                      # waited long enough: the exit goes ahead
    assert e.exit(b.active, "test") and not b.store.active_trades()
    assert b.broker.stops["PAPER-SL-1"]["status"] == "OPEN"
    del b.broker.resolve_reference                       # now Groww shows it
    b.tick()
    assert b.broker.stops["PAPER-SL-1"]["status"] == "CANCELLED"
    assert not b.store.get_setting("orphan_stops")
