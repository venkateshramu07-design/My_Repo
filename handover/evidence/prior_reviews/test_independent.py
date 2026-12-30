"""Offline acceptance criteria, including the requested shared daily loss limit."""
from test_engine import Bot,both,DAY
import trial

def test_uncertain_stop(monkeypatch):
    b=Bot(monkeypatch)
    real=b.broker.stop_loss_order
    refs=[]
    def no_ack(symbol,side,qty,trigger,ref,limit=None):
        real(symbol,side,qty,trigger,ref,limit=limit)
        refs.append(ref)
        raise TimeoutError("accepted but response lost")
    b.broker.stop_loss_order=no_ack
    b.alert('AAA')
    b.tick()
    assert len(refs)==1, f'{len(refs)} submissions after missing stop acknowledgement'

def test_unresolved_entry(monkeypatch):
    b=Bot(monkeypatch,stop_loss_pct=0)
    refs=[]
    def lost(symbol,side,qty,ref):
        refs.append(ref)
        raise TimeoutError('unknown entry state')
    monkeypatch.setattr('engine.time.sleep',lambda _:None)
    b.broker.market_order=lost
    b.broker.resolve_reference=lambda ref:None
    b.broker.net_position=lambda s:None
    b.alert('AAA')
    b.at('11:05')
    b.alert('AAA')
    assert len(refs)==1, f'{len(refs)} submissions with unresolved order and position'

def test_shared_limit(monkeypatch):
    b=both(monkeypatch,long_paper=True,daily_loss_limit=5000,stop_loss_pct=1.5,margin_per_trade=40000,fresh_signal_only=False)
    b.broker.ltp=lambda s:1000
    b.alert('AAA');b.along('BBB')
    e=b.app.engine
    b.broker.ltp=lambda s:1013 if s=='AAA' else 987
    assert len(b.store.active_trades())==2
    assert e.day_pnl() < -5000
    assert e.check_loss_limit(), f'combined {e.day_pnl():.2f} exceeded limit'

def test_trial_stock_disagreement(monkeypatch):
    b=Bot(monkeypatch,paper_trial_start=DAY,paper_trial_days=1,daily_loss_limit=5000)
    b.alert('AAA');b.at('15:15');b.tick()
    e=b.app.engine
    e.day_pnl=lambda *a,**kw:1000
    rec=trial.evening(e,DAY,lambda *a:dict(net=1000,trades=['BBB']))
    assert rec['only_paper']==['AAA'] and rec['only_replay']==['BBB']
    assert trial.state(e.cfg,b.store)['verdict']!='READY'

def test_loss_overshoot(monkeypatch):
    b=Bot(monkeypatch,paper_trial_start=DAY,paper_trial_days=1,daily_loss_limit=5000)
    b.alert('AAA');b.at('15:15');b.tick()
    e=b.app.engine
    e.day_pnl=lambda *a,**kw:-5200
    r=trial.evening(e,DAY,lambda *a:dict(net=-5200,trades=['AAA']))
    assert any('beyond' in s for s in r['issues'])

def test_rules_changed(monkeypatch):
    b=Bot(monkeypatch,paper_trial_start=DAY,paper_trial_days=2)
    e=b.app.engine
    trial._save(b.store,{d:dict(day=d,paper=300,match=True,replay=300,issues=[],trades=['AAA'],miss_threshold=k,
        rules={'exit_after_missed':str(k)},execution_match=True) for d,k in [(DAY,3),('2026-11-30',5)]})
    assert trial.state(e.cfg,b.store)['verdict']!='READY'

def test_stale_quote_blocks_new_exposure(monkeypatch):
    b=Bot(monkeypatch,max_open_trades=2,daily_loss_limit=5000)
    b.broker.ltp=lambda s:1000
    b.alert('AAA');e=b.app.engine
    e.day_pnl()
    b.at('11:30')
    b.broker.ltp=lambda s:None if s=='AAA' else 1000
    b.alert('AAA,BBB')
    assert len(b.store.active_trades())==1
