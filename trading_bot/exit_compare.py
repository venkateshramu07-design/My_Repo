"""Replay days of live alerts with EXIT_AFTER_MISSED_ALERTS = 1, 2, 3, 4, 5 (read-only: no orders, no settings
changed, nothing saved). Uses the Simulator with Groww's real 1-minute prices and the alerts the bot logged.

    .venv/bin/python exit_compare.py 2026-12-18               # one day
    .venv/bin/python exit_compare.py 2026-12-18 2026-12-24    # a range

Run it after 15:35 or on a holiday / weekend (it loads Groww price history).
"""
import dataclasses
import sys
from datetime import date

import simulate_day as sd
from broker import GrowwBroker
from config import Config
from store import Store


def alerts_by_day(store, day_from, day_to):
    by_day, rejects = {}, {}
    for d in store.alert_days():
        day = date.fromisoformat(d)
        if day_from <= day <= day_to and day.weekday() < 5:
            a = sd.parse_alerts(store.alerts_on(d))
            if a:
                by_day[day] = a
                rejects[day] = sd.real_rejects(store, d)
    return by_day, rejects


def compare(cfg, store, client, day_from, day_to, counts=(1, 2, 3, 4, 5), out=print):
    by_day, rejects = alerts_by_day(store, day_from, day_to)
    if not by_day:
        out(f"No alerts logged between {day_from} and {day_to}.")
        return {}
    sd.use_live_circuits(store, list(by_day))
    sd.load_bands(store)
    results = {}
    for n in counts:
        c = dataclasses.replace(cfg, exit_after_missed=n)
        res = sd.simulate_range(c, by_day, client, progress=lambda msg: None, rejects_by_day=rejects)
        trades = [o for o in res["opportunities"] if o["taken"]]
        results[n] = dict(net=round(sum(o["net"] or 0 for o in trades), 2), trades=trades)
    now = getattr(cfg, "exit_after_missed", 1)
    out(f"Replay {day_from} to {day_to}, {sum(len(v) for v in by_day.values())} alerts, Groww 1-minute prices.")
    out("Each row is the WHOLE day replayed with that rule (later entries change too: slots free up at other times).")
    out("")
    out(f"{'Exit after':<14}{'Trades':>7}{'Wins':>6}{'Net (after charges)':>22}")
    for n, r in results.items():
        wins = sum(1 for o in r["trades"] if (o["net"] or 0) > 0)
        mark = "  <- your setting" if n == now else ""
        out(f"{str(n) + ' missed':<14}{len(r['trades']):>7}{wins:>6}{'₹{:,.0f}'.format(r['net']):>22}{mark}")
    for n, r in results.items():
        out("")
        out(f"--- Exit after {n} missed ---")
        for o in r["trades"]:
            out(f"  {o['day']} {o['symbol']:<12} {o['side']:<4} in {o['entry_time']} @ {o['entry_price']:>9,.2f}  "
                f"out {o['exit_time']} @ {(o['exit_price'] or 0):>9,.2f}  ₹{(o['net'] or 0):>8,.0f}  ({o['exit_reason']})")
    return results


def main(argv):
    if not argv:
        print(__doc__)
        return 1
    day_from = date.fromisoformat(argv[0])
    day_to = date.fromisoformat(argv[1]) if len(argv) > 1 else day_from
    cfg = Config.from_env()
    store = Store(cfg.db_path)
    compare(cfg, store, GrowwBroker(cfg).client(), day_from, day_to)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
