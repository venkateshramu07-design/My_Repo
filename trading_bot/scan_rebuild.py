"""Rebuild the X_SHORT Chartink scan from Groww 5-minute prices, check it against the live alerts, then replay
months of it with the Simulator (read-only: no orders, no settings changed, nothing written to trades.db).

Why: Chartink's backtest only goes back 1 month, and for a scan on [0] (forming) candles its backtest does not
show what live really sends. This rebuilds each 5-minute alert the way live sees it: the 1h / 30m / 15m candles
still forming at the alert time.

    .venv/bin/python scan_rebuild.py 2026-06-22 2026-12-18
        1. downloads 5-minute prices for the stocks in x_short_universe.txt (saved in data/rebuild/, so a re-run
           only downloads what is new)
        2. CHECK: rebuilt alerts vs the alerts the bot really got (from 18 Dec, this scan's trial)
        3. only if the check matches 80%+ : replays every day with your .env settings, short side only
    add --force to replay even when the check is below 80% (the result then can't be trusted)
    add --check-only to stop after the check
    .venv/bin/python scan_rebuild.py --calibrate
    .venv/bin/python scan_rebuild.py 2026-06-22 2026-12-21 --final
        calibrate, then replay with the best formula (even below 80%, labelled approximate)
        tries each formula choice (DI / ATR smoothing, Aroon ties) against the live alerts (saved prices only)

Run it after 15:35 or on a holiday / weekend. It takes 1-3 hours the first time; run it in the background:
    nohup .venv/bin/python scan_rebuild.py 2026-06-22 2026-12-18 > data/rebuild.log 2>&1 &
When it finishes, the result comes to the bot's Telegram chat (message + files). Send it again:
    .venv/bin/python scan_rebuild.py --send
"""
import csv
import gzip
import json
import os
import sys
import time as _time
from collections import defaultdict
from datetime import date, datetime, time, timedelta

import simulate_day as sd
from broker import IST, now_ist

OPEN_MIN, CLOSE_MIN = 9 * 60 + 15, 15 * 60 + 30
TFS = (5, 15, 30, 60)
WARM_BARS = 60            # bars of history an indicator needs before it is trusted
WARM_DAYS = 45            # calendar days downloaded before the first replayed day (indicator warm-up)
CHECK_FROM = date(2026, 12, 18)   # the current X_SHORT version: the live alerts from this day are the truth
PASS_MATCH = 0.80
SCAN_NAME = "Rebuilt X_SHORT"
HERE = os.path.dirname(os.path.abspath(__file__))


# ---------- indicators: one step per candle, so a forming candle can be "peeked" without committing it ----------
def _ema(prev, x, n):
    return x if prev is None else prev + (x - prev) * 2.0 / (n + 1)


def _rma(prev, x, n):
    return x if prev is None else prev + (x - prev) / n


# Formula choices where Chartink's exact method is not published; --calibrate tries each against live alerts.
PARAMS = dict(di="wilder", atr="wilder", aroon="latest")
CALIBRATE = [dict(di=di, atr=atr, aroon=ar) for di in ("wilder", "ema") for atr in ("wilder", "ema")
             for ar in ("latest", "earliest")]
EPS = 0.01   # "%K < %D" needs a real gap: a frozen price (circuit lock) leaves them equal up to rounding


def _smooth(kind, prev, x, n):
    return _ema(prev, x, n) if kind == "ema" else _rma(prev, x, n)


EMPTY = dict(n=0, hl=(), e1r=None, e2r=None, e1g=None, e2g=None, smid=None, ph=None, pl=None, pc=None,
             rtr=None, rmdm=None, atr=None, fu=None, fl=None, down=None)


def step(s, bar):
    """One candle (o, h, l, c) on top of state s. Returns (new state, values). Pure: s is not changed.
    SMI %K(10,3,3), %D(10,3,3,10) = EMA10 of %K, DI-(14) Wilder, Aroon Down(25), Supertrend(7,3)."""
    o, h, l, c = bar
    win = s["hl"] + ((h, l),)                     # up to 26 candles: this one and the 25 before
    last10 = win[-10:]
    hh, ll = max(x[0] for x in last10), min(x[1] for x in last10)
    e1r = _ema(s["e1r"], c - (hh + ll) / 2, 3)
    e2r = _ema(s["e2r"], e1r, 3)
    e1g = _ema(s["e1g"], hh - ll, 3)
    e2g = _ema(s["e2g"], e1g, 3)
    k = 100 * e2r / (0.5 * e2g) if e2g else 0.0
    d = _ema(s["smid"], k, 10)
    pc = s["pc"]
    if pc is None:
        tr, mdm = h - l, 0.0
    else:
        tr = max(h - l, abs(h - pc), abs(l - pc))
        up, dn = h - s["ph"], s["pl"] - l
        mdm = dn if dn > up and dn > 0 else 0.0
    rtr, rmdm = _smooth(PARAMS["di"], s["rtr"], tr, 14), _smooth(PARAMS["di"], s["rmdm"], mdm, 14)
    dim = 100 * rmdm / rtr if rtr else 0.0
    lows = [x[1] for x in win]
    at = [i for i, v in enumerate(lows) if v == min(lows)]
    low_at = at[0] if PARAMS["aroon"] == "earliest" else at[-1]   # which candle counts when lows tie
    aroon = 100.0 * (25 - (len(win) - 1 - low_at)) / 25
    atr = _smooth(PARAMS["atr"], s["atr"], tr, 7)
    mid = (h + l) / 2
    bu, bl = mid + 3 * atr, mid - 3 * atr
    if s["fu"] is None:
        fu, fl, down = bu, bl, c < mid
    else:
        fu = bu if (bu < s["fu"] or pc > s["fu"]) else s["fu"]
        fl = bl if (bl > s["fl"] or pc < s["fl"]) else s["fl"]
        down = (c <= fu) if s["down"] else (c < fl)
    st = fu if down else fl
    n = s["n"] + 1
    new = dict(n=n, hl=win[-25:], e1r=e1r, e2r=e2r, e1g=e1g, e2g=e2g, smid=d, ph=h, pl=l, pc=c,
               rtr=rtr, rmdm=rmdm, atr=atr, fu=fu, fl=fl, down=down)
    return new, dict(n=n, k=k, d=d, dim=dim, aroon=aroon, st=st, close=c, flat=hh == ll)


def short_ok(v):
    """X_SHORT's conditions on one timeframe."""
    return (v["n"] >= WARM_BARS and not v["flat"] and v["k"] < -40 and v["d"] < -40 and v["dim"] > 30
            and v["d"] - v["k"] > EPS and v["aroon"] > 95 and v["close"] < v["st"])


def _merge(a, b):
    if a is None:
        return b
    return (a[0], max(a[1], b[1]), min(a[2], b[2]), b[3])


# ---------- the scan, candle by candle ----------
def rebuild_stock(candles, days, variants=("A", "B"), probe=None):
    """candles: [(datetime IST, o, h, l, c)] 5-minute candles by START time, sorted, several days.
    Returns {variant: {day: {alert minute-of-day: price}}} for the days in `days`.
    Alert minute T = the 5-minute mark the live alert belongs to (it arrives a few seconds after T).
      A: [0] candles hold everything up to T (the 5-min candle that just closed, bigger ones still forming)
      B: [0] candles are the ones that started at T (one tick old): the 5-min candle is just its first price
    probe: {(day, T): None} filled with variant A's values on every timeframe at those marks (for --why)"""
    state = {tf: dict(EMPTY) for tf in TFS}
    out = {v: defaultdict(dict) for v in variants}
    by_day = defaultdict(list)
    for t, o, h, l, c in candles:
        m = t.hour * 60 + t.minute
        if OPEN_MIN <= m < CLOSE_MIN:
            by_day[t.date()].append((m, (o, h, l, c)))
    prev_close = None
    want = set(days)
    for day in sorted(by_day):
        rows = sorted(by_day[day])
        opens = {m: bar[0] for m, bar in rows}
        live = day in want and prev_close is not None and 100 < prev_close < 2000   # 1 day ago Close 100-2000
        part = {tf: None for tf in TFS}
        pstart = {tf: None for tf in TFS}
        for i, (m, bar) in enumerate(rows):
            T = m + 5
            last = i == len(rows) - 1
            vals_a = {}
            for tf in TFS:
                bs = OPEN_MIN + (m - OPEN_MIN) // tf * tf
                if part[tf] is not None and pstart[tf] != bs:   # a missing candle: close the old bar first
                    state[tf] = step(state[tf], part[tf])[0]
                    part[tf] = None
                part[tf], pstart[tf] = _merge(part[tf], bar), bs
                if (T - OPEN_MIN) % tf == 0 or T >= CLOSE_MIN or last:
                    state[tf], vals_a[tf] = step(state[tf], part[tf])
                    part[tf] = None
            if not live:
                continue
            if probe is not None and (day, T) in probe:
                probe[(day, T)] = {tf: vals_a.get(tf) or step(state[tf], part[tf])[1] for tf in TFS}
            if "A" in out:
                ok = short_ok(vals_a[5])
                for tf in TFS[1:]:
                    if not ok:
                        break
                    v = vals_a.get(tf) or step(state[tf], part[tf])[1]
                    ok = short_ok(v)
                if ok:
                    out["A"][day][T] = bar[3]
            if "B" in out and T in opens:
                tick = opens[T]
                tb = (tick, tick, tick, tick)
                ok = True
                for tf in TFS:
                    ok = short_ok(step(state[tf], _merge(part[tf], tb))[1])
                    if not ok:
                        break
                if ok:
                    out["B"][day][T] = tick
        prev_close = rows[-1][1][3]
    return out


# ---------- Groww 5-minute prices, cached on disk ----------
class Prices:
    def __init__(self, client, folder, out=print):
        self.g, self.folder, self.out = client, folder, out
        self.chunk = 28          # days per request; halves if Groww refuses the range
        self.calls = 0
        os.makedirs(folder, exist_ok=True)

    def _path(self, sym):
        return os.path.join(self.folder, sym.replace("/", "_") + ".json.gz")

    def _read(self, sym):
        try:
            with gzip.open(self._path(sym), "rt") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def _write(self, sym, data):
        tmp = self._path(sym) + ".tmp"
        with gzip.open(tmp, "wt") as fh:
            json.dump(data, fh)
        os.replace(tmp, self._path(sym))

    def _request(self, sym, d1, d2):
        """5-minute candles d1..d2 (dates). Newer Groww service first (data back to 2020), then the older one."""
        s, e = f"{d1} 09:15:00", f"{d2} 15:30:00"
        last = None
        for how in ("new", "old"):
            for wait in (0.5, 2.0, 5.0):
                try:
                    self.calls += 1
                    if how == "new":
                        if not hasattr(self.g, "get_historical_candles"):
                            break
                        r = self.g.get_historical_candles(
                            exchange=self.g.EXCHANGE_NSE, segment=self.g.SEGMENT_CASH, groww_symbol=f"NSE-{sym}",
                            start_time=s, end_time=e, candle_interval=getattr(self.g, "CANDLE_INTERVAL_MIN_5", "5minute"),
                            timeout=20)
                    else:
                        r = self.g.get_historical_candle_data(
                            trading_symbol=sym, exchange=self.g.EXCHANGE_NSE, segment=self.g.SEGMENT_CASH,
                            start_time=s, end_time=e, interval_in_minutes=5, timeout=20)
                    _time.sleep(0.15)
                    return [(t.isoformat(), o, h, l, c) for t, o, h, l, c, _v in sd.HistoryPrices._parse(r)], None
                except Exception as err:
                    last = err
                    _time.sleep(wait)
        return None, last

    def _range(self, sym, d1, d2):
        got, d = [], d1
        while d <= d2:
            e = min(d2, d + timedelta(days=self.chunk - 1))
            part, err = self._request(sym, d, e)
            if part is None and self.chunk > 7:
                self.chunk = max(7, self.chunk // 2)
                self.out(f"  Groww refused a {sym} request ({type(err).__name__}: {str(err)[:80]}); "
                         f"now asking {self.chunk} days at a time")
                continue
            if part is None:
                return None, f"{sym} {d}..{e}: {type(err).__name__}: {str(err)[:100]}"
            got += part
            d = e + timedelta(days=1)
        return got, None

    def candles(self, sym, d1, d2):
        """[(datetime, o, h, l, c)] for d1..d2; downloads only what the cache does not have. None if it failed."""
        have = self._read(sym) or dict(start=None, end=None, candles=[])
        rows, err = list(have["candles"]), None
        start = date.fromisoformat(have["start"]) if have["start"] else None
        end = date.fromisoformat(have["end"]) if have["end"] else None
        if start is None or d1 < start or d2 > end:
            parts = [(d1, d2)] if start is None else \
                [(a, b) for a, b in ((d1, start - timedelta(days=1)), (end + timedelta(days=1), d2)) if a <= b]
            for a, b in parts:
                got, err = self._range(sym, a, b)
                if got is None:
                    break
                rows += got
            if err is None:
                seen = {}
                for r in rows:
                    seen[r[0]] = r
                rows = [seen[k] for k in sorted(seen)]
                start, end = min(d1, start or d1), max(d2, end or d2)
                self._write(sym, dict(start=start.isoformat(), end=end.isoformat(), candles=rows))
        out = [(datetime.fromisoformat(t), o, h, l, c) for t, o, h, l, c in rows]
        out = [x for x in out if d1 <= x[0].date() <= d2]
        return (out or None), err


def load_universe(path=None):
    path = path or os.path.join(HERE, "x_short_universe.txt")
    with open(path) as fh:
        return [s.strip().upper() for s in fh if s.strip() and not s.startswith("#")]


def rebuild(client, symbols, day_from, day_to, folder, out=print):
    """{variant: {day: {T: {sym: price}}}} plus download problems."""
    prices = Prices(client, folder, out)
    last_full = now_ist().date() if now_ist().time() >= time(15, 35) else now_ist().date() - timedelta(days=1)
    day_to = min(day_to, last_full)
    fetch_from = day_from - timedelta(days=WARM_DAYS)
    days = [day_from + timedelta(days=i) for i in range((day_to - day_from).days + 1)]
    days = [d for d in days if d.weekday() < 5]
    res = {v: defaultdict(lambda: defaultdict(dict)) for v in ("A", "B")}
    problems, no_data, seen_days = [], [], set()
    for n, sym in enumerate(symbols, 1):
        candles, err = prices.candles(sym, fetch_from, day_to)
        if err:
            problems.append(err)
        if not candles:
            no_data.append(sym)
        else:
            seen_days |= {c[0].date() for c in candles}
            for v, by_day in rebuild_stock(candles, days).items():
                for d, marks in by_day.items():
                    for T, px in marks.items():
                        res[v][d][T][sym] = px
        if n % 25 == 0 or n == len(symbols):
            out(f"Prices: {n} of {len(symbols)} stocks done ({prices.calls} Groww requests"
                + (f", {len(problems)} problems" if problems else "") + ")")
    first = min(seen_days) if seen_days else None
    return res, dict(problems=problems, no_data=no_data, first_day=first, fetch=(fetch_from, day_to),
                     trading_days=sorted(d for d in seen_days if day_from <= d <= day_to))


# ---------- check against the live alerts ----------
def _mark(t):
    """The 5-minute mark (minute of day) an alert received at t belongs to."""
    m = t.hour * 60 + t.minute + t.second / 60.0
    return OPEN_MIN + int(round((m - OPEN_MIN) / 5.0)) * 5


def live_pairs(store, day_from, day_to):
    """{day: {(T, sym)}} from the short alerts the bot logged."""
    out = defaultdict(set)
    for d in store.alert_days():
        day = date.fromisoformat(d)
        if not (day_from <= day <= day_to):
            continue
        for when, book, payload in sd.parse_alerts(store.alerts_on(d)):
            if (book or "main") != "main":
                continue
            for s in str(payload.get("stocks") or "").split(","):
                if s.strip():
                    out[day].add((_mark(when), s.strip().upper()))
    return out


def check(rebuilt, live, universe, out=print, detail=None, days=None):
    """Match per variant: of the live stock-times, how many the rebuild has (caught), and of the rebuilt ones,
    how many really came live (real). Returns {variant: (caught, real)}.
    Only days the rebuild has Groww prices for (`days`), and only stocks in the stock list: a day without
    prices or a stock not in the list can never match, so counting them would only hide the real match."""
    uni = set(universe)
    if days is not None:
        skipped = sorted(d for d in live if d not in days)
        if skipped:
            out(f"  (not checked, no Groww prices yet: {', '.join(str(d) for d in skipped)})")
        live = {d: p for d, p in live.items() if d in days}
    L_all = {(d, T, s) for d, pairs in live.items() for T, s in pairs}
    outside = sorted({s for _, _, s in L_all if s not in uni})
    L = {x for x in L_all if x[2] in uni}
    if outside:
        out(f"  ({len(L_all) - len(L)} live stock-times of {len(outside)} stock(s) not in x_short_universe.txt, "
            f"not counted: {', '.join(outside[:8])})")
    res = {}
    for v, by_day in rebuilt.items():
        R = {(d, T, s) for d in live for T, syms in by_day.get(d, {}).items() for s in syms}
        both = L & R
        caught = len(both) / len(L) if L else 0.0
        real = len(both) / len(R) if R else 0.0
        res[v] = (caught, real)
        if detail is not None:
            detail.append(f"== Variant {v}: live {len(L)}, rebuilt {len(R)}, both {len(both)}")
            for tag, rows in (("LIVE ONLY", L - R), ("REBUILT ONLY", R - L)):
                for d, T, s in sorted(rows):
                    detail.append(f"{tag:<13}{d} {T // 60:02d}:{T % 60:02d} {s}")
        out(f"Variant {v}: live stock-times {len(L)}, rebuilt {len(R)}, in both {len(both)}  ->  "
            f"caught {caught:.0%} of live, {real:.0%} of rebuilt were real")
        for d in sorted(live):
            l = {x for x in L if x[0] == d}
            r = {x for x in R if x[0] == d}
            b = l & r
            out(f"   {d}: caught {len(b)}/{len(l)}, real {len(b)}/{len(r)}")
        extra = {}
        for _, _, s in R - L:
            extra[s] = extra.get(s, 0) + 1
        top = sorted(extra.items(), key=lambda x: -x[1])[:5]
        if top:
            out("   rebuilt but never live most: " + ", ".join(f"{s} {n}" for s, n in top))
    return res


# ---------- why: which condition makes the rebuild differ from live ----------
CONDS = [   # (name, margin: > 0 passes, "close to the limit" when margin <= this)
    ("SMI %K < -40", lambda v: -40 - v["k"], 5),
    ("SMI %D < -40", lambda v: -40 - v["d"], 5),
    ("DI- > 30", lambda v: v["dim"] - 30, 3),
    ("%K < %D", lambda v: v["d"] - v["k"], 2),
    ("Aroon Down > 95", lambda v: v["aroon"] - 95, 2),
    ("Close < Supertrend", lambda v: (v["st"] - v["close"]) / v["close"] * 100, 0.2),
]
TF_NAME = {5: "5m", 15: "15m", 30: "30m", 60: "1h"}


def why(rebuilt, live, universe, candles_of, days, out=print, detail=None):
    """For each mismatch of variant A: a live-only stock-time -> the conditions the rebuild says FAILED;
    a rebuilt-only one -> the conditions that passed only just (close to the limit). Tallied by condition and
    timeframe: if one condition on one timeframe stands out, that is where Chartink and the rebuild differ."""
    uni = set(universe)
    L = {(d, T, s) for d, pairs in live.items() if d in days for T, s in pairs if s in uni}
    R = {(d, T, s) for d in days if d in live for T, syms in rebuilt.get(d, {}).items() for s in syms}
    groups = (("LIVE ONLY", L - R), ("REBUILT ONLY", R - L))
    by_sym = defaultdict(set)
    for _, rows in groups:
        for d, T, s in rows:
            by_sym[s].add((d, T))
    vals = {}
    for s, marks in sorted(by_sym.items()):
        candles = candles_of(s)
        if not candles:
            continue
        probe = dict.fromkeys(marks)
        rebuild_stock(candles, sorted({d for d, _ in marks}), variants=("A",), probe=probe)
        for (d, T), v in probe.items():
            if v:
                vals[(d, T, s)] = v
    for tag, rows in groups:
        tally, single = defaultdict(int), defaultdict(int)
        for d, T, s in sorted(rows):
            v = vals.get((d, T, s))
            if v is None:
                tally["no 5-min candle at that time"] += 1
                hits = ["no candle"]
            else:
                hits = []
                for tf in TFS:
                    if v[tf]["n"] < WARM_BARS:
                        hits.append(f"{TF_NAME[tf]} too little history")
                    for name, f, near in CONDS:
                        m = f(v[tf])
                        if (m <= 0) if tag == "LIVE ONLY" else (m <= near):
                            hits.append(f"{TF_NAME[tf]} {name} ({m:+.2f})")
                for h in hits:
                    tally[h.split(" (")[0]] += 1
                if len(hits) == 1:
                    single[hits[0].split(" (")[0]] += 1
                if not hits:
                    tally["nothing close to a limit"] += 1
            if detail is not None:
                detail.append(f"{tag:<13}{d} {T // 60:02d}:{T % 60:02d} {s:<12} " + "; ".join(hits or ["-"]))
        what = "failed in the rebuild" if tag == "LIVE ONLY" else "passed only just"
        out(f"WHY {tag} ({len(rows)}), conditions that {what}, most common:")
        for k, n in sorted(tally.items(), key=lambda x: -x[1])[:8]:
            out(f"   {k}: {n}" + (f" (the only one in {single[k]})" if single.get(k) else ""))


def calibrate(client, universe, live, data_dir, out=print):
    """Each formula choice in CALIBRATE, rebuilt on the live days only, matched against the live alerts.
    Prices come from the saved downloads (run the normal rebuild first). Returns [(choice, caught, real)]."""
    days = sorted(live)
    prices = Prices(client, os.path.join(data_dir, "rebuild"), out)
    f0, f1 = days[0] - timedelta(days=WARM_DAYS), days[-1]
    got = [defaultdict(lambda: defaultdict(dict)) for _ in CALIBRATE]
    keep = dict(PARAMS)
    try:
        for n, sym in enumerate(universe, 1):
            candles, _ = prices.candles(sym, f0, f1)
            if candles:
                for i, choice in enumerate(CALIBRATE):
                    PARAMS.update(choice)
                    for d, marks in rebuild_stock(candles, days, variants=("A",))["A"].items():
                        for T, px in marks.items():
                            got[i][d][T][sym] = px
            if n % 100 == 0 or n == len(universe):
                out(f"Calibrating: {n} of {len(universe)} stocks")
    finally:
        PARAMS.clear()
        PARAMS.update(keep)
    rows = []
    for choice, by_day in zip(CALIBRATE, got):
        sc = check({"A": by_day}, live, universe, out=lambda m: None, days=set(days))["A"]
        rows.append((choice, sc[0], sc[1]))
    out("")
    out("CALIBRATE: each formula choice vs the live alerts (caught = live it has, real = its alerts that came live)")
    for choice, c, r in sorted(rows, key=lambda x: -min(x[1], x[2])):
        mark = "  <- now used" if choice == keep else ""
        out(f"   DI {choice['di']:<6} ATR {choice['atr']:<6} Aroon ties {choice['aroon']:<8} "
            f"caught {c:.0%}  real {r:.0%}{mark}")
    return rows


# ---------- replay ----------
def to_alerts(by_day):
    """{day: {T: {sym: price}}} -> {day: [(alert time, "main", payload)]}: what live Chartink would have sent."""
    out = {}
    for d, marks in by_day.items():
        rows = []
        for T in sorted(marks):
            syms = sorted(marks[T])
            when = datetime.combine(d, time(T // 60, T % 60, 9), IST)
            rows.append((when, "main", {"stocks": ",".join(syms),
                                        "trigger_prices": ",".join(f"{marks[T][s]:.2f}" for s in syms),
                                        "scan_name": SCAN_NAME}))
        if rows:
            out[d] = rows
    return out


def replay(cfg, store, client, alerts, out=print, csv_path=None):
    sd.use_live_circuits(store, list(alerts))
    sd.load_bands(store)
    seen = set()

    def progress(msg):
        head = msg.split(":")[0]
        if head.startswith("Day") and head not in seen:
            seen.add(head)
            out(f"Replaying {head}…")
    res = sd.simulate_range(cfg, alerts, client, progress=progress)
    trades = [o for o in res["opportunities"] if o["taken"]]
    daily = defaultdict(float)
    for o in trades:
        daily[o["day"]] += o["net"] or 0
    months = defaultdict(lambda: [0, 0, 0.0])
    for o in trades:
        m = months[o["day"][:7]]
        m[0] += 1
        m[1] += (o["net"] or 0) > 0
        m[2] += o["net"] or 0
    out("")
    out(f"{'Month':<9}{'Trades':>7}{'Wins':>6}{'Net':>12}")
    for k in sorted(months):
        t, w, n = months[k]
        out(f"{k:<9}{t:>7}{w:>6}{'₹{:,.0f}'.format(n):>12}")
    total = sum(daily.values())
    out(f"{'TOTAL':<9}{len(trades):>7}{sum(1 for o in trades if (o['net'] or 0) > 0):>6}{'₹{:,.0f}'.format(total):>12}")
    peak = run = dd = 0.0
    for d in sorted(daily):
        run += daily[d]
        peak = max(peak, run)
        dd = min(dd, run - peak)
    days = len(alerts)
    losing = [d for d in daily if daily[d] < 0]
    out(f"Days replayed {days}, days with trades {len(daily)}, losing days {len(losing)}, "
        f"worst day ₹{min(daily.values(), default=0):,.0f}, biggest drop from a high ₹{dd:,.0f}")
    big = [d for d in daily if daily[d] <= -(cfg.daily_loss_limit or 3000)]
    if big:
        out(f"Days losing ₹{cfg.daily_loss_limit or 3000:,.0f} or more: {len(big)} ({', '.join(sorted(big)[:6])})")
    if csv_path:
        with open(csv_path, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["day", "symbol", "side", "entry_time", "entry_price", "exit_time", "exit_price", "net", "exit_reason"])
            for o in trades:
                w.writerow([o["day"], o["symbol"], o["side"], o["entry_time"], o["entry_price"], o["exit_time"],
                            o["exit_price"], o["net"], o["exit_reason"]])
        out(f"Every trade: {csv_path}")
    return dict(trades=trades, daily=dict(daily), total=round(total, 2), drawdown=round(dd, 2))


def run(cfg, store, client, day_from, day_to, out=print, force=False, check_only=False, data_dir=None,
        universe=None):
    data_dir = data_dir or os.path.join(HERE, "data")
    universe = universe or load_universe()
    live_days = sorted(date.fromisoformat(d) for d in store.alert_days() if date.fromisoformat(d) >= CHECK_FROM)
    end = max([day_to] + live_days)
    out(f"Rebuilding X_SHORT for {len(universe)} stocks, {day_from} to {end} (+{WARM_DAYS} days warm-up)…")
    rebuilt, info = rebuild(client, universe, day_from, end, os.path.join(data_dir, "rebuild"), out)
    if info["no_data"]:
        out(f"No prices for {len(info['no_data'])} stock(s): {', '.join(info['no_data'][:10])}")
    for p in info["problems"][:5]:
        out(f"  problem: {p}")
    tdays = info["trading_days"]
    out(f"Groww prices start {info['first_day']}; trading days in range: {len(tdays)}"
        + (f" ({tdays[0]} to {tdays[-1]})" if tdays else ""))
    if not tdays or tdays[0] > day_from + timedelta(days=10):
        out(f"WARNING: Groww has no prices that far back: the replay can only start {tdays[0] if tdays else '-'}.")
    out("")
    out(f"CHECK against the live alerts from {CHECK_FROM} (the truth for this scan):")
    live = live_pairs(store, CHECK_FROM, end)
    if not live:
        out("No live short alerts logged from that day: nothing to check against. Stopping.")
        return None
    detail = []
    scores = check(rebuilt, live, universe, out, detail, days=set(tdays))
    with open(os.path.join(data_dir, "rebuild_check.txt"), "w") as fh:
        fh.write("\n".join(detail) + "\n")
    best = max(scores, key=lambda v: min(scores[v]))
    if min(scores[best]) < PASS_MATCH and "A" in rebuilt:
        prices = Prices(client, os.path.join(data_dir, "rebuild"), out)
        f0, f1 = info["fetch"]
        reasons = []
        out("")
        why(rebuilt["A"], live, universe, lambda s: prices.candles(s, f0, f1)[0], set(tdays), out, reasons)
        with open(os.path.join(data_dir, "rebuild_why.txt"), "w") as fh:
            fh.write("\n".join(reasons) + "\n")
        out("")
    caught, real = scores[best]
    ok = min(caught, real) >= PASS_MATCH
    out(f"Best: variant {best} ({min(caught, real):.0%}). Needed {PASS_MATCH:.0%}: {'PASSED' if ok else 'NOT PASSED'}."
        f" Mismatches listed in data/rebuild_check.txt")
    if check_only or not (ok or force):
        if not ok and not check_only:
            out("Not replaying: a rebuild that doesn't match live would give made-up profit numbers.")
        return dict(scores=scores, best=best)
    if not ok:
        out("--force: replaying anyway. THE RESULT CAN'T BE TRUSTED (the rebuild doesn't match live well).")
    alerts = to_alerts({d: m for d, m in rebuilt[best].items() if day_from <= d <= day_to})
    out("")
    out(f"REPLAY {day_from} to {day_to}: {len(alerts)} days with rebuilt alerts, your .env settings, short side only, "
        "Groww 1-minute prices, net after charges (no slippage)…")
    r = replay(cfg, store, client, alerts, out, csv_path=os.path.join(data_dir, "rebuild_trades.csv"))
    return dict(scores=scores, best=best, replay=r)


def send_telegram(cfg, text, files, post=None):
    """The result as a Telegram message (split to fit) plus the detail files, to the bot's chat. True if sent."""
    if not (cfg.telegram_bot_token and cfg.telegram_chat_id):
        print("Telegram is not set up in .env: result only in data/rebuild_summary.txt")
        return False
    if post is None:
        import requests
        post = requests.post
    base = f"https://api.telegram.org/bot{cfg.telegram_bot_token}"
    try:
        for i in range(0, len(text), 3500):   # Telegram's limit is 4096 characters a message
            post(f"{base}/sendMessage", json={"chat_id": cfg.telegram_chat_id, "text": text[i:i + 3500]},
                 timeout=15).raise_for_status()
        for path in files:
            if os.path.exists(path):
                with open(path, "rb") as fh:
                    post(f"{base}/sendDocument", data={"chat_id": cfg.telegram_chat_id},
                         files={"document": (os.path.basename(path), fh)}, timeout=60).raise_for_status()
        return True
    except Exception as e:   # never print the token: only the kind of error
        print(f"Telegram send failed: {type(e).__name__}")
        return False


def final_run(cfg, store, client, day_from, day_to, out=print, data_dir=None, universe=None):
    """The last step: pick the formula that matches live best, then replay with it. The replay runs even below
    80% match, and the result says how far it can be trusted."""
    data_dir = data_dir or os.path.join(HERE, "data")
    universe = universe or load_universe()
    last_full = now_ist().date() if now_ist().time() >= time(15, 35) else now_ist().date() - timedelta(days=1)
    live = {d: p for d, p in live_pairs(store, CHECK_FROM, last_full).items() if d <= last_full}
    if not live:
        out("No live short alerts to calibrate against. Stopping.")
        return None
    out(f"STEP 1 of 2: calibrating on the live alerts of {', '.join(str(d) for d in sorted(live))}…")
    rows = calibrate(client, universe, live, data_dir, out)
    best, c, r = max(rows, key=lambda x: min(x[1], x[2]))
    PARAMS.update(best)
    out(f"Using DI {best['di']}, ATR {best['atr']}, Aroon ties {best['aroon']} (match: caught {c:.0%}, real {r:.0%}).")
    out("")
    out("STEP 2 of 2: replay with that formula.")
    res = run(cfg, store, client, day_from, day_to or last_full, out=out, force=True, data_dir=data_dir,
              universe=universe)
    if min(c, r) < PASS_MATCH:
        out("")
        out(f"NOTE: the rebuild matches live {min(c, r):.0%} (below 80%): treat these profit numbers as APPROXIMATE.")
    return res


def summary_lines(lines):
    """The lines worth reading on a phone: no per-stock download progress, no per-day replay progress."""
    keep = [l for l in lines if not l.startswith(("Prices: ", "Replaying Day", "Calibrating: "))]
    done = [l for l in lines if l.startswith("Prices: ")][-1:]
    return done + keep


def main(argv):
    force, check_only, resend = "--force" in argv, "--check-only" in argv, "--send" in argv
    calib, final = "--calibrate" in argv, "--final" in argv
    argv = [a for a in argv if not a.startswith("--")]
    from broker import GrowwBroker
    from config import Config
    from store import Store
    cfg = Config.from_env()
    data = os.path.join(HERE, "data")
    summary = os.path.join(data, "rebuild_summary.txt")
    files = [os.path.join(data, "rebuild_check.txt"), os.path.join(data, "rebuild_why.txt"),
             os.path.join(data, "rebuild_trades.csv")]
    if resend:   # send the last result to Telegram again
        with open(summary) as fh:
            return 0 if send_telegram(cfg, fh.read(), [summary] + files) else 1
    if not argv and not (calib or final):
        print(__doc__)
        return 1
    day_from = date.fromisoformat(argv[0]) if argv else None
    day_to = date.fromisoformat(argv[1]) if len(argv) > 1 else now_ist().date()
    lines = []

    def out(msg):
        lines.append(msg)
        print(msg, flush=True)
    for f in files:   # never send an older run's files with this run's result
        if os.path.exists(f):
            os.remove(f)
    try:
        if final:   # calibrate, use the best formula, replay the 6 months whatever the match (labelled)
            final_run(cfg, Store(cfg.db_path), GrowwBroker(cfg).client(), day_from, day_to, out)
        elif calib:
            store = Store(cfg.db_path)
            live = live_pairs(store, CHECK_FROM, now_ist().date())
            last_full = now_ist().date() if now_ist().time() >= time(15, 35) else now_ist().date() - timedelta(days=1)
            live = {d: p for d, p in live.items() if d <= last_full}
            out(f"Calibrating on the live alerts of {', '.join(str(d) for d in sorted(live))}…")
            calibrate(GrowwBroker(cfg).client(), load_universe(), live, data, out)
        else:
            run(cfg, Store(cfg.db_path), GrowwBroker(cfg).client(), day_from, day_to, out=out, force=force,
                check_only=check_only)
    except Exception as e:
        out(f"STOPPED by an error: {type(e).__name__}: {str(e)[:200]}")
    text = "SCAN REBUILD RESULT\n" + "\n".join(summary_lines(lines))
    with open(summary, "w") as fh:
        fh.write(text + "\n")
    send_telegram(cfg, text, [summary] + files)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
