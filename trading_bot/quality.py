"""Quality score (0-6) of a fresh signal, from what the market looks like at the moment the bot would enter.

SHORT side (study of 1,840 short-scan signals, 6 Oct - 2 Dec): signals scoring 5-6 became real trend legs
38-52% of the time and averaged +Rs300-400 a trade; 0-2 lost about Rs60 a trade.
  1. time      entry inside your short trade window (was 10:00-12:00 in the study)
  2. market    Nifty not already down more than 0.75% today
  3. push      the stock fell 0.3% or more in the 30 minutes up to the signal
  4. candle    the signal candle's range (high-low) is 0.4% or more
  5. first     it's the stock's first run of the day in this scan (the alerts in a row leading to the entry
               count as one run)
  6. room      the stock isn't already down more than 4% today

LONG side (study of 444 buys at the 3rd alert in a row, same period): buys scoring 5-6 averaged +Rs140 a trade and
died at the very next alert 28% of the time; below 5 averaged -Rs46 and died 50% of the time.
  1. rising    the stock rose 0.2% or more in the 30 minutes up to the buy
  2. high      it's within 0.4% of the day's high
  3. volume    the signal candle's volume is at least 0.7x its normal 15-minute volume
  4. largecap  it's a large cap (marketcap.csv, from your Chartink exports)
  5. tailwind  Nifty rose 0.05% or more in the last 30 minutes
  6. nifty_up  Nifty isn't down today

A check whose data isn't available counts as passed and is shown as "?".
"""
import csv
import json
from datetime import datetime, time, timedelta
from pathlib import Path

SHORT_CHECKS = ("time", "market", "push", "candle", "first", "room")
LONG_CHECKS = ("rising", "high", "volume", "largecap", "tailwind", "nifty_up")
LABELS = {
    "time": "inside your trade window", "market": "Nifty not down >0.75%", "push": "fell 0.3%+ in 30 min",
    "candle": "signal candle 0.4%+", "first": "first signal today", "room": "not already down >4%",
    "rising": "rose 0.2%+ in 30 min", "high": "within 0.4% of day's high", "volume": "volume 0.7x+ normal",
    "largecap": "large cap", "tailwind": "Nifty rising last 30 min", "nifty_up": "Nifty not down today",
}
_CAPS = None


def market_cap(symbol):
    """'Largecap', 'Midcap' or None, from marketcap.csv (built from Chartink exports)."""
    global _CAPS
    if _CAPS is None:
        _CAPS = {}
        p = Path(__file__).with_name("marketcap.csv")
        if p.exists():
            for r in csv.DictReader(p.open()):
                _CAPS[r["symbol"].strip().upper()] = r["marketcap"].strip()
    return _CAPS.get(symbol.upper())


def _floor(t, m):
    return t.replace(minute=t.minute - t.minute % m, second=0, microsecond=0)


def candle_minutes(engine):
    """The scan's candle size: 5 for 5-minute alerts, else 15 (what the score was first built on)."""
    return 5 if getattr(engine.cfg, "alert_interval_minutes", 15) == 5 else 15


def _call(fn, *args):
    try:
        return fn(*args)
    except Exception:
        return None


def score(engine, symbol, book, alert_id, now, side="SELL"):
    """{'score': int, 'checks': {name: True/False/None}, 'text': '5/6 ✓✓✓✓✓✗', 'failed': [...], 'has_data': bool}"""
    b = engine.broker
    names = SHORT_CHECKS if side == "SELL" else LONG_CHECKS
    c = dict.fromkeys(names)
    m = candle_minutes(engine)
    if not hasattr(b, "candles"):
        raw = None
    elif m == 15:
        raw = _call(b.candles, symbol, now)
    else:
        raw = _call(b.candles, symbol, now, m)                      # [(start, o, h, l, c[, v])]
    nifty = _call(b.index_day_change) if hasattr(b, "index_day_change") else None
    has_data = raw is not None or nifty is not None
    candles = raw or []
    sig_start = _floor(now, m) - timedelta(minutes=m)          # the candle Chartink just scanned
    by_start = {k[0]: k for k in candles}
    # the move over the 30 minutes up to now: from the open of the candle 30 min back to the signal candle's close
    sig, before = by_start.get(sig_start), by_start.get(sig_start - timedelta(minutes=30 - m))
    move30 = (sig[4] / before[1] - 1) * 100 if (sig and before and before[1]) else None
    # a 5-minute candle moves less than a 15-minute one: the range bar scales with the square root of the time
    range_min = 0.4 if m == 15 else 0.25

    if side == "SELL":
        c["time"] = in_window(engine, book, now)
        if nifty is not None:
            c["market"] = nifty > -0.75
        if move30 is not None:
            c["push"] = move30 <= -0.3
        if sig and sig[1]:
            c["candle"] = (sig[2] - sig[3]) / sig[1] * 100 >= range_min
        c["first"] = _first_today(engine, symbol, book, alert_id, now)
        chg = _call(b.day_change_pct, symbol)
        if chg is not None:
            c["room"] = chg > -4
    else:
        if move30 is not None:
            c["rising"] = move30 >= 0.2
        if sig:
            day_high = max(k[2] for k in candles if k[0] <= sig_start)
            c["high"] = (sig[4] / day_high - 1) * 100 >= -0.4
        if sig and len(sig) > 5 and hasattr(b, "avg_volume"):
            normal = _call(b.avg_volume, symbol, now)        # normal 15-minute volume
            if normal and m != 15:
                normal = normal * m / 15
            if normal:
                c["volume"] = sig[5] / normal >= 0.7
        cap = market_cap(symbol)
        if cap:
            c["largecap"] = cap == "Largecap"
        n30 = _call(b.index_change, 30, now) if hasattr(b, "index_change") else None
        if n30 is not None:
            c["tailwind"] = n30 >= 0.05
        if nifty is not None:
            c["nifty_up"] = nifty >= 0

    n = sum(1 for v in c.values() if v is not False)
    marks = "".join("✓" if c[k] is True else "?" if c[k] is None else "✗" for k in names)
    return dict(score=n, checks=c, text=f"{n}/6 {marks}", failed=[("signal candle 0.25%+" if k == "candle" and m == 5 else LABELS[k]) for k in names if c[k] is False],
                has_data=has_data)


def in_window(engine, book, now):
    """The "time" check follows YOUR trade window for that side (it was 10:00-12:00 when the score was built)."""
    cfg = engine.cfg
    B = getattr(engine, "books", {}).get(book)
    start = (getattr(B, "start", None) or cfg.entry_start)
    end = (getattr(B, "end", None) or cfg.entry_end)
    return start <= now.time() < end


def _first_today(engine, symbol, book, alert_id, now):
    """True when this is the stock's first run of the day in this scan. The alerts in a row that led to this
    entry (the stock in each, no gap between them) are part of the same run, so they don't count against it."""
    try:
        today = now.date().isoformat()
        gap = timedelta(minutes=getattr(engine.cfg, "alert_interval_minutes", 15) + 1)
        streak, last = True, now
        for received_at, raw in (engine.store.alerts_before(alert_id, book, limit=200) if alert_id else []):
            if not received_at.startswith(today):
                break
            when = datetime.fromisoformat(received_at)
            has = symbol in {s for s, _ in engine.parse_alert(json.loads(raw))}
            if streak and has and last - when <= gap:
                last = when            # still the same run of alerts
                continue
            streak = False
            if has:
                return False
        return True
    except Exception:
        return None
