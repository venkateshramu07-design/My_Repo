"""Replay one day's real Chartink alerts (as the bot logged them) through the bot's own code, with Groww 1-minute prices.

Compares your current rules with "every signal" in a time window. Paper only: it sends no orders, never touches the
bot's trades, and runs in its own engine with its own clock (so it can run while the bot is trading).

Dashboard: the Simulator tab.  Command line:
    .venv/bin/python simulate_day.py                      # today, every signal 10:00-14:30 vs current rules
    .venv/bin/python simulate_day.py 2026-11-30 10:00 14:30
"""
import dataclasses
import json
import sqlite3
import sys
import threading
import time as _time
from collections import defaultdict
from datetime import datetime, time, timedelta

import dashboard
from broker import IST, GrowwBroker, PaperBroker, now_ist
from config import Config
from engine import Engine
from store import Store

_candles = {}           # (day, symbol) -> (fetched monotonic, {minute: (o, h, l, c)})
_candles_lock = threading.Lock()


class SimBroker(PaperBroker):
    """Paper broker that doesn't write to the bot's log."""

    def market_order(self, symbol, side, qty, ref):
        oid = f"SIM-{len(self.orders) + 1}"
        self.orders.append({"id": oid, "symbol": symbol, "side": side, "qty": qty})
        self.positions[symbol] = self.positions.get(symbol, 0) + (qty if side == "BUY" else -qty)
        return oid

    def stop_loss_order(self, symbol, side, qty, trigger, ref):
        oid = f"PAPER-SL-{len(self.stops) + 1}"
        self.stops[oid] = {"symbol": symbol, "side": side, "qty": qty, "trigger": trigger, "status": "OPEN"}
        return oid


class HistoryPrices:
    """Prices at the simulated time, from Groww 1-minute candles (fetched once per stock and cached)."""

    def __init__(self, client, day, clock, progress=None):
        self.g, self.day, self.clock, self.progress = client, day, clock, progress
        self.fetched = 0

    def _load(self, sym):
        key = (self.day, sym)
        today_open = self.day == now_ist().date().isoformat() and now_ist().time() < time(15, 31)
        with _candles_lock:
            hit = _candles.get(key)
        if hit and not (today_open and _time.monotonic() - hit[0] > 300):
            return hit[1]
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
            except Exception:
                _time.sleep(1.5)
        _time.sleep(0.15)  # stay well inside Groww's rate limits
        with _candles_lock:
            _candles[key] = (_time.monotonic(), rows)
        self.fetched += 1
        if self.progress:
            self.progress(f"Loaded Groww prices for {self.fetched} stock(s)… ({sym})")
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


def run_variant(cfg, alerts, prices, clock, day):
    store = Store(":memory:")
    eng = Engine(cfg, SimBroker(cfg, data=prices), store, clock=lambda: clock[0], quiet=True)
    t = datetime.combine(day, time(9, 15), tzinfo=IST)
    end = datetime.combine(day, time(15, 20), tzinfo=IST)
    i, decisions = 0, []
    while t <= end:
        while i < len(alerts) and alerts[i][0] <= t:
            when, book, payload = alerts[i]
            i += 1
            if book not in eng.books:
                continue
            clock[0] = when
            aid = store.log_alert(when.isoformat(timespec="seconds"), json.dumps(payload), book)
            res = eng.handle_alert(payload, aid, book)
            decisions.append(dict(time=when.strftime("%H:%M"), book=book, stocks=str(payload.get("stocks") or ""),
                                  result=str(res)))
        clock[0] = t
        eng._last_stop_check.clear()  # check stops every simulated minute
        eng.tick()
        t += timedelta(minutes=1)
    rows = [dashboard._trade_row(x) for x in store.trades_on(day.isoformat()) if x["status"] != "FAILED"]
    return rows, decisions


def summarize(result, cfg):
    rows, decisions = result
    done = [r for r in rows if r["net"] is not None]
    wins = sum(1 for r in done if r["net"] > 0)
    peak = 0
    for r in rows:
        peak = max(peak, sum(1 for o in rows if o["entry_time"] <= r["entry_time"] < (o["exit_time"] or "99")))
    hours = defaultdict(lambda: dict(trades=0, wins=0, net=0.0))
    for r in done:
        h = hours[r["entry_time"][:2] + ":00"]
        h["trades"] += 1
        h["wins"] += r["net"] > 0
        h["net"] = round(h["net"] + r["net"], 2)
    curve, cum = [dict(t="09:15", v=0.0)], 0.0
    for r in sorted(done, key=lambda r: r["exit_time"] or "99"):
        cum += r["net"]
        curve.append(dict(t=r["exit_time"], v=round(cum, 2)))
    return dict(
        trades=len(rows), wins=wins, losses=len(done) - wins,
        win_rate=round(wins / len(done) * 100) if done else None,
        net=round(sum(r["net"] for r in done), 2), gross=round(sum(r["gross"] for r in done), 2),
        charges=round(sum(r["charges"] for r in done), 2),
        best=max((r["net"] for r in done), default=None), worst=min((r["net"] for r in done), default=None),
        peak_open=peak, margin_needed=peak * cfg.margin_per_trade,
        by_hour=dict(sorted(hours.items())), curve=curve,
        trades_list=sorted(rows, key=lambda r: (r["entry_time"], r["symbol"])), decisions=decisions,
    )


def simulate(base, alerts, client, day, start, stop, progress=None):
    """Run current rules and every-signal-in-[start, stop] on one day's alerts. Returns a dict for the dashboard."""
    quiet = dict(dry_run=True, trading_enabled=True, telegram_bot_token="", telegram_chat_id="", db_path=":memory:",
                 max_prior_move_pct=0)
    current = dataclasses.replace(base, **quiet)
    end_t = (datetime.combine(day, stop) + timedelta(minutes=1)).time()  # include the alert at the end time itself
    every = dataclasses.replace(base, **quiet, entry_start=start, entry_end=end_t, max_open_trades=999,
                                max_trades_per_day=999, long_max_open=999, long_max_per_day=999,
                                long_second_only_after_win=False)
    clock = [datetime.combine(day, time(9, 15), tzinfo=IST)]
    prices = HistoryPrices(client, day.isoformat(), clock, progress)
    if progress:
        progress("Replaying with your current rules…")
    a = summarize(run_variant(current, alerts, prices, clock, day), base)
    if progress:
        progress("Replaying every signal…")
    b = summarize(run_variant(every, alerts, prices, clock, day), base)
    return dict(
        day=day.isoformat(), start=f"{start:%H:%M}", stop=f"{stop:%H:%M}",
        alerts=dict(short=sum(1 for x in alerts if x[1] == "main"), long=sum(1 for x in alerts if x[1] == "long")),
        current=dict(label=f"Current rules ({base.entry_start:%H:%M}–{base.entry_end:%H:%M}, limits as set)", **a),
        every=dict(label=f"Every signal {start:%H:%M}–{stop:%H:%M} (no trade limits)", **b),
        margin_per_trade=base.margin_per_trade,
    )


def parse_alerts(rows):
    out = []
    for when, payload, book in rows:
        try:
            out.append((datetime.fromisoformat(when), book or "main", json.loads(payload)))
        except (ValueError, TypeError):
            pass
    return out


# ---------- dashboard jobs (one simulation at a time, in the background) ----------
_job = {"state": "idle"}
_job_lock = threading.Lock()


def start_job(engine, store, day, start, stop):
    from dashboard import _groww
    with _job_lock:
        if _job.get("state") == "running":
            return dict(_job)
        g = _groww(engine)
        if g is None:
            _job.clear()
            _job.update(state="error", error="Groww keys aren't set, so price history can't be loaded.")
            return dict(_job)
        alerts = parse_alerts(store.alerts_on(day.isoformat()))
        if not alerts:
            _job.clear()
            _job.update(state="error", error=f"No Chartink alerts were logged on {day}.")
            return dict(_job)
        _job.clear()
        _job.update(state="running", progress="Starting…", params=dict(day=day.isoformat(), start=f"{start:%H:%M}", stop=f"{stop:%H:%M}"))

    def work():
        try:
            res = simulate(engine.cfg, alerts, g.client(), day, start, stop,
                           progress=lambda msg: _job.update(progress=msg))
            _job.update(state="done", result=res, finished=now_ist().strftime("%H:%M:%S"))
        except Exception as e:
            _job.update(state="error", error=str(e)[:300])

    threading.Thread(target=work, daemon=True).start()
    return dict(_job)


def job_status():
    return dict(_job)


# ---------- command line ----------
def _print(v):
    print(f"\n=== {v['label']} ===")
    print(f"{'Side':5} {'Stock':12} {'Qty':>5} {'In':>5} {'Out':>5} {'Entry':>9} {'Exit':>9} {'Net':>8}  Reason")
    for r in v["trades_list"]:
        net_s = "–" if r["net"] is None else f"{r['net']:+,.0f}"
        print(f"{'SHORT' if r['side'] == 'SELL' else 'LONG':5} {r['symbol'][:12]:12} {r['qty']:>5} {r['entry_time']:>5} "
              f"{r['exit_time'] or '-':>5} {r['entry_price'] or 0:>9.2f} {r['exit_price'] or 0:>9.2f} {net_s:>8}  {r['reason']}")
    print(f"\nTrades {v['trades']} | won {v['wins']}, lost {v['losses']} | win rate {v['win_rate'] or 0}% | "
          f"NET after charges ₹{v['net']:+,.0f}")
    print(f"Most open at once: {v['peak_open']} (margin needed ~₹{v['margin_needed']:,.0f})")
    if v["by_hour"]:
        print("By entry hour: " + " | ".join(f"{h} {x['trades']} trades {x['wins']} won ₹{x['net']:+,.0f}" for h, x in v["by_hour"].items()))


def main():
    day = datetime.strptime(sys.argv[1], "%Y-%m-%d").date() if len(sys.argv) > 1 else now_ist().date()
    start = datetime.strptime(sys.argv[2] if len(sys.argv) > 2 else "10:00", "%H:%M").time()
    stop = datetime.strptime(sys.argv[3] if len(sys.argv) > 3 else "14:30", "%H:%M").time()
    base = Config.from_env()
    db = sqlite3.connect(f"file:{base.db_path}?mode=ro", uri=True)
    alerts = parse_alerts(db.execute(
        "SELECT received_at, payload, COALESCE(book,'main') FROM alerts WHERE received_at LIKE ? ORDER BY id", (f"{day}%",)))
    if not alerts:
        print(f"No alerts logged on {day}.")
        return 1
    print(f"{day}: {sum(1 for a in alerts if a[1] == 'main')} short-scan alerts, {sum(1 for a in alerts if a[1] == 'long')} "
          f"long-scan alerts (Groww 1-minute prices; paper only, no orders)")
    res = simulate(base, alerts, GrowwBroker(base).client(), day, start, stop, progress=print)
    _print(res["current"])
    _print(res["every"])
    d = res["every"]["net"] - res["current"]["net"]
    print(f"\nDifference: every signal {'made' if d >= 0 else 'lost'} ₹{abs(d):,.0f} {'more' if d >= 0 else 'less'} than the current rules.")
    print("Note: prices are 1-minute candles, so fills and stop-losses are close to, not exactly, what live trading gets.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
