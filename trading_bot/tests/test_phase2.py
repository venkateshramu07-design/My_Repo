"""Additional recovery scenarios. All brokers are local fakes."""
from datetime import timedelta
from types import SimpleNamespace

from broker import GrowwBroker, PaperBroker
from engine import Engine
from simulate_day import HistoryPrices, SimBroker
from test_engine import Bot, DAY
import trial


def test_reference_recovery_through_restart(monkeypatch):
    b = Bot(monkeypatch, stop_loss_pct=0)
    b.alert("AAA")
    e = b.app.engine
    refs = []
    def lost_reply(symbol, side, qty, ref):
        refs.append(ref)
        raise TimeoutError()
    b.broker.market_order = lost_reply
    assert e.panic()[1] == ["AAA"]
    # A fresh instance reads the stored reference. No second submission.
    pb = PaperBroker(e.cfg)
    fresh = Engine(e.cfg, pb, b.store)
    pb.resolve_reference = lambda ref: "X" if ref == refs[0] else None
    pb.order_state = lambda oid: ("OPEN", 0, 0)
    fresh.tick()
    assert b.active["pending_order"] == "X"
    pb.order_state = lambda oid: ("EXECUTED", 100, 991)
    pb.positions["AAA"] = 0
    fresh.tick()
    assert b.active is None and not pb.orders
    assert b.store.trades_on(DAY)[0]["exit_price"] == 991


def test_partial_cancel_freezes_entries(monkeypatch):
    b = Bot(monkeypatch, stop_loss_pct=0, max_open_trades=2)
    b.alert("AAA")
    e = b.app.engine
    sent = []
    b.broker.market_order = lambda *a: sent.append(a) or "pending"
    b.broker.wait_for_fill = lambda oid: (20, 999)
    assert not e.exit(b.active, "test")
    b.broker.order_state = lambda oid: ("CANCELLED", 20, 999)
    b.broker.positions["AAA"] = -80
    b.tick()
    assert "pending exit" in b.alert("AAA,BBB")
    assert len(sent) == 1 and b.active["symbol"] == "AAA"


def test_reference_must_match():
    client = SimpleNamespace(SEGMENT_CASH="CASH")
    client.get_order_status_by_reference = lambda **kw: dict(order_reference_id="abc", groww_order_id="ID")
    broker = SimpleNamespace(client=lambda: client)
    assert GrowwBroker.resolve_reference(broker, "other") is None
    assert GrowwBroker.resolve_reference(broker, "abc") == "ID"


def test_misses_across_restart_and_next_interval(monkeypatch):
    b = Bot(monkeypatch, exit_after_missed=2, alert_interval_minutes=5)
    b.alert("AAA")
    b.at("11:05")
    b.alert("BBB")
    e = Engine(b.app.engine.cfg, PaperBroker(b.app.engine.cfg), b.store)
    b.at("11:06")
    e.handle_alert(dict(stocks="BBB",trigger_prices="1000"))
    assert b.active["symbol"] == "AAA" and b.active["missed"] == 1
    b.at("11:10")
    e.handle_alert(dict(stocks="BBB",trigger_prices="1000"))
    assert b.active["symbol"] == "BBB"


def test_gap_beyond_limit(monkeypatch):
    b = Bot(monkeypatch)
    t = b.app.engine.now()
    clock = [t]
    h = HistoryPrices(None, DAY, clock)
    h._load = lambda s: dict(times=[t + timedelta(minutes=i) for i in range(3)],
        opens=[100,110,102], highs=[100,110,102], lows=[100,110,102], closes=[100,110,102])
    pb = SimBroker(b.app.engine.cfg, data=h, clock=clock)
    pb.market_order("AAA", "SELL", 1, "a")
    oid = pb.stop_loss_order("AAA", "BUY", 1, 101.5, "b", limit=103.5)
    clock[0] += timedelta(minutes=1)
    assert pb.order_state(oid)[0] == "OPEN"
    clock[0] += timedelta(minutes=1)
    assert pb.order_state(oid) == ("EXECUTED", 1, 102)



def test_odd_filled_quantity_still_closes_when_broker_is_flat(monkeypatch):
    """Groww reports an odd filled quantity but the position is gone: close the trade, don't freeze the day."""
    b = Bot(monkeypatch, stop_loss_pct=0)
    b.alert("AAA")
    e = b.app.engine
    real = b.broker.wait_for_fill
    def odd(oid):
        done, avg = real(oid)
        return 0, avg            # filled, but the reply says 0 shares
    b.broker.wait_for_fill = odd
    assert e.exit(b.active, "test")
    assert b.active is None


def test_odd_filled_quantity_freezes_when_position_remains(monkeypatch):
    b = Bot(monkeypatch, stop_loss_pct=0)
    b.alert("AAA")
    e = b.app.engine
    b.broker.wait_for_fill = lambda oid: (0, 999)
    b.broker.net_position = lambda s: -100      # still short at the broker
    assert not e.exit(b.active, "test")
    assert b.active["symbol"] == "AAA"
