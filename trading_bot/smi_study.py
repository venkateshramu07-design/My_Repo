"""SMI study: how the SMI on each timeframe looked at every short signal of a day, and how it relates to profit/loss.

    .venv/bin/python smi_study.py              # today
    .venv/bin/python smi_study.py 2026-12-10   # a given day

Read-only: replays the day's logged alerts like the Simulator (every signal, each traded on its own with your
exit rules), then for each signal computes SMI %K(10,3,3) and %D(10,3,3,10) on 15 / 30 / 45 / 60 minute candles
as they stood when the alert arrived (the 30/45/60-minute candle still forming, like Chartink's [0]), and groups
the signals' profit/loss by those readings. Saves the report (plus a per-signal table) to data/smi_study_<day>.txt; download it from the dashboard
(Simulator tab > Download SMI study).

SMI here is the usual Stochastic Momentum Index (Blau): over the last 10 candles,
  K = 100 * EMA3(EMA3(close - midpoint of high/low)) / (0.5 * EMA3(EMA3(high - low))),  D = EMA10(K).
Chartink's numbers can differ by a few points, but the shape (how deep, rising or falling, K vs D) is the same.
"""
import csv
import os
import sqlite3
import sys
import time as _time
from collections import defaultdict
from datetime import datetime, timedelta

import simulate_day
from broker import IST, GrowwBroker, now_ist
from config import Config

TFS = (15, 30, 45, 60)
N, S1, S2, SIG = 10, 3, 3, 10


def ema(xs, n):
    out, a, v = [], 2 / (n + 1), None
    for x in xs:
        v = x if v is None else v + a * (x - v)
        out.append(v)
    return out


def smi(bars):
    """bars: [(o, h, l, c)] oldest first -> (K list, D list)."""
    diff, rng = [], []
    for i in range(len(bars)):
        w = bars[max(0, i - N + 1): i + 1]
        hh, ll = max(b[1] for b in w), min(b[2] for b in w)
        diff.append(bars[i][3] - (hh + ll) / 2)
        rng.append(hh - ll)
    d2, r2 = ema(ema(diff, S1), S2), ema(ema(rng, S1), S2)
    k = [100 * a / (0.5 * b) if b else 0.0 for a, b in zip(d2, r2)]
    return k, ema(k, SIG)


def fetch_15m(g, sym, day):
    start = f"{(day - timedelta(days=21)).isoformat()} 09:15:00"
    end = f"{day.isoformat()} 15:30:00"
    for how in ("old", "new"):
        for wait in (0.5, 1.5, 3.0):
            try:
                hp = simulate_day.HistoryPrices.__new__(simulate_day.HistoryPrices)
                hp.g = g
                rows = simulate_day.HistoryPrices._parse(simulate_day.HistoryPrices._call(hp, how, sym, 15, start, end))
                if rows:
                    return sorted({r[0]: r for r in rows}.values())
                break
            except Exception:
                _time.sleep(wait)
    return []


def tf_bars(rows15, minutes, upto):
    """15-minute candles that closed by `upto`, grouped into `minutes` candles from 9:15 each day
    (the last one may still be forming, like Chartink's [0])."""
    groups = {}
    for t, o, h, l, c, _v in rows15:
        if t + timedelta(minutes=15) > upto:
            continue
        slot = ((t.hour * 60 + t.minute) - 555) // minutes
        key = (t.date(), slot)
        g = groups.get(key)
        groups[key] = (o, h, l, c) if g is None else (g[0], max(g[1], h), min(g[2], l), c)
    return [groups[k] for k in sorted(groups)]


def readings(rows15, at):
    out = {}
    for m in TFS:
        bars = tf_bars(rows15, m, at)
        if len(bars) < 30:
            return None
        k, d = smi(bars)
        out[f"k{m}"], out[f"d{m}"] = round(k[-1], 1), round(d[-1], 1)
        out[f"gap{m}"] = round(k[-1] - d[-1], 1)          # below 0 = K under D (momentum still down)
        out[f"slope{m}"] = round(k[-1] - k[-2], 1)        # below 0 = K still falling
        if m == 60:
            out["k60p"], out["d60p"] = round(k[-2], 1), round(d[-2], 1)   # the [-1] hour your scan checks
    out["kmin"] = min(out[f"k{m}"] for m in TFS)
    out["kavg"] = round(sum(out[f"k{m}"] for m in TFS) / len(TFS), 1)
    out["falling"] = sum(1 for m in TFS if out[f"slope{m}"] < 0)
    return out


def summ(rows):
    done = [r for r in rows if r["net"] is not None]
    w = sum(1 for r in done if r["net"] > 0)
    net = sum(r["net"] for r in done)
    return len(done), w, net


def line(label, rows, width=22):
    n, w, net = summ(rows)
    if not n:
        return f"  {label:<{width}}    0"
    return f"  {label:<{width}} {n:>4}  {w * 100 // n:>3}% won  avg {net / n:>+6.0f}  net {net:>+8,.0f}"


def bucket(rows, key, edges, fmt):
    out = []
    lo = None
    for e in list(edges) + [None]:
        sel = [r for r in rows if (lo is None or r[key] >= lo) and (e is None or r[key] < e)]
        if sel:
            out.append(line(fmt(lo, e), sel))
        lo = e
    return out


def rng_label(lo, hi):
    if lo is None:
        return f"below {hi:g}"
    if hi is None:
        return f"{lo:g} and above"
    return f"{lo:g} to {hi:g}"


def name(f):
    fixed = {"k60p": "previous 1-hour K", "kmin": "deepest K of the 4", "kavg": "average K of the 4",
             "falling": "timeframes with K falling"}
    if f in fixed:
        return fixed[f]
    for p, label in (("slope", "K change"), ("gap", "K minus D"), ("k", "K"), ("d", "D")):
        if f.startswith(p):
            return f"{f[len(p):]}-min {label}"
    return f


def best_rules(rows, min_n):
    """Single-threshold filters ('keep only signals where X < v' or '> v') that would have done best."""
    feats = [f"{p}{m}" for m in TFS for p in ("k", "d", "gap", "slope")] + ["k60p", "kmin", "kavg", "falling"]
    out = []
    for f in feats:
        vals = sorted({r[f] for r in rows})
        for v in vals:
            for op in ("<", ">="):
                sel = [r for r in rows if (r[f] < v if op == "<" else r[f] >= v)]
                n, w, net = summ(sel)
                if n >= min_n:
                    out.append((net, f, op, v, n, w))
    out.sort(reverse=True)
    seen, top = set(), []
    for net, f, op, v, n, w in out:
        if f in seen:
            continue
        seen.add(f)
        top.append(f"  keep only {name(f)} {op} {v + 0.0:g}: {n} signals, {w * 100 // n}% won, net {net:+,.0f}")
        if len(top) == 8:
            break
    return top


def report_path(cfg, day):
    """Where the report is saved: next to the bot's database (data/), so the dashboard can serve it."""
    return os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), f"smi_study_{day}.txt")


def main():
    day = datetime.strptime(sys.argv[1], "%Y-%m-%d").date() if len(sys.argv) > 1 else now_ist().date()
    base = Config.from_env()
    db = sqlite3.connect(f"file:{base.db_path}?mode=ro", uri=True)
    alerts = simulate_day.parse_alerts(db.execute(
        "SELECT received_at, payload, COALESCE(book,'main') FROM alerts WHERE received_at LIKE ? ORDER BY id",
        (f"{day}%",)))
    alerts = [a for a in alerts if a[1] != "long"]
    if not alerts:
        print(f"No short alerts logged on {day}.")
        return 1
    g = GrowwBroker(base).client()
    print(f"{day}: replaying {len(alerts)} short alerts (every signal, your exit rules)…")
    res = simulate_day.simulate(base, alerts, g, day, progress=lambda m: print("  " + m))
    sigs = [o for o in res["opportunities"] if o["side"] == "SELL" and o["net"] is not None]
    syms = sorted({o["symbol"] for o in sigs})
    print(f"Loading 15-minute candles for {len(syms)} stocks…")
    candles = {}
    for i, s in enumerate(syms, 1):
        candles[s] = fetch_15m(g, s, day)
        if i % 20 == 0:
            print(f"  {i}/{len(syms)}")
    rows, skipped = [], []
    for o in sigs:
        at = datetime.fromisoformat(o["entry_at"]).astimezone(IST).replace(second=0, microsecond=0)
        r = readings(candles.get(o["symbol"]) or [], at)
        if r is None:
            skipped.append(o["symbol"])
            continue
        rows.append(dict(time=o["entry_time"], symbol=o["symbol"], net=o["net"], taken=o["taken"],
                         exit=o.get("exit_reason") or "", **r))
    if not rows:
        print("No SMI readings (no candle history from Groww).")
        return 1
    morning = [r for r in rows if r["time"] <= "12:00"]
    report = []
    P = report.append
    P("\n" + "=" * 64)
    P(f"SMI STUDY {day}: {len(rows)} short signals with SMI readings"
      + (f" ({len(skipped)} skipped: too little history)" if skipped else ""))
    P(line("ALL signals", rows))
    P(line("Morning (to 12:00)", morning))
    P(line("Afternoon", [r for r in rows if r["time"] > "12:00"]))
    for name, sel in (("ALL SIGNALS", rows), ("MORNING ONLY (09:30-12:00)", morning)):
        if len(sel) < 6:
            continue
        P("\n" + "-" * 64 + f"\n{name}")
        for m in TFS:
            P(f"\n{m}-min SMI %K (how deep below -40):")
            for x in bucket(sel, f"k{m}", (-80, -60, -40), rng_label):
                P(x)
            P(f"{m}-min K vs D (K - D; below 0 = K under D, momentum still down):")
            for x in bucket(sel, f"gap{m}", (-10, -3, 0), rng_label):
                P(x)
            P(f"{m}-min K direction since the last candle:")
            P(line("falling (K going down)", [r for r in sel if r[f"slope{m}"] < 0]))
            P(line("rising (K turning up)", [r for r in sel if r[f"slope{m}"] >= 0]))
        P("\nHow many of the 4 timeframes still falling:")
        for n in range(5):
            s = [r for r in sel if r["falling"] == n]
            if s:
                P(line(f"{n} of 4 falling", s))
        P("\nBest single SMI filter on this day (look for ones that also make sense):")
        for x in best_rules(sel, max(5, len(sel) // 5)):
            P(x)
    P("\nCAUTION: one day is a small sample. Run this on several days before changing the scan.")
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0]))
    w.writeheader()
    w.writerows(rows)
    path = report_path(base, day)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("\n".join(report) + "\n\n" + "=" * 64 + "\nEVERY SIGNAL (CSV)\n" + buf.getvalue())
    print("\n" + report[2].strip() if len(report) > 2 else "")
    print("\nDONE. Report saved. Get it on your phone: Dashboard > Simulator tab > 'Download SMI study'.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
