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
    assert any("Exit after" in l for l in lines)
