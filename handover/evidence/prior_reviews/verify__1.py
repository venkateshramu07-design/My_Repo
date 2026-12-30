from replay import *
import sys
folder=Path(sys.argv[1]); root=Path(sys.argv[2])
days,names,x=load(folder/'groww600.zip')
s=dict(np.load(root/'decisions.npz'));meta=json.loads((root/'manifest.json').read_text())
assert fingerprint(folder/'groww600.zip')==meta['input_sha256']
assert all(fingerprint(root/f)==meta[f] for f in ('signals.csv','decisions.npz'))
assert fingerprint('replay.py')==meta['code_sha256']
# Uncapped run: independently rerun entire cross-section with future bars replaced
# from halfway inside a still forming hour, then compare every decision up through that point.
assert meta['cap_file_sha256'] is None
cut=days.index('2026-12-18')*75+17
y=x.copy()
y.reshape(-1,5,len(names))[cut:,:4,:]*=1.4
for a,j,g,m,w,p,gap,info in run(y,warm=meta['hourly_warmup'],limit=cut):
 assert np.array_equal(s['mask'][a,j],m)
 assert np.array_equal(s['status'][a,j],w.astype('u1')+2*p+4*gap+8*g)
print('PASS: future prices changed, unchanged prior decision slots',cut*len(names))
def signature(arr):
 for a,j,g,m,w,p,gap,info in run(arr,warm=100,details=True):
  if a==15 and j==16:
   return np.stack(list(info.values()))
# Truncate a session mid-hour without peeking at later rows.
subset=x[:16,:,:,:3].copy()
original=signature(subset)
subset[-1,17:]=np.nan
np.testing.assert_equal(original,signature(subset))
print('PASS: masked remainder of session leaves all earlier indicator values unchanged')
frame=Frame(1)
for n in range(120):
 h=np.array([300.-n]);l=h-2;c=h-1.9
 frame.step(h,l,c,True)
assert frame.n[0]==120
before=frame.step(h,l,c,False)
for _ in range(8): frame.step(h+500,l,c,False)
after=frame.step(h,l,c,False)
np.testing.assert_equal(before[1],after[1])
assert frame.n[0]==120 and after[1][6][0]==100 and after[1][7][0]==0
assert after[1][0][0]<-40 and after[1][4][0]>30 and after[1][5][0]>c[0]
print('PASS: repeated previews never commit; declining series directional indicators')
assert clock(1)=='09:20' and clock(75)=='15:30'
assert not ((s['status']&8>0)&(s['status']&4>0)).any()
assert not ((s['status']&8>0)&(s['mask']!=2**25-1)).any()
print('PASS: clock, same-session gap blocking, 25 technical conditions')
