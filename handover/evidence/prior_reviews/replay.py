"""Offline X_SHORT as-of engine. Timestamps in IST. No network or broker access."""
import argparse, csv, hashlib, json, zipfile
from pathlib import Path
import numpy as np
import pandas as pd

def clock(i):
    return '%02d:%02d'%divmod(555+5*i,60)
def div(x,y):
    return np.divide(x,y,out=np.zeros_like(x),where=y>0)
def ema(old,new,k):
    return np.where(np.isnan(old),new,old+k*(new-old))
class Frame:
    """Vector of independent symbols. Preview a developing bar against closed state."""
    def __init__(self,n):
        self.n=np.zeros(n,int)
        self.h=np.full((25,n),-np.inf)
        self.l=-self.h
        self.prev={k:np.full(n,np.nan) for k in
          'c x xx y yy d tr plus minus adx atr upper lower st down'.split()}
    def step(self,h,l,c,commit):
        p=self.prev
        seen=self.n>0
        pc=np.where(seen,p['c'],c)
        top=np.maximum(self.h[:9].max(axis=0),h)
        bot=np.minimum(self.l[:9].min(axis=0),l)
        x=ema(p['x'],c-(top+bot)/2,.5)
        xx=ema(p['xx'],x,.5)
        y=ema(p['y'],(top-bot)/2,.5)
        yy=ema(p['yy'],y,.5)
        k=100*div(xx,yy)
        d=ema(p['d'],k,2/11)
        tr0=np.maximum(h-l,np.maximum(abs(h-pc),abs(l-pc)))
        a=np.where(seen,h-self.h[0],0.)
        b=np.where(seen,self.l[0]-l,0.)
        tr=ema(p['tr'],tr0,1/14)
        plus=ema(p['plus'],np.where((a>0)&(a>b),a,0),1/14)
        minus=ema(p['minus'],np.where((b>0)&(b>a),b,0),1/14)
        di=100*div(minus,tr)
        adx=ema(p['adx'],100*div(abs(plus-minus),plus+minus),1/14)
        atr=ema(p['atr'],tr0,1/7)
        u=(h+l)/2+3*atr; v=(h+l)/2-3*atr
        upper=np.where(~seen|(u<p['upper'])|(pc>p['upper']),u,p['upper'])
        lower=np.where(~seen|(v>p['lower'])|(pc<p['lower']),v,p['lower'])
        st=np.where(~seen|(p['st']==p['upper']),np.where(c>upper,lower,upper),np.where(c<lower,upper,lower))
        down=100.-4*np.argmin(np.vstack((l,self.l)),axis=0)
        up=100.-4*np.argmax(np.vstack((h,self.h)),axis=0)
        tests=[k< -40,d< -40,adx>p['adx'],adx>30,di>30,k<d,c<st,down>95]
        flags=sum((q.astype(np.uint16)<<j) for j,q in enumerate(tests))
        prior=p['adx'];prior_down=p['down']
        if commit:
            valid=np.isfinite(c)
            vals=locals()
            self.prev={name:np.where(valid,vals[name],old) for name,old in p.items()}
            for buf,new in [(self.h,h),(self.l,l)]:
                buf[1:,valid]=buf[:-1,valid]
                buf[0,valid]=new[valid]
            self.n+=valid
        return flags,(k,d,adx,prior,di,st,down,up,prior_down)

def load(path):
    with zipfile.ZipFile(path) as z:
        f=pd.read_csv(z.open('candles.csv'))
        cov=pd.read_csv(z.open('coverage.csv'))
    days=sorted(cov.day.unique()); names=sorted(cov.symbol.unique())
    t=pd.to_datetime(f.bar_start_IST)
    a=pd.Index(days).get_indexer(f.bar_start_IST.str[:10])
    b=pd.Index(names).get_indexer(f.symbol)
    m=(t.dt.hour*60+t.dt.minute-555).to_numpy()
    if (a<0).any() or (b<0).any() or not ((m>=0)&(m<375)&(m%5==0)&(t.dt.second==0)).all():raise ValueError('calendar')
    if f.duplicated(['symbol','bar_start_IST']).any():raise ValueError('duplicate bars')
    arr=np.full((len(days),75,5,len(names)),np.nan)
    data=f[['open','high','low','close','volume_raw']].to_numpy()
    o,h,l,c,v=data.T
    if not (np.isfinite(data).all() and ((l>0)&(l<=np.minimum(o,c))&(h>=np.maximum(o,c))&(v>=0)).all()):raise ValueError('OHLCV')
    arr[a,m//5,:,b]=data
    return days,names,arr

def run(bars,caps=None,warm=100,details=False,limit=None):
    n=bars.shape[-1]
    frames={p:Frame(n) for p in (3,6,12)}
    prev=np.full(n,np.nan)
    for day,session in enumerate(bars):
        gap=np.zeros(n,bool)
        for j,bar in enumerate(session):
            if limit is not None and day*75+j>=limit:return
            o,h,l,c,v=bar
            gap|=~np.isfinite(c)
            ready=frames[12].n>=warm
            price=(prev>100)&(prev<2000)
            last5=prev if j==0 else session[j-1,3]
            universe=price&(last5>0)&~gap&ready
            if caps is not None:universe&=caps[day]>5000
            info={};bits=[]
            for p,frame in frames.items():
                window=session[j-j%p:j+1]
                peak=np.fmax.reduce(window[:,1],axis=0)
                low=np.fmin.reduce(window[:,2],axis=0)
                close=c
                # No imputed signal. For a past incomplete bucket, retain the last observed close.
                if np.isnan(c).any():
                    close=c.copy()
                    for old in window[-2::-1,3]:close=np.where(np.isnan(close),old,close)
                flags,values=frame.step(peak,low,close,(j+1)%p==0 or j==74)
                bits.append(flags)
                for name,x in zip(('K','D','ADX','prevADX','minusDI','ST','down','up','prevDown'),values):
                    info[str(p*5)+'_'+name]=x
            mask=bits[0].astype(np.uint32)+(bits[1].astype(np.uint32)<<8)+(bits[2].astype(np.uint32)<<16)
            mask|=((info['15_up']<15).astype(np.uint32)<<24)
            good=universe&(mask==2**25-1)
            yield day,j,good,mask,ready,price,gap.copy(),info if details else {}
        prev=session[-1,3].copy()

def fingerprint(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('archive',type=Path);ap.add_argument('output',type=Path)
    ap.add_argument('--caps',type=Path,help='day,symbol,cap_cr known at open; missing = excluded')
    ap.add_argument('--warm',type=int,default=100)
    opt=ap.parse_args()
    if opt.warm<30:ap.error('minimum 30 completed hourly bars')
    days,names,bars=load(opt.archive)
    caps=None
    if opt.caps:
        caps=pd.read_csv(opt.caps).pivot(index='day',columns='symbol',values='cap_cr').reindex(index=days,columns=names).to_numpy(float)
    root=opt.output;root.mkdir(exist_ok=False,parents=True)
    shape=(len(days),75,len(names))
    masks=np.zeros(shape,np.uint32);status=np.zeros(shape,np.uint8)
    picks=[]
    with open(root/'signals.csv','x',newline='') as fp:
        writer=csv.writer(fp)
        for a,j,g,m,w,p,gap,info in run(bars,caps,opt.warm,True):
            masks[a,j]=m
            status[a,j]=w.astype('u1')+2*p+4*gap+8*g+16*(caps is not None and (caps[a]>5000))
            if (a,j)==(0,0):writer.writerow(['day','bar_start','decision_IST','symbol','close','previous_close','cap_cr','rank',*info])
            # Diagnostic priority only. Strongest weakest-link minusDI then symbol.
            for rank,i in enumerate(sorted(np.flatnonzero(g),key=lambda i:-min(info[f'{t}_minusDI'][i] for t in (15,30,60))),1):
                writer.writerow([days[a],clock(j),clock(j+1),names[i],bars[a,j,3,i],bars[a-1,-1,3,i],caps[a,i] if caps is not None else '',rank,*[round(x[i],6) for x in info.values()]])
                picks.append((a,j,i))
    np.savez_compressed(root/'decisions.npz',days=days,symbols=names,mask=masks,status=status)
    meta=dict(input_sha256=fingerprint(opt.archive),code_sha256=fingerprint(__file__),cap_file_sha256=fingerprint(opt.caps) if opt.caps else None,
      hourly_warmup=opt.warm,symbols=len(names),days=len(days),bars=int(np.isfinite(bars[:,:,3]).sum()),slots=int(status.size),
      warmed=int(((status&1)>0).sum()),signals=len(picks),stock_days=len(set((a,i) for a,j,i in picks)))
    for file in ('signals.csv','decisions.npz'):meta[file]=fingerprint(root/file)
    (root/'manifest.json').write_text(json.dumps(meta,indent=2))
    print(meta)
if __name__=='__main__':main()
