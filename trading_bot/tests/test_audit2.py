"""Failure audit (Dec 2026): lost entry replies, Telegram token in logs, slow Telegram, blind loss limit, Simulator
during live market hours."""
import logging
from datetime import timedelta

import requests

from test_engine import Bot, DAY, SECRET


def test_lost_entry_reply_pending_order_is_found_and_cancelled(monkeypatch):
    """Groww's reply to an entry is lost while the order waits: the bot finds it by reference and cancels it."""
    b = Bot(monkeypatch, stop_loss_pct=0)
    monkeypatch.setattr("engine.time.sleep", lambda s: None)
    refs, cancelled = [], []
    def lost(symbol, side, qty, ref):
        refs.append(ref)
        raise TimeoutError("reply lost")
    b.broker.market_order = lost
    b.broker.resolve_reference = lambda ref: "OID-1" if ref == refs[0] else None
    state = {"s": "OPEN"}
    b.broker.order_state = lambda oid: (state["s"], 0, 0)
    def cancel(oid):
        cancelled.append(oid)
        state["s"] = "CANCELLED"
    b.broker.cancel = cancel
    out = b.alert("AAA")
    assert "entry failed" in out and cancelled == ["OID-1"] and not b.store.active_trades()


def test_lost_entry_reply_filled_order_is_tracked(monkeypatch):
    b = Bot(monkeypatch, stop_loss_pct=0)
    monkeypatch.setattr("engine.time.sleep", lambda s: None)
    def lost(symbol, side, qty, ref):
        raise TimeoutError("reply lost")
    b.broker.market_order = lost
    b.broker.resolve_reference = lambda ref: "OID-2"
    b.broker.order_state = lambda oid: ("EXECUTED", 40, 1001.5)
    b.alert("AAA")
    t = b.active
    assert t["symbol"] == "AAA" and t["qty"] == 40 and t["entry_price"] == 1001.5


def test_telegram_token_never_logged(monkeypatch, caplog):
    b = Bot(monkeypatch)
    e = b.app.engine
    e.cfg.telegram_bot_token, e.cfg.telegram_chat_id = "123456:SECRET-TOKEN", "1"
    def boom(url, **kw):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")
    monkeypatch.setattr("engine.requests.post", boom)
    with caplog.at_level(logging.WARNING):
        e._send_telegram("hello")
    assert "SECRET-TOKEN" not in caplog.text and "<telegram-token>" in caplog.text


def test_messages_queue_when_notifier_runs(monkeypatch):
    """With the notifier thread on, notify() never waits for Telegram."""
    b = Bot(monkeypatch)
    e = b.app.engine
    e.cfg.telegram_bot_token, e.cfg.telegram_chat_id = "t", "1"
    import queue
    e._tg_queue = queue.Queue()          # no worker: a direct send would show up as a network call
    monkeypatch.setattr("engine.requests.post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("sent inline")))
    e.notify("SHORT SOLD AAA")
    assert e._tg_queue.get_nowait() == "SHORT SOLD AAA"


def test_loss_limit_sees_open_loss_when_price_fails(monkeypatch):
    b = Bot(monkeypatch, stop_loss_pct=0, daily_loss_limit=3000)
    b.broker.ltp = lambda s: 1000.
    b.alert("AAA")
    e = b.app.engine
    b.broker.ltp = lambda s: 1020.          # 2% against a short
    loss = e.day_pnl()
    assert loss < 0
    def fail(s):
        raise TimeoutError("Groww slow")
    b.broker.ltp = fail
    assert abs(e.day_pnl() - loss) < 1e-6   # the last good price keeps the loss visible


def test_simulator_refused_during_market_hours_when_live(monkeypatch):
    b = Bot(monkeypatch)
    b.app.engine.cfg.dry_run = False
    b.at("11:00")
    r = b.client.post(f"/api/simulate/{SECRET}", json={"day": DAY})
    assert r.status_code == 409 and "after 15:35" in r.get_json()["error"]


def test_live_margin_check_uses_groww_real_margin(monkeypatch):
    """5x is assumed for the size, but a stock Groww gives only 2x needs more margin: skip it cleanly."""
    b = Bot(monkeypatch, stop_loss_pct=0, margin_per_trade=40000, leverage=5)
    e = b.app.engine
    e.cfg.dry_run = False
    b.broker.ltp = lambda s: 1000.
    b.broker.available_margin = lambda: 60000.
    b.broker.margin_per_share = lambda symbol, side, price, qty: price / 2     # Groww: 2x for this stock
    out = b.alert("AAA")
    assert "not enough margin" in out and not b.store.active_trades()


def test_stock_whose_entry_keeps_failing_is_skipped(monkeypatch):
    b = Bot(monkeypatch, stop_loss_pct=0, fresh_signal_only=False, exit_after_missed=1)
    def reject(*a):
        raise RuntimeError("RMS: not allowed intraday")
    b.broker.market_order = reject
    b.broker.net_position = lambda s: 0
    assert "entry failed" in b.alert("AAA")
    b.at("11:05")
    assert "entry failed" in b.alert("AAA")
    b.at("11:10")
    assert "kept failing" in b.alert("AAA")
