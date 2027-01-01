import threading

import trial
from test_engine import Bot


def _day(monkeypatch, replay_net, replay_trades, **over):
    b = Bot(monkeypatch, paper_trial_start="2026-11-27", paper_trial_days=2, **over)
    sent = []
    b.app.engine.notify = sent.append
    monkeypatch.setattr(trial, "replay", lambda e, d: dict(net=replay_net, trades=replay_trades))
    monkeypatch.setattr(trial, "weekly", lambda e, s, d: "WEEKLY")
    b.broker.ltp = lambda s: 1000.0
    b.at("11:00")
    b.alert("ADANIGREEN", "1000")
    b.broker.ltp = lambda s: 990.0
    b.at("15:15"); b.tick()                       # square-off closes it with a profit
    return b, sent


def test_trial_waits_until_after_the_square_off_and_runs_once(monkeypatch):
    b, sent = _day(monkeypatch, 0, [])
    monkeypatch.setattr(threading, "Thread", lambda target, args, **k: type("T", (), {"start": lambda s: target(*args)})())
    b.at("15:30"); b.tick()
    assert not any("Paper trial" in m for m in sent)
    b.at("15:40"); b.tick(); b.tick()
    assert sum("Paper trial day 1 of 2" in m for m in sent) == 1


def test_trial_day_matches_the_replay(monkeypatch):
    b, sent = _day(monkeypatch, None, ["ADANIGREEN"])
    e = b.app.engine
    paper = round(e.day_pnl(e.now(), live=False), 2)
    monkeypatch.setattr(trial, "replay", lambda e, d: dict(net=paper + 300, trades=["ADANIGREEN"]))
    b.at("15:40")
    trial.run(e, "2026-11-27")
    assert sent[-1] == "WEEKLY"                   # 27 Nov is a Friday: the full Simulator check follows
    text = sent[-2]
    assert "Paper trial day 1 of 2" in text and "✅ matches" in text and "✅ all fine" in text
    st = trial.state(e.cfg, e.store)
    assert st["day_n"] == 1 and st["verdict"] is None and st["total"] == paper > 0


def test_trial_flags_a_mismatch_and_the_verdict(monkeypatch):
    b, sent = _day(monkeypatch, -5000, ["ADANIGREEN", "SBIN"])
    e = b.app.engine
    b.at("15:40")
    trial.run(e, "2026-11-27")
    assert "DOES NOT MATCH" in sent[-2] and "Replay traded, bot didn't: SBIN" in sent[-2]
    # second day: an open trade left after the square-off is a problem; day 2 of 2 gives the verdict
    b.at("11:00", day=30)
    b.broker.ltp = lambda s: 1000.0
    b.alert("INFY", "1000")
    e.store.trades_on("2026-11-30")   # still OPEN: no tick at the square-off
    b.at("15:40", day=30)
    trial.run(e, "2026-11-30")
    assert "still open after 15:15: INFY" in sent[-2] and "NOT READY" in sent[-2]
    assert sent[-1] == "WEEKLY"                   # the last trial day also runs the full Simulator check
    st = trial.state(e.cfg, e.store)
    assert st["verdict"] == "NOT READY" and st["issue_days"] == ["2026-11-30"]


def test_trial_ready_verdict_and_weekly_text(monkeypatch):
    b, sent = _day(monkeypatch, None, ["ADANIGREEN"])
    e = b.app.engine
    days = {d: dict(day=d, paper=1500.0, trades=["A"], count=60, version="abc1234", rules={"stop_loss_pct": "1.5"},
                    issues=[], replay=1400.0, match=True, only_replay=[], only_paper=[]) for d in ("2026-11-27", "2026-11-30")}
    trial._save(e.store, days)
    st = trial.state(e.cfg, e.store)
    assert st["verdict"] == "READY" and st["total"] == 3000
    res = dict(days=2, taken=dict(net=3000.0, count=4, win_rate=75), advice=dict(
        need=500, base_full=dict(first_half=1000, second_half=2000),
        exit_tests=[dict(title="Stop-loss 2%", delta=900, first_half=1500, second_half=2400, lucky=False),
                    dict(title="Take profit at 1%", delta=800, first_half=500, second_half=3300, lucky=False),
                    dict(title="Pick by the signal model (learned from earlier days)", delta=-200,
                         first_half=900, second_half=1900)]))
    w = trial.weekly_message(res, "2026-11-27", "2026-11-30")
    assert "Stop-loss 2%: +₹900" in w and "Take profit" not in w and "Signal model vs your picking: -₹200" in w


def test_trial_off_and_in_the_simulator(monkeypatch):
    b = Bot(monkeypatch)
    b.at("15:40")
    assert trial.check(b.app.engine) is False and trial.state(b.app.engine.cfg, b.store) is None
    b2 = Bot(monkeypatch, paper_trial_start="2026-11-27")
    b2.app.engine.quiet = True
    assert trial.check(b2.app.engine) is False


def test_trial_replay_uses_the_logged_alerts(monkeypatch):
    from datetime import datetime as _dt
    import simulate_day
    from test_engine import IST

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, **k):
            start = int(_dt(2026, 11, 27, 9, 15, tzinfo=IST).timestamp())
            return {"candles": [[start + 60 * i, 1000 * (1 - 0.001 * min(i, 135)), 0, 0, 1000 * (1 - 0.001 * min(i + 1, 135)), 1]
                                for i in range(375)]}

    class Data:
        def ltp(self, s): return None
        def client(self): return Client()
    b = Bot(monkeypatch, paper_trial_start="2026-11-27")
    b.broker.data = Data()
    simulate_day._candles.clear()
    for hhmm, stocks in (("11:00", "AAA"), ("11:15", "AAA"), ("11:30", "")):
        b.at(hhmm)
        b.alert(stocks, "1000" if stocks else "")
    r = trial.replay(b.app.engine, "2026-11-27")
    assert r["trades"] == ["AAA"] and r["net"] != 0


def test_replay_uses_the_circuit_limits_the_live_bot_saw(monkeypatch):
    from datetime import datetime as _dt
    import simulate_day
    from test_engine import IST
    b = Bot(monkeypatch)
    b.broker.circuits["UNOMINDA"] = (1240.0, 1520.0, 1381.5)     # real limits: far from the lower circuit
    b.broker.ltp = lambda s: 1381.5
    b.at("11:25")
    b.alert("UNOMINDA", "1381.5")
    assert b.store.circuits_on("2026-11-27") == {"UNOMINDA": (1240.0, 1520.0)}
    simulate_day.use_live_circuits(b.store, ["2026-11-27"])
    clock = [_dt(2026, 11, 27, 11, 25, tzinfo=IST)]
    hp = simulate_day.HistoryPrices(object(), "2026-11-27", clock)
    t0 = _dt(2026, 11, 27, 9, 15, tzinfo=IST)
    monkeypatch.setattr(hp, "_load", lambda s: dict(times=[t0], opens=[1390.0], closes=[1381.5], lows=[1375.0],
                                                     highs=[1400.0], prev_close=1444.0))
    monkeypatch.setattr(hp, "_price_at", lambda d, t: 1381.5)
    lo, hi, price, day_lo, day_hi, est = hp.circuit_limits("UNOMINDA")
    assert (lo, hi, price, est) == (1240.0, 1520.0, 1381.5, False)
    simulate_day._live_circuits.clear()


def test_replay_widens_a_circuit_limit_the_stock_went_past(monkeypatch):
    # CUPID 30 Dec: the live bot saw 341.40 / 417.20 (10% of 379.30) in the morning; NSE then widened the band and the
    # stock fell to 303.40 (20%) and then 273. The replay skipped it all day as "at lower circuit (303.40, limit 341.40)".
    from datetime import datetime as _dt
    import simulate_day
    from test_engine import IST
    simulate_day._live_circuits.clear()
    simulate_day._live_circuits[("2026-12-30", "CUPID")] = (341.40, 417.20)
    clock = [_dt(2026, 12, 30, 11, 15, tzinfo=IST)]
    hp = simulate_day.HistoryPrices(object(), "2026-12-30", clock)
    t0 = _dt(2026, 12, 30, 9, 15, tzinfo=IST)
    day = dict(times=[t0], opens=[379.0], closes=[303.4], lows=[303.40], highs=[380.0], prev_close=379.30)
    monkeypatch.setattr(hp, "_load", lambda s: day)
    monkeypatch.setattr(hp, "_price_at", lambda d, t: price[0])
    price = [303.40]                                       # at the 20% limit: still a real circuit
    lo, hi, p, day_lo, day_hi, est = hp.circuit_limits("CUPID")
    assert abs(lo - 303.4) < 0.2 and hi == 417.20 and est
    day.update(lows=[292.0]); price[0] = 292.0             # later: past the 20% limit, so the band is wider again
    lo, hi, p, day_lo, day_hi, est = hp.circuit_limits("CUPID")
    assert lo < 292.0 * 0.99 and est
    b = Bot(monkeypatch)
    b.app.engine.broker = type("B", (), {"circuit_limits": staticmethod(lambda s: hp.circuit_limits(s))})()
    assert b.app.engine._near_circuit("CUPID", "SELL") is None   # tradable, not "at lower circuit"
    simulate_day._live_circuits.clear()


def test_trial_flags_rejected_orders(monkeypatch):
    b = Bot(monkeypatch, paper_trial_start="2026-11-27")
    b.store.add_trade(day="2026-11-27", symbol="IREDA", side="SELL", qty=1, scan_name="x",
                      entry_time="2026-11-27T11:00:00+05:30", last_signal_at="2026-11-27T11:00:00+05:30",
                      status="FAILED", book="main", note="RMS: stock not allowed for intraday short")
    assert any("Groww rejected 1 order(s): IREDA (RMS: stock not allowed" in x for x in trial.day_checks(b.app.engine, "2026-11-27"))


def test_simulator_tests_fewer_slots():
    import dataclasses
    import advisor
    from engine import Book
    from test_engine import make_cfg
    cfg = make_cfg(max_open_trades=3, total_max_open=3)
    vs = {v["key"]: v for v in advisor.entry_exit_variants(cfg, {"main": Book("main", "SELL", 2, 6, 1)})}
    assert "slots=1" in vs and "slots=2" in vs and "slots=3" not in vs
    c = dataclasses.replace(cfg, **vs["slots=1"]["over"])
    assert c.total_max_open == c.max_open_trades == 1 and vs["slots=1"]["settings"]["TOTAL_MAX_OPEN"] == "1"


def test_circuit_band_is_kept_between_runs():
    import simulate_day
    from store import Store

    class G:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def __init__(self, lo, hi): self.lo, self.hi = lo, hi
        def get_quote(self, **k): return {"lower_circuit_limit": self.lo, "upper_circuit_limit": self.hi}
    s = Store(":memory:")
    simulate_day.load_bands(s)
    simulate_day._bands.clear()
    assert simulate_day.circuit_band(G(95.0, 105.0), "AAA", today="2026-12-18") == 0.05
    simulate_day.save_bands(s)
    simulate_day.load_bands(s)
    simulate_day._bands.clear()
    # Groww's quote changed the next evening: the run still uses the band it first read
    assert simulate_day.circuit_band(G(90.0, 110.0), "AAA", today="2026-12-19") == 0.05
    simulate_day.load_bands(Store(":memory:"))
    simulate_day._bands.clear()


def test_long_paper_replay_runs_beside_the_short_trial(monkeypatch):
    from datetime import datetime as _dt
    import simulate_day
    from test_engine import IST, SECRET

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, **k):
            start = int(_dt(2026, 11, 27, 9, 15, tzinfo=IST).timestamp())
            # rises 0.1% a minute until 11:30, so longs win
            return {"candles": [[start + 60 * i, 1000 * (1 + 0.001 * min(i, 135)), 0, 0, 1000 * (1 + 0.001 * min(i + 1, 135)), 1]
                                for i in range(375)]}

    class Data:
        def ltp(self, s): return None
        def client(self): return Client()
    b = Bot(monkeypatch, paper_trial_start="2026-11-27", long_max_open=1)
    b.broker.data = Data()
    simulate_day._candles.clear()
    for hhmm, stocks in (("11:00", "DABUR"), ("11:15", "DABUR"), ("11:30", "")):
        b.at(hhmm)
        b.client.post(f"/webhook-long/{SECRET}", json={"stocks": stocks, "trigger_prices": "1000" if stocks else ""})
    assert not b.store.trades_on("2026-11-27")                       # the real bot traded nothing
    r = trial.long_replay(b.app.engine, "2026-11-27")
    assert r["count"] == 1 and r["net"] > 0 and r["trades"][0].startswith("DABUR +₹")
    text = trial.long_evening(b.app.engine, "2026-11-27", sim=lambda e, d: r)
    assert "Long paper" in text and "1 trade(s)" in text and trial.long_state(b.store)["total"] == r["net"]
    # the short trial's replay ignores the long alerts
    assert trial.replay(b.app.engine, "2026-11-27")["trades"] == []


def test_trial_counts_only_the_live_side_and_reports_paper_longs(monkeypatch):
    from test_engine import both
    b = both(monkeypatch, long_paper=True, paper_trial_start="2026-11-27", fresh_signal_only=False,
             max_open_trades=3, total_max_open=3, long_max_open=1, stop_loss_pct=0)
    e = b.app.engine
    b.broker.ltp = lambda s: 1000.0
    b.at("10:00")
    b.alert("INFY")
    b.along("DABUR")
    b.broker.ltp = lambda s: 1010.0                    # short loses, long wins
    b.at("15:15"); b.tick()
    sent = []
    e.notify = sent.append
    monkeypatch.setattr(trial, "replay", lambda e, d: dict(net=-2100.0, trades=["INFY"]))
    monkeypatch.setattr(trial, "weekly", lambda e, s, d: None)
    b.at("15:40")
    trial.run(e, "2026-11-27")
    rec = trial._log(e.store)["2026-11-27"]
    assert rec["trades"] == ["INFY"] and rec["paper"] < 0          # the trial counts the short only
    long_msg = sent[-1]
    assert long_msg.startswith("📈 Long paper (real time") and "Today: +₹" in long_msg and "1 trade(s)" in long_msg


def test_long_memory_keeps_every_long_signal(tmp_path):
    import simulate_day
    path = str(tmp_path / "long_signals.json")
    mem = simulate_day.load_long_memory(path)
    assert mem == {}
    opps = [dict(book="long", day="2026-11-27", features={"moved": 1.0}, net=100.0),
            dict(book="main", day="2026-11-27", features={"moved": 1.0}, net=50.0),      # shorts aren't remembered
            dict(book="long", day="2026-11-30", features={"moved": 2.0}, net=-80.0)]
    assert simulate_day.save_long_memory(path, mem, opps) == 2
    mem = simulate_day.load_long_memory(path)
    # the same day replayed again replaces that day's signals instead of counting them twice
    assert simulate_day.save_long_memory(path, mem, [dict(book="long", day="2026-11-27", features={"moved": 3.0}, net=5.0)]) == 2
    assert simulate_day.load_long_memory(path)["2026-11-27"] == [[{"moved": 3.0}, 5.0]]


def test_long_weekly_check_runs_on_fridays_with_paper_longs(monkeypatch):
    from test_engine import both, SECRET
    b = both(monkeypatch, long_paper=True, paper_trial_start="2026-11-27", fresh_signal_only=False)
    e = b.app.engine
    b.at("10:00")
    b.along("DABUR")
    seen = {}
    def fake_weekly(engine, start, end, wait=7200, only_books=("main",), msg=None):
        seen.update(start=start, end=end, books=only_books)
        res = dict(days=1, taken=dict(net=1200.0, count=2, win_rate=50), long_model=dict(memory=140, saved=True),
                   advice=dict(base_full=dict(first_half=0, second_half=0), exit_tests=[
                       dict(title="Long model: skip longs it expects below ₹0", delta=-500)]))
        return msg(res, start, end)
    monkeypatch.setattr(trial, "weekly", fake_weekly)
    text = trial.long_weekly(e, "2026-11-27")
    assert seen == dict(start="2026-11-27", end="2026-11-27", books=("long",))
    assert "Weekly long check" in text and "retrained on 140" in text and "and saved" in text
    assert "Long model (skip below ₹0) vs now: −₹500" in text or "Long model (skip below ₹0) vs now:" in text
    e.paper_books = set()
    assert trial.long_weekly(e, "2026-11-27") is None         # long side not on paper: no long check


def test_short_memory_is_kept_apart_from_long(tmp_path):
    import simulate_day
    opps = [dict(book="long", day="2026-11-27", features={"moved": 1.0}, net=100.0),
            dict(book="main", day="2026-11-27", features={"moved": 2.0}, net=50.0),
            dict(day="2026-11-27", features={"moved": 3.0}, net=-20.0)]          # no book = the short side
    p = str(tmp_path / "short_signals.json")
    assert simulate_day.save_long_memory(p, {}, opps, "main") == 2
    assert [y for _, y in simulate_day.load_long_memory(p)["2026-11-27"]] == [50.0, -20.0]


def test_short_only_run_keeps_remembered_long_days_in_the_long_model(monkeypatch):
    """A run with no long signals on a day must not drop that day's remembered long signals from the long model."""
    import datetime as dt
    import simulate_day
    s = dict(count=1, wins=1, losses=0, net=50.0, win_rate=100)
    def fake(base, alerts, client, d, **kw):
        o = dict(book="main", features={"moved": 1.0}, net=50.0, taken=True)
        return dict(day=d.isoformat(), taken=s, missed=dict(s, count=0, net=0.0), all=s, reasons=[], opportunities=[o],
                    current=dict(decisions=[]), alerts=dict(short=1, long=0), rules={}, curves=None)
    monkeypatch.setattr(simulate_day, "simulate", fake)
    monkeypatch.setattr(simulate_day, "drop_day", lambda d: None)
    mem = {"2026-12-17": [[{"moved": 1.0}, 10.0]] * 60, "2026-12-18": [[{"moved": 2.0}, -5.0]] * 60}
    res = simulate_day.simulate_range(type("C", (), {"margin_per_trade": 1})(), {dt.date(2026, 12, 18): []}, None,
                                      prior_long=mem, prior_short={})
    assert res["long_model"]["signals"] == 120      # 18 Dec's long signals stay: the run had none to replace them
    assert res["short_model"]["signals"] == 1


def _two_days(e, **second):
    base = dict(paper=1500.0, trades=["A"], count=60, version="abc1234", rules={"stop_loss_pct": "1.5"},
                issues=[], replay=1400.0, match=True, only_replay=[], only_paper=[])
    days = {"2026-11-27": dict(base, day="2026-11-27"), "2026-11-30": dict(base, day="2026-11-30", **second)}
    trial._save(e.store, days)
    return trial.state(e.cfg, e.store)


def test_trial_not_ready_with_too_few_trades(monkeypatch):
    b, _ = _day(monkeypatch, None, ["ADANIGREEN"])
    st = _two_days(b.app.engine, count=10)
    assert st["verdict"] == "NOT READY" and "only 70 paper trades, at least 100 needed" in st["reasons"][0]


def test_trial_not_ready_when_the_bot_version_changed(monkeypatch):
    b, _ = _day(monkeypatch, None, ["ADANIGREEN"])
    st = _two_days(b.app.engine, version="def5678")
    assert st["verdict"] == "NOT READY" and any("bot version changed" in r for r in st["reasons"])


def test_trial_not_ready_when_a_rule_changed(monkeypatch):
    b, _ = _day(monkeypatch, None, ["ADANIGREEN"])
    st = _two_days(b.app.engine, rules={"stop_loss_pct": "2"})
    assert st["verdict"] == "NOT READY" and any("rules changed during the trial (stop_loss_pct)" in r for r in st["reasons"])


def test_trial_day_records_the_version_and_trade_count(monkeypatch):
    b, _ = _day(monkeypatch, 0, ["ADANIGREEN"])
    rec = trial.evening(b.app.engine, "2026-11-27")
    assert rec["count"] == 1 and rec["version"] == trial._version()


def test_estimated_circuit_is_widened_when_the_price_went_past_it(monkeypatch):
    # SWIGGY 1 Jan (Simulator, no live limits): skipped as "at lower circuit (187.45, limit 195.94, estimated)", i.e.
    # 4% below the estimated limit. An estimate the price already went past must be widened.
    from datetime import datetime as _dt
    import simulate_day
    from test_engine import IST
    simulate_day._live_circuits.clear()
    clock = [_dt(2027, 1, 1, 11, 51, tzinfo=IST)]
    g = type("G", (), {"get_quote": lambda self, **k: None})()
    hp = simulate_day.HistoryPrices(g, "2027-01-01", clock)
    t0 = _dt(2027, 1, 1, 9, 15, tzinfo=IST)
    day = dict(times=[t0], opens=[205.0], closes=[187.45], lows=[180.0], highs=[206.0], prev_close=206.25)
    monkeypatch.setattr(hp, "_load", lambda s: day)
    monkeypatch.setattr(hp, "_price_at", lambda d, t: 187.45)
    monkeypatch.setattr(simulate_day, "circuit_band", lambda g, s: 0.05)      # Groww's band now: 5%
    lo, hi, p, day_lo, day_hi, est = hp.circuit_limits("SWIGGY")
    assert lo <= 180.0 and est                                  # 195.94 -> widened below the day's low
    b = Bot(monkeypatch)
    b.app.engine.broker = type("B", (), {"circuit_limits": staticmethod(lambda s: hp.circuit_limits(s))})()
    assert b.app.engine._near_circuit("SWIGGY", "SELL") is None   # 187.45 is 4% above the widened limit: tradable


def test_estimated_circuit_unchanged_when_the_price_stayed_inside(monkeypatch):
    from datetime import datetime as _dt
    import simulate_day
    from test_engine import IST
    simulate_day._live_circuits.clear()
    clock = [_dt(2027, 1, 1, 11, 51, tzinfo=IST)]
    g = type("G", (), {"get_quote": lambda self, **k: None})()
    hp = simulate_day.HistoryPrices(g, "2027-01-01", clock)
    day = dict(times=[_dt(2027, 1, 1, 9, 15, tzinfo=IST)], opens=[205.0], closes=[197.0], lows=[196.5],
               highs=[206.0], prev_close=206.25)
    monkeypatch.setattr(hp, "_load", lambda s: day)
    monkeypatch.setattr(hp, "_price_at", lambda d, t: 197.0)
    monkeypatch.setattr(simulate_day, "circuit_band", lambda g, s: 0.05)
    lo = hp.circuit_limits("SWIGGY")[0]
    assert lo == 195.94                                          # inside the band: a real "near lower circuit"
