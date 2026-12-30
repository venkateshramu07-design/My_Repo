import csv,json,gzip,glob,pickle,collections,datetime as dt
from collections import Counter,defaultdict
def read(f):return list(csv.DictReader(open(f,encoding='utf-8-sig')))
A=read('signals.csv');U={x['symbol'] for x in read('universe.csv')};V=U-{x['symbol'] for x in read('missing.csv')}
B=defaultdict(dict)
for s,d,t,o,h,l,c,v in map(json.loads,gzip.open(glob.glob('*gz')[0])):
 assert 0<l<=min(o,c)<=max(o,c)<=h and t%5==0
 B[d,s][t]=(o,h,l,c,v)
S=defaultdict(lambda:defaultdict(list))
for a in A:
 t=a['alert_IST'];d=a['day'];s=a['symbol'];m=int(t[:2])*60+int(t[3:])
 S[d][m].append(s)
 assert m-5 in B[d,s]
 if a['gross_30m_bp']:assert abs(float(a['gross_30m_bp'])-10000*(1-B[d,s][m+35][0]/B[d,s][m+5][0]))<.001
print(Counter((d,max(b)) for (d,s),b in B.items() if max(b)<915))
D=sorted(set(S)-{'2026-09-29'})
F={};seen=Counter();fx=[]
for d in D:
 for t,syms in sorted(S[d].items()):
    for s in syms:
        b=B[d,s];z=[v for m,v in b.items() if m<t]
        o,h,l,c,v=z[-1];total=sum((r[4] or 0) for r in z)
        vol=[r[4] for r in z[-3:]]
        vc=v/sum(vol) if len(vol)==3 and all(vol) else None
        vw=sum((r[1]+r[2]+r[3])/3*(r[4] or 0) for r in z)/total if total else c
        F[d,t,s]=dict(volume=vc,fall5=1-c/o,fall15=1-c/z[-3][0] if len(z)>=3 else None,extension=1-c/vw,range5=(h-l)/c,close_low=(h-c)/(h-l) if h>l else .5,prior=seen[d,s],turnover=c*v if v else None)
        seen[d,s]+=1
print('days',len(D),D[99:102],len(F))
P={(x['day'],x['alert_IST'],x['symbol']) for x in A}
C=set()
for a in read(glob.glob('../upload/Backtest X_Short*')[0]):
 t=dt.datetime.strptime(a['Date'],'%d-%m-%Y %I:%M %p')+dt.timedelta(minutes=5)
 C.add((str(t.date()),t.strftime('%H:%M'),a['Symbol']))
live=json.load(open(glob.glob('../upload/*live*')[0]))['result']['decisions']
L={(x['day'],x['time'],s) for x in live for s in x['stocks'].split(',') if s}
with open('out/matches.csv','w') as f:
 w=csv.writer(f);w.writerow(['reference','date','IST','symbol','reference_match','reconstructed','covered_symbol'])
 for name,ref in [('Chartink_export',C),('live_log',L)]:
    dates={r[0] for r in ref};p={x for x in P if x[0] in dates}
    print(name,len(p),len(ref),len(p&ref),len([x for x in ref if x[2] in V]))
    for x in sorted(p|ref):w.writerow([name,*x,int(x in ref),int(x in p),int(x[2] in V)])
pickle.dump((dict((d,dict(a)) for d,a in S.items()),dict(B),F,D),open('local.p','wb'))
