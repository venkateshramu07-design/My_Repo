"""Rebuild the CHAPTER_1 Chartink scan from 1-minute prices (research only: no orders, nothing in trades.db).

The scan (Chartink, cash segment), every condition on [-1] = the last FINISHED candle of that timeframe:
    market cap > 5000 cr                     (not in the price data: the stock list stands in for it)
    1 day ago close < 2000 and > 200
    RSI(14) < 20                             on 5, 3, 2 and 1 minute
    RSI(14)[-1] < RSI(14)[-6]                on 5 and 1 minute
    ADX(14) > DI-(14) + 10                   on 5, 3 and 2 minute
    ADX(14) > 50                             on 5 and 3 minute
    DI-(14) > 40                             on 5 and 3 minute
    DI+(14) < 15                             on 5, 3 and 1 minute

How it is built (the choices that matched Chartink best in the reviewers' calibration, 29-31 Dec):
    * 2 / 3 / 5-minute candles are built from the 1-minute candles, counted from 09:15 (09:15-09:17, ...); a candle
      with some minutes missing still counts (Groww has no candle for a minute without trades).
    * RSI, DI+/DI-, ADX: Wilder's smoothing (alpha 1/14), started with a 14-candle average, run continuously across
      days (the previous days' candles warm the indicators up, as on Chartink).
    * A scan at clock time T uses, for each timeframe, the last candle that finished at or before T.
    * Chartink's exact formulas are not public: this is an APPROXIMATION. Check it with --check before trusting it.

Usage:
    python chapter1_rebuild.py DATA.zip [DATA2.zip ...] --from 2026-10-05 --to 2026-11-23 --out signals.csv
        DATA: the 1-minute zips, either the Tradebot_1min layout (SYMBOL_DAY.csv.xz files) or the bot's
        history_download.py --interval 1 layout (candles.csv inside history_1min_YYYY-MM.zip). Several zips are
        joined (later files win on the same minute).
        --every 3     scan every 3 minutes from 09:15 (Chartink's backtest rows are 3 minutes apart); default 1
        --out         Chartink backtest layout: "Date","Symbol" ("01-01-2027 9:27 am"), for the Simulator
    python chapter1_rebuild.py DATA.zip ... --check "Backtest_Chapter_1 (38).csv"
        compares with a real Chartink backtest file on the days it covers: matches, missed, extra, and the same
        with the rebuilt times shifted -3..+3 minutes (to see if Chartink's row time means something else)
"""
import argparse
import bisect
import csv
import io
import lzma
import os
import sys
import zipfile
from collections import defaultdict
from datetime import date, datetime

import numpy as np

OPEN = 9 * 60 + 15          # 09:15 in minutes after midnight
SESSION = 375               # 09:15 .. 15:29
N = 14


# ---------------------------------------------------------------- data
def load(paths):
    """{symbol: {day: {minute_of_session: (o, h, l, c)}}} from the 1-minute zips."""
    data = defaultdict(lambda: defaultdict(dict))

    def add(sym, ts, o, h, l, c):
        try:
            day, hm = ts[:10], ts[11:16]
            m = int(hm[:2]) * 60 + int(hm[3:5]) - OPEN
            o, h, l, c = float(o), float(h), float(l), float(c)
        except (ValueError, IndexError):
            return
        if 0 <= m < SESSION and min(o, h, l, c) > 0 and l <= min(o, c) and h >= max(o, c):
            data[sym][day][m] = (o, h, l, c)

    for p in paths:
        with zipfile.ZipFile(p) as z:
            for name in z.namelist():
                base = os.path.basename(name)
                if base.endswith(".csv.xz"):                       # Tradebot_1min layout: SYMBOL_YYYY-MM-DD.csv.xz
                    sym = base.rsplit("_", 1)[0]
                    rows = csv.DictReader(io.StringIO(lzma.decompress(z.read(name)).decode()))
                    for r in rows:
                        add(sym, r["timestamp_IST"], r["open"], r["high"], r["low"], r["close"])
                elif base == "candles.csv":                        # history_download.py layout
                    with z.open(name) as fh:
                        for r in csv.DictReader(io.TextIOWrapper(fh, newline="")):
                            add(r["symbol"], r["bar_start_IST"], r["open"], r["high"], r["low"], r["close"])
    return data


# ---------------------------------------------------------------- indicators
def wilder(x):
    """Wilder smoothing (alpha 1/N), seeded with the mean of the first N values; NaN before that."""
    y = np.full(len(x), np.nan)
    if len(x) < N:
        return y
    y[N - 1] = x[:N].mean()
    if len(x) > N:
        try:
            from scipy.signal import lfilter
            y[N:] = lfilter([1 / N], [1, 1 / N - 1], x[N:], zi=[(1 - 1 / N) * y[N - 1]])[0]
        except ImportError:
            for i in range(N, len(x)):
                y[i] = y[i - 1] + (x[i] - y[i - 1]) / N
    return y


def indicators(h, l, c):
    """RSI, ADX, DI+, DI- (Wilder, 14) for one continuous candle series. Arrays the length of c (NaN at the start)."""
    n = len(c)
    rsi = np.full(n, np.nan)
    adx = np.full(n, np.nan)
    dip = np.full(n, np.nan)
    dim = np.full(n, np.nan)
    if n < 2 * N + 1:
        return rsi, adx, dip, dim
    d = np.diff(c)
    g, ls = wilder(np.maximum(d, 0)), wilder(np.maximum(-d, 0))
    with np.errstate(invalid="ignore", divide="ignore"):
        rsi[1:] = np.where(g + ls > 0, 100 * g / (g + ls), 50.0)
    up, dn = np.diff(h), -np.diff(l)
    plus = np.where((up > dn) & (up > 0), up, 0.0)
    minus = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = np.maximum(h[1:] - l[1:], np.maximum(abs(h[1:] - c[:-1]), abs(l[1:] - c[:-1])))
    atr, sp, sm = wilder(tr), wilder(plus), wilder(minus)
    with np.errstate(invalid="ignore", divide="ignore"):
        p = np.where(atr > 0, 100 * sp / atr, 0.0)
        m = np.where(atr > 0, 100 * sm / atr, 0.0)
        dx = np.where(p + m > 0, 100 * abs(p - m) / (p + m), 0.0)
    a = np.full(len(dx), np.nan)
    a[N - 1:] = wilder(dx[N - 1:])          # ADX: Wilder average of DX, once DX exists
    dip[1:], dim[1:], adx[1:] = p, m, a
    return rsi, adx, dip, dim


def candles(day_minutes, tf):
    """One day's tf-minute candles from its 1-minute candles: [(end minute, h, l, c)], counted from 09:15."""
    out = []
    for k in range(0, SESSION, tf):
        mins = [day_minutes[m] for m in range(k, min(k + tf, SESSION)) if m in day_minutes]
        if mins:
            out.append((min(k + tf, SESSION), max(x[1] for x in mins), min(x[2] for x in mins), mins[-1][3]))
    return out


# ---------------------------------------------------------------- the scan
TFS = (1, 2, 3, 5)


def scan_stock(days_data, days, every=1):
    """[(day, minute_of_session)] where this stock passes CHAPTER_1 (prices only; the price rule included)."""
    all_days = sorted(days_data)
    series = {}
    for tf in TFS:                      # continuous series across every day we have (warm-up included)
        rows = []
        for d in all_days:
            rows += [(d, e, h, l, c) for e, h, l, c in candles(days_data[d], tf)]
        if not rows:
            return []
        h = np.array([r[2] for r in rows])
        l = np.array([r[3] for r in rows])
        c = np.array([r[4] for r in rows])
        series[tf] = (rows, *indicators(h, l, c))
    # each timeframe's candles that pass that timeframe's conditions (vectorised), then for every scan time the
    # last candle finished at or before it
    passed, ends = {}, {}
    for tf in TFS:
        rows, rsi, adx, dip, dim = series[tf]
        with np.errstate(invalid="ignore"):
            ok = rsi < 20
            if tf in (1, 5):
                older = np.r_[np.full(5, np.nan), rsi[:-5]]
                ok &= rsi < older
            if tf in (2, 3, 5):
                ok &= adx > dim + 10
            if tf in (3, 5):
                ok &= (adx > 50) & (dim > 40)
            if tf in (1, 3, 5):
                ok &= dip < 15
        passed[tf] = ok
        per_day = defaultdict(lambda: ([], []))
        for j, r in enumerate(rows):
            per_day[r[0]][0].append(r[1])
            per_day[r[0]][1].append(j)
        ends[tf] = per_day
    prev_close = {}
    for i, d in enumerate(all_days):
        if i:
            last = days_data[all_days[i - 1]]
            prev_close[d] = last[max(last)][3]
    hits = []
    for d in days:
        if d not in days_data or d not in prev_close or not (200 < prev_close[d] < 2000):
            continue
        if not all(passed[tf][ends[tf][d][1]].any() for tf in TFS if ends[tf][d][1]):
            continue                                        # some timeframe never passes this day: no signal
        for t in range(every, SESSION + 1, every):          # scan at 09:15 + t minutes
            for tf in TFS:
                e, js = ends[tf][d]
                k = bisect.bisect_right(e, t) - 1
                if k < 0 or not passed[tf][js[k]]:
                    break
            else:
                hits.append((d, t))
    return hits


def run(data, d1, d2, every=1, out=print):
    days = sorted({d for s in data.values() for d in s if d1 <= d <= d2})
    sig = []
    for k, sym in enumerate(sorted(data), 1):
        for d, t in scan_stock(data[sym], days, every):
            sig.append((d, t, sym))
        if k % 100 == 0:
            out(f"  {k}/{len(data)} stocks, {len(sig)} signals so far")
    return sorted(sig), days


def clock(t):
    m = OPEN + t
    return f"{m // 60:02d}:{m % 60:02d}"


def chartink_time(d, t):
    m = OPEN + t
    h, mm = divmod(m, 60)
    return f"{d[8:10]}-{d[5:7]}-{d[:4]} {h % 12 or 12}:{mm:02d} {'am' if h < 12 else 'pm'}"


def read_chartink(path):
    """{(day, minute_of_session, symbol)} from a Chartink backtest file."""
    out = set()
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            t = datetime.strptime(r["Date"].strip(), "%d-%m-%Y %I:%M %p")
            out.add((t.date().isoformat(), t.hour * 60 + t.minute - OPEN, r["Symbol"].strip()))
    return out


def check(sig, ref, days, out=print):
    """Rebuilt vs Chartink on the days both cover. Returns the best shift's numbers."""
    ref = {x for x in ref if x[0] in days}
    if not ref:
        out("No Chartink row falls on a day the price data covers: nothing to compare.")
        return None
    ref_days = {x[0] for x in ref}
    sig = [x for x in sig if x[0] in ref_days]      # only the days the Chartink file covers
    best = None
    for shift in range(-3, 4):
        mine = {(d, t + shift, s) for d, t, s in sig}
        tp = len(mine & ref)
        fp, fn = len(mine - ref), len(ref - mine)
        prec, rec = tp / max(1, tp + fp), tp / max(1, len(ref))
        out(f"  shift {shift:+d} min: {tp} match, {fn} Chartink-only (missed), {fp} rebuild-only (extra); "
            f"precision {prec:.0%}, recall {rec:.0%}")
        if best is None or tp > best[1]:
            best = (shift, tp, fp, fn, prec, rec)
    return best


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("data", nargs="+")
    ap.add_argument("--from", dest="start", default="2000-01-01")
    ap.add_argument("--to", default="2100-01-01")
    ap.add_argument("--every", type=int, default=1)
    ap.add_argument("--out")
    ap.add_argument("--check", action="append", default=[])
    a = ap.parse_args(argv)
    print(f"Loading {len(a.data)} file(s)…", flush=True)
    data = load(a.data)
    print(f"{len(data)} symbols", flush=True)
    sig, days = run(data, a.start, a.to, a.every, out=lambda s: print(s, flush=True))
    print(f"{len(sig)} signals on {len(days)} days ({days[0] if days else '-'} to {days[-1] if days else '-'}), "
          f"{len({s for _, _, s in sig})} stocks", flush=True)
    if a.out:
        with open(a.out, "w", newline="") as fh:
            w = csv.writer(fh, quoting=csv.QUOTE_ALL)
            w.writerow(["Date", "Symbol"])
            for d, t, s in sig:
                w.writerow([chartink_time(d, t), s])
        print(f"written {a.out}")
    for p in a.check:
        print(f"Check against {os.path.basename(p)}:")
        check(sig, read_chartink(p), set(days))
    return 0


if __name__ == "__main__":
    sys.exit(main())
