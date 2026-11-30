"""Replay one day's real Chartink alerts (as the bot logged them) through the bot's own code, with Groww 1-minute prices.

Compares your current rules with "every signal" in a time window. Read-only: it opens the bot's database read-only,
sends no orders and changes nothing.

    .venv/bin/python simulate_day.py                      # today, every signal 10:00-14:30 vs current rules
    .venv/bin/python simulate_day.py 2026-11-30 10:00 14:30
"""
import dataclasses
import json
import sqlite3
import sys
import time as _time
from collections import defaultdict
from datetime import datetime, time, timedelta

import dashboard
import engine as engine_mod
from broker import IST, GrowwBroker, PaperBroker, now_ist
from config import Config
from engine import Engine
from store import Store


class HistoryPrices:
    """Prices at the simulated time, from Groww 1-minute candles (fetched once per stock)."""

    def __init__(self, groww, day, clock):
        self.g, self.day, self.clock, self.candles = groww.client(), day, clock, {}

    def _load(self, sym):
        if sym in self.candles:
            return self.candles[sym]
        rows = {}
        for attempt in range(3):
            try:
                r = self.g.get_historical_candle_data(
                    trading_symbol=sym, exchange=self.g.EXCHANGE_NSE, segment=self.g.SEGMENT_CASH,
                    start_time=f"{self.day} 09:15:00", end_time=f"{self.day} 15:30:00", interval_in_minutes=1, timeout=15)
                for c in (r or {}).get("candles") or []:
                    ts = c[0]
                    if isinstance(ts, str):
                        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        t = t.astimezone(IST) if t.tzinfo else t.replace(tzinfo=IST)
                    else:
                        t = datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, IST)
                    rows[t.replace(second=0, microsecond=0)] = (float(c[1]), float(c[2]), float(c[3]), float(c[4]))
                break
            except Exception as e:
                print(f"  (price history for {sym} failed: {str(e)[:80]}; retrying)")
                _time.sleep(1.5)
        _time.sleep(0.2)
        self.candles[sym] = rows
        return rows

    def ltp(self, sym):
        rows = self._load(sym)
        if not rows:
            return None
        minute = self.clock[0].replace(second=0, microsecond=0)
        if minute in rows:
            return rows[minute][0]          # this minute's open
        earlier = [t for t in rows if t < minute]
        return rows[max(earlier)][3] if earlier else None

    def day_change_pct(self, sym):
        return None


def run(cfg, alerts, prices, clock, day):
    store = Store(":memory:")
    broker = PaperBroker(cfg, data=prices)
    eng = Engine(cfg, broker, store)
    engine_mod.now_ist = lambda: clock[0]
    t = datetime.combine(day, time(9, 15), tzinfo=IST)
    end = datetime.combine(day, time(15, 20), tzinfo=IST)
    i = 0
    while t <= end:
        while i < len(alerts) and alerts[i][0] <= t:
            when, book, payload = alerts[i]
            i += 1
            if book not in eng.books:
                continue
            clock[0] = when
            aid = store.log_alert(when.isoformat(timespec="seconds"), json.dumps(payload), book)
            eng.handle_alert(payload, aid, book)
        clock[0] = t
        eng._last_stop_check.clear()  # check stops every simulated minute
        eng.tick()
        t += timedelta(minutes=1)
    return [dashboard._trade_row(x) for x in store.trades_on(day.isoformat()) if x["status"] != "FAILED"]


def summary(name, rows, cfg):
    done = [r for r in rows if r["net"] is not None]
    net = sum(r["net"] for r in done)
    wins = sum(1 for r in done if r["net"] > 0)
    peak = 0
    for r in rows:
        peak = max(peak, sum(1 for o in rows if o["entry_time"] <= r["entry_time"] < (o["exit_time"] or "99")))
    print(f"\n=== {name} ===")
    print(f"{'Side':5} {'Stock':12} {'Qty':>5} {'In':>5} {'Out':>5} {'Entry':>9} {'Exit':>9} {'Net':>8}  Reason")
    for r in sorted(rows, key=lambda r: (r["entry_time"], r["symbol"])):
        side = "SHORT" if r["side"] == "SELL" else "LONG"
        net_s = "–" if r["net"] is None else f"{r['net']:+,.0f}"
        print(f"{side:5} {r['symbol'][:12]:12} {r['qty']:>5} {r['entry_time']:>5} {r['exit_time'] or '-':>5} "
              f"{r['entry_price'] or 0:>9.2f} {r['exit_price'] or 0:>9.2f} {net_s:>8}  {r['reason']}")
    hours = defaultdict(lambda: [0, 0, 0.0])
    for r in done:
        h = hours[r["entry_time"][:2] + ":00"]
        h[0] += 1
        h[1] += r["net"] > 0
        h[2] += r["net"]
    print(f"\nTrades {len(rows)} | won {wins}, lost {len(done) - wins} | win rate {wins / len(done) * 100 if done else 0:.0f}% | "
          f"NET after charges ₹{net:+,.0f}")
    print(f"Most open at once: {peak} (margin needed ~₹{peak * cfg.margin_per_trade:,.0f} at ₹{cfg.margin_per_trade:,.0f} a trade)")
    if hours:
        print("By entry hour: " + " | ".join(f"{h} {v[0]} trades {v[1]} won ₹{v[2]:+,.0f}" for h, v in sorted(hours.items())))
    return net


def main():
    day = datetime.strptime(sys.argv[1], "%Y-%m-%d").date() if len(sys.argv) > 1 else now_ist().date()
    start = datetime.strptime(sys.argv[2] if len(sys.argv) > 2 else "10:00", "%H:%M").time()
    stop = datetime.strptime(sys.argv[3] if len(sys.argv) > 3 else "14:30", "%H:%M").time()
    base = Config.from_env()
    db = sqlite3.connect(f"file:{base.db_path}?mode=ro", uri=True)
    alerts = []
    for when, payload, book in db.execute(
            "SELECT received_at, payload, COALESCE(book,'main') FROM alerts WHERE received_at LIKE ? ORDER BY id", (f"{day}%",)):
        try:
            alerts.append((datetime.fromisoformat(when), book, json.loads(payload)))
        except ValueError:
            pass
    if not alerts:
        print(f"No alerts logged on {day}.")
        return 1
    print(f"{day}: {sum(1 for a in alerts if a[1] == 'main')} short-scan alerts, {sum(1 for a in alerts if a[1] == 'long')} long-scan alerts "
          f"(Groww 1-minute prices; paper only, no orders)")

    quiet = dict(dry_run=True, trading_enabled=True, telegram_bot_token="", telegram_chat_id="", db_path=":memory:",
                 max_prior_move_pct=0)
    current = dataclasses.replace(base, **quiet)
    end_t = (datetime.combine(day, stop) + timedelta(minutes=1)).time()  # include the alert at the end time itself
    every = dataclasses.replace(base, **quiet, entry_start=start, entry_end=end_t, max_open_trades=999,
                                max_trades_per_day=999, long_max_open=999, long_max_per_day=999,
                                long_second_only_after_win=False)
    clock = [datetime.combine(day, time(9, 15), tzinfo=IST)]
    prices = HistoryPrices(GrowwBroker(base), day.isoformat(), clock)

    n1 = summary(f"CURRENT RULES ({base.entry_start:%H:%M}-{base.entry_end:%H:%M}, limits as set)",
                 run(current, alerts, prices, clock, day), base)
    n2 = summary(f"EVERY SIGNAL {start:%H:%M}-{stop:%H:%M} (no limits on trades)", run(every, alerts, prices, clock, day), base)
    print(f"\nDifference: every signal {'made' if n2 >= n1 else 'lost'} ₹{abs(n2 - n1):,.0f} {'more' if n2 >= n1 else 'less'} than the current rules.")
    print("Note: prices are 1-minute candles, so fills and stop-losses are close to, not exactly, what live trading gets.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
