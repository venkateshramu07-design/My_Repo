"""Backtest the rebuilt CHAPTER_1 signals with the bot's current rules, on 1-minute prices (research only).

Rules (the live settings on 2 Jan 2027):
    short (SELL) every signal, entered on its first alert (CONFIRM_ALERTS=1), alerts from 10:00 to 14:30
    entry price: the open of the minute the alert arrives in (the scan at T uses candles finished by T)
    no limit on open trades or trades a day; a stock already held is held, not added to
    after an exit the stock can be entered again on a later alert, unless that trade lost (NO_REENTRY_AFTER_LOSS)
    exits: 0.7% stop-loss (checked on every 1-minute high; a gap past it fills at that minute's open),
           60 minutes after entry (the open of that minute), and 15:15 square-off
    size: Rs 2,72,000 a trade (the paper bot's margin x leverage); Groww charges as in dashboard.charges
    --slip 0.05 adds 0.05% worse price on entry and on exit (stress)

    python backtest.py DATA.zip [...] --from D1 --to D2 [--every 1] [--stop 0.7] [--hold 60] [--slip 0] [--trades out.csv]
The signals come from chapter1_rebuild.py (an APPROXIMATION of Chartink: 64% of its signals matched on 29-31 Dec).
"""
import argparse
import csv
import os
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))
import chapter1_rebuild as c   # noqa: E402

SIZE = 272000.0
START, END, SQUARE = 45, 315, 360   # 10:00, 14:30, 15:15 as minutes after 09:15


def charges(entry, exit_price, qty):
    from dashboard import charges as ch
    return ch("SELL", entry, exit_price, qty)


def trades_for(day_min, hits, stop_pct, hold, slip):
    """Short trades for one stock on one day. day_min {minute: (o, h, l, c)}; hits: sorted scan minutes."""
    out, free_from, lost = [], -1, False
    mins = sorted(day_min)
    for t in hits:
        if lost or t < START or t > END or t <= free_from or t not in day_min:
            continue
        entry = day_min[t][0] * (1 - slip)
        stop = entry * (1 + stop_pct / 100)
        qty = int(SIZE // entry)
        if qty <= 0:
            continue
        exit_p = exit_m = why = None
        for k in mins:
            if k < t:
                continue
            o, h, l, cl = day_min[k]
            if hold and k >= t + hold:
                exit_p, exit_m, why = o, k, f"{hold} min"
                break
            if k >= SQUARE:
                exit_p, exit_m, why = o, k, "15:15"
                break
            if h >= stop:
                exit_p, exit_m, why = max(stop, o) if k > t else stop, k, "stop"
                break
        if exit_p is None:                         # ran out of candles: the last close
            exit_m = mins[-1]
            exit_p, why = day_min[exit_m][3], "last"
        exit_p *= (1 + slip)
        g = (entry - exit_p) * qty
        net = g - charges(entry, exit_p, qty)
        out.append(dict(entry_t=t, exit_t=exit_m, entry=round(entry, 2), exit=round(exit_p, 2), qty=qty,
                        gross=round(g, 2), net=round(net, 2), why=why))
        free_from = exit_m
        lost = net < 0
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("data", nargs="+")
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--to", required=True)
    ap.add_argument("--every", type=int, nargs="+", default=[1])
    ap.add_argument("--stop", type=float, nargs="+", default=[0.7])
    ap.add_argument("--hold", type=int, nargs="+", default=[60])
    ap.add_argument("--slip", type=float, nargs="+", default=[0.0])
    ap.add_argument("--trades")
    a = ap.parse_args(argv)
    data = c.load(a.data)
    days = sorted({d for s in data.values() for d in s if a.start <= d <= a.to})
    hits = {}
    for sym in data:
        h = c.scan_stock(data[sym], days, 1)
        if h:
            hits[sym] = h
    print(f"{len(days)} days {days[0]}..{days[-1]}, {sum(map(len, hits.values()))} signal-minutes, {len(hits)} stocks")
    results = []
    for every in a.every:
        for stop in a.stop:
            for hold in a.hold:
                for slip in a.slip:
                    rows = []
                    for sym, hs in hits.items():
                        per = defaultdict(list)
                        for d, t in hs:
                            if t % every == 0:
                                per[d].append(t)
                        for d, ts in per.items():
                            for r in trades_for(data[sym][d], sorted(ts), stop, hold, slip / 100):
                                rows.append(dict(day=d, symbol=sym, **r))
                    results.append(((every, stop, hold, slip), rows))
    print(f"{'alerts':>7} {'stop':>5} {'hold':>5} {'slip':>5} {'trades':>6} {'won':>4} {'net Rs':>10} {'avg':>7} "
          f"{'worst day':>10} {'days +/-':>8}")
    for (every, stop, hold, slip), rows in results:
        net = sum(r["net"] for r in rows)
        won = sum(1 for r in rows if r["net"] > 0)
        byday = defaultdict(float)
        for r in rows:
            byday[r["day"]] += r["net"]
        up = sum(1 for v in byday.values() if v > 0)
        print(f"{every:>5}m {stop:>5} {hold or '-':>5} {slip:>5} {len(rows):>6} {won / max(1, len(rows)):>4.0%} "
              f"{net:>10,.0f} {net / max(1, len(rows)):>7,.0f} {min(byday.values(), default=0):>10,.0f} "
              f"{up:>3}/{len(byday) - up:<3}")
    if a.trades and results:
        (_, rows) = results[0]
        with open(a.trades, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["day", "symbol", "entry", "exit", "qty", "entry_price", "exit_price", "gross", "net", "exit_reason"])
            for r in sorted(rows, key=lambda r: (r["day"], r["entry_t"], r["symbol"])):
                w.writerow([r["day"], r["symbol"], c.clock(r["entry_t"]), c.clock(r["exit_t"]), r["qty"], r["entry"],
                            r["exit"], r["gross"], r["net"], r["why"]])
        print(f"trades of the first setting written to {a.trades}")
    return results


if __name__ == "__main__":
    main()
