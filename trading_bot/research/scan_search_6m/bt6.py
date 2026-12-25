import os
exec(open(os.environ.get('H6','.')+'/feat6.py').read())
COST=0.0013
def trades(sig,side,H=None,stop=0.015,t0=5,t1=63,rank=None,top=3,delay=0):
    """sig[d,t,s]: candle t finished. First signal per stock-day; at most `top` new trades a day (by rank, highest first;
    else by time then list). Entry open t+1+delay. Exit open after H bars, at 15:15 (slot 72) or stop. Returns arrays."""
    out=[]
    for d in range(ND):
        s=sig[d].copy(); s[:t0]=False; s[t1+1:]=False; s&=okp[d][None,:]
        if not s.any(): continue
        tt,ss=np.where(s); first={}
        for t,i in zip(tt,ss):
            if i not in first: first[i]=t
        cand=sorted(first.items(),key=lambda x:(x[1],-(rank[d,x[1],x[0]] if rank is not None else 0)))
        n=0; busy=[]
        for i,t in cand:
            busy=[b for b in busy if b>t]
            if len(busy)>=top: continue
            a=t+1+delay
            if a>71: continue
            e=O[d,a,i]
            if not np.isfinite(e): continue
            b=72 if H is None else min(72,a+H)
            seg_h=H_[d,a:b,i]; seg_l=L[d,a:b,i]
            x=O[d,b,i] if np.isfinite(O[d,b,i]) else Cf[d,b-1,i]
            if stop:
                lvl=e*(1+stop) if side<0 else e*(1-stop)
                hit=np.flatnonzero(seg_h>=lvl) if side<0 else np.flatnonzero(seg_l<=lvl)
                if hit.size: x=lvl; b=a+hit[0]+1
            r=side*(x-e)/e-COST
            if np.isfinite(r): out.append((d,i,t,r)); busy.append(b)
    a=np.array(out,dtype=float).reshape(-1,4); return a
H_=H
def stats(a):
    if len(a)==0: return dict(n=0)
    r=a[:,3]; d=a[:,0].astype(int)
    tr,te=TRAIN[d],TEST[d]
    def s(m): return (r[m].mean()*100 if m.any() else np.nan)
    mm={k:r[month[d]==k].sum()*270000 for k in sorted(set(month[d]))}
    return dict(n=len(r),n_tr=int(tr.sum()),avg_tr=s(tr),avg_te=s(te),
                rs_tr=r[tr].sum()*270000,rs_te=r[te].sum()*270000,
                pos_months_tr=sum(1 for k,v in mm.items() if k<'2026-10' and v>0),months_tr=sum(1 for k in mm if k<'2026-10'))
