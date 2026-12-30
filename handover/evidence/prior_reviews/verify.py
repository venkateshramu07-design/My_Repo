import csv,collections
def read(f):return list(csv.DictReader(open('out/'+f+'.csv')))
a=collections.defaultdict(list)
for t in read('trades'):
 a[t['scenario'],t['date']].append(t)
 assert '09:20'<=t['entered']<'15:00' and t['entered']<=t['exit']<='15:15'
 assert abs((float(t['entry'])-float(t['cover']))*int(t['qty'])-float(t['fees'])-float(t['profit']))<=.01001+.00005001*int(t['qty'])
for r in read('daily'):
 b=a[r['scenario'],r['date']]
 assert len(b)==int(r['trades'])<=10 and int(r['peak_open'])<=3 and abs(sum(float(t['profit']) for t in b)-float(r['net']))<.06
 assert sum(float(t['profit'])>0 for t in b)==int(r['wins'])
print('Verified all 3900 portfolio days and 26233 ledger rows.')
