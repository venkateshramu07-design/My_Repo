"""Check the Simulator's price data against Groww (read-only: no orders).

Groww has two price-history services. The Simulator uses the older one for the last ~3 months and the newer one
for days before that. This checks, on real Groww data, that:
  1. both services give the SAME 1-minute prices for a recent day (same times, same open/close), and
  2. an older day (about 4 months back) has a full day of 1-minute candles, 09:15 to 15:29.

    .venv/bin/python check_prices.py            # RELIANCE, SBIN, NIFTY
    .venv/bin/python check_prices.py TCS INFY
"""
import sys
from datetime import timedelta

from broker import GrowwBroker, now_ist
from config import Config
from simulate_day import HistoryPrices


def _weekday_back(d, days):
    d = d - timedelta(days=days)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def main(g=None):
    syms = [s.upper() for s in sys.argv[1:]] or ["RELIANCE", "SBIN", "NIFTY"]
    g = g or GrowwBroker(Config.from_env()).client()
    today = now_ist().date()
    recent = _weekday_back(today, 1)    # the last full trading day before today (holidays: pick another day)
    old_day = _weekday_back(today, 120)
    hp = HistoryPrices(g, recent.isoformat(), [None])
    ok = True
    print(f"Recent day {recent}: older service vs newer service, 1-minute candles")
    for s in syms:
        a = hp._parse(hp._call("old", s, 1, f"{recent} 09:15:00", f"{recent} 15:30:00"))
        b = hp._parse(hp._call("new", s, 1, f"{recent} 09:15:00", f"{recent} 15:30:00"))
        a = {x[0]: x for x in a if x[0].date() == recent}
        b = {x[0]: x for x in b if x[0].date() == recent}
        both = sorted(set(a) & set(b))
        same = sum(1 for t in both if abs(a[t][1] - b[t][1]) < 0.06 and abs(a[t][4] - b[t][4]) < 0.06)
        first = min(b).strftime("%H:%M") if b else "-"
        good = a and b and len(both) >= 0.95 * max(len(a), len(b)) and same >= 0.98 * len(both) and first == "09:15"
        ok &= bool(good)
        print(f"  {s:<10} older: {len(a)} candles · newer: {len(b)} (first {first}) · same time: {len(both)}"
              f" · same price: {same}  -> {'OK' if good else 'DIFFERENT'}")
    print(f"Older day {old_day} (newer service only):")
    for s in syms:
        b = [x for x in hp._parse(hp._call("new", s, 1, f"{old_day} 09:15:00", f"{old_day} 15:30:00"))
             if x[0].date() == old_day]
        good = len(b) >= 360 and b[0][0].strftime("%H:%M") == "09:15"
        ok &= good
        print(f"  {s:<10} {len(b)} candles, {b[0][0]:%H:%M}–{b[-1][0]:%H:%M}" if b else f"  {s:<10} no candles",
              "-> OK" if good else "-> PROBLEM")
    print("\nRESULT:", "prices OK on both services" if ok else "something differs: send me this output")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
