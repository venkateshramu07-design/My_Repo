"""Independent review of 20 Dec: an unanswered stop-loss is never sent twice, an entry Groww gave no clear answer to
pauses new entries until it is found out (also after a restart), and an open trade without a fresh price blocks
new risk."""
from engine import Engine
from test_engine import Bot


def _no_reply_entry(b, monkeypatch, places=True):
    """market_order: the order reaches the (paper) broker if `places`, but the reply is lost; nothing readable."""
    real = b.broker.market_order
    monkeypatch.setattr("engine.time.sleep", lambda _: None)

    def lost(symbol, side, qty, ref):
        if places:
            real(symbol, side, qty, ref)
        raise TimeoutError("reply lost")
    b.broker.market_order = lost
    b.broker.resolve_reference = lambda ref: None
    b.broker.net_position = lambda s: None
    return real


def _groww_back(b, real):
    """Groww answers again: the real paper lookups."""
    b.broker.market_order = real
    for name in ("resolve_reference", "net_position"):
        b.broker.__dict__.pop(name, None)


# ---- from the reviewer (unchanged) ----
def test_uncertain_stop(monkeypatch):
    b = Bot(monkeypatch)
    real = b.broker.stop_loss_order
    refs = []

    def no_ack(symbol, side, qty, trigger, ref, limit=None):
        real(symbol, side, qty, trigger, ref, limit=limit)
        refs.append(ref)
        raise TimeoutError("accepted but response lost")
    b.broker.stop_loss_order = no_ack
    b.alert('AAA')
    b.tick()
    assert len(refs) == 1, f'{len(refs)} submissions after missing stop acknowledgement'


def test_unresolved_entry(monkeypatch):
    b = Bot(monkeypatch, stop_loss_pct=0)
    refs = []

    def lost(symbol, side, qty, ref):
        refs.append(ref)
        raise TimeoutError('unknown entry state')
    monkeypatch.setattr('engine.time.sleep', lambda _: None)
    b.broker.market_order = lost
    b.broker.resolve_reference = lambda ref: None
    b.broker.net_position = lambda s: None
    b.alert('AAA')
    b.at('11:05')
    b.alert('AAA')
    assert len(refs) == 1, f'{len(refs)} submissions with unresolved order and position'


def test_stale_quote_blocks_new_exposure(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2, daily_loss_limit=5000)
    b.broker.ltp = lambda s: 1000
    b.alert('AAA')
    e = b.app.engine
    e.day_pnl()
    b.at('11:30')
    b.broker.ltp = lambda s: None if s == 'AAA' else 1000
    b.alert('AAA,BBB')
    assert len(b.store.active_trades()) == 1


# ---- mine ----
def test_unanswered_stop_is_found_after_a_restart_not_sent_again(monkeypatch):
    b = Bot(monkeypatch)
    real = b.broker.stop_loss_order
    sent = []

    def no_ack(symbol, side, qty, trigger, ref, limit=None):
        real(symbol, side, qty, trigger, ref, limit=limit)
        sent.append(ref)
        raise TimeoutError("reply lost")
    b.broker.stop_loss_order = no_ack
    b.alert("AAA")
    assert b.active["sl_ref"] == sent[0] and b.active["sl_order_id"] is None   # the reference is saved
    e2 = Engine(b.app.engine.cfg, b.broker, b.store)   # restart
    e2.tick()
    assert len(sent) == 1 and b.active["sl_order_id"] == "PAPER-SL-1" and b.active["sl_ref"] is None


def test_stop_never_sent_is_placed_again_after_the_lookup_wait(monkeypatch):
    b = Bot(monkeypatch)
    real = b.broker.stop_loss_order
    b.broker.stop_loss_order = lambda *a, **k: (_ for _ in ()).throw(TimeoutError("lost before Groww"))
    b.alert("AAA")
    b.broker.stop_loss_order = real
    e = b.app.engine
    e._last_stop_try.clear()
    b.tick()   # Groww has no such order: looked up again first, nothing sent yet
    assert b.broker.stops == {} and b.active["sl_order_id"] is None
    e.STOP_LOOKUP_GRACE_SECONDS = 0
    e._last_stop_try.clear()
    b.tick()
    assert len(b.broker.stops) == 1 and b.active["sl_order_id"]


def test_exit_cancels_a_stop_whose_reply_was_lost(monkeypatch):
    b = Bot(monkeypatch)
    real = b.broker.stop_loss_order

    def no_ack(symbol, side, qty, trigger, ref, limit=None):
        real(symbol, side, qty, trigger, ref, limit=limit)
        raise TimeoutError("reply lost")
    b.broker.stop_loss_order = no_ack
    b.alert("AAA")
    t = b.active
    assert b.app.engine.exit(t, "test")
    assert b.broker.stops["PAPER-SL-1"]["status"] == "CANCELLED"   # no stray stop left at the broker


def test_unconfirmed_entry_found_filled_becomes_a_managed_trade(monkeypatch):
    b = Bot(monkeypatch)
    real = _no_reply_entry(b, monkeypatch, places=True)
    assert "entry unconfirmed" in b.alert("AAA")
    assert not b.store.active_trades()
    b.at("11:05")
    assert "paused" in b.alert("BBB")             # no new risk while AAA is unknown
    _groww_back(b, real)
    b.tick()
    t = b.active
    assert t["symbol"] == "AAA" and t["entry_price"] == 1000 and t["sl_order_id"]   # managed, with a stop-loss
    assert "entered SELL BBB" in b.alert("BBB")   # entries resume
    # one AAA entry only (the BUY after it is its exit: AAA left the alert)
    assert [o["side"] for o in b.broker.orders if o["symbol"] == "AAA"] == ["SELL", "BUY"]


def test_unconfirmed_entry_never_placed_is_cleared_after_the_wait(monkeypatch):
    b = Bot(monkeypatch)
    real = _no_reply_entry(b, monkeypatch, places=False)
    b.alert("AAA")
    _groww_back(b, real)
    e = b.app.engine
    b.tick()
    assert e._unconfirmed_entries()                # not found yet: keep waiting (Groww may lag)
    e.ENTRY_LOOKUP_GRACE_SECONDS = 0
    e._last_recon.clear()
    b.tick()
    assert not e._unconfirmed_entries() and not b.store.active_trades()
    b.at("11:05")
    assert "entered SELL BBB" in b.alert("BBB")


def test_unconfirmed_entry_still_pauses_entries_after_a_restart(monkeypatch):
    b = Bot(monkeypatch)
    _no_reply_entry(b, monkeypatch, places=False)
    b.alert("AAA")
    e2 = Engine(b.app.engine.cfg, b.broker, b.store)   # restart: Groww still unreadable
    b.at("11:05")
    assert "paused" in e2.handle_alert({"stocks": "BBB", "trigger_prices": "1000", "scan_name": "Short scan"})


def test_fresh_prices_let_entries_continue(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2)
    b.broker.ltp = lambda s: 1000
    b.alert("AAA")
    b.app.engine.day_pnl()
    b.at("11:30")
    b.alert("AAA,BBB")
    assert len(b.store.active_trades()) == 2


def test_a_short_price_gap_does_not_block(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2)
    b.broker.ltp = lambda s: 1000
    b.alert("AAA")
    b.app.engine.day_pnl()
    b.at("11:01")   # 60 s without AAA's price: under QUOTE_STALE_SECONDS
    b.broker.ltp = lambda s: None if s == "AAA" else 1000
    b.alert("AAA,BBB")
    assert len(b.store.active_trades()) == 2
