import os
"""All monthly zips -> arrays [day, slot(0..74 from 09:15), symbol] float32. Cached as npz."""
import zipfile,glob,os,numpy as np,pandas as pd
HERE=os.environ.get('H6','.')+''; CACHE=os.path.join(HERE,'h6.npz')
if not os.path.exists(CACHE):
    parts=[]
    for f in sorted(glob.glob(os.path.join(HERE,'in','*.zip'))):
        parts.append(pd.read_csv(zipfile.ZipFile(f).open('candles.csv'),dtype={'symbol':str}))
    df=pd.concat(parts); df=df.drop_duplicates(['symbol','bar_start_IST'])
    days=np.array(sorted(df.bar_start_IST.str[:10].unique())); syms=np.array(sorted(df.symbol.unique()))
    a=pd.Index(days).get_indexer(df.bar_start_IST.str[:10]); b=pd.Index(syms).get_indexer(df.symbol)
    t=df.bar_start_IST.str[11:16]; m=(t.str[:2].astype(int)*60+t.str[3:].astype(int)-555)//5
    X=np.full((5,len(days),75,len(syms)),np.nan,np.float32)
    X[:,a,m.to_numpy(),b]=df[['open','high','low','close','volume_raw']].to_numpy(np.float32).T
    np.savez(CACHE,X=X,days=days,syms=syms)
z=np.load(CACHE); X=z['X']; days=list(z['days']); syms=list(z['syms'])
O,H,L,C,V=X; ND,_,NS=C.shape
