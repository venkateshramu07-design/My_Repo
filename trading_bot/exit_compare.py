"""Replay days of live alerts with different rules (read-only: no orders, no settings changed, nothing saved).
Uses the Simulator with Groww's real 1-minute prices and the alerts the bot logged.

Exit: EXIT_AFTER_MISSED_ALERTS = 1, 2, 3, 4, 5
    .venv/bin/python exit_compare.py 2026-12-18               # one day
    .venv/bin/python exit_compare.py 2026-12-18 2026-12-24    # a range
Entry: which alert signals are entered (every stock / only new ones / only after 2 or 3 alerts in a row)
    .venv/bin/python exit_compare.py entry 2026-12-18
Grid: enter after 1, 2, 3 alerts in a row x exit after 1-5 missed alerts (15 replays, a table of nets)
    .venv/bin/python exit_compare.py grid 2026-12-18
Add --no-profit-lock to replay with PROFIT_LOCK off (every row):
    .venv/bin/python exit_compare.py entry 2026-12-18 --no-profit-lock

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


def replay_rules(cfg, store, client, day_from, day_to, variants, out=print, base=None, details=True):
    """variants: [(label, {config field: value})]. Each is the whole range replayed with those settings."""
    by_day, rejects = alerts_by_day(store, day_from, day_to)
    if not by_day:
        out(f"No alerts logged between {day_from} and {day_to}.")
        return {}
    sd.use_live_circuits(store, list(by_day))
    sd.load_bands(store)
    results = {}
    for label, over in variants:
        c = dataclasses.replace(cfg, **{**(base or {}), **over})
        res = sd.simulate_range(c, by_day, client, progress=lambda msg: None, rejects_by_day=rejects)
        trades = [o for o in res["opportunities"] if o["taken"]]
        mine = all(getattr(cfg, k, None) == v for k, v in over.items())
        results[label] = dict(net=round(sum(o["net"] or 0 for o in trades), 2), trades=trades, mine=mine)
    out(f"Replay {day_from} to {day_to}, {sum(len(v) for v in by_day.values())} alerts, Groww 1-minute prices."
        + (" PROFIT LOCK OFF." if base and base.get("profit_lock") == 0 else ""))
    out("Each row is the WHOLE day replayed with that rule (later entries change too: slots free up at other times).")
    out("")
    width = max(14, max(len(l) for l, _ in variants) + 2)
    out(f"{'Rule':<{width}}{'Trades':>7}{'Wins':>6}{'Net (after charges)':>22}")
    for label, r in results.items():
        wins = sum(1 for o in r["trades"] if (o["net"] or 0) > 0)
        out(f"{label:<{width}}{len(r['trades']):>7}{wins:>6}{'₹{:,.0f}'.format(r['net']):>22}"
            + ("  <- your setting" if r["mine"] else ""))
    for label, r in (results.items() if details else ()):
        out("")
        out(f"--- {label} ---")
        for o in r["trades"]:
            out(f"  {o['day']} {o['symbol']:<12} {o['side']:<4} in {o['entry_time']} @ {o['entry_price']:>9,.2f}  "
                f"out {o['exit_time']} @ {(o['exit_price'] or 0):>9,.2f}  ₹{(o['net'] or 0):>8,.0f}  ({o['exit_reason']})")
    return results


def compare(cfg, store, client, day_from, day_to, counts=(1, 2, 3, 4, 5), out=print, base=None):
    """Exit rule: EXIT_AFTER_MISSED_ALERTS = each of `counts`. Returns {n: result}."""
    res = replay_rules(cfg, store, client, day_from, day_to,
                       [(f"{n} missed", dict(exit_after_missed=n)) for n in counts], out, base)
    return {n: res[f"{n} missed"] for n in counts} if res else {}


ENTRY_RULES = [
    ("Every stock in the alert", dict(fresh_signal_only=False, confirm_alerts=1)),
    ("New in this alert only", dict(fresh_signal_only=True, confirm_alerts=1)),
    ("In 2 alerts in a row", dict(fresh_signal_only=False, confirm_alerts=2)),
    ("New, then held 2 alerts", dict(fresh_signal_only=True, confirm_alerts=2)),
    ("In 3 alerts in a row", dict(fresh_signal_only=False, confirm_alerts=3)),
]


def compare_entry(cfg, store, client, day_from, day_to, out=print, base=None):
    """Entry rule: FRESH_SIGNAL_ONLY and CONFIRM_ALERTS (shorts; the long side follows the short side's confirm)."""
    return replay_rules(cfg, store, client, day_from, day_to, ENTRY_RULES, out, base)


def compare_grid(cfg, store, client, day_from, day_to, out=print, base=None, confirms=(1, 2, 3),
                 misses=(1, 2, 3, 4, 5)):
    """Every entry (in N alerts in a row) x exit (missing from M alerts) combination. Returns {(N, M): result}."""
    variants = [(f"in {n} row / exit {m} missed", dict(fresh_signal_only=False, confirm_alerts=n, exit_after_missed=m))
                for n in confirms for m in misses]
    res = replay_rules(cfg, store, client, day_from, day_to, variants, out, base, details=False)
    if not res:
        return {}
    grid = {(n, m): res[f"in {n} row / exit {m} missed"] for n in confirms for m in misses}
    out("")
    out("Net after charges (rows: enter after N alerts in a row; columns: exit after M missed alerts)")
    out(f"{'':<12}" + "".join(f"{'exit ' + str(m):>10}" for m in misses))
    for n in confirms:
        out(f"{'enter ' + str(n):<12}" + "".join(
            f"{'₹{:,.0f}'.format(grid[(n, m)]['net']) + ('*' if grid[(n, m)]['mine'] else ''):>10}" for m in misses))
    out("* = your setting")
    return grid


def main(argv):
    base = None
    if "--no-profit-lock" in argv:
        argv = [a for a in argv if a != "--no-profit-lock"]
        base = dict(profit_lock=0.0, long_profit_lock=0.0)
    mode = argv[0] if argv and argv[0] in ("entry", "grid") else "exit"
    argv = argv[1:] if mode != "exit" else argv
    if not argv:
        print(__doc__)
        return 1
    day_from = date.fromisoformat(argv[0])
    day_to = date.fromisoformat(argv[1]) if len(argv) > 1 else day_from
    cfg = Config.from_env()
    store = Store(cfg.db_path)
    run = dict(exit=compare, entry=compare_entry, grid=compare_grid)[mode]
    run(cfg, store, GrowwBroker(cfg).client(), day_from, day_to, base=base)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
