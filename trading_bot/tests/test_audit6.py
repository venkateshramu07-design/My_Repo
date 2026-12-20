"""Consolidated review of 20 Dec (the reviewer's system tests, unchanged). Left out on purpose, as risk-policy
decisions for the owner: test_loss_gap (reserve each trade's stop risk inside the daily limit) and
test_combined_caps (one slot cap across the real short book and the paper long book)."""
from test_engine import Bot,both,SECRET,DAY
from concurrent.futures import ThreadPoolExecutor
import pytest,random,json
from broker import PaperBroker
from engine import Engine

def test_repeat_symbol(monkeypatch):
 b=Bot(monkeypatch,max_open_trades=3)
 b.alert('AAA,AAA,BBB')
 print(b.sides)
 assert len([x for x in b.sides if x[1]=='AAA'])==1

def test_blank_price_alignment(monkeypatch):
 b=Bot(monkeypatch,max_open_trades=3)
 b.alert('AAA,,BBB','1000,500,1250')
 print(b.sides)
 assert not any(s=='BBB' and q!=80 for _,s,q in b.sides)

def test_concurrent_retries(monkeypatch):
 b=Bot(monkeypatch,max_open_trades=3)
 def call(i):
    with b.app.test_client() as c:
        return c.post('/webhook/'+SECRET,json={'stocks':'AAA','trigger_prices':'1000','event_id':'dedup'}).status_code
 with ThreadPoolExecutor(8) as pool:assert set(pool.map(call,range(32)))=={200}
 assert len(b.sides)==len(b.store.alerts_on(DAY))==1

def test_pending_inbox_restart(monkeypatch):
 b=Bot(monkeypatch)
 p={'event_id':'interrupted','stocks':'AAA','trigger_prices':'1000'}
 b.store.log_unique_alert(b.app.engine.now().isoformat(),json.dumps(p),'main',p['event_id'])
 e=Engine(b.app.engine.cfg,PaperBroker(b.app.engine.cfg),b.store)
 e.tick()
 res=b.client.post('/webhook/'+SECRET,json=p)
 print(res.json,b.store.alerts_with_results(DAY))
 assert b.store.alerts_with_results(DAY)[0][-1] is not None

def test_partial_stop_cancellation(monkeypatch):
 b=Bot(monkeypatch)
 b.alert('AAA')
 oid=b.active['sl_order_id']
 b.broker.positions['AAA']=-60
 b.broker.stops[oid]['status']='CANCELLED'
 orig=b.broker.order_state
 b.broker.order_state=lambda x: ('CANCELLED',40,1020) if x==oid else orig(x)
 b.tick();b.tick()
 print(b.broker.stops)
 assert sum(s['qty'] for s in b.broker.stops.values() if s['status']=='OPEN')<=60

def test_one_book_limit(monkeypatch):
 b=Bot(monkeypatch,max_open_trades=3,max_trades_per_day=10,stop_loss_pct=1.5)
 for i in range(8):
    b.at('11:%02d'%(i*5));b.alert(','.join('S'+str(i*4+j) for j in range(4)))
    assert len(b.store.active_trades())<=3
 assert b.store.count_trades(DAY,'main')==10

@pytest.mark.parametrize('hhmm,day,count',[('10:59',27,0),('11:00',27,1),('14:59',27,1),('15:00',27,0),('12:00',28,0),('12:00',29,0)])
def test_gate(monkeypatch,hhmm,day,count):
 b=Bot(monkeypatch);b.at(hhmm,day);b.alert('AAA');assert len(b.sides)==count

def test_report_lifecycle(monkeypatch):
 b=Bot(monkeypatch)
 b.alert('AAA')
 for url in ['/health','/heartbeat','/dashboard/'+SECRET,'/api/dashboard/'+SECRET,'/api/report/'+SECRET]:
    assert b.client.get(url).status_code==200
 assert b.client.get('/api/report/'+SECRET+'?day=bad').status_code==400
 assert b.client.post('/api/panic/'+SECRET).json['ok']
 b.at('11:05');b.alert('BBB');assert not b.active
 b.client.post('/api/resume/'+SECRET);b.at('11:10');b.alert('BBB');assert b.active
 b.at('15:15');b.tick();assert not b.active and not any(b.broker.positions.values())

@pytest.mark.parametrize('seed',range(10))
def test_day_sequence(monkeypatch,seed):
 b=Bot(monkeypatch,max_open_trades=3,exit_after_missed=2,alert_interval_minutes=5,signal_timeout_minutes=0)
 rng=random.Random(seed)
 for k in range(24):
    b.at('%02d:%02d'%(11+k//12,k%12*5))
    b.alert(','.join(rng.sample(list('ABCDEFG'),rng.randrange(6))))
    b.tick()
    trades=b.store.active_trades()
    assert len(trades)<=3 and b.store.count_trades(DAY,'main')<=10
    assert {s:q for s,q in b.broker.positions.items() if q}=={t['symbol']:-t['qty'] for t in trades}
    assert {t['sl_order_id'] for t in trades}=={i for i,s in b.broker.stops.items() if s['status']=='OPEN'}
 b.at('15:15');b.tick()
 assert not b.store.active_trades() and not any(b.broker.positions.values())

def test_never_started_timer(monkeypatch):
 import watchdog,io
 monkeypatch.setattr(watchdog.urllib.request,'urlopen',lambda *a,**kw:io.BytesIO(b'{"loop_age":null}'))
 assert any(watchdog.check() for _ in range(5))

@pytest.mark.parametrize('key',['daily_loss_limit','margin_per_trade','stop_loss_pct'])
def test_finite_config(key):
 from test_engine import make_cfg
 with pytest.raises(ValueError):make_cfg(**{key:float('nan')}).validate()

def test_scorer(monkeypatch):
 import scorer
 k=scorer.FEATURES[0]
 rows=[({k:i},i*100,j) for j in range(40) for i in [-1,1]]
 model=scorer.fit(rows,min_signals=10)
 assert model and scorer.score(model,{k:1})>scorer.score(model,{k:-1})
 assert not scorer.fit(rows[:2],min_signals=10)
 b=Bot(monkeypatch)
 e=b.app.engine
 e.current_model=lambda:model
 e._feat={'A':{k:-1},'B':{k:1}}
 assert e.model_pick([('A',100),('B',100)])[0][0][0]=='B'

def test_fallback_list(monkeypatch):
 b=Bot(monkeypatch,pick_order='model')
 b.app.engine.current_model=lambda:None
 b.alert('ZZZ,AAA')
 assert b.active['symbol']=='ZZZ'

def test_missing_quotes(monkeypatch):
 b=Bot(monkeypatch)
 b.alert('AAA','nan')
 assert not b.active

def test_reconcile_net(monkeypatch):
 import dashboard
 b=Bot(monkeypatch)
 b.broker.ltp=lambda s:1000
 b.alert('AAA')
 b.broker.ltp=lambda s:990
 b.at('11:05');b.alert('')
 r=dashboard._trade_row(b.store.trades_on(DAY)[0])
 assert r['gross']==1000 and r['charges']>0 and abs(r['net']-b.app.engine.day_pnl())<0.02

def test_late_alert(monkeypatch):
 b=Bot(monkeypatch)
 b.at('14:59')
 e=b.app.engine
 actual=e.stretch
 def slow(*a,**kw):
    b.at('15:01')
    return actual(*a,**kw)
 e.stretch=slow
 b.alert('AAA')
 assert not b.broker.orders


# ---- mine ----
def test_fresh_restart_is_not_stuck_but_never_started_is(monkeypatch):
    import watchdog, io
    for body, bad in [(b'{"loop_age":null,"uptime":30}', False), (b'{"loop_age":null,"uptime":600}', True),
                      (b'{"loop_age":5,"uptime":600}', False)]:
        monkeypatch.setattr(watchdog.urllib.request, 'urlopen', lambda *a, body=body, **kw: io.BytesIO(body))
        assert bool(watchdog.check()) == bad


def test_part_filled_stop_counts_in_the_day_pnl(monkeypatch):
    b = Bot(monkeypatch)
    b.alert('AAA')
    oid = b.active['sl_order_id']
    b.broker.positions['AAA'] = -60
    b.broker.stops[oid]['status'] = 'CANCELLED'
    orig = b.broker.order_state
    b.broker.order_state = lambda x: ('CANCELLED', 40, 1020) if x == oid else orig(x)
    b.tick()
    rows = b.store.trades_on(DAY)
    part = [t for t in rows if t['status'] == 'CLOSED']
    assert len(part) == 1 and part[0]['qty'] == 40 and part[0]['exit_price'] == 1020
    assert b.active['qty'] == 60 and b.store.count_trades(DAY, 'main') == 1   # not a new trade
    assert b.app.engine.day_pnl(live=False) < -800                          # the 40 shares' loss is counted


def test_prices_that_dont_line_up_are_not_used(monkeypatch):
    from engine import Engine
    assert Engine.parse_alert({'stocks': 'AAA,BBB', 'trigger_prices': '1000'}) == [('AAA', None), ('BBB', None)]
    assert Engine.parse_alert({'stocks': 'AAA, ,BBB,aaa', 'trigger_prices': '1,2,3,4'}) == [('AAA', 1.0), ('BBB', 3.0)]
    assert Engine.parse_alert({'stocks': 'AAA', 'trigger_prices': ''}) == [('AAA', None)]
