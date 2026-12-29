"""No-repaint backtest of the XX_S (short) and XX_L (long) Chartink scans, 29 Dec 2026 versions.

Every indicator uses FINISHED 15-min and 30-min candles only (Chartink [-1] instead of [0]), so a signal can't
appear and vanish inside a candle. The bot's rules are then replayed on 5-minute alerts:
  confirm = stock in N alerts in a row, then entry at the next 5-min candle's open;
  exit when missing from M alerts in a row (next open), 1.5% stop-loss, 15:15 square-off;
  3 open per side, no re-entry after a loss, daily loss limit across both sides, entries 09:15-15:00.
Run with H6=<folder with in/*.zip>:  python nr_xx.py
Not modelled: Market Cap > 5000 (the 600-stock list is used as is), Chartink's own list order (here: biggest % move
first), real fills (entry/exit at candle open, stop at the stop price).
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

print('building indicators...', flush=True)
I15, I30 = indicators(3), indicators(6)

def last_done(I, k, d, t):
    """Index of the last FINISHED k-min candle when the 5-min candle t of day d has just finished."""
    return d * I['nb'] + (t + 1) // k - 1      # may be the previous day's last candle at the open

def scan_ok(side, d, t, cloud=True, ema_rows=True, wr=None):
    a = last_done(I15, 3, d, t); b = last_done(I30, 6, d, t)
    with np.errstate(all='ignore'):
        if side < 0:
            ok = (I30['D'][b] > I30['K'][b]) & (I15['D'][a] > I15['K'][a])
            ok &= (I30['adx'][b] > 30) & (I30['dim'][b] > 30) & (I15['adx'][a] > 30) & (I15['dim'][a] > 30)
            ok &= (I30['conv'][b] < I30['base'][b]) & (I15['conv'][a] < I15['base'][a])
            if wr is not None:      # 30 Dec XX_S: Williams %R rows instead of Ichimoku
                ok = (I30['D'][b] > I30['K'][b]) & (I15['D'][a] > I15['K'][a])
                ok &= (I30['adx'][b] > 30) & (I30['dim'][b] > 30) & (I15['adx'][a] > 30) & (I15['dim'][a] > 30)
                ok &= (I30['wr'][b] < wr) & (I15['wr'][a] < wr)
            elif cloud:
                ok &= (I30['o'][b] < I30['A'][b]) & (I30['o'][b] < I30['B'][b])
                ok &= (I15['o'][a] < I15['A'][a]) & (I15['o'][a] < I15['B'][a])
        else:
            ok = (I30['K'][b] > I30['D'][b]) & (I15['K'][a] > I15['D'][a])
            ok &= (I30['adx'][b] > 30) & (I30['dip'][b] > 30) & (I15['adx'][a] > 30) & (I15['dip'][a] > 30)
            if ema_rows:
                ok &= (I15['o'][a] > I15['e9'][a]) & (I15['o'][a] > I15['e21'][a])
    return ok

# prior day close for the price filter, and % change for the list order
dayclose = np.full((ND, NS), np.nan)
for d in range(ND):
    cc = C[d]; idx = cc.shape[0] - 1 - np.argmax(np.isfinite(cc[::-1]), axis=0)
    dayclose[d] = cc[idx, np.arange(NS)]
prevc = np.vstack([np.full((1, NS), np.nan), dayclose[:-1]])
okp = (prevc > 100) & (prevc < 2000)

WARM = 6   # days used only to warm up the indicators (52 x 30-min candles = 4 days)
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

def run(confirm=2, missed=1, stop=0.015, loss_limit=5000, sides=(-1, 1), **kw):
    sig = {sd: signals(sd, **kw) for sd in sides}
    out = []                                  # (day, side, sym, entry_slot, exit_slot, net, reason)
    for d in range(WARM, ND):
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
                        x = C[d, t, i] if p['a'] <= t else p['e']
                        net = sd * (x - p['e']) * p['q'] - CHG; realized += net
                        out.append((d, sd, i, p['a'], t, net, 'loss limit')); lost[sd].add(i)
                    open_[sd] = {}
                halted = True
            if nxt >= SQ:   # 15:15 square-off at the open of slot 72
                for sd in sides:
                    for i, p in list(open_[sd].items()):
                        x = O[d, SQ, i] if np.isfinite(O[d, SQ, i]) else C[d, SQ - 1, i]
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
                        x = O[d, nxt, i] if np.isfinite(O[d, nxt, i]) else C[d, t, i]
                        net = sd * (x - p['e']) * p['q'] - CHG; realized += net
                        out.append((d, sd, i, p['a'], nxt, net, 'missed')); del open_[sd][i]
                        if net <= 0: lost[sd].add(i)
                if halted or t > LAST_ALERT: continue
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

if __name__ == '__main__':
    print(f'{ND} days {DAYS[0]}..{DAYS[-1]}, {NS} stocks; trading days used: {DAYS[WARM]}..{DAYS[-1]}')
    res = {}
    res['now'] = report('Your current rules (confirm 2, exit after 1 missed, loss limit ₹5,000)', run())
    res['m3'] = report('Same, exit after 3 missed', run(missed=3))
    res['noll'] = report('Same as current, no daily loss limit', run(loss_limit=0))
    res['bare'] = report('Scans without the cloud / EMA rows (current bot rules)', run(cloud=False, ema_rows=False))
    out = os.path.join(HERE, 'nr_xx_trades.csv')
    t = res['now'].copy(); t['sym'] = [SYMS[i] for i in t.i]; t['entry'] = t.a.map(hm); t['exit'] = t.x.map(hm)
    t[['day', 'side', 'sym', 'entry', 'exit', 'net', 'why']].to_csv(out, index=False); print('trades ->', out)
