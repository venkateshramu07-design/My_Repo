"""Signal model: learns from past signals which kind of signal makes money, and scores new ones.

Every signal the scan sends is described by the same numbers (time of day, how many stocks were in the alert, how far
the stock has already moved, where it sits in today's range, VWAP, momentum, volume, Nifty ...). The model is a ridge
regression of each signal's net result (as if traded on its own, after charges, capped at ±₹3,000 so one huge day
doesn't decide everything) on those numbers.

It learns WITHIN each alert: when an alert offers several stocks, only the differences between them matter for which
one to take (time of day, Nifty, how crowded the alert is are the same for all of them). So every signal's result
and numbers are taken relative to the other signals that fired at the same moment, and the model learns which
differences made one stock beat the others. Its score is how many rupees a stock is expected to make more (or less)
than the alert's average.

The Simulator trains it walk-forward: each day is scored with a model trained only on the days BEFORE it, so its test
results are what it would have done live. At the end of a run the model trained on every day is saved for the live
bot (data/model.json).
"""
import json
import math
import os

# numbers that describe one signal at the moment it fires (engine.signal_features); "bias" is added by the model
FEATURES = ("t_open30", "t_morning", "t_midday", "t_after1330", "crowd", "list_pos", "fresh", "seen_today",
            "moved", "stretch", "rel_nifty", "nifty", "gap", "range_pos", "vwap_dist", "last_body", "mom3", "vol_ratio",
            "day_range")
MIN_SIGNALS = 150      # fewer finished signals than this: no model yet (the bot uses PICK_ORDER's fallback)
LONG_MIN_SIGNALS = 100 # the long trade model (LONG_MODEL_MIN) starts after this many long signals
CAP = 3000.0           # each signal's result is capped at ±₹3,000 for training
RIDGE = 50.0           # shrinks every weight towards 0: with few signals the model stays cautious


def _row(f):
    return [1.0] + [float(f.get(k) or 0.0) for k in FEATURES]


def _solve(a, b):
    """Gaussian elimination with partial pivoting: x with a x = b."""
    n = len(b)
    m = [list(a[i]) + [b[i]] for i in range(n)]
    for i in range(n):
        p = max(range(i, n), key=lambda r: abs(m[r][i]))
        m[i], m[p] = m[p], m[i]
        if abs(m[i][i]) < 1e-12:
            continue
        for r in range(n):
            if r != i and m[r][i]:
                k = m[r][i] / m[i][i]
                m[r] = [x - k * y for x, y in zip(m[r], m[i])]
    return [m[i][n] / m[i][i] if abs(m[i][i]) > 1e-12 else 0.0 for i in range(n)]


def within_alert(samples):
    """samples: [(features, net, alert key)]. Each alert with 2+ signals gives its signals' numbers and results
    relative to that alert's average (capped results); alerts with one signal teach nothing about choosing."""
    groups = {}
    for f, y, g in samples:
        if f and y is not None:
            groups.setdefault(g, []).append((f, max(-CAP, min(CAP, float(y)))))
    out = []
    for rows in groups.values():
        if len(rows) < 2:
            continue
        mf = {k: sum(float(f.get(k) or 0.0) for f, _ in rows) / len(rows) for k in FEATURES}
        my = sum(y for _, y in rows) / len(rows)
        out += [({k: float(f.get(k) or 0.0) - mf[k] for k in FEATURES}, y - my) for f, y in rows]
    return out


def fit(samples, ridge=RIDGE, min_signals=None):
    """samples: [(features dict, net rupees, alert key)] (learned within each alert), or [(features, net)] (learned
    across all signals). Returns a model dict, or None with too few samples."""
    samples = [s for s in samples if s[0] and s[1] is not None]
    within = bool(samples) and len(samples[0]) > 2
    if within:
        samples = within_alert(samples)
    else:
        samples = [(f, y) for f, y, *_ in samples]
    if len(samples) < (MIN_SIGNALS if min_signals is None else min_signals):
        return None
    x = [_row(f) for f, _ in samples]
    y = [max(-CAP, min(CAP, float(v))) for _, v in samples]
    k = len(x[0])
    mu = [0.0] + [sum(r[j] for r in x) / len(x) for j in range(1, k)]
    sd = [1.0] + [max(1e-9, math.sqrt(sum((r[j] - mu[j]) ** 2 for r in x) / len(x))) for j in range(1, k)]
    z = [[(r[j] - mu[j]) / sd[j] for j in range(k)] for r in x]
    a = [[sum(row[i] * row[j] for row in z) + (ridge if i == j and i else 0.0) for j in range(k)] for i in range(k)]
    b = [sum(row[i] * v for row, v in zip(z, y)) for i in range(k)]
    w = _solve(a, b)
    return dict(features=list(FEATURES), mu=mu, sd=sd, w=w, n=len(samples), within=within,
                avg=round(sum(y) / len(y), 2),
                weights={name: round(wj, 1) for name, wj in zip(("bias",) + FEATURES, w)})


def score(model, f):
    """Expected net rupees of a signal with these features (None without a model or features)."""
    if not model or not f:
        return None
    r = _row({k: f.get(k) for k in model.get("features", FEATURES)}) if model.get("features") == list(FEATURES) else \
        [1.0] + [float(f.get(k) or 0.0) for k in model["features"]]
    return sum(wj * (xj - mj) / sj for wj, xj, mj, sj in zip(model["w"], r, model["mu"], model["sd"]))


def save(model, path, **info):
    if not model:
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(dict(model, **info), fh)
    os.replace(tmp, path)


def load(path):
    try:
        with open(path) as fh:
            m = json.load(fh)
        return m if m.get("w") and m.get("features") else None
    except (OSError, ValueError):
        return None
