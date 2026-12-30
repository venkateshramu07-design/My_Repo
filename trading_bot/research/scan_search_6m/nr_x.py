"""No-repaint backtest of the X_SHORT (short) and X_LONG_F (long) Chartink scans, versions traded from 31 Dec 2026.

Every indicator uses FINISHED 1-hour, 30-min and 15-min candles only (Chartink [-1] instead of [0]). Formulas follow
trading_bot/scan_rebuild.py, which matched Chartink's live X_SHORT alerts best (18/21 Dec):
  SMI %K(10,3,3) = 100 * EMA3(EMA3(C - mid10)) / (0.5 * EMA3(EMA3(HH10 - LL10))), %D(10,3,3,10) = EMA10(%K);
  ADX / DI(14) Wilder; Supertrend(7,3) with Wilder ATR; Aroon(25) over 26 candles, latest candle on ties.
Bot rules replayed on 5-min alerts as in nr_xx.py (confirm 2, exit after 1 missed, 1.5% stop, 3 open, no re-entry
after a loss, ₹5,000 daily loss limit, 09:15-15:00 entries, 15:15 square-off, ₹2.7 lakh a trade, ₹142 charges).
The short and long sides are run SEPARATELY, each with its own ₹5,000 limit (as the bot does with LONG_PAPER).
Run with H6=<folder with in/*.zip>:  python nr_x.py
Not modelled: Market Cap > 5000, Chartink's list order, real fills.
"""
import os, glob, zipfile, sys
import numpy as np, pandas as pd

HERE = os.environ.get('H6', '.')
CACHE = os.path.join(HERE, 'h6.npz')
if not os.path.exists(CACHE):
    parts = [pd.read_csv(zipfile.ZipFile(f).open('candles.csv'), dtype={'symbol': str})
             for f in sorted(glob.glob(os.path.join(HERE, 'in', '*.zip')))]
    df = pd.concat(parts).drop_duplicates(['symbol', 'bar_start_IST'])
    days = np.array(sorted(df.bar_start_IST.str[:10].unique())); syms = np.array(sorted(df.symbol.unique()))
    a = pd.Index(days).get_indexer(df.bar_start_IST.str[:10]); b = pd.Index(syms).get_indexer(df.symbol)
    t = df.bar_start_IST.str[11:16]; m = (t.str[:2].astype(int) * 60 + t.str[3:].astype(int) - 555) // 5
    X = np.full((5, len(days), 75, len(syms)), np.nan, np.float32)
    X[:, a, m.to_numpy(), b] = df[['open', 'high', 'low', 'close', 'volume_raw']].to_numpy(np.float32).T
    np.savez(CACHE, X=X, days=days, syms=syms)
z = np.load(CACHE); X = z['X'].astype(np.float64); DAYS = list(z['days']); SYMS = list(z['syms'])
O, H, L, C, V = X; ND, NT, NS = C.shape

# ---------- bigger candles from 5-min ones (aligned to 09:15), one continuous series per stock ----------
def agg(k):
    nb = -(-NT // k)
    o = np.full((ND, nb, NS), np.nan); h = o.copy(); l = o.copy(); c = o.copy()
    for j in range(nb):
        sl = slice(j * k, min(NT, (j + 1) * k))
        oo = O[:, sl]; cc = C[:, sl]
        first = np.argmax(np.isfinite(oo), axis=1); last = cc.shape[1] - 1 - np.argmax(np.isfinite(cc[:, ::-1]), axis=1)
        o[:, j] = np.take_along_axis(oo, first[:, None], 1)[:, 0]
        c[:, j] = np.take_along_axis(cc, last[:, None], 1)[:, 0]
        with np.errstate(all='ignore'):
            h[:, j] = np.nanmax(H[:, sl], axis=1); l[:, j] = np.nanmin(L[:, sl], axis=1)
    return [a.reshape(ND * nb, NS) for a in (o, h, l, c)], nb

def ffill(a):
    a = a.copy()
    for i in range(1, len(a)):
        m = ~np.isfinite(a[i]); a[i][m] = a[i - 1][m]
    return a

def roll(a, n, f):
    out = np.full_like(a, np.nan)
    for i in range(n - 1, len(a)):
        out[i] = f(a[i - n + 1:i + 1], axis=0)
    return out

def sma(a, n): return roll(a, n, np.mean)

def rma(a, n):           # Wilder smoothing
    out = np.full_like(a, np.nan); s = np.nanmean(a[:n], axis=0); out[n - 1] = s
    for i in range(n, len(a)):
        s = s + (a[i] - s) / n; out[i] = s
    return out

def ema(a, n):
    out = np.empty_like(a); s = a[0].copy(); k = 2 / (n + 1)
    for i in range(len(a)):
        s = np.where(np.isfinite(s), s + k * (a[i] - s), a[i]); out[i] = s
    return out

def indicators(k):
    (o, h, l, c), nb = agg(k)
    keep = np.isfinite(c).any(axis=1)          # drop empty slots (none expected)
    c = ffill(c); o = np.where(np.isfinite(o), o, c); h = np.where(np.isfinite(h), h, c); l = np.where(np.isfinite(l), l, c)
    hh14 = roll(h, 14, np.max); ll14 = roll(l, 14, np.min)
    with np.errstate(all='ignore'):
        fk = 100 * (c - ll14) / (hh14 - ll14)
    K = sma(fk, 3); D = sma(K, 3)                                   # Slow Stochastic %K(14,3), %D
    pc = np.vstack([c[:1], c[:-1]])
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    up = h - np.vstack([h[:1], h[:-1]]); dn = np.vstack([l[:1], l[:-1]]) - l
    pdm = np.where((up > dn) & (up > 0), up, 0.); mdm = np.where((dn > up) & (dn > 0), dn, 0.)
    atr = rma(tr, 14)
    with np.errstate(all='ignore'):
        dip = 100 * rma(pdm, 14) / atr; dim = 100 * rma(mdm, 14) / atr
        dx = 100 * abs(dip - dim) / (dip + dim)
    adx = rma(np.nan_to_num(dx), 14)
    conv = (roll(h, 9, np.max) + roll(l, 9, np.min)) / 2; base = (roll(h, 26, np.max) + roll(l, 26, np.min)) / 2
    sa = (conv + base) / 2; sb = (roll(h, 52, np.max) + roll(l, 52, np.min)) / 2
    sh = lambda a, n: np.vstack([np.full((n, NS), np.nan), a[:-n]])
    cloudA, cloudB = sh(sa, 26), sh(sb, 26)                        # the cloud drawn under the candle (shifted 26)
    with np.errstate(all='ignore'):
        wr = -100 * (hh14 - c) / (hh14 - ll14)                     # Williams %R(14): 0 to -100
    return dict(wr=wr, o=o, c=c, K=K, D=D, adx=adx, dip=dip, dim=dim, conv=conv, base=base, A=cloudA, B=cloudB,
                e9=ema(c, 9), e21=ema(c, 21), nb=nb)


from numpy.lib.stride_tricks import sliding_window_view as _sw

def _ema_s(a, n):
    k = 2 / (n + 1); out = np.empty_like(a); s = np.full(a.shape[1], np.nan)
    for i in range(len(a)):
        s = np.where(np.isfinite(s), s + k * (a[i] - s), a[i]); out[i] = s
    return out

def _rma_s(a, n):
    out = np.empty_like(a); s = np.full(a.shape[1], np.nan)
    for i in range(len(a)):
        s = np.where(np.isfinite(s), s + (a[i] - s) / n, a[i]); out[i] = s
    return out

def _aroon(x, low=True):
    """100 * (25 - candles since the lowest low / highest high in the last 26 candles) / 25; ties: latest."""
    out = np.full_like(x, np.nan)
    w = _sw(x, 26, axis=0)[:, :, ::-1]                     # (rows-25, stocks, 26), newest first
    since = (np.argmin(w, axis=2) if low else np.argmax(w, axis=2))
    out[25:] = 100.0 * (25 - since) / 25
    return out

def indicators(k):
    (o, h, l, c), nb = agg(k)
    c = ffill(c); o = np.where(np.isfinite(o), o, c); h = np.where(np.isfinite(h), h, c); l = np.where(np.isfinite(l), l, c)
    hh = roll(h, 10, np.max); ll = roll(l, 10, np.min)
    num = _ema_s(_ema_s(np.nan_to_num(c - (hh + ll) / 2), 3), 3)
    den = _ema_s(_ema_s(np.nan_to_num(hh - ll), 3), 3)
    with np.errstate(all='ignore'):
        K = np.where(den > 0, 100 * num / (0.5 * den), 0.)
    D = _ema_s(K, 10)
    pc = np.vstack([c[:1], c[:-1]])
    tr = np.maximum(h - l, np.maximum(abs(h - pc), abs(l - pc)))
    up = h - np.vstack([h[:1], h[:-1]]); dn = np.vstack([l[:1], l[:-1]]) - l
    pdm = np.where((up > dn) & (up > 0), up, 0.); mdm = np.where((dn > up) & (dn > 0), dn, 0.)
    rtr = _rma_s(tr, 14)
    with np.errstate(all='ignore'):
        dip = np.where(rtr > 0, 100 * _rma_s(pdm, 14) / rtr, 0.); dim = np.where(rtr > 0, 100 * _rma_s(mdm, 14) / rtr, 0.)
        dx = np.where(dip + dim > 0, 100 * abs(dip - dim) / (dip + dim), 0.)
    adx = _rma_s(dx, 14)
    adx_prev = np.vstack([np.full((1, NS), np.nan), adx[:-1]])
    atr = _rma_s(tr, 7); mid = (h + l) / 2; bu, bl = mid + 3 * atr, mid - 3 * atr
    st = np.empty_like(c); fu, fl, down = bu[0].copy(), bl[0].copy(), c[0] < mid[0]
    st[0] = np.where(down, fu, fl)
    for i in range(1, len(c)):
        fu = np.where((bu[i] < fu) | (pc[i] > fu), bu[i], fu)
        fl = np.where((bl[i] > fl) | (pc[i] < fl), bl[i], fl)
        down = np.where(down, c[i] <= fu, c[i] < fl)
        st[i] = np.where(down, fu, fl)
    flat = hh == ll
    return dict(c=c, K=K, D=D, adx=adx, adxp=adx_prev, dip=dip, dim=dim, st=st, flat=flat,
                ad=_aroon(l, True), au=_aroon(h, False), nb=nb)

print('building indicators (1h, 30m, 15m)...', flush=True)
TF = {12: indicators(12), 6: indicators(6), 3: indicators(3)}
EPS = 0.01

def last_done(I, k, d, t):
    return d * I['nb'] + (t + 1) // k - 1

def scan_ok(side, d, t, smi=40, aroon_hi=95, aroon_lo=15):
    ok = np.ones(NS, bool)
    with np.errstate(all='ignore'):
        for k, I in TF.items():
            j = last_done(I, k, d, t)
            v = lambda n: I[n][j]
            ok &= ~v('flat') & (v('adx') > v('adxp')) & (v('adx') > 30)
            if side < 0:
                ok &= (v('K') < -smi) & (v('D') < -smi) & (v('D') - v('K') > EPS) & (v('dim') > 30)
                ok &= (v('c') < v('st')) & (v('ad') > aroon_hi)
                if k == 3: ok &= v('au') < aroon_lo
            else:
                ok &= (v('K') > smi) & (v('D') > smi) & (v('K') - v('D') > EPS) & (v('dip') > 30)
                ok &= (v('c') > v('st')) & (v('au') > aroon_hi)
                if k == 3: ok &= v('ad') < aroon_lo
    return ok

# prior day close for the price filter, and % change for the list order
dayclose = np.full((ND, NS), np.nan)
for d in range(ND):
    cc = C[d]; idx = cc.shape[0] - 1 - np.argmax(np.isfinite(cc[::-1]), axis=0)
    dayclose[d] = cc[idx, np.arange(NS)]
prevc = np.vstack([np.full((1, NS), np.nan), dayclose[:-1]])
okp = (prevc > 100) & (prevc < 2000)

SIGS = {}
def signals(side, **kw):
    key = (side, tuple(sorted(kw.items())))
    if key not in SIGS:
        s = np.zeros((ND, NT, NS), bool)
        for d in range(WARM, ND):
            for t in range(NT):
                s[d, t] = scan_ok(side, d, t, **kw) & okp[d] & np.isfinite(C[d, t])
        SIGS[key] = s
    return SIGS[key]

MARGIN, LEV, CHG = 54073.74, 5, 142.0
SIZE = MARGIN * LEV
LAST_ALERT = (15 * 60 - 555) // 5 - 1    # 5-min candle finishing at 15:00 -> slot 56
SQ = (15 * 60 + 15 - 555) // 5           # 15:15 -> slot 72 open

def px(d, nxt, t, i):
    """Exit price: the next candle's open, else the last finite close at or before candle t (never NaN, review S-7)."""
    if nxt < NT and np.isfinite(O[d, nxt, i]): return O[d, nxt, i]
    cc = C[d, :t + 1, i][np.isfinite(C[d, :t + 1, i])]
    return cc[-1] if len(cc) else np.nan

BR = None
def breadth():
    """Median % move of all stocks since the day's open, at the close of each 5-min candle (market proxy)."""
    global BR
    if BR is None:
        with np.errstate(all='ignore'):
            BR = np.nanmedian((C / O[:, :1, :] - 1) * 100, axis=2)
    return BR

def run(confirm=2, missed=1, stop=0.015, loss_limit=5000, sides=(-1, 1), start=0, last=None, mkt=None,
        d0=None, d1=None, **kw):
    """start / last: first and last 5-min candle whose alert may enter (0 = 09:15 candle; default last = 15:00).
    mkt: skip entries once the market (breadth) has already moved more than this % your way today.
    d0 / d1: only days d0 <= day < d1 (YYYY-MM-DD)."""
    sig = {sd: signals(sd, **kw) for sd in sides}
    out = []                                  # (day, side, sym, entry_slot, exit_slot, net, reason)
    br = breadth() if mkt is not None else None
    lastA = LAST_ALERT if last is None else last
    for d in range(WARM, ND):
        if (d0 and DAYS[d] < d0) or (d1 and DAYS[d] >= d1): continue
        chg = (C[d] - prevc[d]) / prevc[d]
        streak = {sd: np.zeros(NS, int) for sd in sides}; miss = {sd: {} for sd in sides}
        open_ = {sd: {} for sd in sides}; lost = {sd: set() for sd in sides}; realized = 0.; halted = False
        for t in range(NT - 1):
            nxt = t + 1
            # stops and loss limit inside candle t (positions entered at an earlier open)
            for sd in sides:
                for i, p in list(open_[sd].items()):
                    if p['a'] > t: continue
                    lvl = p['e'] * (1 - sd * stop)
                    hit = (L[d, t, i] <= lvl) if sd > 0 else (H[d, t, i] >= lvl)
                    if stop and hit:
                        net = sd * (lvl - p['e']) * p['q'] - CHG; realized += net
                        out.append((d, sd, i, p['a'], t, net, 'stop')); lost[sd].add(i); del open_[sd][i]
            mtm = realized + sum(sd * (C[d, t, i] - p['e']) * p['q'] - CHG for sd in sides for i, p in open_[sd].items()
                                 if p['a'] <= t and np.isfinite(C[d, t, i]))
            if loss_limit and not halted and mtm <= -loss_limit:
                for sd in sides:
                    for i, p in list(open_[sd].items()):
                        x = (px(d, t + 1, t, i) if np.isfinite(C[d, t, i]) else px(d, t + 1, t, i)) if p['a'] <= t else p['e']
                        net = sd * (x - p['e']) * p['q'] - CHG; realized += net
                        out.append((d, sd, i, p['a'], t, net, 'loss limit')); lost[sd].add(i)
                    open_[sd] = {}
                halted = True
            if nxt >= SQ:   # 15:15 square-off at the open of slot 72
                for sd in sides:
                    for i, p in list(open_[sd].items()):
                        x = px(d, SQ, SQ - 1, i)
                        net = sd * (x - p['e']) * p['q'] - CHG; realized += net
                        out.append((d, sd, i, p['a'], SQ, net, '15:15'))
                    open_[sd] = {}
                break
            # the alert at the end of candle t
            for sd in sides:
                cur = sig[sd][d, t]
                streak[sd] = np.where(cur, streak[sd] + 1, 0)
                for i, p in list(open_[sd].items()):
                    if p['a'] > t + 1: continue
                    if cur[i]: p['m'] = 0; continue
                    p['m'] += 1
                    if p['m'] >= missed:
                        x = px(d, nxt, t, i)
                        net = sd * (x - p['e']) * p['q'] - CHG; realized += net
                        out.append((d, sd, i, p['a'], nxt, net, 'missed')); del open_[sd][i]
                        if net <= 0: lost[sd].add(i)
                if halted or t > lastA or t + 1 < start: continue
                if br is not None and sd * br[d, t] > mkt: continue
                ready = np.flatnonzero(streak[sd] >= confirm)
                ready = [i for i in ready if i not in open_[sd] and i not in lost[sd] and np.isfinite(O[d, nxt, i])]
                ready.sort(key=lambda i: -sd * chg[t, i])        # list order: biggest move your way first
                for i in ready:
                    if len(open_[sd]) >= 3: break
                    e = O[d, nxt, i]; q = int(SIZE // e)
                    if q < 1: continue
                    open_[sd][i] = dict(e=e, q=q, a=nxt, m=0)
    return pd.DataFrame(out, columns=['d', 'side', 'i', 'a', 'x', 'net', 'why'])

def hm(s): m = 555 + 5 * s; return f'{m // 60:02d}:{m % 60:02d}'

def report(name, r):
    r = r.copy(); r['day'] = [DAYS[d] for d in r.d]; r['month'] = r.day.str[:7]
    print(f'\n=== {name}: {len(r)} trades, net ₹{r.net.sum():,.0f}, won {100 * (r.net > 0).mean():.0f}%')
    for sd, nm in ((-1, 'SHORT'), (1, 'LONG')):
        x = r[r.side == sd]
        if not len(x): continue
        best3 = x.net.nlargest(3).sum()
        print(f'  {nm}: {len(x)} trades, net ₹{x.net.sum():,.0f}, won {100 * (x.net > 0).mean():.0f}%, '
              f'avg ₹{x.net.mean():,.0f}, without best 3 ₹{x.net.sum() - best3:,.0f}')
        print('    by month:', ', '.join(f'{k} ₹{v:,.0f}' for k, v in x.groupby('month').net.sum().items()))
        print('    exits:', ', '.join(f'{k} {len(g)} (₹{g.net.sum():,.0f})' for k, g in x.groupby('why')))
    dd = r.groupby('day').net.sum()
    print(f'  days: {len(dd)} with trades, {(dd > 0).sum()} up, {(dd < 0).sum()} down, worst ₹{dd.min():,.0f}, best ₹{dd.max():,.0f}')
    h = len(DAYS[WARM:]) // 2; first = set(DAYS[WARM:WARM + h])
    print(f'  first half ₹{r[r.day.isin(first)].net.sum():,.0f}, second half ₹{r[~r.day.isin(first)].net.sum():,.0f}')
    return r


WARM = 10   # 1-hour indicators need ~10 days to settle (7 candles a day)

if __name__ == '__main__':
    print(f'{ND} days {DAYS[0]}..{DAYS[-1]}, {NS} stocks; trading days used: {DAYS[WARM]}..{DAYS[-1]}')
    res = {}
    for sd, nm in ((-1, 'X_SHORT'), (1, 'X_LONG_F')):
        res[nm] = report(f'{nm}: your rules (confirm 2, exit after 1 missed, 1.5% stop, loss limit ₹5,000)', run(sides=(sd,)))
        report(f'{nm}: exit after 3 missed', run(sides=(sd,), missed=3))
        report(f'{nm}: no daily loss limit', run(sides=(sd,), loss_limit=0))
        CHG = 142.0 + 2 * 0.0005 * SIZE
        report(f'{nm}: your rules + slippage 5 bps a side (₹{CHG:,.0f} a trade)', run(sides=(sd,)))
        CHG = 142.0
    out = os.path.join(HERE, 'nr_x_trades.csv')
    t = pd.concat(res.values()); t['sym'] = [SYMS[i] for i in t.i]; t['entry'] = t.a.map(hm); t['exit'] = t.x.map(hm)
    t[['day', 'side', 'sym', 'entry', 'exit', 'net', 'why']].to_csv(out, index=False); print('trades ->', out)
