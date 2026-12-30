"""Independent diagnostics. No reconstructed final-bar signals reach paper execution."""
from replay import *
import sys
folder=Path(sys.argv[1]); root=Path(sys.argv[2])
days,names,bars=load(folder/'groww600.zip')
snap=np.load(root/'decisions.npz',allow_pickle=False)
assert np.array_equal(snap['days'],days) and np.array_equal(snap['symbols'],names)
m=snap['mask'];status=snap['status']
pit=status&8>0
summary={}
# Deliberately biased diagnostic. Substitute final higher-frame values at each slot.
end=[np.minimum(74,(np.arange(75)//p+1)*p-1) for p in (3,6,12)]
final=(m[:,end[0]]&(255+2**24))|(m[:,end[1]]&65280)|(m[:,end[2]]&16711680)
eligible=(status&7)==3
if json.loads((root/'manifest.json').read_text())['cap_file_sha256']:eligible&=(status&16)>0
biased=eligible&(final==2**25-1)
assert np.array_equal(pit[:,11::12],biased[:,11::12])
def stats(a,b):
 return dict(asof=int(a.sum()),reference=int(b.sum()),common=int((a&b).sum()),asof_only=int((a&~b).sum()),reference_only=int((b&~a).sum()))
summary['final_bar_diagnostic']=stats(pit,biased)
summary['eligible']=int(eligible.sum())
summary['first_day']=days[np.where((status&1)>0)[0][0]]
summary['active_days']=int(pit.any(axis=(1,2)).sum())
summary['entry_window']=int(pit[:,:69].sum())
def stamp(a,j,i):return days[a],clock(j+1),names[i]
def sets(a):return {stamp(*r) for r in zip(*np.where(a))}
actual=sets(pit); fake=sets(biased)
with open(root/'final_bar_comparison.csv','w',newline='') as f:
 w=csv.writer(f);w.writerow(['day','decision','symbol','asof','final_bar_only_model'])
 for k in sorted(actual|fake):w.writerow([*k,int(k in actual),int(k in fake)])
def compare(label,ref,coverage):
 valid={stamp(a,j,i) for a,j,i in zip(*np.where(coverage))}
 r=ref&valid; a=actual&valid
 summary[label]=dict(incoming=len(ref),excluded=len(ref-valid),asof=len(a),reference=len(r),common=len(r&a),asof_only=len(a-r),reference_only=len(r-a))
 with open(root/(label+'.csv'),'w',newline='') as f:
  w=csv.writer(f);w.writerow(['day','decision','symbol','asof','reference','comparable'])
  for k in sorted(a|ref):w.writerow([*k,int(k in actual),int(k in ref),int(k in valid)])
# retain price mismatches as failures and filter out insufficient history or missing data
usable=((status&5)==1)
for f in folder.glob('simulation_*_live*.json'):
 s=json.loads(f.read_text())['result']
 if s['day_from']!=s['day_to'] or s['day_from'] not in days:continue
 day=s['day_from']
 ref={(day,x['time'],sym.strip()) for x in s['decisions'] if x['book']=='main' for sym in x['stocks'].split(',') if sym.strip()}
 compare('live_'+day,ref,usable&(np.array(days)[:,None,None]==day))
f=folder/'Backtest X_Short (86).csv'
if f.exists():
 x=pd.read_csv(f)
 t=pd.to_datetime(x.Date,format='%d-%m-%Y %I:%M %p')+pd.Timedelta(minutes=5)
 ref=set(zip(t.dt.strftime('%Y-%m-%d'),t.dt.strftime('%H:%M'),x.Symbol))
 compare('older_export',ref,usable&(np.array(days)[:,None,None]<=max(t.dt.strftime('%Y-%m-%d'))))
# Illustrative paper experiment. Signals at close, executions delayed one full bar.
s=pd.read_csv(root/'signals.csv')
ledger=[]
for a,day in enumerate(days):
 orders={}
 for row in s[s.day==day].itertuples():
  j=next(i for i in range(75) if clock(i+1)==row.decision_IST)
  orders.setdefault(j+2,[]).append(names.index(row.symbol))
 used=set();pos=None;real=0;blocked=False
 for j,(o,h,l,c,v) in enumerate(bars[a]):
  if pos is None and not blocked and j<=69 and real-3200>=-4500:
   for i in orders.get(j,[]):
    if i in used or not np.isfinite(o[i]) or not pit[a,j-1,i]:continue
    entry=o[i];qty=int(200000/entry);stop=entry*1.015
    pos=i;used.add(i);start=j;gap=False;break
  if pos is None:continue
  i=pos
  if not np.isfinite(o[i]):gap=True;continue
  if j>=72:why='square';price=o[i]
  elif j>start and not pit[a,j-2,i]:why='missing';price=o[i]
  elif h[i]>=stop:why='stop';price=max(o[i],stop)
  else:continue
  net=qty*(entry-price)-200;real+=net
  ledger.append([day,names[i],clock(start-1),clock(start),clock(j),entry,price,qty,why,gap,net])
  if gap or real<=-4000:blocked=True
  pos=None
 if pos is not None:ledger.append([day,names[pos],clock(start-1),clock(start),'',entry,None,qty,'unpriced',True,None])
df=pd.DataFrame(ledger,columns='day symbol signal entry exit_bar entry_px exit_px qty reason gap net'.split())
df.to_csv(root/'paper.csv',index=False)
print(df.to_string(index=False))
print(summary)
(root/'audit.json').write_text(json.dumps(summary,indent=2))
