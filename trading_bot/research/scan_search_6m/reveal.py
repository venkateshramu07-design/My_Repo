import os
exec(open(os.environ.get('H6','.')+'/mom.py').read().split('times=')[0])
lab=lambda T:'%02d:%02d'%divmod(555+5*(T+1),60)
import pandas as pd
def ledger(T,K,side,mask,stop=0.0):
    out=[]
    for d in np.flatnonzero(mask):
        e=O[d,T+1]; x=exit_px[d].copy(); sc=rel[d,T]*side
        ok=okp[d]&np.isfinite(e)&np.isfinite(x)&np.isfinite(sc)&((Cf[d,T]>vwap[d,T]) if side>0 else (Cf[d,T]<vwap[d,T]))
        idx=np.flatnonzero(ok)
        for i in idx[np.argsort(-sc[idx])[:K]]:
            xx=x[i]
            if stop:
                lvl=e[i]*(1-stop) if side>0 else e[i]*(1+stop)
                seg=L[d,T+1:72,i] if side>0 else H[d,T+1:72,i]
                if (np.nanmin(seg)<=lvl if side>0 else np.nanmax(seg)>=lvl): xx=lvl
            out.append((days[d],syms[i],side,side*(xx-e[i])/e[i]))
    return pd.DataFrame(out,columns=['day','sym','side','gross'])
def show(lbl,df,cost=0.0013):
    df=df.assign(net=(df.gross-cost)*270000); dd=df.groupby('day').net.sum(); mm=df.groupby(df.day.str[:7]).net.sum()
    top=df.net.sort_values(ascending=False)
    print(f"{lbl:34} trades {len(df):3} ₹/trade {df.net.mean():+5.0f} total ₹{df.net.sum():+9,.0f} win {np.mean(df.net>0):.0%} "
          f"days +{(dd>0).sum()}/{len(dd)} worst day ₹{dd.min():+,.0f} w/o best3 ₹{top.iloc[3:].sum():+,.0f} | months "+' '.join(f'{k[5:]}:{v/1000:+.0f}k' for k,v in mm.items()))
for per,mask in (('SEARCH',TRAIN),('UNSEEN TEST',TEST)):
    print(f'\n===== {per} =====')
    for T in (35,41,47):
        lg=ledger(T,3,1,mask); sh=ledger(T,3,-1,mask)
        show(f'{lab(T)} long top3',lg); show(f'{lab(T)} short top3',sh); show(f'{lab(T)} both (3+3)',pd.concat([lg,sh]))
    lg=ledger(41,3,1,mask); sh=ledger(41,3,-1,mask)
    show('12:15 both, cost 0.20%',pd.concat([lg,sh]),0.002)
    show('12:15 both, 1.5% stop',pd.concat([ledger(41,3,1,mask,0.015),ledger(41,3,-1,mask,0.015)]))
