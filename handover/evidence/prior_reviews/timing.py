"""Run after replay.py, using the same argument."""
from pathlib import Path
exec(Path('replay.py').read_text().split('grid=[]')[0])
q=sources['hour']
checks=[]
for start in [29,30,31,32,33,34,35,38]:
 for cap in [1,2,3]:
  a=q[q.t>=start]
  d=orders(a,1,'mom','all',1,0)
  log=[]
  y=[sim(i,d[i],.0075,72,cap,200,log) for i in range(1,26)]
  checks.append([clock(start+1),cap,*stats(y[:15]),*stats(y[15:]),*stats(y)])
  if cap==3:print(clock(start+1),stats(y),stats(y[15:]),flush=True)
pd.DataFrame(checks,columns=['first_entry','cap']+[a+'_'+f for a in ['train','test','all'] for f in fields]).to_csv('timing.csv',index=False)
