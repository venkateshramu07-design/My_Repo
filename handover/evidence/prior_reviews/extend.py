"""Merge a new non-overlapping session file into a fresh archive, without editing inputs."""
import sys,zipfile,pandas as pd
from pathlib import Path
def extend(a,b,out):
 with zipfile.ZipFile(a) as x,zipfile.ZipFile(b) as y:
  one=pd.read_csv(x.open('coverage.csv'));two=pd.read_csv(y.open('coverage.csv'))
  if min(two.day)<=max(one.day) or set(one.symbol)!=set(two.symbol):raise ValueError('dates overlap or universe differs')
  with zipfile.ZipFile(out,'x',zipfile.ZIP_DEFLATED) as z:
   for key in ('coverage.csv','candles.csv'):
    p=x.read(key);q=y.read(key)
    assert p.split(b'\n',1)[0].strip()==q.split(b'\n',1)[0].strip()
    z.writestr(key,p.rstrip(b'\r\n')+b'\n'+q.split(b'\n',1)[1])
if __name__=='__main__':extend(*sys.argv[1:])
