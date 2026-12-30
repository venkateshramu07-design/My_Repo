from study import *
from statistics import mean
z=[]
for i in range(30):
 z.append(summary('alpha_random_'+str(i),[run(d,rank='shuffle',seed=i)[0] for d in D]))
print('shuffle',min(r['net'] for r in z),mean(r['net'] for r in z),max(r['net'] for r in z))
dump('shuffles',z)
a=[r for r in csv.DictReader(open('signals.csv')) if r['day'] in D and r['gross_30m_bp']]
print('raw',len(a),mean(float(x['gross_30m_bp']) for x in a),sum(float(x['gross_30m_bp'])>0 for x in a))
data=defaultdict(list)
for r in a:
 x=float(r['gross_30m_bp']);s=r['symbol'];d=r['day'];m=int(r['alert_IST'][:2])*60+int(r['alert_IST'][3:])
 p=B[d,s][m+5][0];n=int(200000/p);q=B[d,s][m+35][0];p*=.9995;q*=1.0005
 data[d,m].append((s,x,(p-q)*n-fees(p,q,n)))
output=[]
for part,ds in [('all',D),('first100',D[:100]),('last50',D[100:])]:
 for k in next(iter(F.values())):
    groups=[(d,m,g) for (d,m),g in data.items() if d in ds and len(g)>=2 and len(g)==len(S[d][m]) and all(F[d,m,s][k]!=None for s,x,v in g)]
    for direction in [1,-1]:
        picks=[];diffs=defaultdict(list)
        for d,m,g in groups:
            sel=max(g,key=lambda r:direction*F[d,m,r[0]][k]);picks.append(sel)
            diffs[d].append(sel[2]-mean(r[2] for r in g))
        output.append(dict(period=part,factor=('-' if direction<0 else '')+k,groups=len(groups),win_pct=round(mean(p[2]>0 for p in picks)*100,2),average_net=round(mean(p[2] for p in picks),2),vs_group_mean=round(mean(v for a in diffs.values() for v in a),2)))
dump('ranking',output)
for r in output:
 if r['period']=='all':print(r)
