import os
exec(open(os.environ.get('H6','.')+'/feat6.py').read())
# Hold-to-15:15 return of buying/shorting at open of slot T+1 the K stocks strongest/weakest vs market at candle T (finished)
exit_px=np.where(np.isfinite(O[:,72]),O[:,72],Cf[:,71])
def run(T,K,side,mask=TRAIN,need_vwap=True):
    r=[]
    for d in np.flatnonzero(mask):
        e=O[d,T+1]; x=exit_px[d]; sc=rel[d,T]*side
        ok=okp[d]&np.isfinite(e)&np.isfinite(x)&np.isfinite(sc)
        if need_vwap: ok&=(Cf[d,T]>vwap[d,T]) if side>0 else (Cf[d,T]<vwap[d,T])
        idx=np.flatnonzero(ok); 
        if not idx.size: continue
        pick=idx[np.argsort(-sc[idx])[:K]]
        r+=list(side*(x[pick]-e[pick])/e[pick])
    r=np.array(r); return r.mean()*100, len(r)
times=[5,11,17,23,29,35,41,47,53,59]
lab=lambda T:'%02d:%02d'%divmod(555+5*(T+1),60)
for side in (1,-1):
  print('LONG strongest' if side>0 else 'SHORT weakest','| gross % per trade (before 0.13% costs), held to 15:15, SEARCH PERIOD only')
  print('time   '+'  '.join(f'K={K:>3}' for K in (3,10,30,100)))
  for T in times: print(lab(T),' '.join(f'{run(T,K,side)[0]:+6.3f}' for K in (3,10,30,100)))
