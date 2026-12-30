import pickle,statistics as st,random,csv,math
from collections import Counter,defaultdict
S,B,F,D=pickle.load(open('local.p','rb'))
def tm(x):return '%02d:%02d'%divmod(x,60)
def fees(p,q,n):
 b=q*n;s=p*n;br=min(20,.001*b)+min(20,.001*s)
 return 1.18*(br+.0000307*(b+s))+.00025*s+.00003*b
def run(d,rank='abc',rule=5,bp=5,delay=5,reserve=False,seed=0):
 pos={};closed=[];lost=set();halt=False;net=0;peak=0;minp=0;gap=0
 def close(s,t,x,why):
    nonlocal net
    a=pos.pop(s);p=a['entry'];n=a['qty'];q=x*(1+bp/10000)
    fee=fees(p,q,n);profit=(p-q)*n-fee
    if profit<=0:lost.add(s)
    net+=profit
    closed.append(dict(**a,exit=tm(t),cover=round(q,4),reason=why,fees=round(fee,2),profit=round(profit,2)))
 def risk(t):
    nonlocal halt,minp
    val=net
    for s,a in pos.items():
        p=a['entry'];n=a['qty'];q=a['mark']*(1+bp/10000);val+=(p-q)*n-fees(p,q,n)
    minp=min(minp,val)
    if val<=-5000:halt=True
    if halt or t==915:
        for s,a in list(pos.items()):
            if t in B[d,s]:close(s,t,B[d,s][t][0],'halt' if halt else 'square')
 for t in range(555,916,5):
    for s,a in list(pos.items()):
        b=B[d,s]
        if t not in b:gap+=1;continue
        a['mark']=b[t][0]
        if a['mark']>=a['stop']:close(s,t,a['mark'],'gap_stop')
    risk(t)
    if halt and not pos:break
    m=t-delay
    names=S[d].get(m,[])
    for s,a in list(pos.items()):
        if m>a['sig'] and names:
            a['miss']=0 if s in names else a['miss']+1
        if t in B[d,s] and (a['miss']>=rule or (rule==30 and t-a['start']>=30)):
            close(s,t,B[d,s][t][0],'time30' if rule==30 else 'missing')
    risk(t)
    if not halt and t<900 and names:
        pool=[s for s in names if s not in pos and s not in lost]
        if rank=='shuffle':random.Random(f'{seed}-{d}-{m}').shuffle(pool)
        elif rank!='abc':
            key=rank.lstrip('-')
            def sortkey(s):
                x=F[d,m,s][key]
                return (x is None,(x or 0)*(1 if rank.startswith('-') else -1),s)
            pool.sort(key=sortkey)
        for s in pool:
            if len(pos)>=3 or len(pos)+len(closed)>=10:break
            if t not in B[d,s]:continue
            x=B[d,s][t][0];p=x*(1-bp/10000);n=int(200000/x);stop=p*1.015
            if reserve:
                q=stop*(1+(bp+20)/10000)
                if pos or max(0,-net)+(q-p)*n+fees(p,q,n)>5000:break
            pos[s]=dict(date=d,symbol=s,alert=tm(m),entered=tm(t),sig=m,start=t,entry=p,qty=n,mark=x,stop=stop,miss=0)
    peak=max(peak,len(pos))
    risk(t)
    if t<915:
        for s,a in list(pos.items()):
            if t not in B[d,s]:continue
            if B[d,s][t][1]>=a['stop']:close(s,t,a['stop'],'stop')
            else:a['mark']=B[d,s][t][3]
        if net<=-5000:halt=True
 if pos:raise ValueError((d,pos))
 assert peak<=3 and len(closed)<=10
 return dict(date=d,trades=len(closed),wins=sum(a['profit']>0 for a in closed),net=round(net,2),peak_open=peak,missing_bars=gap,low_sampled=round(min(net,minp),2)),closed
def dump(file,rows):
 with open('out/'+file+'.csv','w') as f:
    w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
def summary(name,a):
 x=[r['net'] for r in a];cum=peak=dd=0
 for v in x:cum+=v;peak=max(peak,cum);dd=max(dd,peak-cum)
 return dict(scenario=name,days=len(a),trades=sum(r['trades'] for r in a),wins=sum(r['wins'] for r in a),net=round(sum(x),2),positive=sum(v>0 for v in x),target=sum(v>=10000 for v in x),breaches=sum(v< -5000 for v in x),worst=min(x),best=max(x),drawdown=round(dd,2),missing=sum(r['missing_bars'] for r in a))
if __name__=='__main__':
 daily=[];trades=[];results=[]
 def test(name,**kw):
    a=[]
    for d in D:
        day,t=run(d,**kw);a.append(day);daily.append(dict(scenario=name,**day))
        trades.extend(dict(scenario=name,**r) for r in t)
    for period,b in [('all',a),('first100',a[:100]),('last50',a[100:])]:
        results.append(dict(period=period,**summary(name,b)))
 for name,kw in [('no_slip',dict(bp=0)),('base',{}),('stress',dict(bp=10)),('zero_delay',dict(delay=0)),('miss1',dict(rule=1)),('miss3',dict(rule=3)),('miss8',dict(rule=8)),('time30',dict(rule=30)),('hold',dict(rule=999)),('reserve',dict(reserve=True))]:test(name,**kw)
 for key in next(iter(F.values())):
    for sign in ('','-'):test(sign+key,rank=sign+key)
 dump('summary',results);dump('daily',daily);dump('trades',trades)
