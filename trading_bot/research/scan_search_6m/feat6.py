import os
"""Finished-candle features. Value at [d,t,s] uses only candles 0..t of day d and earlier days."""
exec(open(os.environ.get('H6','.')+'/load6.py').read())
import warnings; warnings.filterwarnings('ignore')
def ffill_t(x):
    x=x.copy()
    for t in range(1,x.shape[1]): x[:,t]=np.where(np.isnan(x[:,t]),x[:,t-1],x[:,t])
    return x
Cf=ffill_t(C)
dclose=Cf[:,-1,:]                                   # each day's last close
prev=np.full((ND,NS),np.nan,np.float32); prev[1:]=dclose[:-1]
dopen=np.where(np.isnan(O[:,0]),Cf[:,0],O[:,0])
gap=dopen/prev-1
dchg=Cf/prev[:,None]-1                              # vs yesterday's close
ropen=Cf/dopen[:,None]-1                            # since today's open
mkt=np.nanmedian(ropen,axis=2)                      # market proxy: median stock since open
rel=ropen-mkt[:,:,None]
vv=np.nan_to_num(V); tp=np.nan_to_num((H+L+C)/3)
vwap=np.cumsum(tp*vv,1)/np.maximum(np.cumsum(vv,1),1); vwap[np.cumsum(vv,1)==0]=np.nan
dhi=np.fmax.accumulate(np.nan_to_num(H,nan=-np.inf),1); dlo=np.fmin.accumulate(np.nan_to_num(L,nan=np.inf),1)
or30h=np.nanmax(H[:,:6],1); or30l=np.nanmin(L[:,:6],1)      # valid from slot 5 (09:45 close)
# daily context, known before the day starts
dhigh=np.nanmax(H,1); dlow=np.nanmin(L,1)
def roll_prev(x,n,f):
    out=np.full_like(x,np.nan)
    for d in range(n,ND): out[d]=f(x[d-n:d],axis=0)
    return out
sma20=roll_prev(dclose,20,np.nanmean)               # SMA of the 20 closes before today
rng14=roll_prev((dhigh-dlow)/dclose,14,np.nanmean)  # normal daily range
ret5=np.full_like(prev,np.nan); ret5[6:]=dclose[5:-1]/dclose[:-6]-1
# volume vs the same 5-min slot on the previous 10 days
vslot=np.full_like(V,np.nan)
for d in range(10,ND): vslot[d]=np.nanmean(V[d-10:d],axis=0)
vratio=V/vslot
okp=(prev>100)&(prev<2000)
TRAIN=np.array([d<'2026-10-01' for d in days]); TEST=~TRAIN
month=np.array([d[:7] for d in days])
