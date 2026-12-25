import os
exec(open(os.environ.get('H6','.')+'/bt6.py').read())
import itertools,pandas as pd
slot=np.arange(75)[None,:,None]
prevC=np.concatenate([np.full((ND,1,NS),np.nan,np.float32),Cf[:,:-1]],1)
up20=(prev>sma20)[:,None,:]; dn20=(prev<sma20)[:,None,:]
absrel=np.abs(rel)
R=[]
def add(name,side,sig,rank=None,t0=5,t1=63): R.append((name,side,sig,rank,t0,t1))
# F1 30-min opening range breakout (first close beyond), market-relative and volume filters, daily trend filter
for x,vr,tr in itertools.product((0.0,0.01),(1.0,2.0),('any','trend')):
    L1=(Cf>or30h[:,None])&(prevC<=or30h[:,None])&(rel>x)&(vratio>vr); S1=(Cf<or30l[:,None])&(prevC>=or30l[:,None])&(rel<-x)&(vratio>vr)
    if tr=='trend': L1&=up20; S1&=dn20
    add(f'L ORB30 rel>{x} vol>{vr} {tr}',1,L1,absrel); add(f'S ORB30 rel<-{x} vol>{vr} {tr}',-1,S1,absrel)
# F2 late-day momentum: at fixed time, strong vs market and beyond VWAP; hold to 15:15
for T,x in itertools.product((41,47,53,59),(0.01,0.02,0.03)):
    at=(slot==T)
    add(f'L late T{T} rel>{x}',1,at&(rel>x)&(Cf>vwap),absrel,T,T); add(f'S late T{T} rel<-{x}',-1,at&(rel<-x)&(Cf<vwap),absrel,T,T)
# F3/F4 gap fade and gap continuation, decided at 09:45 (slot 5)
for g in (0.01,0.02,0.03):
    at=(slot==5); G=gap[:,None,:]
    add(f'S gapfade gap>{g}',-1,at&(G>g)&(Cf<dopen[:,None]),np.abs(G)*np.ones_like(Cf),5,5)
    add(f'L gapfade gap<-{g}',1,at&(G<-g)&(Cf>dopen[:,None]),np.abs(G)*np.ones_like(Cf),5,5)
    add(f'L gapgo gap>{g}',1,at&(G>g)&(Cf>or30h[:,None]*0.999),np.abs(G)*np.ones_like(Cf),5,5)
    add(f'S gapgo gap<-{g}',-1,at&(G<-g)&(Cf<or30l[:,None]*1.001),np.abs(G)*np.ones_like(Cf),5,5)
# F5 relative strength at a fixed early time (10:15 / 10:45), above VWAP, daily trend filter
for T,x,tr in itertools.product((11,17),(0.01,0.02),('any','trend')):
    at=(slot==T); Ls=at&(rel>x)&(Cf>vwap); Ss=at&(rel<-x)&(Cf<vwap)
    if tr=='trend': Ls&=up20; Ss&=dn20
    add(f'L RS T{T} rel>{x} {tr}',1,Ls,absrel,T,T); add(f'S RS T{T} rel<-{x} {tr}',-1,Ss,absrel,T,T)
# F7 trend pullback: daily uptrend, intraday dips under VWAP then closes back above (mirror for shorts)
for x in (0.0,0.01):
    add(f'L pullback dchg>{x}',1,up20&(prevC<vwap)&(Cf>vwap)&(dchg>x)&(Cf>Cf[:,0:1]),absrel)
    add(f'S pullback dchg<-{x}',-1,dn20&(prevC>vwap)&(Cf<vwap)&(dchg<-x)&(Cf<Cf[:,0:1]),absrel)
# F8 extreme 5-min candle reversal: big candle vs normal daily range, against it
body=(Cf-O)/prev[:,None]
for k in (0.25,0.4):
    big=np.abs(body)>k*rng14[:,None,:]
    add(f'S revert bigup>{k}rng',-1,big&(body>0)&(vratio>2),absrel); add(f'L revert bigdn>{k}rng',1,big&(body<0)&(vratio>2),absrel)
rows=[]
for (name,side,sig,rank,t0,t1) in R:
    for Hh,st in ((6,0.015),(12,0.015),(None,0.015),(None,0.0)):
        a=trades(sig,side,Hh,st,t0,t1,rank); s=stats(a)
        rows.append(dict(rule=name,hold='15:15' if Hh is None else f'{Hh*5}m',stop=st,**s))
df=pd.DataFrame(rows); df.to_csv('grid6_full.csv',index=False)
tr=df[['rule','hold','stop','n_tr','avg_tr','rs_tr','pos_months_tr','months_tr']]
print(len(df),'setups. TRAIN ONLY (Jun 24 - Sep 30), sorted by avg net per trade:')
print(tr[tr.n_tr>=60].sort_values('avg_tr',ascending=False).head(30).round(3).to_string(index=False))
print('setups with train avg>0:',int((df.avg_tr>0).sum()),'of',len(df))
