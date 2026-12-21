"""scan_rebuild.py: X_SHORT rebuilt from 5-minute prices, checked against live alerts, replayed (no network)."""
import json
import math
from datetime import date, datetime, time, timedelta

import scan_rebuild as rb
from store import Store
from test_engine import make_cfg, IST

DAY = date(2026, 12, 18)


def series(sym, d1, d2, fall_day=DAY, scale=1.0, skip=()):
    """5-minute candles. FALL drops faster and faster all of fall_day (the scan should catch it in the
    afternoon); any other symbol just wobbles around 1000 (never in the scan)."""
    out, d = [], d1
    while d <= d2:
        if d.weekday() < 5:
            for i in range(75):
                m = 9 * 60 + 15 + 5 * i
                t = datetime.combine(d, time(m // 60, m % 60), IST)
                if t in skip:
                    continue
                falling = sym == "FALL" and d == fall_day
                o = 1000 + 5 * math.sin(i / 3.0 + d.toordinal())
                if falling:
                    o -= 0.003 * (m - 555) ** 2
                c = o - 0.2 if falling else o + 0.1
                out.append((t, o * scale, (max(o, c) + 0.3) * scale, (min(o, c) - 0.3) * scale, c * scale))
        d += timedelta(days=1)
    return out


def hhmm(T):
    return f"{T // 60:02d}:{T % 60:02d}"


# ---------- indicators ----------
def test_indicators_on_a_falling_and_a_rising_market():
    s, v = dict(rb.EMPTY), None
    for i in range(80):
        p = 1000 - i * 2
        s, v = rb.step(s, (p, p + 0.5, p - 2.5, p - 2))
    assert v["aroon"] == 100 and v["dim"] > 30 and v["close"] < v["st"] and v["k"] < -40
    s, v = dict(rb.EMPTY), None
    for i in range(80):
        p = 1000 + i * 2
        s, v = rb.step(s, (p, p + 2.5, p - 0.5, p + 2))
    assert v["aroon"] == 0 and v["dim"] < 5 and v["close"] > v["st"] and v["k"] > 40
    assert not rb.short_ok(v)


def test_step_does_not_change_the_state_it_peeks():
    s = dict(rb.EMPTY)
    for i in range(30):
        s, _ = rb.step(s, (1000 - i, 1001 - i, 999 - i, 1000 - i))
    before = dict(s)
    rb.step(s, (900, 900, 900, 900))
    assert s == before


# ---------- the scan ----------
def test_scan_catches_the_falling_stock_in_the_afternoon_only():
    r = rb.rebuild_stock(series("FALL", date(2026, 11, 1), DAY), [DAY])
    a, b = sorted(r["A"][DAY]), sorted(r["B"][DAY])
    assert a and b and hhmm(a[0]) >= "13:00" and hhmm(b[0]) >= "13:00"
    flat = rb.rebuild_stock(series("FLAT", date(2026, 11, 1), DAY), [DAY])
    assert not flat["A"] and not flat["B"]


def test_only_requested_days_and_the_price_filter():
    before = DAY - timedelta(days=1)
    r = rb.rebuild_stock(series("FALL", date(2026, 11, 1), DAY), [before])
    assert not r["A"].get(DAY)                       # 18 Dec was not asked for
    big = rb.rebuild_stock(series("FALL", date(2026, 11, 1), DAY, scale=2.5), [DAY])
    assert not big["A"] and not big["B"]             # 1 day ago Close above 2000: not in the scan


def test_missing_candle_does_not_shift_the_bigger_candles():
    gap = {datetime(2026, 12, 18, 10, 10, tzinfo=IST)}    # the last 5-min candle of the 9:15 hour is missing
    full = rb.rebuild_stock(series("FALL", date(2026, 11, 1), DAY), [DAY])
    holed = rb.rebuild_stock(series("FALL", date(2026, 11, 1), DAY, skip=gap), [DAY])
    assert sorted(holed["A"][DAY]) == sorted(full["A"][DAY])


# ---------- Groww 5-minute prices, cached ----------
class Groww:
    SEGMENT_CASH, EXCHANGE_NSE, CANDLE_INTERVAL_MIN_5 = "CASH", "NSE", "5minute"

    def __init__(self, limit_days=None):
        self.calls, self.limit_days = [], limit_days

    def get_historical_candles(self, groww_symbol, start_time, end_time, **k):
        d1, d2 = date.fromisoformat(start_time[:10]), date.fromisoformat(end_time[:10])
        self.calls.append((groww_symbol, d1, d2))
        if self.limit_days and (d2 - d1).days + 1 > self.limit_days:
            raise RuntimeError("range too long")
        sym = groww_symbol.split("-", 1)[1]
        return {"candles": [[t.isoformat(), o, h, l, c, 1000] for t, o, h, l, c in series(sym, d1, d2)]}

    def get_historical_candle_data(self, trading_symbol, start_time, end_time, interval_in_minutes=1, **k):
        """The older service: 5-minute candles, or 1-minute prices for the Simulator (each 5-minute candle
        spread over its minutes)."""
        d1, d2 = date.fromisoformat(start_time[:10]), date.fromisoformat(end_time[:10])
        if interval_in_minutes == 5:
            return self.get_historical_candles(f"NSE-{trading_symbol}", start_time, end_time)
        out = []
        for t, o, h, l, c in series(trading_symbol, d1, d2):
            for j in range(5):
                p = o + (c - o) * j / 4
                out.append([(t + timedelta(minutes=j)).isoformat(), p, p, p, p, 1000])
        return {"candles": out}


def test_prices_are_cached_and_only_new_days_downloaded(tmp_path, monkeypatch):
    monkeypatch.setattr(rb._time, "sleep", lambda s: None)
    g = Groww()
    p = rb.Prices(g, str(tmp_path))
    got, err = p.candles("FALL", date(2026, 11, 1), date(2026, 12, 10))
    assert err is None and got and len(g.calls) == 2               # 28 days a request
    n = len(g.calls)
    again, _ = rb.Prices(g, str(tmp_path)).candles("FALL", date(2026, 11, 1), date(2026, 12, 10))
    assert len(g.calls) == n and len(again) == len(got)
    more, _ = rb.Prices(g, str(tmp_path)).candles("FALL", date(2026, 11, 1), DAY)
    assert g.calls[-1][1:] == (date(2026, 12, 11), DAY) and more[-1][0].date() == DAY


def test_prices_ask_smaller_ranges_when_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(rb._time, "sleep", lambda s: None)
    g = Groww(limit_days=10)
    lines = []
    got, err = rb.Prices(g, str(tmp_path), lines.append).candles("FALL", date(2026, 11, 1), DAY)
    assert err is None and got[-1][0].date() == DAY and any("7 days at a time" in l for l in lines)


# ---------- check + replay ----------
def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(rb._time, "sleep", lambda s: None)
    monkeypatch.setattr(rb, "now_ist", lambda: datetime(2026, 12, 20, 12, 0, tzinfo=IST))
    monkeypatch.setattr(rb, "WARM_DAYS", 30)
    import simulate_day as sd
    monkeypatch.setattr(sd._time, "sleep", lambda s: None)
    cfg = make_cfg(max_prior_move_pct=0, stop_loss_pct=0, daily_loss_limit=0, alert_interval_minutes=5,
                   entry_start=time(9, 15))
    cfg.signal_timeout_minutes = 0
    return cfg, Store(str(tmp_path / "t.db")), Groww()


def _log_live(store, pairs):
    by_t = {}
    for T, s in pairs:
        by_t.setdefault(T, []).append(s)
    for T, syms in sorted(by_t.items()):
        at = datetime.combine(DAY, time(T // 60, T % 60, 9), IST)
        store.log_alert(at.isoformat(), json.dumps({"stocks": ",".join(syms), "trigger_prices": ""}), "main")


def test_check_then_replay_when_the_rebuild_matches_live(tmp_path, monkeypatch):
    cfg, store, g = _setup(tmp_path, monkeypatch)
    want = rb.rebuild_stock(series("FALL", date(2026, 11, 1), DAY), [DAY])["A"][DAY]
    _log_live(store, [(T, "FALL") for T in want])
    lines = []
    r = rb.run(cfg, store, g, DAY, DAY, out=lines.append, data_dir=str(tmp_path), universe=["FALL", "FLAT"])
    assert r["best"] == "A" and r["scores"]["A"] == (1.0, 1.0)
    assert any("PASSED" in l for l in lines) and any(l.startswith("TOTAL") for l in lines)
    assert r["replay"]["trades"] and all(o["symbol"] == "FALL" for o in r["replay"]["trades"])
    assert (tmp_path / "rebuild_trades.csv").exists() and (tmp_path / "rebuild_check.txt").exists()


def test_no_replay_when_the_rebuild_does_not_match_live(tmp_path, monkeypatch):
    cfg, store, g = _setup(tmp_path, monkeypatch)
    _log_live(store, [(10 * 60 + 5 * i, "OTHER") for i in range(10)])
    lines = []
    r = rb.run(cfg, store, g, DAY, DAY, out=lines.append, data_dir=str(tmp_path), universe=["FALL", "FLAT"])
    assert "replay" not in r and any("NOT PASSED" in l for l in lines)
    assert any("Not replaying" in l for l in lines) and any("OTHER" in l for l in lines)   # not in the stock list
    forced = rb.run(cfg, store, g, DAY, DAY, out=lines.append, data_dir=str(tmp_path), universe=["FALL", "FLAT"],
                    force=True)
    assert "replay" in forced and any("CAN'T BE TRUSTED" in l for l in lines)


def test_live_alert_times_map_to_their_5_minute_mark():
    assert rb._mark(datetime(2026, 12, 18, 10, 5, 9)) == 10 * 60 + 5
    assert rb._mark(datetime(2026, 12, 18, 10, 4, 58)) == 10 * 60 + 5
    assert rb._mark(datetime(2026, 12, 18, 10, 6, 40)) == 10 * 60 + 5


def test_result_goes_to_telegram_without_progress_lines(tmp_path):
    cfg = make_cfg(telegram_bot_token="tok", telegram_chat_id="1")
    (tmp_path / "rebuild_check.txt").write_text("x")
    sent = []

    class R:
        def raise_for_status(self):
            pass

    def post(url, **k):
        sent.append((url.rsplit("/", 1)[1], k.get("json", {}).get("text") or k["files"]["document"][0]))
        return R()
    lines = ["Rebuilding…", "Prices: 25 of 589", "Prices: 589 of 589", "Variant A: caught 85%",
             "Replaying Day 1 of 2…", "TOTAL 5"]
    text = "\n".join(rb.summary_lines(lines))
    assert "25 of 589" not in text and "589 of 589" in text and "Replaying" not in text and "TOTAL 5" in text
    assert rb.send_telegram(cfg, text, [str(tmp_path / "rebuild_check.txt"), str(tmp_path / "missing.csv")], post)
    assert [s[0] for s in sent] == ["sendMessage", "sendDocument"] and sent[1][1] == "rebuild_check.txt"
    assert not rb.send_telegram(make_cfg(), text, [], post)


def test_check_skips_days_without_prices_and_stocks_not_in_the_list():
    d2 = DAY + timedelta(days=3)
    live = {DAY: {(600, "FALL"), (605, "FALL"), (600, "EMUDHRA")}, d2: {(600, "FALL")}}
    rebuilt = {"A": {DAY: {600: {"FALL": 1}, 605: {"FALL": 1}, 610: {"FALL": 1}}}}
    lines = []
    r = rb.check(rebuilt, live, ["FALL"], lines.append, days={DAY})
    assert r["A"] == (1.0, 2 / 3)
    assert any("no Groww prices yet" in l and str(d2) in l for l in lines)
    assert any("EMUDHRA" in l and "not counted" in l for l in lines)
    assert any("never live most: FALL 1" in l for l in lines)


def test_why_lists_the_conditions_behind_each_mismatch(tmp_path, monkeypatch):
    cfg, store, g = _setup(tmp_path, monkeypatch)
    want = sorted(rb.rebuild_stock(series("FALL", date(2026, 11, 1), DAY), [DAY])["A"][DAY])
    _log_live(store, [(10 * 60, "FALL")] + [(T, "FALL") for T in want[:2]])   # 10:00: the stock was not falling yet
    lines = []
    r = rb.run(cfg, store, g, DAY, DAY, out=lines.append, data_dir=str(tmp_path), universe=["FALL", "FLAT"],
               check_only=True)
    assert "replay" not in r
    text = (tmp_path / "rebuild_why.txt").read_text()
    assert "LIVE ONLY    2026-12-18 10:00 FALL" in text and "REBUILT ONLY" in text
    live_row = next(l for l in text.splitlines() if l.startswith("LIVE ONLY"))
    assert "1h" in live_row and "(-" in live_row             # a failed condition, with how far it missed
    assert any(l.startswith("WHY LIVE ONLY (1)") for l in lines)
    assert any(l.startswith("WHY REBUILT ONLY") for l in lines)


def test_frozen_price_is_not_a_signal():
    """A stock locked at its lower circuit: the price stops moving, %K and %D meet. Chartink sends no alert."""
    s, v = dict(rb.EMPTY), None
    for i in range(80):
        p = 1000 - 0.05 * i * i     # falling faster and faster: %K keeps dropping below %D
        s, v = rb.step(s, (p, p + 0.5, p - 2.5, p - 2))
    assert rb.short_ok(v)
    for i in range(12):
        s, v = rb.step(s, (838, 838, 838, 838))
    assert v["flat"] and not rb.short_ok(v)


def test_calibrate_tries_each_formula_and_restores_the_setting(tmp_path, monkeypatch):
    cfg, store, g = _setup(tmp_path, monkeypatch)
    want = rb.rebuild_stock(series("FALL", date(2026, 11, 1), DAY), [DAY])["A"][DAY]
    _log_live(store, [(T, "FALL") for T in want])
    rb.Prices(g, str(tmp_path / "rebuild")).candles("FALL", DAY - timedelta(days=rb.WARM_DAYS), DAY)
    before = dict(rb.PARAMS)
    lines = []
    rows = rb.run.__globals__["calibrate"](g, ["FALL"], rb.live_pairs(store, DAY, DAY), str(tmp_path), lines.append)
    assert len(rows) == len(rb.CALIBRATE) and rb.PARAMS == before
    mine = next(r for r in rows if r[0] == before)
    assert mine[1:] == (1.0, 1.0)
    assert any("<- now used" in l for l in lines)


def test_final_run_calibrates_then_replays(tmp_path, monkeypatch):
    cfg, store, g = _setup(tmp_path, monkeypatch)
    want = rb.rebuild_stock(series("FALL", date(2026, 11, 1), DAY), [DAY])["A"][DAY]
    _log_live(store, [(T, "FALL") for T in want])
    rb.Prices(g, str(tmp_path / "rebuild")).candles("FALL", DAY - timedelta(days=rb.WARM_DAYS), DAY)
    before = dict(rb.PARAMS)
    lines = []
    try:
        r = rb.final_run(cfg, store, g, DAY, DAY, lines.append, data_dir=str(tmp_path), universe=["FALL", "FLAT"])
    finally:
        rb.PARAMS.clear()
        rb.PARAMS.update(before)
    assert any(l.startswith("STEP 1 of 2") for l in lines) and any(l.startswith("STEP 2 of 2") for l in lines)
    assert "replay" in r and any(l.startswith("TOTAL") for l in lines)
