"""Run python replay.py /path/to/upload. Requires numpy, pandas and the three named files."""
import sys,zipfile,itertools
from pathlib import Path
import pandas as pd,numpy as np
from numpy.lib.stride_tricks import sliding_window_view
base=Path(sys.argv[1])
with zipfile.ZipFile(base/'groww600.zip') as z:
 assert z.testzip() is None
 bars=pd.read_csv(z.open('candles.csv'))
 cov=pd.read_csv(z.open('coverage.csv'))
dates=sorted(cov.day.unique()); syms=sorted(cov.symbol.unique())
assert len(dates)==26 and len(syms)==600
ts=pd.to_datetime(bars.bar_start_IST)
idx=pd.Index(dates).get_indexer(bars.bar_start_IST.str[:10])*600+pd.Index(syms).get_indexer(bars.symbol)
slot=((ts.dt.hour*60+ts.dt.minute-555)//5).to_numpy()
assert not bars.duplicated(['symbol','bar_start_IST']).any() and np.all((slot>=0)&(slot<75)) and (ts.dt.minute%5==0).all()
pool=np.full((5,15600,75),np.nan)
pool[:,idx,slot]=bars[['open','high','low','close','volume_raw']].to_numpy().T
o,h,l,c,v=pool
assert np.array_equal(np.isfinite(o).sum(1),cov.set_index(['day','symbol']).bars.reindex(pd.MultiIndex.from_product([dates,syms])).values)
assert np.all((l<=np.minimum(o,c))&(h>=np.maximum(o,c))&(l>0)&(v>=0)|np.isnan(o))
print('bars',len(bars),'complete',sum(np.isfinite(c).all(1)), 'missing',np.isnan(o).sum(),flush=True)
del bars
prev=np.roll(c[:,-1],600);prev[:600]=np.nan
ok=(prev>100)&(prev<2000)
def clock(t):return '%02d:%02d'%divmod(555+t*5,60)
# Only preceding 12 bars, excluding the signal bar
def roll(x,func):return func(sliding_window_view(x,12,axis=1)[:,:-1],axis=2)
cc=c[:,12:]; move=100*(cc/c[:,:-12]-1)
vol=v[:,12:]/np.maximum(roll(v,np.mean),1)
hi=roll(h,np.max);lo=roll(l,np.min)
z=(cc>hi).astype(int)-(cc<lo).astype(int)
mask=(z!=0)&(move*z>0.4)&(move*z<2)&(vol>1.25)&ok[:,None]
print('breakouts all bars',mask.sum(),flush=True)
orig=[]; allrows=0
for side,name in [(1,'Backtest X_Long_F (4).csv'),(-1,'Backtest X_Short (86).csv')]:
 f=pd.read_csv(base/name)
 t=pd.to_datetime(f.Date,format='%d-%m-%Y %I:%M %p')
 for s,dt in zip(f.Symbol,t):
  allrows+=1
  if s in syms:orig.append((dates.index(str(dt.date()))*600+syms.index(s),(dt.hour*60+dt.minute-555)//5,side))
print('original rows found',len(orig),allrows)
new=[(int(i),int(j)+12,int(z[i,j])) for i,j in zip(*np.where(mask))]
def first(seq):
 d={}
 for i,t,b in seq:
  if i>=600 and 12<=t<=67:d.setdefault((i,b),t)
 return d
aa,bb=first(orig),first(new)
for b in [1,-1,0]:
 pairs=[aa[k]-bb[k] for k in aa if k in bb and (not b or k[1]==b)]
 print('comparison',b,sum(not b or k[1]==b for k in aa),len(pairs),sum(x>0 for x in pairs),pairs.count(0),sum(x<0 for x in pairs),np.median(pairs)*5)
# rank ties by symbol. No information after signal close in rankings.
def signals(seq):
 out=[]
 for i,t,b in seq:
  if i<600 or t<12 or t>67:continue
  j=t-12
  if not np.isfinite(vol[i,j]+move[i,j]+prev[i]):continue
  out.append((i//600,i,t,b,vol[i,j],move[i,j]*b,100*(c[i,t]/prev[i]-1)*b,c[i,t]*v[i,t],(c[i,t]-o[i,t])*b/max(h[i,t]-l[i,t],.01)))
 return pd.DataFrame(out,columns='day i t b rv mom daymove value body'.split())
sources={'hour':signals(new),'old':signals(orig)}
print({k:len(x) for k,x in sources.items()},flush=True)
# cache candidate entry lists by scenario
def orders(f,side,rank,window,quality,delay):
 q=f[(f.value>=4000000)&(f.t+1+delay<=68)]
 if side:q=q[q.b==side]
 if window=='am':q=q[q.t<32]
 if window=='pm':q=q[q.t>=32]
 if quality:q=q[(q.body>.35)&(q.daymove.abs()<3)&(q.rv>=1.5)]
 q=q.sort_values(['day','t',rank,'i'],ascending=[True,True,rank=='mom',True])
 d=[{} for _ in dates]
 for a,i,t,b in q[['day','i','t','b']].itertuples(index=False,name=None):
  d[a].setdefault(t+1+delay,[]).append((i,b))
 return d
def sim(day,orders,stop,hold,cap,cost,log=None):
 # reserve stop losses plus costs at entry; no daily profit ceiling
 active={};used=set();net=0;halt=False;trades=0;deferred=0
 def exit(i,t,p,why):
  nonlocal net
  b,e,q,start=active.pop(i)
  r=(p-e)*b*q-cost
  net+=r
  if log is not None:log.append([dates[day],syms[i%600],b,clock(start),clock(t),e,p,q,why,r])
 for t in range(13,75):
  for i,(b,e,q,start) in list(active.items()):
   if t>=72 or t-start>=hold or halt:
    if np.isfinite(o[i,t]):exit(i,t,o[i,t],'halt' if halt else 'time')
    else:deferred+=1
  if net<=-4000:halt=True
  if not halt and t in orders:
   for i,b in orders[t]:
    if len(active)>=cap or net-(len(active)+1)*(stop*200000+cost)<-4500:break
    if i in used or not np.isfinite(o[i,t]):continue
    e=o[i,t];q=int(200000/e)
    active[i]=(b,e,q,t);used.add(i);trades+=1
  mark=net
  for i,(b,e,q,start) in list(active.items()):
   if not np.isfinite(o[i,t]):
    mark-=stop*200000+cost;continue
   threshold=e*(1-stop*b)
   if (l[i,t] if b==1 else -h[i,t])<=threshold*b:
    before=net;exit(i,t,b*min(o[i,t]*b,threshold*b),'stop');mark+=net-before
   else:mark+=(c[i,t]-e)*b*q-cost
  if mark<=-4000:halt=True
 for i,(b,e,q,start) in list(active.items()):
  deferred+=1000
  exit(i,74,e*(1-b*.02),'unpriced stress only')
 return net,trades,deferred
def stats(y):
 p,n,m=np.array(y).T
 eq=np.r_[0,np.cumsum(p)]
 return [round(p.sum(),2),round(p.mean(),2),int((p<0).sum()),int((p>=5000).sum()),round(p.min(),2),int(n.sum()),int((n==0).sum()),round((np.maximum.accumulate(eq)-eq).max(),2),int(m.sum())]
fields='net avg losses hits worst trades idle drawdown delayed'.split()
def evaluate(k,cost=200,delay=0,log=None):
 src,side,rank,win,quality,stop,hold,cap=k
 d=orders(sources[src],side,rank,win,quality,delay)
 return [sim(a,d[a],stop,hold,cap,cost,log) for a in range(1,26)]
params='source side rank window quality stop hold cap'.split()
grid=[]
for src,side,rank,win,quality in itertools.product(sources,[1,-1,0],['rv','value','mom'],['am','pm','all'],[0,1]):
 d=orders(sources[src],side,rank,win,quality,0)
 for stop,hold,cap in itertools.product([.004,.0075,.012],[3,6,12,72],[1,3]):
  k=(src,side,rank,win,quality,stop,hold,cap)
  y=[sim(a,d[a],stop,hold,cap,200) for a in range(1,26)]
  grid.append([*k,*stats(y[:15]),*stats(y[15:]),*stats(y)])
g=pd.DataFrame(grid,columns=params+[a+'_'+f for a in ['train','test','all'] for f in fields])
g.to_csv('grid.csv',index=False)
# Fixed selection by development net minus end-of-day drawdown with activity floor
g['score']=g.train_net-g.train_drawdown
print(len(g),g.all_hits.max(),g.all_losses.min(),g.all_net.max(),flush=True)
report=[];ledger=[];stress=[]
for (src,side),sub in g.groupby(['source','side']):
 eligible=sub[(sub.train_delayed<1000)&(sub.train_idle<=3)&(sub.train_trades>=15)].sort_values('score',ascending=False,kind='stable')
 if eligible.empty:print('No qualifying selection',src,side);continue
 best=eligible.iloc[0]
 k=best[params].tolist();print(k,flush=True)
 for cost,delay in [(200,0),(120,0),(320,0),(200,1)]:
  live=cost==200 and delay==0
  log=[];y=evaluate(k,cost,delay,log)
  if live:
   report.extend([[src,side,dates[a+1],*v] for a,v in enumerate(y)])
   ledger.extend([[src,side,*x] for x in log])
   print('train/test/all',stats(y[:15]),stats(y[15:]),stats(y))
  stress.append([*k,cost,delay,*stats(y[:15]),*stats(y[15:]),*stats(y)])
pd.DataFrame(report,columns='source side day net trades delayed'.split()).to_csv('daily.csv',index=False)
pd.DataFrame(ledger,columns='source portfolio day symbol side entry exit_bar entry_price exit_price qty reason net'.split()).to_csv('ledger.csv',index=False)
pd.DataFrame(stress,columns=params+['cost','delay']+list(g.columns[len(params):-1])).to_csv('selected.csv',index=False)
