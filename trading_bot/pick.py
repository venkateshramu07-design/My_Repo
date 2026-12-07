"""Pick score: which of several signals in one alert to take first, when there are more signals than free slots.

A different angle from the quality score (which asks "is the market set up for this signal?"). This asks
"HOW is the stock moving right now?":

  1. clean move (70%)  Over the last hour of 5-minute candles, how much of the stock's travel went YOUR way.
                       Efficiency = net move / total distance travelled. 1.0 = it moved in a straight line your
                       way; 0 = it went nowhere (chop); negative = it moved against you. A clean, one-way move
                       is more likely to keep going than a choppy one of the same size.
  2. beating Nifty (30%) In the last 30 minutes, did the stock move your way MORE than Nifty did?
                       (shorts: weaker than the market; longs: stronger). Capped at 1 percentage point.

pick = 70 x efficiency + 30 x (relative move, capped to -1..+1), so -100 to +100. Higher = take it first.
It only ORDERS the signals; it never skips one.
"""
from datetime import timedelta


def _call(fn, *args):
    try:
        return fn(*args)
    except Exception:
        return None


def score(engine, symbol, side, now):
    """dict(pick, clean, vs_nifty, text) or None when there are no 5-minute candles for the stock."""
    b = engine.broker
    if not hasattr(b, "candles"):
        return None
    rows = _call(b.candles, symbol, now, 5)
    if not rows:
        return None
    hour = [c for c in rows if c[0] >= now - timedelta(minutes=65)][-12:]
    if len(hour) < 3 or not hour[0][1]:
        return None
    d = -1 if side == "SELL" else 1
    first = hour[0][1]
    closes = [first] + [c[4] for c in hour]
    net = d * (closes[-1] - first)
    path = sum(abs(closes[i] - closes[i - 1]) for i in range(1, len(closes)))
    clean = net / path if path else 0.0
    last30 = hour[-6:]
    move30 = (last30[-1][4] / last30[0][1] - 1) * 100 if last30[0][1] else None
    n30 = _call(b.index_change, 30, now) if hasattr(b, "index_change") else None
    rel = d * (move30 - n30) if move30 is not None and n30 is not None else None
    pick = 70 * clean + 30 * max(-1.0, min(1.0, rel if rel is not None else 0.0))
    text = f"{pick:+.0f} (clean {clean:+.2f}" + (f", vs Nifty {rel:+.2f}%" if rel is not None else "") + ")"
    return dict(pick=round(pick, 1), clean=round(clean, 2), vs_nifty=None if rel is None else round(rel, 2), text=text)
