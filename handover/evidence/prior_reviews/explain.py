import numpy as np,pandas as pd,sys
from pathlib import Path
root=Path(sys.argv[1]);s=dict(np.load(root/'decisions.npz'))
terms=['K<-40','D<-40','ADX rising','ADX>30','minusDI>30','K<D','close<ST','Down>95']
labels=[str(t)+'m '+name for t in (15,30,60) for name in terms]+['15m Up<15']
for f in list(root.glob('live_*.csv'))+[root/'older_export.csv']:
 if not f.exists():continue
 x=pd.read_csv(f);problems=[]
 for r in x.itertuples():
  if not r.comparable:problems.append('insufficient data');continue
  a=list(s['days']).index(r.day);b=list(s['symbols']).index(r.symbol)
  h,m=map(int,r.decision.split(':'));j=(h*60+m-555)//5-1
  bits=int(s['mask'][a,j,b]);flags=s['status'][a,j,b]
  fail=[v for k,v in enumerate(labels) if not (bits>>k)&1]
  if not flags&2:fail.append('prev close')
  problems.append(' | '.join(fail))
 x['failed_replay_checks']=problems
 x.to_csv(f,index=False)
 print(f,x[(x["asof"]==0)&(x.comparable==1)].failed_replay_checks.str.split(' | ',regex=False).explode().value_counts().head())
