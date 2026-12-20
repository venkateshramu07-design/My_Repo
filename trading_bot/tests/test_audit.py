"""Offline acceptance tests for ca1d87c. Copy beside tests/test_engine.py. No Groww credentials required."""
import trial
from engine import Engine
from broker import PaperBroker
from test_engine import Bot, both, DAY

def test_require_replays(monkeypatch):
    b = Bot(monkeypatch, paper_trial_start=DAY, paper_trial_days=5)
    e = b.app.engine
    e.day_pnl = lambda *args, **kwargs: 100
    for d in ('2026-11-27','2026-11-30','2026-12-01','2026-12-02','2026-12-03'):
        trial.evening(e,d,lambda *args: dict(error='missing replay'))
    assert trial.state(e.cfg,b.store)['verdict'] != 'READY'

def test_duplicate_delivery(monkeypatch):
    b = Bot(monkeypatch,exit_after_missed=5)
    b.alert('AAA')
    b.at('11:05')
    for _ in range(5):
        b.alert('BBB')
    assert [t['symbol'] for t in b.store.active_trades()] == ['AAA']

def test_restart_panic(monkeypatch):
    b = Bot(monkeypatch, signal_timeout_minutes=0)
    b.alert('AAA')
    b.broker.net_position = lambda s: None
    e = b.app.engine
    assert e.panic()[1] == ['AAA']
    new = Engine(e.cfg,PaperBroker(e.cfg),b.store)
    assert new.halted()
    new.tick()
    assert not b.store.active_trades()

def test_same_symbol_paper(monkeypatch):
    b = both(monkeypatch,long_paper=True,fresh_signal_only=False,stop_loss_pct=0)
    b.at('10:00')
    b.broker.ltp = lambda s: 1000.
    assert 'entered SELL' in b.alert('AAA')
    assert 'entered BUY' in b.along('AAA')
    b.at('10:05')
    b.along('')
    assert len(b.store.active_trades('main')) == 1
    assert not b.store.active_trades('long')
    assert b.broker.net_position('AAA') == -100

def test_restart_stop_ids(monkeypatch):
    b = Bot(monkeypatch,max_open_trades=2)
    b.alert('AAA,BBB')
    e = b.app.engine
    old = b.store.active_trades()
    second = old[1]['sl_order_id']
    pb = PaperBroker(e.cfg)
    pb.restore([old[1]])
    new = pb.stop_loss_order('CCC','BUY',1,100,'ref')
    assert second != new

def test_loss_limit_restart(monkeypatch):
    b = Bot(monkeypatch,daily_loss_limit=3000,margin_per_trade=40000,stop_loss_pct=0)
    b.broker.ltp = lambda s: 1000.
    b.alert('AAA')
    e = b.app.engine
    quotes = iter([1016.,1010.])
    b.broker.ltp = lambda s: next(quotes,1010.)
    assert e.check_loss_limit()
    assert -3000 < e.day_pnl(live=False) < 0
    new = Engine(e.cfg,PaperBroker(e.cfg),b.store)
    assert new._loss_limit_hit(new.now()) is not None

def test_unknown_exit_ack(monkeypatch):
    b = Bot(monkeypatch,stop_loss_pct=0)
    b.alert('AAA')
    sent = []
    def accepted_without_ack(symbol,side,qty,ref):
        # First order is accepted but pending. The position still shows short.
        sent.append(ref)
        raise TimeoutError('broker response lost')
    b.broker.market_order = accepted_without_ack
    b.app.engine.panic()
    b.tick()
    assert len(sent) == 1

def test_intraminute_stop(monkeypatch):
    from simulate_day import HistoryPrices, SimBroker
    from datetime import timedelta
    b = Bot(monkeypatch)
    t = b.app.engine.now()
    clock = [t]
    h = HistoryPrices(None, DAY, clock)
    h._load = lambda s: dict(times=[t,t+timedelta(minutes=1)],opens=[100,100],
                             highs=[102,100],lows=[99,100],closes=[100,100])
    pb = SimBroker(b.app.engine.cfg,data=h,clock=clock)
    pb.market_order('AAA','SELL',1,'a')
    oid = pb.stop_loss_order('AAA','BUY',1,101.5,'b',limit=103.5)
    pb.order_state(oid)
    clock[0] += timedelta(minutes=1)
    # A completed bar crossed the stop. At least flag the ambiguity.
    assert pb.order_state(oid)[0] != 'OPEN'

def test_only_long_alerts(monkeypatch):
    b = both(monkeypatch,long_paper=True,paper_trial_start=DAY,paper_trial_days=5)
    b.along('AAA')
    b.at('15:40')
    e = b.app.engine
    assert not b.store.active_trades('main')
    day = trial.due(e,e.now())
    if day:
        trial.evening(e,day,lambda *args: dict(net=0,trades=[]))
    assert trial.state(e.cfg,b.store)['day_n'] == 0
