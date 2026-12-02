"""Quality score (0-6) of a fresh signal, from what the market looks like at the moment the alert arrives.

From the study of 1,840 short-scan signals (6 Oct - 2 Dec): signals passing 5-6 checks became real trend legs
(4+ alerts) 38-52% of the time and averaged +Rs300-400 per trade; signals passing 0-2 averaged about -Rs60.

Checks (for a short; mirrored for a long):
  1. time      entry between 10:00 and 12:00
  2. market    Nifty not already down more than 0.75% today
  3. push      the stock fell 0.3% or more in the 30 minutes up to the signal
  4. candle    the signal candle's range (high-low) is 0.4% or more
  5. first     it's the stock's first signal of the day in this scan
  6. room      the stock isn't already down more than 4% today
A check whose data isn't available counts as passed and is shown as "?".
"""
from datetime import datetime, time, timedelta

CHECKS = ("time", "market", "push", "candle", "first", "room")
LABELS = {"time": "10:00-12:00", "market": "Nifty not down >0.75%", "push": "fell 0.3%+ in 30 min",
          "candle": "signal candle 0.4%+", "first": "first signal today", "room": "not already down >4%"}


def _floor15(t):
    return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)


def score(engine, symbol, book, alert_id, now, side="SELL"):
    """{'score': int, 'checks': {name: True/False/None}, 'text': '5/6 ✓✓✓✓✓✗'}"""
    b = engine.broker
    sign = -1 if side == "SELL" else 1           # a short wants falling prices
    c = dict.fromkeys(CHECKS)
    c["time"] = time(10, 0) <= now.time() < time(12, 0)

    try:
        nifty = b.index_day_change()
    except Exception:
        nifty = None
    if nifty is not None:
        c["market"] = (nifty > -0.75) if side == "SELL" else (nifty < 0.75)

    try:
        raw = b.candles(symbol, now)                # [(start, open, high, low, close)], finished candles only
    except Exception:
        raw = None
    has_data = raw is not None or nifty is not None
    candles = raw or []
    sig_start = _floor15(now) - timedelta(minutes=15)   # the candle Chartink just scanned
    by_start = {k[0]: k for k in candles}
    sig = by_start.get(sig_start)
    before = by_start.get(sig_start - timedelta(minutes=15))
    if sig and before and before[1]:
        move = (sig[4] / before[1] - 1) * 100       # open 30 min ago -> close of the signal candle
        c["push"] = sign * move >= 0.3
    if sig and sig[1]:
        c["candle"] = (sig[2] - sig[3]) / sig[1] * 100 >= 0.4

    try:
        earlier = engine.store.alerts_before(alert_id, book, limit=60) if alert_id else []
        today = now.date().isoformat()
        seen = False
        for received_at, raw in earlier:
            if not received_at.startswith(today):
                break
            if symbol in {s for s, _ in engine.parse_alert(__import__("json").loads(raw))}:
                seen = True
                break
        c["first"] = not seen
    except Exception:
        c["first"] = None

    try:
        chg = b.day_change_pct(symbol)
    except Exception:
        chg = None
    if chg is not None:
        c["room"] = (chg > -4) if side == "SELL" else (chg < 4)

    n = sum(1 for v in c.values() if v is not False)
    marks = "".join("✓" if c[k] is True else "?" if c[k] is None else "✗" for k in CHECKS)
    failed = [LABELS[k] for k in CHECKS if c[k] is False]
    return dict(score=n, checks=c, text=f"{n}/6 {marks}", failed=failed, has_data=has_data)
