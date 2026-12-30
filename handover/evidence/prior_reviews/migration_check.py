import sqlite3,sys,tempfile,importlib.util
from pathlib import Path
def load(name):
    spec=importlib.util.spec_from_file_location(name,Path(name)/'store.py')
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    return mod.Store
old,new=map(load,sys.argv[1:])
with tempfile.TemporaryDirectory() as tmp:
    path=str(Path(tmp)/'paper.db')
    s=old(path)
    s.log_alert("2026-12-18T11:00:00","{}")
    s.set_setting('sentinel','before')
    s.add_trade(day='2026-12-18',symbol='TEST',side='SELL',qty=25,last_signal_at='2026-12-18T11:00:00',entry_price=1000,entry_time='2026-12-18T11:00:00',status='OPEN',book='main',sl_order_id='PAPER-SL-22',sl_price=1015)
    original=s.active_trade()
    s.db.close()
    for j in range(2):
        s=new(path)
        assert all(s.active_trade()[k]==v for k,v in original.items())
        assert s.get_setting('sentinel')=='before'
        result=s.log_unique_alert("2026-12-18T11:05:00","{}","main","same")
        assert (result is None)==bool(j)
        assert len(s.alerts_on('2026-12-18'))==2
        assert s.db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        s.db.close()
print("Synthetic SQLite migration passed twice. Existing alert, settings and open trade preserved. Duplicate ID suppressed after reopen.")
