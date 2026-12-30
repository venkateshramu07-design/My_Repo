from study import *
import glob,json,gzip,datetime
from statistics import mean
def read(f):return list(csv.DictReader(open(f)))
def stats(name,a):
 x=[float(r['profit']) for r in a]
 return dict(segment=name,n=len(x),wins=sum(p>0 for p in x),mean=round(mean(x),2),total=round(sum(x),2))
a=[r for r in read('out/trades.csv') if r['scenario']=='base']
print('fees',sum(float(r['fees']) for r in a),Counter(r['reason'] for r in a))
z=[]
for label,k in [('month',lambda x:x['date'][:7]),('entry hour',lambda x:x['entered'][:2]),('exit',lambda x:x['reason'])]:
 for g in sorted(set(map(k,a))):
    t=[x for x in a if k(x)==g];row=stats(label+' '+g,t)
    for cut,ds in [('first100',D[:100]),('last50',D[100:])]:
        part=[x for x in t if x['date'] in ds]
        if part:row[cut]=stats('',part)['mean']
    z.append(dict(first100='',last50='',**{})|row);print(row)
dump('segments',z)
refs=read('out/matches.csv')
for name in ['Chartink_export','live_log']:
 days={x['date'] for x in refs if x['reference']==name}
 signals={(x['date'],x['IST'],x['symbol']) for x in refs if x['reference']==name and x['reference_match']=='1'}
 for tag in ['both','only_reconstruction']:
    y=[float(r['gross_30m_bp']) for r in read('signals.csv') if r['gross_30m_bp'] and r['day'] in days and ((r['day'],r['alert_IST'],r['symbol']) in signals)==(tag=='both')]
    print(name,tag,len(y),mean(y))
# Paired diagnostics from identical OHLC support across the two streams.
days=D[-26:]
assert days[0]=='2026-11-12'
C=defaultdict(lambda:defaultdict(list))
v={r['symbol'] for r in read('coverage.csv')}-{r['symbol'] for r in read('missing.csv')}
for r in read(glob.glob('../upload/Backtest X_Short*')[0]):
 t=datetime.datetime.strptime(r[next(iter(r))],'%d-%m-%Y %I:%M %p')+datetime.timedelta(minutes=5)
 if r['Symbol'] in v:C[str(t.date())][t.hour*60+t.minute].append(r['Symbol'])
O={d:S[d] for d in days}
for file in glob.glob('../upload/*.gz'):
 for d,s,b in map(json.loads,gzip.open(file)):
    if (d,s) in B:continue
    tmp=defaultdict(list)
    for k,bar in sorted(b.items()):tmp[(int(k[:2])*60+int(k[3:]))//5*5].append(bar)
    B[d,s]={t:(l[0][0],max(x[1] for x in l),min(x[2] for x in l),l[-1][3],sum(x[4] for x in l)) for t,l in tmp.items() if len(l)==5}
out=[]
for label,source in [('reconstructed',O),('export',C)]:
 for d in days:
    S[d]={t:sorted(g) for t,g in source[d].items()}
 for bp in (0,5):
    r=[run(d,bp=bp)[0] for d in days];out.append(summary(label+str(bp),r));print(out[-1])
dump('overlap',out)
out=[]
for label,source in [('reconstructed',O),('export',C)]:
 for d in days:
    S[d]={t:sorted(s for s in g if len(B.get((d,s),{}))==75) for t,g in source[d].items()}
 for bp in (0,5):
    r=[run(d,bp=bp)[0] for d in days];out.append(summary(label+str(bp),r));print(out[-1])
dump('complete_bar_overlap',out)
