"""exit_compare.py: the same logged day replayed with EXIT_AFTER_MISSED_ALERTS 1..5 (no network)."""
import json
from datetime import datetime, timedelta, time as dtime, date

import exit_compare
from store import Store
from test_engine import make_cfg, IST


class Flat:
    """Groww price history: AAA falls 1 rupee a minute from 1000 (a short wins the longer it is held)."""
    SEGMENT_CASH, EXCHANGE_NSE = "CASH", "NSE"

    def get_historical_candle_data(self, end_time, trading_symbol=None, **k):
        d, out = datetime.strptime(end_time[:10], "%Y-%m-%d"), []
        for back in range(7):
            m = datetime.combine(d - timedelta(days=back), dtime(9, 15))
            n = 0
            while m.time() <= dtime(15, 29):
                p = 1000 - n * 0.2 if trading_symbol == "AAA" and back == 0 else 1000
                out.append([m.isoformat(), p, p, p, p, 1000]); m += timedelta(minutes=1); n += 1
            if back == 0:
                pass
        return {"candles": out}


def test_each_missed_setting_replays_the_day(tmp_path):
    cfg = make_cfg(max_prior_move_pct=0, fresh_signal_only=False, stop_loss_pct=0, daily_loss_limit=0)
    cfg.signal_timeout_minutes = 0
    store = Store(str(tmp_path / "t.db"))
    day = "2026-12-18"
    # AAA in the 11:00 alert, then alerts without it every 5 minutes
    for i in range(12):
        at = datetime(2026, 12, 18, 11, 0, 9, tzinfo=IST) + timedelta(minutes=5 * i)
        stocks = "AAA" if i == 0 else "BBB"
        store.log_alert(at.isoformat(), json.dumps({"stocks": stocks, "trigger_prices": "1000"}), "main")
    lines = []
    r = exit_compare.compare(cfg, store, Flat(), date(2026, 12, 18), date(2026, 12, 18), counts=(1, 2, 3),
                             out=lines.append)
    aaa = {n: next(o for o in r[n]["trades"] if o["symbol"] == "AAA") for n in r}
    assert aaa[1]["exit_time"] < aaa[2]["exit_time"] < aaa[3]["exit_time"]   # 1 missed exits first
    assert aaa[1]["net"] < aaa[3]["net"]                                       # the falling stock: holding longer wins
    assert any(l.startswith("1 missed") for l in lines)


def test_entry_rules_replay(tmp_path):
    cfg = make_cfg(max_prior_move_pct=0, fresh_signal_only=False, stop_loss_pct=0, daily_loss_limit=0,
                   alert_interval_minutes=5)
    cfg.signal_timeout_minutes = 0
    store = Store(str(tmp_path / "t.db"))
    # AAA in 3 alerts in a row (11:00-11:10), then gone
    for i in range(10):
        at = datetime(2026, 12, 18, 11, 0, 9, tzinfo=IST) + timedelta(minutes=5 * i)
        store.log_alert(at.isoformat(), json.dumps({"stocks": "AAA" if i < 3 else "", "trigger_prices": ""}), "main")
    lines = []
    r = exit_compare.compare_entry(cfg, store, Flat(), date(2026, 12, 18), date(2026, 12, 18), out=lines.append)
    entry = {k: [o["entry_time"] for o in v["trades"]] for k, v in r.items()}
    assert entry["Every stock in the alert"] == ["11:00"]
    assert entry["In 2 alerts in a row"] == ["11:05"] and entry["In 3 alerts in a row"] == ["11:10"]
    assert r["Every stock in the alert"]["mine"] and not r["In 2 alerts in a row"]["mine"]


def test_no_profit_lock_option(tmp_path):
    cfg = make_cfg(max_prior_move_pct=0, fresh_signal_only=False, stop_loss_pct=0, daily_loss_limit=0,
                   alert_interval_minutes=5, profit_lock=100)
    cfg.signal_timeout_minutes = 0
    store = Store(str(tmp_path / "t.db"))
    for i in range(10):
        at = datetime(2026, 12, 18, 11, 0, 9, tzinfo=IST) + timedelta(minutes=5 * i)
        store.log_alert(at.isoformat(), json.dumps({"stocks": "AAA", "trigger_prices": ""}), "main")
    lines = []
    locked = exit_compare.compare(cfg, store, Flat(), date(2026, 12, 18), date(2026, 12, 18), counts=(5,),
                                  out=lines.append)
    free = exit_compare.compare(cfg, store, Flat(), date(2026, 12, 18), date(2026, 12, 18), counts=(5,),
                                out=lines.append, base=dict(profit_lock=0.0, long_profit_lock=0.0))
    assert locked[5]["trades"][0]["exit_reason"] == "profit lock"
    assert free[5]["trades"][0]["exit_reason"] != "profit lock" and free[5]["net"] > locked[5]["net"]
    assert any("PROFIT LOCK OFF" in l for l in lines)


def test_grid_entry_by_exit(tmp_path):
    cfg = make_cfg(max_prior_move_pct=0, fresh_signal_only=False, stop_loss_pct=0, daily_loss_limit=0,
                   alert_interval_minutes=5, exit_after_missed=2)
    cfg.signal_timeout_minutes = 0
    store = Store(str(tmp_path / "t.db"))
    for i in range(12):   # AAA in 3 alerts in a row, then gone (other stocks keep the alerts coming)
        at = datetime(2026, 12, 18, 11, 0, 9, tzinfo=IST) + timedelta(minutes=5 * i)
        store.log_alert(at.isoformat(), json.dumps({"stocks": "AAA" if i < 3 else "ZZZ", "trigger_prices": ""}), "main")
    lines = []
    g = exit_compare.compare_grid(cfg, store, Flat(), date(2026, 12, 18), date(2026, 12, 18), out=lines.append,
                                  confirms=(1, 3), misses=(1, 2))
    aaa = {k: next(o for o in v["trades"] if o["symbol"] == "AAA") for k, v in g.items()}
    assert aaa[(1, 1)]["entry_time"] == "11:00" and aaa[(3, 1)]["entry_time"] == "11:10"
    assert aaa[(1, 1)]["exit_time"] < aaa[(1, 2)]["exit_time"]
    assert g[(1, 2)]["mine"] and not g[(1, 1)]["mine"]
    assert any(l.startswith("enter 3") for l in lines) and not any(l.startswith("---") for l in lines)
