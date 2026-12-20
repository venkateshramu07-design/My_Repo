from test_engine import Bot, DAY, SECRET
import trial
import pytest

def test_id_replay(monkeypatch):
    b=Bot(monkeypatch)
    url='/webhook/'+SECRET
    body={'stocks':'A','trigger_prices':'1000','event_id':'scan-20261127-1100'}
    b.client.post(url,json=body)
    b.at('11:10')
    assert 'duplicate' in b.client.post(url,json=body).get_json()['result']
    assert len(b.store.alerts_on(DAY))==1
    assert len(b.sides)==1
    body['event_id']='scan-20261127-1110'
    b.client.post(url,json=body)
    assert len(b.store.alerts_on(DAY))==2

@pytest.mark.parametrize("bad",[{},[],{'stocks':None},{'stocks':123},{'stocks':'X','event_id':''}])
def test_bad_body_does_not_exit(monkeypatch,bad):
    b=Bot(monkeypatch)
    b.alert('AAA')
    assert b.client.post('/webhook/'+SECRET,json=bad).status_code==400
    assert b.active['symbol']=='AAA' and len(b.store.alerts_on(DAY))==1

def trialbot(mp):
    b=Bot(mp,paper_trial_start=DAY,paper_trial_days=1,daily_loss_limit=5000)
    b.alert('A')
    b.at('15:15');b.tick()
    b.app.engine.day_pnl=lambda *a,**k:1000
    return b




def test_interruption(monkeypatch):
    b=trialbot(monkeypatch);e=b.app.engine
    monkeypatch.setattr(trial,'evening',lambda *a:1/0)
    trial.run(e,DAY)
    assert b.store.get_setting('paper_trial_checked')!=DAY

def test_nonfinite_replay(monkeypatch):
    b=trialbot(monkeypatch);e=b.app.engine
    r=trial.evening(e,DAY,lambda *a:dict(net=float('nan'),trades=['A']))
    assert r.get('replay_error')
