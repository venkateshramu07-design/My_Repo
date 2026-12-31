"""Runs the six pre-registered hypotheses of PROTOCOL.md. Run with H6=<folder with h6.npz>:  python search.py
Development numbers print first; the holdout is printed after them in the same run (parameters are fixed in advance)."""
import os, sys
import numpy as np, pandas as pd

HERE = os.environ.get('H6', '.')
z = np.load(os.path.join(HERE, 'h6.npz')); X = z['X'].astype(np.float64); DAYS = [str(d) for d in z['days']]
SYMS = [str(s) for s in z['syms']]
O, H, L, C, V = X; ND, NT, NS = C.shape
SIZE, CHG, SQ, WARM = 54073.74 * 5, 142.0, 72, 10
DEV, HOLD, END = '2026-07-09', '2026-10-01', '2026-12-25'

dayclose = np.full((ND, NS), np.nan)
for d in range(ND):
    idx = NT - 1 - np.argmax(np.isfinite(C[d][::-1]), axis=0); dayclose[d] = C[d][idx, np.arange(NS)]
prevc = np.vstack([np.full((1, NS), np.nan), dayclose[:-1]])
okp = (prevc > 100) & (prevc < 2000)
with np.errstate(all='ignore'):
    MKT = np.nanmedian(C / O[:, :1, :] - 1, axis=2) * 100            # market since open, % (day, slot)
    tp = (H + L + C) / 3; vv = np.nan_to_num(V)
    VWAP = np.cumsum(np.nan_to_num(tp) * vv, axis=1) / np.cumsum(vv, axis=1)
    HI = np.fmax.accumulate(np.where(np.isfinite(H), H, -np.inf), axis=1)
    LO = np.fmin.accumulate(np.where(np.isfinite(L), L, np.inf), axis=1)
    dret = dayclose / prevc - 1; mret = np.nanmedian(dret, axis=1)
BETA = np.full((ND, NS), np.nan)
for d in range(21, ND):
    r = dret[d - 20:d]; m = mret[d - 20:d][:, None]
    with np.errstate(all='ignore'):
        mm = m - np.nanmean(m); rr = r - np.nanmean(r, axis=0)
        BETA[d] = np.nansum(rr * mm, axis=0) / np.nansum(mm * mm)

def trade(d, i, side, es, lvl):
    """Enter at the open of slot es, stop at lvl (inside-candle, gap-aware), else exit at the 15:15 open."""
    e = O[d, es, i]
    if not np.isfinite(e) or e <= 0: return None
    q = int(SIZE // e)
    if q < 1: return None
    x, why = None, '15:15'
    for t in range(es, SQ):
        if not np.isfinite(L[d, t, i]): continue
        if side > 0 and L[d, t, i] <= lvl: x = min(lvl, O[d, t, i]) if np.isfinite(O[d, t, i]) else lvl; why = 'stop'; break
        if side < 0 and H[d, t, i] >= lvl: x = max(lvl, O[d, t, i]) if np.isfinite(O[d, t, i]) else lvl; why = 'stop'; break
    if x is None:
        x = O[d, SQ, i] if np.isfinite(O[d, SQ, i]) else C[d, :SQ, i][np.isfinite(C[d, :SQ, i])][-1]
    return dict(day=DAYS[d], sym=SYMS[i], side=side, entry=e, exit=x, qty=q, gross=side * (x - e) * q, why=why)

def pick(d, side, es, cands, stop_pct=None, lvls=None):
    out = []
    for k, i in enumerate(cands[:3]):
        e = O[d, es, i]
        if not np.isfinite(e): continue
        lvl = lvls[k] if lvls is not None else e * (1 - side * stop_pct)
        t = trade(d, i, side, es, lvl)
        if t: out.append(t)
    return out

def ranked(mask, score):
    idx = np.flatnonzero(mask & np.isfinite(score)); return list(idx[np.argsort(-score[idx])])

def h2():
    out = []
    for d in range(WARM, ND):
        t, m = 11, MKT[d, 11]
        mv = (C[d, t] / O[d, 0] - 1) * 100
        if m >= 0.40:
            ok = okp[d] & (C[d, t] > VWAP[d, t]) & (C[d, t] >= HI[d, t] * 0.985)
            out += pick(d, 1, 12, ranked(ok, mv), 0.015)
        elif m <= -0.40:
            ok = okp[d] & (C[d, t] < VWAP[d, t]) & (C[d, t] <= LO[d, t] * 1.015)
            out += pick(d, -1, 12, ranked(ok, -mv), 0.015)
    return out

def h3():
    out = []
    for d in range(WARM, ND):
        t = 56; m = MKT[d, t]; ch = (C[d, t] / prevc[d] - 1) * 100
        if m > -0.25: out += pick(d, 1, 57, ranked(okp[d] & (ch <= -4), -ch), 0.015)
        if m < 0.25: out += pick(d, -1, 57, ranked(okp[d] & (ch >= 4), ch), 0.015)
    return out

def h4():
    out = []
    for d in range(WARM, ND):
        g = (O[d, 0] / prevc[d] - 1) * 100
        with np.errstate(all='ignore'):
            hi = np.nanmax(H[d, :6], axis=0); lo = np.nanmin(L[d, :6], axis=0); c = C[d, 5]; mid = (hi + lo) / 2
        for side in (1, -1):
            ok = okp[d] & (side * g >= 1.5) & (side * (c - mid) > 0)
            c3 = ranked(ok, side * g)[:3]
            lv = []
            for i in c3:
                e = O[d, 6, i]; cap = e * (1 - side * 0.02)
                lv.append(max(lo[i], cap) if side > 0 else min(hi[i], cap))
            out += pick(d, side, 6, c3, lvls=lv)
    return out

def h5():
    out = []
    for d in range(WARM, ND):
        with np.errstate(all='ignore'):
            hi15 = np.nanmax(H[d, :3], axis=0); lo15 = np.nanmin(L[d, :3], axis=0)
            hi30 = np.nanmax(H[d, :15], axis=0); lo30 = np.nanmin(L[d, :15], axis=0)
        up = (hi15 / prevc[d] - 1) * 100; dn = (1 - lo15 / prevc[d]) * 100
        sh = okp[d] & (hi15 >= hi30) & (up >= 1) & (C[d, 14] < O[d, 0])
        lg = okp[d] & (lo15 <= lo30) & (dn >= 1) & (C[d, 14] > O[d, 0])
        out += pick(d, -1, 15, ranked(sh, up), 0.015) + pick(d, 1, 15, ranked(lg, dn), 0.015)
    return out

def h6():
    out = []
    for d in range(WARM, ND):
        t = 65; m = MKT[d, t]
        if m >= 0.5: out += pick(d, 1, 66, ranked(okp[d] & (C[d, t] > VWAP[d, t]), BETA[d]), 0.01)
        elif m <= -0.5: out += pick(d, -1, 66, ranked(okp[d] & (C[d, t] < VWAP[d, t]), BETA[d]), 0.01)
    return out

def h1():
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'scan_search_6m', 'nr_x.py')).read()
    g = {'__name__': 'nr_x_lib'}; exec(src.split("if __name__ == '__main__':")[0], g)
    out = []
    for sd in (-1, 1):
        r = g['run'](sides=(sd,), missed=10 ** 6, loss_limit=0)
        for _, x in r.iterrows():
            d, i, a, xx = int(x.d), int(x.i), int(x.a), int(x.x)
            e = O[d, a, i]; q = int(SIZE // e); gross = x.net + CHG          # nr_x net already has ₹142 off
            xp = e + gross / (sd * q)
            out.append(dict(day=DAYS[d], sym=SYMS[i], side=sd, entry=e, exit=xp, qty=q, gross=gross, why=x.why))
    return out

def score(tr, bp):
    t = pd.DataFrame(tr)
    if not len(t): return t
    t['net'] = t.gross - CHG - bp / 1e4 * (t.entry + t.exit) * t.qty
    return t

def line(t, lab):
    if not len(t): return f'{lab}: 0 trades'
    ex3 = t.net.sum() - t.net.nlargest(3).sum()
    s = ' / '.join(f"{'long' if sd > 0 else 'short'} {len(g)} ₹{g.net.sum():,.0f}" for sd, g in t.groupby('side'))
    return (f'{lab}: {len(t)} trades, net ₹{t.net.sum():,.0f}, won {100 * (t.net > 0).mean():.0f}%, '
            f'without best 3 ₹{ex3:,.0f}  [{s}]')

if __name__ == '__main__':
    HYP = dict(H1=h1, H2=h2, H3=h3, H4=h4, H5=h5, H6=h6)
    trades, rows = {}, []
    for k, f in HYP.items():
        trades[k] = pd.DataFrame(f()); print(k, 'built', len(trades[k]), flush=True)
    print('\n===== DEVELOPMENT (Jul 9 – Sep 30), 5 bp per side =====')
    for k, t in trades.items():
        print(line(score(t[(t.day >= DEV) & (t.day < HOLD)].to_dict('records'), 5), k))
    print('\n===== HOLDOUT (Oct 1 – Dec 24), run once =====')
    for k, t in trades.items():
        dv = score(t[(t.day >= DEV) & (t.day < HOLD)].to_dict('records'), 5)
        ho = score(t[(t.day >= HOLD) & (t.day < END)].to_dict('records'), 5)
        h10 = score(t[(t.day >= HOLD) & (t.day < END)].to_dict('records'), 10)
        print(line(ho, k + ' 5bp'), '|', f'10bp ₹{h10.net.sum():,.0f}' if len(h10) else '')
        g = [len(dv) >= 20 and dv.net.sum() > 0, len(ho) >= 20 and ho.net.sum() > 0,
             len(ho) and ho.net.sum() - ho.net.nlargest(3).sum() > 0, len(h10) and h10.net.sum() > 0]
        rows.append(dict(hyp=k, dev_trades=len(dv), dev_net=round(dv.net.sum()) if len(dv) else 0,
                         hold_trades=len(ho), hold_net=round(ho.net.sum()) if len(ho) else 0,
                         hold_net_10bp=round(h10.net.sum()) if len(h10) else 0,
                         gates=''.join('P' if x else 'F' for x in g), verdict='CANDIDATE' if all(g) else 'FAILED'))
        allt = score(t.to_dict('records'), 5); allt['hyp'] = k; trades[k] = allt
    res = pd.DataFrame(rows); print('\n' + res.to_string(index=False))
    out = os.path.dirname(os.path.abspath(__file__))
    res.to_csv(os.path.join(out, 'results.csv'), index=False)
    pd.concat(trades.values()).to_csv(os.path.join(out, 'trades.csv'), index=False)
