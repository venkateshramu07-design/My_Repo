import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import engine as engine_mod  # noqa: E402
from app import create_app  # noqa: E402
from broker import IST, PaperBroker  # noqa: E402
from config import Config  # noqa: E402
from store import Store  # noqa: E402

SECRET = "test-secret-1234567890"
DAY = "2026-11-27"  # a Friday


def t(s):
    return datetime.strptime(s, "%H:%M").time()


def make_cfg(**over):
    base = dict(
        dry_run=True, trading_enabled=True, webhook_secret=SECRET, groww_api_key="", groww_totp_secret="",
        groww_api_secret="", side="SELL", margin_per_trade=20000, leverage=5, exchange="NSE",
        entry_start=t("11:00"), entry_end=t("15:00"), square_off_time=t("15:15"), signal_timeout_minutes=16, max_trades_per_day=10, stop_loss_pct=2, fresh_signal_only=False, max_prior_move_pct=3, max_open_trades=1,
        telegram_bot_token="", telegram_chat_id="", db_path=":memory:",
    )
    base.update(over)
    return Config(**base)


class Bot:
    def __init__(self, monkeypatch, **over):
        self.mp = monkeypatch
        cfg = make_cfg(**over)
        self.broker, self.store = PaperBroker(cfg), Store(":memory:")
        self.app = create_app(cfg, self.broker, self.store, start_timer=False, background=False)
        self.client = self.app.test_client()
        self.at("11:00")

    def at(self, hhmm, day=27):
        h, m = map(int, hhmm.split(":"))
        self.mp.setattr(engine_mod, "now_ist", lambda: datetime(2026, 11, day, h, m, tzinfo=IST))

    def alert(self, stocks, prices=None, scan="Short scan"):
        prices = prices or ",".join("1000" for _ in stocks.split(",")) if stocks else ""
        r = self.client.post(f"/webhook/{SECRET}", json={"stocks": stocks, "trigger_prices": prices, "scan_name": scan})
        return r.get_json()["result"]

    def tick(self):
        self.app.engine.tick()

    @property
    def sides(self):
        return [(o["side"], o["symbol"], o["qty"]) for o in self.broker.orders]

    @property
    def active(self):
        return self.store.active_trade()


@pytest.fixture
def bot(monkeypatch):
    return Bot(monkeypatch)


def test_wrong_secret_rejected(bot):
    assert bot.client.post("/webhook/wrong", json={"stocks": "INFY"}).status_code == 404
    assert bot.broker.orders == []


def test_enters_short_100_and_holds_while_signal_repeats(bot):
    bot.at("11:05")
    assert bot.alert("ADANIGREEN", "1000") == "entered SELL ADANIGREEN x100"
    for minute in ("11:20", "11:35", "11:50"):
        bot.at(minute)
        assert "holding ADANIGREEN" in bot.alert("ADANIGREEN,INFY")
        bot.tick()
    assert bot.sides == [("SELL", "ADANIGREEN", 100)]


def test_exits_when_alert_no_longer_contains_stock(bot):
    bot.at("11:05")
    bot.alert("ADANIGREEN", "1000")
    bot.at("11:10")
    bot.alert("INFY", "1000")  # same scan, ADANIGREEN gone -> exit, then INFY is a fresh signal
    assert bot.sides == [("SELL", "ADANIGREEN", 100), ("BUY", "ADANIGREEN", 100), ("SELL", "INFY", 100)]
    closed = bot.store.trades_on(DAY)[0]
    assert closed["exit_reason"] == "signal no longer true"


def test_exits_when_signals_stop_arriving(bot):
    bot.at("11:05")
    bot.alert("ADANIGREEN")
    bot.at("11:21")
    bot.tick()
    assert bot.active is not None  # exactly 16 min: still in
    bot.at("11:22")
    bot.tick()
    assert bot.active is None
    assert bot.sides[-1] == ("BUY", "ADANIGREEN", 100)


def test_only_one_trade_at_a_time(bot):
    bot.at("11:05")
    bot.alert("ADANIGREEN,INFY,TCS")
    assert bot.sides == [("SELL", "ADANIGREEN", 100)]
    bot.alert("ADANIGREEN,TCS")
    assert len(bot.sides) == 1


def test_entry_window_11_to_3(bot):
    bot.at("10:59")
    assert "outside entry window" in bot.alert("ADANIGREEN")
    bot.at("15:00")
    assert "outside entry window" in bot.alert("ADANIGREEN")
    bot.at("11:00", day=28)  # Saturday
    assert "weekend" in bot.alert("ADANIGREEN")
    assert bot.broker.orders == []


def test_trade_opened_before_3_held_after_3_and_closed_at_315(bot):
    bot.at("14:58")
    bot.alert("ADANIGREEN")
    for minute in ("15:00", "15:14"):
        bot.at(minute)
        assert "holding" in bot.alert("ADANIGREEN")
        bot.tick()
    assert bot.active is not None
    bot.at("15:15")
    bot.tick()
    assert bot.active is None
    assert bot.store.trades_on(DAY)[0]["exit_reason"] == "15:15 square-off"


def test_after_exit_no_new_entry_after_3pm(bot):
    bot.at("14:58")
    bot.alert("ADANIGREEN")
    bot.at("15:05")
    assert "no entry" in bot.alert("INFY")
    assert bot.sides == [("SELL", "ADANIGREEN", 100), ("BUY", "ADANIGREEN", 100)]


def test_alert_from_other_scan_does_not_close_trade(bot):
    bot.at("11:05")
    bot.alert("ADANIGREEN", scan="Short scan")
    assert "another scan" in bot.alert("INFY", scan="Some other scan")
    assert bot.active["symbol"] == "ADANIGREEN"


def test_does_not_buy_back_if_closed_by_hand(bot):
    bot.at("11:05")
    bot.alert("ADANIGREEN")
    bot.broker.positions["ADANIGREEN"] = 0  # you closed it in the Groww app
    bot.at("11:10")
    bot.alert("INFY")
    assert ("BUY", "ADANIGREEN", 100) not in bot.sides


def test_failed_exit_keeps_trade_open_and_retries(bot, monkeypatch):
    bot.at("11:05")
    bot.alert("ADANIGREEN")
    real = bot.broker.market_order
    monkeypatch.setattr(bot.broker, "market_order", lambda *a: (_ for _ in ()).throw(RuntimeError("network")))
    bot.at("11:30")
    bot.tick()
    assert bot.active is not None
    monkeypatch.setattr(bot.broker, "market_order", real)
    bot.tick()
    assert bot.active is None


def test_failed_signal_exit_is_retried_on_next_tick(bot, monkeypatch):
    bot.at("11:05")
    bot.alert("INFY", "1000")
    real = bot.broker.market_order
    monkeypatch.setattr(bot.broker, "market_order", lambda *a: (_ for _ in ()).throw(RuntimeError("network")))
    bot.at("11:20")
    assert "failed" in bot.alert("TCS")
    monkeypatch.setattr(bot.broker, "market_order", real)
    bot.at("11:21")  # well before the 16-minute timeout
    bot.tick()
    assert bot.active is None
    assert bot.store.trades_on(DAY)[0]["exit_reason"] == "signal no longer true"


def test_manual_exit_endpoint(bot):
    bot.at("11:05")
    bot.alert("ADANIGREEN")
    r = bot.client.post(f"/exit/{SECRET}").get_json()
    assert r["ok"] and r["halted_at"]                    # Exit also stops new trades, like the panic button
    assert bot.active is None


def test_buy_side_also_works(monkeypatch):
    b = Bot(monkeypatch, side="BUY", margin_per_trade=2000)
    b.at("12:00")
    b.alert("INFY")
    b.at("12:05")
    b.alert("TCS")
    assert b.sides[:2] == [("BUY", "INFY", 10), ("SELL", "INFY", 10)]


def test_quantity_from_fixed_margin(monkeypatch):
    b = Bot(monkeypatch, margin_per_trade=25000, leverage=5)
    b.at("11:05")
    assert b.alert("ADANIGREEN", "1327.6") == "entered SELL ADANIGREEN x94"  # 25000*5/1327.6 = 94.1
    b.at("11:10")
    b.alert("CHEAPSTOCK", "200")  # ADANIGREEN dropped -> exit; new trade sized at 625
    assert b.sides[-1] == ("SELL", "CHEAPSTOCK", 625)


def test_skips_when_margin_too_small_or_no_price(monkeypatch):
    b = Bot(monkeypatch, margin_per_trade=100, leverage=5)
    b.at("11:05")
    assert "margin too small" in b.alert("MRF", "130000")
    assert "no price" in b.alert("INFY", "abc")
    assert b.broker.orders == []


def test_one_trade_a_day_from_10(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:10"), max_trades_per_day=1)
    b.at("10:00")  # alert for the 9:45 candle: too early
    assert "outside entry window" in b.alert("TCS")
    b.at("10:15")  # first alert for a signal candle at/after 10:00
    assert b.alert("FIVESTAR", "405.8") == "entered SELL FIVESTAR x246"
    b.at("10:30")
    b.alert("FIVESTAR")
    b.at("10:45")
    b.alert("INFY")  # FIVESTAR gone -> exit; INFY must NOT be traded (one a day)
    assert b.active is None
    assert b.sides == [("SELL", "FIVESTAR", 246), ("BUY", "FIVESTAR", 246)]
    b.at("12:00")
    assert "already took 1 trade(s) today" in b.alert("INFY")
    b.at("10:15", day=30)  # next trading day: trades again
    assert "entered" in b.alert("INFY")


def test_failed_entry_does_not_use_up_the_days_trade(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:10"), max_trades_per_day=1)
    real = b.broker.market_order
    monkeypatch.setattr(b.broker, "market_order", lambda *a: (_ for _ in ()).throw(RuntimeError("rejected")))
    b.at("10:15")
    assert "entry failed" in b.alert("INFY")
    monkeypatch.setattr(b.broker, "market_order", real)
    b.at("10:30")
    assert "entered" in b.alert("INFY")


def test_stop_loss_placed_2pct_above_short_entry(bot):
    bot.at("11:05")
    bot.alert("INFY", "1000")
    tr = bot.active
    assert tr["sl_price"] == 1020.0
    stop = bot.broker.stops[tr["sl_order_id"]]
    assert (stop["side"], stop["qty"], stop["trigger"], stop["status"]) == ("BUY", 100, 1020.0, "OPEN")


def test_signal_exit_cancels_stop_and_buys_back_once(bot):
    bot.at("11:05")
    bot.alert("INFY", "1000")
    sl = bot.active["sl_order_id"]
    bot.at("11:20")
    bot.alert("TCS")
    assert bot.broker.stops[sl]["status"] == "CANCELLED"
    assert bot.sides[:2] == [("SELL", "INFY", 100), ("BUY", "INFY", 100)]
    assert bot.broker.positions["INFY"] == 0


def test_stop_hit_closes_trade_without_extra_order(bot):
    bot.at("11:05")
    bot.alert("INFY", "1000")
    sl = bot.active["sl_order_id"]
    bot.broker.trigger_stop(sl, 1020.5)
    bot.at("11:10")
    bot.tick()
    assert bot.active is None
    closed = bot.store.trades_on(DAY)[0]
    assert (closed["exit_reason"], closed["exit_price"]) == ("2% stop-loss", 1020.5)
    assert bot.sides == [("SELL", "INFY", 100)]  # Groww's stop order did the buy-back
    assert bot.broker.positions["INFY"] == 0


def test_stop_hit_seen_at_next_alert_is_not_bought_twice(bot):
    bot.at("11:05")
    bot.alert("INFY", "1000")
    bot.broker.trigger_stop(bot.active["sl_order_id"], 1021)
    bot.at("11:20")
    bot.alert("TCS")  # INFY gone; stop already filled -> no second buy
    assert ("BUY", "INFY", 100) not in bot.sides
    assert bot.store.trades_on(DAY)[0]["exit_reason"] == "2% stop-loss"


def test_failed_stop_order_is_retried_and_trade_continues(bot, monkeypatch):
    real = bot.broker.stop_loss_order
    monkeypatch.setattr(bot.broker, "stop_loss_order", lambda *a: (_ for _ in ()).throw(RuntimeError("busy")))
    bot.at("11:05")
    assert "entered" in bot.alert("INFY", "1000")
    assert bot.active["sl_order_id"] is None
    monkeypatch.setattr(bot.broker, "stop_loss_order", real)
    # the failed stop is first looked up at Groww by its reference; not found for STOP_LOOKUP_GRACE_SECONDS,
    # it counts as never sent and a new one is placed (0 here, so the test doesn't wait)
    monkeypatch.setattr(bot.app.engine, "STOP_LOOKUP_GRACE_SECONDS", 0)
    bot.at("11:06")
    bot.tick()
    assert bot.active["sl_price"] == 1020.0 and len(bot.broker.stops) == 1


def test_stop_loss_can_be_turned_off(monkeypatch):
    b = Bot(monkeypatch, stop_loss_pct=0)
    b.at("11:05")
    b.alert("INFY", "1000")
    assert b.active["sl_order_id"] is None and b.broker.stops == {}


def test_stop_price_rounding():
    from engine import Engine
    e = Engine(make_cfg(), None, None)
    assert e.stop_price(405.8, "SELL") == 414.0      # 413.916 -> next 0.10
    assert e.stop_price(17.28, "SELL") == 17.7       # 17.6256 -> 17.70
    assert e.stop_price(5100, "SELL") == 5202.0


def test_fresh_signal_only_skips_stocks_already_in_scan(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:10"), entry_end=t("11:15"), max_trades_per_day=1, fresh_signal_only=True)
    b.at("9:45")
    b.alert("WABAG,MANYAVAR")
    b.at("10:00")
    b.alert("WABAG,MANYAVAR")
    b.at("10:15")
    assert "no fresh signal" in b.alert("WABAG,MANYAVAR")   # both were already there
    b.at("10:30")
    assert b.alert("WABAG,LLOYDSME", "1815,1648") == "entered SELL LLOYDSME x60"  # LLOYDSME is new


def test_fresh_signal_after_a_gap_counts_as_new(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:10"), entry_end=t("11:15"), max_trades_per_day=1, fresh_signal_only=True)
    b.at("9:45")
    b.alert("INFY")
    # no alert at 10:00 / 10:15 (scan was empty), INFY reappears at 10:30
    b.at("10:30")
    assert "entered SELL INFY" in b.alert("INFY")


def test_fresh_signal_ignores_other_scans(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:10"), entry_end=t("11:15"), max_trades_per_day=1, fresh_signal_only=True)
    b.at("10:00")
    b.alert("INFY", scan="Other scan")
    b.at("10:15")
    assert "entered SELL INFY" in b.alert("INFY")


def test_morning_window_ends_at_1115(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:10"), entry_end=t("11:15"), max_trades_per_day=1, fresh_signal_only=True)
    b.at("11:15")
    assert "outside entry window" in b.alert("INFY")
    b.at("11:00")
    assert "entered" in b.alert("TCS")


def test_skips_stock_already_down_more_than_3pct(bot):
    bot.broker.day_change["INFY"] = -3.08
    bot.broker.day_change["TCS"] = -1.2
    bot.at("11:05")
    assert bot.alert("INFY,TCS", "1074.6,2000") == "entered SELL TCS x50; skipped INFY (already fallen 3.1% today)"


def test_all_fresh_stocks_too_far_down_means_wait(bot):
    bot.broker.day_change["INFY"] = -3.5
    bot.at("11:05")
    result = bot.alert("INFY", "1074.6")
    assert result.startswith("no entry: skipped INFY (already fallen 3.5% today)")
    assert bot.broker.orders == []
    bot.at("11:20")
    assert "entered SELL WIPRO" in bot.alert("WIPRO", "200")  # next signal can still trade


def test_exactly_3pct_is_allowed_and_unknown_change_trades(bot):
    bot.broker.day_change["INFY"] = -3.0
    bot.at("11:05")
    assert "entered SELL INFY" in bot.alert("INFY", "1000")


def test_prior_move_rule_can_be_turned_off(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0)
    b.broker.day_change["INFY"] = -6
    b.at("11:05")
    assert "entered SELL INFY" in b.alert("INFY", "1000")


def test_option_a_two_trades_a_day_one_at_a_time(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("09:40"), entry_end=t("11:30"), max_trades_per_day=2,
            fresh_signal_only=True, max_prior_move_pct=0)
    b.at("9:30")
    assert "outside entry window" in b.alert("TCS")
    b.at("9:45")
    assert "entered SELL INFY" in b.alert("TCS,INFY")  # TCS was in the 9:30 alert, INFY is fresh
    b.at("10:00")
    assert "holding INFY" in b.alert("INFY,WIPRO")       # still in trade: WIPRO ignored
    b.at("10:15")
    assert "entered SELL WIPRO" not in b.alert("WIPRO")  # INFY exits; WIPRO is not fresh any more
    assert b.active is None
    b.at("10:30")
    assert "entered SELL HCLTECH" in b.alert("WIPRO,HCLTECH")  # 2nd trade of the day
    b.at("10:45")
    b.alert("SBIN")                                       # HCLTECH exits; SBIN fresh but limit reached
    assert b.active is None
    assert [s for s in b.sides if s[0] == "SELL"] == [("SELL", "INFY", 100), ("SELL", "HCLTECH", 100)]


def two_four(monkeypatch, **over):
    kw = dict(entry_start=t("09:40"), entry_end=t("11:30"), max_trades_per_day=4, max_open_trades=2,
              fresh_signal_only=True, max_prior_move_pct=0)
    kw.update(over)
    return Bot(monkeypatch, **kw)


def test_two_fresh_signals_open_at_the_same_time(monkeypatch):
    b = two_four(monkeypatch)
    b.at("9:45")
    r = b.alert("EXIDEIND,MEDANTA,TCS")
    assert "entered SELL EXIDEIND" in r and "entered SELL MEDANTA" in r and "skipped TCS: max 2 open trades reached" in r
    assert len(b.store.active_trades()) == 2
    stops = [s for s in b.broker.stops.values() if s["status"] == "OPEN"]
    assert {s["symbol"] for s in stops} == {"EXIDEIND", "MEDANTA"}   # each has its own stop-loss


def test_each_trade_exits_on_its_own_signal(monkeypatch):
    b = two_four(monkeypatch)
    b.at("9:45")
    b.alert("EXIDEIND,MEDANTA")
    b.at("10:00")
    r = b.alert("MEDANTA,BHEL")        # EXIDEIND gone -> exit it; MEDANTA held; BHEL fresh -> enter
    assert "exited EXIDEIND" in r and "holding MEDANTA" in r and "entered SELL BHEL" in r
    assert {t["symbol"] for t in b.store.active_trades()} == {"MEDANTA", "BHEL"}
    assert ("BUY", "EXIDEIND", 100) in b.sides


def test_four_trades_a_day_limit(monkeypatch):
    b = two_four(monkeypatch)
    b.at("9:45"); b.alert("A1,A2")
    b.at("10:00"); b.alert("A3,A4")      # A1, A2 exit; A3, A4 enter (4 trades today)
    b.at("10:15"); r = b.alert("A5")     # A3, A4 exit; A5 fresh but the day is used up
    assert "already took 4 trade(s) today" in r
    assert b.store.active_trades() == []
    assert len([s for s in b.sides if s[0] == "SELL"]) == 4


def test_no_third_trade_while_two_are_open(monkeypatch):
    b = two_four(monkeypatch)
    b.at("9:45"); b.alert("A1,A2")
    b.at("10:00"); r = b.alert("A1,A2,A3")   # both still held, A3 fresh but 2 already open
    assert "entered SELL A3" not in r and "fresh signal A3 was skipped" in r
    assert len(b.store.active_trades()) == 2


def test_tick_handles_each_open_trade(monkeypatch):
    b = two_four(monkeypatch)
    b.at("9:45"); b.alert("A1,A2")
    a1 = [t for t in b.store.active_trades() if t["symbol"] == "A1"][0]
    b.broker.trigger_stop(a1["sl_order_id"], 1021)
    b.tick()
    assert [t["symbol"] for t in b.store.active_trades()] == ["A2"]
    b.at("15:15"); b.tick()
    assert b.store.active_trades() == []


def test_manual_exit_closes_all_open_trades(monkeypatch):
    b = two_four(monkeypatch)
    b.at("9:45"); b.alert("A1,A2")
    r = b.client.post(f"/exit/{SECRET}").get_json()
    assert r["ok"] and r["halted_at"]
    assert b.store.active_trades() == []


def test_record_only_alerts_never_trade_and_can_be_downloaded(bot):
    bot.at("10:05")
    r = bot.client.post(f"/record/{SECRET}?tag=5min", json={"stocks": "INFY,TCS", "trigger_prices": "1000,2000", "scan_name": "Short scan"})
    assert r.get_json() == {"ok": True}
    assert bot.broker.orders == [] and bot.active is None
    csv_text = bot.client.get(f"/recorded/{SECRET}?day={DAY}&tag=5min").get_data(as_text=True)
    assert csv_text.splitlines() == [
        "received_at,tag,scan_name,stock,price",
        "2026-11-27T10:05:00+05:30,5min,Short scan,INFY,1000.0",
        "2026-11-27T10:05:00+05:30,5min,Short scan,TCS,2000.0",
    ]
    assert bot.client.post("/record/wrong", json={"stocks": "INFY"}).status_code == 404


def test_recorded_alerts_do_not_affect_fresh_signals(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("09:40"), entry_end=t("11:30"), fresh_signal_only=True, max_prior_move_pct=0)
    b.at("10:10")
    b.client.post(f"/record/{SECRET}?tag=5min", json={"stocks": "INFY", "scan_name": "Short scan"})
    b.at("10:15")
    assert "entered SELL INFY" in b.alert("INFY")   # the recorded 5-min alert doesn't make INFY "old"


# ---------------- long book (current short bot + long scan) ----------------
def both(monkeypatch, **over):
    kw = dict(entry_start=t("09:40"), entry_end=t("11:30"), max_trades_per_day=4, max_open_trades=2,
              fresh_signal_only=True, max_prior_move_pct=0, long_enabled=True)
    kw.update(over)
    b = Bot(monkeypatch, **kw)
    def along(stocks, prices=None, scan="Long scan"):
        prices = prices or ",".join("1000" for _ in stocks.split(",")) if stocks else ""
        r = b.client.post(f"/webhook-long/{SECRET}", json={"stocks": stocks, "trigger_prices": prices, "scan_name": scan})
        return r.get_json()["result"]
    b.along = along
    return b


def test_margin_from_groww_balance_spreads_over_open_slots(monkeypatch):
    b = Bot(monkeypatch, margin_from_balance=True, max_open_trades=3, fresh_signal_only=False, stop_loss_pct=0,
            daily_loss_limit=0, max_prior_move_pct=0, max_trades_per_day=10)
    b.broker.available_margin = lambda: 150000.0          # paper: the real Groww balance, untouched by paper trades
    b.broker.ltp = lambda s: 1000.0
    r1 = (b.at("11:05"), b.alert("INFY"))[1]
    r2 = (b.at("11:10"), b.alert("INFY,TCS"))[1]
    qty = {t["symbol"]: t["qty"] for t in b.store.active_trades()}
    assert qty == {"INFY": 250, "TCS": 250}, (r1, r2)               # 150000 / 3 slots = 50000 x 5 / 1000; then 100000 / 2 slots
    assert b.app.engine.cfg.margin_per_trade == 50000      # shown on the dashboard, used by the Simulator


def test_dashboard_exposure_uses_groww_balance(monkeypatch):
    b = Bot(monkeypatch, margin_from_balance=True, max_open_trades=3, margin_per_trade=40000)
    b.broker.available_margin = lambda: 150000.0
    d = b.client.get(f"/api/dashboard/{SECRET}").get_json()
    assert d["today"]["capacity"] == 150000 and d["margin_per_trade"] == 50000   # before any trade: ÷ 3 slots


def test_margin_from_balance_falls_back_when_groww_cant_say(monkeypatch):
    b = Bot(monkeypatch, margin_from_balance=True, margin_per_trade=40000, fresh_signal_only=False, max_prior_move_pct=0)
    b.broker.ltp = lambda s: 1000.0                        # PaperBroker without a Groww login: no balance
    b.at("11:05"); b.alert("INFY")
    assert [t["qty"] for t in b.store.active_trades()] == [200]


def test_long_webhook_is_off_unless_enabled(bot):
    r = bot.client.post(f"/webhook-long/{SECRET}", json={"stocks": "INFY"})
    assert r.status_code == 200 and "long paper replay" in r.get_json()["result"]
    assert bot.broker.orders == [] and not bot.store.active_trades()          # never traded
    assert [a[2] for a in bot.store.alerts_on("2026-11-27")] == ["long"]      # kept for the long paper replay
    assert bot.client.post(f"/webhook-long/wrong", json={"stocks": "INFY"}).status_code == 404


def test_long_and_short_are_independent(monkeypatch):
    b = both(monkeypatch)
    b.at("9:45"); assert "entered BUY DABUR" in b.along("DABUR"); assert "entered SELL INFY" in b.alert("INFY,TCS")
    assert len(b.store.active_trades("main")) == 2 and len(b.store.active_trades("long")) == 1
    b.at("10:30"); b.alert("INFY,TCS")      # short alert without DABUR must NOT close the long
    assert len(b.store.active_trades("long")) == 1


def test_dashboard_page_and_numbers(bot):
    assert bot.client.get("/dashboard/wrong").status_code == 404
    assert bot.client.get("/api/dashboard/wrong").status_code == 404
    page = bot.client.get(f"/dashboard/{SECRET}")
    assert page.status_code == 200 and b"Trade Bot" in page.data

    bot.at("11:05")
    bot.alert("ADANIGREEN", "1000")
    d = bot.client.get(f"/api/dashboard/{SECRET}").get_json()
    assert d["dry_run"] is True and d["today"]["open"] == 1
    assert d["open_trades"][0]["symbol"] == "ADANIGREEN" and d["open_trades"][0]["stop"] == 1020
    assert d["alerts"][0]["stocks"] == "ADANIGREEN" and d["alerts"][0]["result"].startswith("entered SELL")

    row = d["open_trades"][0]  # no Groww price in tests: falls back to the latest Chartink price
    assert row["live_price"] == 1000 and row["price_source"].startswith("Chartink") and row["net"] < 0
    bot.broker.ltp = lambda sym: 990.0  # live price, as Groww gives it when keys are set
    d = bot.client.get(f"/api/dashboard/{SECRET}").get_json()
    row = d["open_trades"][0]
    assert row["live_price"] == 990 and row["price_source"] == "live" and row["move_pct"] == 1.0
    assert d["today"]["unrealized"] == row["net"] > 0

    bot.at("11:20")
    bot.alert("INFY", "990")  # ADANIGREEN drops out -> closed at 990
    d = bot.client.get(f"/api/dashboard/{SECRET}").get_json()
    row = d["closed_today"][0]
    assert row["symbol"] == "ADANIGREEN" and row["charges"] > 0
    assert row["net"] == round(row["gross"] - row["charges"], 2)
    assert d["history"][-1]["day"] == DAY and d["history"][-1]["trades"] == 1
    assert d["today"]["realized"] == row["net"]


def test_dashboard_shows_short_and_long_separately(monkeypatch):
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, total_max_open=3,
             stop_loss_pct=0, daily_loss_limit=0)
    b.broker.ltp = lambda s: 1000.0
    b.at("10:00")
    b.along("DABUR"); b.alert("INFY")
    b.broker.ltp = lambda s: 990.0                       # short wins, long loses
    d = b.client.get(f"/api/dashboard/{SECRET}").get_json()["today"]
    s, l = d["by_side"]["short"], d["by_side"]["long"]
    assert s["trades"] == 1 and s["net"] > 0 and l["trades"] == 1 and l["net"] < 0 and l["paper"] is True
    assert round(s["net"] + l["net"], 2) == d["total"]


def test_dashboard_marks_open_paper_longs(monkeypatch):
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, total_max_open=3)
    b.broker.ltp = lambda s: 1000.0
    b.at("10:00"); b.along("DABUR"); b.alert("INFY")
    d = b.client.get(f"/api/dashboard/{SECRET}").get_json()
    tags = {r["symbol"]: bool(r.get("paper")) for r in d["open_trades"]}
    assert tags == {"DABUR": True, "INFY": False} and d["dry_run"] is True   # shorts show PAPER via dry_run


def test_dashboard_charges_match_groww_formula():
    import dashboard
    # short 100 @ 1000, cover @ 990: brokerage 20+20, STT 0.025% of 1,00,000, stamp 0.003% of 99,000
    c = dashboard.charges("SELL", 1000, 990, 100)
    turnover = 199000
    expected = 40 + 0.0000297 * turnover + turnover * 1e-6 + 25 + 2.97 + 0.18 * (40 + 0.0000297 * turnover + turnover * 1e-6)
    assert abs(c - expected) < 0.01
    assert dashboard.gross("SELL", 1000, 990, 100) == 1000


def test_paper_restart_keeps_open_trades(bot):
    """A restart must not fake a stop-loss fill: the paper broker forgets its orders on restart."""
    bot.at("11:05")
    bot.alert("ADANIGREEN", "1000")
    cfg = bot.app.engine.cfg
    bot.broker = PaperBroker(cfg)  # a fresh process: empty memory, same database
    bot.app = create_app(cfg, bot.broker, bot.store, start_timer=False, background=False)
    bot.client = bot.app.test_client()
    bot.at("11:10")
    bot.tick()
    assert bot.active and bot.active["symbol"] == "ADANIGREEN"
    bot.at("11:20")
    assert "holding ADANIGREEN" in bot.alert("ADANIGREEN")
    bot.at("11:35")
    bot.alert("INFY", "1000")  # signal stops -> normal exit with a buy-back
    closed = bot.store.trades_on(DAY)[0]
    assert closed["status"] == "CLOSED" and closed["exit_reason"] != "2% stop-loss"
    assert ("BUY", "ADANIGREEN", 100) in bot.sides


def test_paper_stop_fills_on_real_price(bot):
    class Data:
        px = 1000.0
        def ltp(self, s): return self.px
    bot.broker.data = Data()
    bot.at("11:05")
    bot.alert("ADANIGREEN", "1000")  # stop at 1020
    bot.at("11:06"); bot.tick()
    assert bot.active
    bot.broker.data.px = 1021.0  # above the 1020 stop
    bot.app.engine._last_stop_check.clear()
    bot.at("11:07"); bot.tick()
    t = bot.store.trades_on(DAY)[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "2% stop-loss" and t["exit_price"] == 1021.0


def test_exit_without_live_price_uses_last_chartink_price(bot):
    bot.at("11:05")
    bot.alert("ADANIGREEN", "1000")
    bot.at("11:20")
    bot.alert("ADANIGREEN", "985")
    bot.at("11:35")
    bot.alert("INFY", "500")  # ADANIGREEN drops out; no Groww price in tests
    t = bot.store.trades_on(DAY)[0]
    assert t["status"] == "CLOSED" and t["exit_price"] == 985
    d = bot.client.get(f"/api/dashboard/{SECRET}").get_json()
    assert d["closed_today"][0]["net"] > 0 and d["today"]["wins"] == 1 and d["today"]["losses"] == 0


def test_dashboard_estimates_missing_exit_price(bot):
    bot.at("11:05")
    bot.alert("ADANIGREEN", "1000")
    bot.at("11:20")
    bot.alert("ADANIGREEN", "990")
    tid = bot.active["id"]
    bot.store.update_trade(tid, status="CLOSED", exit_time="2026-11-27T11:35:00+05:30", exit_price=None,
                           exit_reason="signal no longer true")  # an old record with no exit price
    row = bot.client.get(f"/api/dashboard/{SECRET}").get_json()["closed_today"][0]
    assert row["exit_price"] == 990 and row["price_source"] == "estimated from Chartink" and row["net"] > 0


def test_skips_entry_when_groww_margin_is_short(bot):
    bot.broker.available_margin = lambda: 5000.0  # needs ~₹20,000 for 100 x ₹1000 at 5x
    bot.at("11:05")
    res = bot.alert("ADANIGREEN", "1000")
    assert res.startswith("no entry: not enough margin for ADANIGREEN") and bot.broker.orders == []
    assert bot.store.count_trades(DAY) == 0  # a skip doesn't use up a trade of the day
    bot.broker.available_margin = lambda: 50000.0
    bot.at("11:20")
    assert bot.alert("INFY", "1000") == "entered SELL INFY x100"


def test_margin_check_failure_skips_the_entry(bot):
    def boom():
        raise RuntimeError("timeout")
    bot.broker.available_margin = boom
    bot.at("11:05")
    assert bot.alert("ADANIGREEN", "1000") == "no entry: margin check failed (RuntimeError): skipped to be safe"
    assert bot.broker.orders == []


def test_no_new_entry_while_an_open_trade_has_no_stop_loss(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=3)
    real = b.broker.stop_loss_order
    monkeypatch.setattr(b.broker, "stop_loss_order", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("rejected")))
    b.at("11:05")
    assert "entered SELL INFY" in b.alert("INFY", "1000")
    b.at("11:10")
    r = b.alert("INFY,TCS", "1000,1000")
    assert "no stop-loss at Groww yet" in r and ("SELL", "TCS", 100) not in b.sides
    monkeypatch.setattr(b.broker, "stop_loss_order", real)
    monkeypatch.setattr(b.app.engine, "STOP_LOOKUP_GRACE_SECONDS", 0)
    b.tick()                                       # the stop is placed on the next check
    b.at("11:15")
    assert "entered SELL TCS" in b.alert("INFY,TCS", "1000,1000")


def test_risk_within_loss_limit_caps_open_stop_risk(monkeypatch):
    # ₹1,00,000 a trade x 2% stop = ₹2,000 risk each; limit ₹5,000 -> 2 trades fit, a 3rd would not
    b = Bot(monkeypatch, max_open_trades=3, daily_loss_limit=5000)
    b.app.engine.cfg.risk_within_loss_limit = True
    b.at("11:05")
    r = b.alert("INFY,TCS,WIPRO", "1000,1000,1000")
    assert "entered SELL INFY" in r and "entered SELL TCS" in r
    assert "more than the ₹5,000 left of the daily loss limit" in r
    assert [s for _, s, _ in b.sides] == ["INFY", "TCS"]


def test_risk_within_loss_limit_is_off_by_default(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=3, daily_loss_limit=5000)
    b.at("11:05")
    b.alert("INFY,TCS,WIPRO", "1000,1000,1000")
    assert len(b.sides) == 3


def test_dashboard_shows_groww_account(bot):
    import dashboard
    dashboard._groww_cache.update(at=-1e9, data=None)

    class Data:
        def ltp(self, s): return None
        def available_margin(self): return 164427.0
        def orders_today(self):
            return [dict(trading_symbol="ADANIGREEN", transaction_type="SELL", quantity=100, filled_quantity=100,
                         average_fill_price=1000.5, order_status="EXECUTED", order_type="MARKET", product="MIS",
                         exchange_time="2026-11-27T11:05:02"),
                    dict(trading_symbol="SBIN", transaction_type="BUY", quantity=10, filled_quantity=10,
                         average_fill_price=800, order_status="EXECUTED", order_type="LIMIT", product="CNC",
                         created_at="2026-11-27T10:00:00")]
        def positions_today(self):
            return [dict(trading_symbol="ADANIGREEN", quantity=0, credit_quantity=100, credit_price=995,
                         debit_quantity=100, debit_price=1000.5, realised_pnl=550, product="MIS")]
    bot.broker.data = Data()
    bot.at("11:05")
    bot.alert("ADANIGREEN", "1000")
    g = bot.client.get(f"/api/dashboard/{SECRET}").get_json()["groww"]
    assert g["available"] and g["margin_free"] == 164427 and g["realised_total"] == 550
    assert [o["symbol"] for o in g["orders"]] == ["ADANIGREEN", "SBIN"] and g["orders"][0]["bot"] is True
    assert g["orders"][1]["bot"] is False and g["positions"][0]["realised"] == 550
    dashboard._groww_cache.update(at=-1e9, data=None)


def test_dashboard_live_samples_and_stats(bot):
    import dashboard
    dashboard._samples.update(day=None, equity=[], spark={}, last=-1e9)
    bot.broker.ltp = lambda s: 1000.0
    bot.at("11:05")
    bot.alert("ADANIGREEN", "1000")
    for hhmm, price in (("11:06", 995.0), ("11:07", 990.0), ("11:08", 1004.0)):
        bot.broker.ltp = lambda s, p=price: p
        bot.at(hhmm)
        dashboard.sample(bot.app.engine, force=True)
    d = bot.client.get(f"/api/dashboard/{SECRET}").get_json()
    row = d["open_trades"][0]
    assert [p["p"] for p in row["spark"]] == [1000.0, 995.0, 990.0, 1004.0]  # entry, then the samples
    assert row["timeout_at"].startswith("2026-11-27T11:21") and row["risk_used_pct"] == 20.0  # 4 of the 20-rupee stop
    vals = [p["v"] for p in d["equity"]]
    assert vals[0] == 0 and vals[-1] == row["net"] and max(vals) > 0
    bot.at("11:20")
    bot.alert("INFY", "1000")  # ADANIGREEN drops out at 1004 -> a loss
    d = bot.client.get(f"/api/dashboard/{SECRET}").get_json()
    s = d["stats"]
    assert s["trades"] == 1 and s["losses"] == 1 and s["max_drawdown"] < 0 and "Signal stopped" in s["by_reason"]
    assert [e["kind"] for e in d["events"]][:3] == ["entry", "entry", "exit"] or {"entry", "exit"} <= {e["kind"] for e in d["events"]}
    assert d["session"]["entry_end"] == "15:00" and d["session"]["last_alert"]["main"].startswith("2026-11-27T11:20")
    dashboard._samples.update(day=None, equity=[], spark={}, last=-1e9)


def test_simulator_replays_logged_alerts(bot):
    import time as _t
    import simulate_day
    from datetime import datetime as _dt

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, **k):
            start = int(_dt(2026, 11, 27, 9, 15, tzinfo=IST).timestamp())
            # falls 0.1% a minute until 11:30, so shorts win
            return {"candles": [[start + 60 * i, 1000 * (1 - 0.001 * min(i, 135)), 0, 0, 1000 * (1 - 0.001 * min(i + 1, 135)), 1]
                                for i in range(375)]}

    class Data:
        def ltp(self, s): return None
        def client(self): return Client()
    bot.broker.data = Data()
    simulate_day._candles.clear()
    for hhmm, stocks in (("11:00", "AAA"), ("11:15", "AAA,BBB"), ("11:30", "BBB,CCC"), ("11:45", "DDD"), ("12:00", "")):
        bot.at(hhmm)
        bot.alert(stocks, ",".join("1000" for _ in stocks.split(",")) if stocks else "")
    bot.at("16:00")   # the Simulator only runs outside market hours
    r = bot.client.post(f"/api/simulate/{SECRET}", json={"day": DAY}).get_json()
    for _ in range(600):
        if r["state"] != "running":
            break
        _t.sleep(0.05)
        r = bot.client.get(f"/api/simulate/{SECRET}").get_json()
    assert r["state"] == "done", r
    res = r["result"]
    real = [(t["symbol"], t["entry_time"][11:16]) for t in bot.store.trades_on(DAY) if t["status"] != "FAILED"]
    # your rules in the simulator take exactly the trades the real bot took on the same alerts
    assert sorted((o["symbol"], o["entry_time"]) for o in res["opportunities"] if o["taken"]) == sorted(real)
    assert len(bot.store.trades_on(DAY)) == len(real)  # the simulation added nothing to the real bot's trades
    opp = {o["symbol"]: o for o in res["opportunities"]}
    assert set(opp) == {"AAA", "BBB", "CCC", "DDD"}                 # every signal of the day
    taken = {s for s, _ in real}
    for sym, o in opp.items():
        assert o["taken"] == (sym in taken)
        if not o["taken"]:
            assert o["reason"] == "A trade was already open" and o["net"] is not None   # max 1 open in the test config
            assert o["exit_reason"] == "signal no longer true"
    assert res["taken"]["count"] == len(real) and res["missed"]["count"] == res["all"]["count"] - len(real) >= 1
    assert res["reasons"][0]["reason"] == "A trade was already open"
    assert res["taken"]["net"] + res["missed"]["net"] == pytest.approx(res["all"]["net"], abs=0.05)
    assert res["days"] == 1 and res["daily"][0]["day"] == DAY and res["curves"]["taken"][0]["t"] == "09:15"
    decs = res["decisions"]
    assert [d["time"] for d in decs] == ["11:00", "11:15", "11:30", "11:45", "12:00"] and "entered SELL AAA" in decs[0]["result"]


def test_explains_fresh_signal_skipped_when_slots_full(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2, fresh_signal_only=True)
    b.at("11:00")
    b.alert("LTFOODS,KARURVYSYA", "400,360")
    b.at("11:15")
    res = b.alert("LTFOODS,HOMEFIRST,KARURVYSYA", "400,1200,360")
    assert "holding LTFOODS" in res and "2 trade(s) already open (max 2), so fresh signal HOMEFIRST was skipped" in res
    assert [o["symbol"] for o in b.broker.orders] == ["LTFOODS", "KARURVYSYA"]  # decisions unchanged


def test_explains_skip_when_slots_fill_during_alert(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2, fresh_signal_only=True)
    b.at("11:00")
    res = b.alert("AAA,BBB,CCC", "100,100,100")
    assert res.count("entered SELL") == 2 and "skipped CCC: max 2 open trades reached" in res


def test_daily_loss_limit_closes_everything_and_stops(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2, daily_loss_limit=1000)
    b.at("11:05")
    b.alert("AAA,BBB", "1000,1000")                 # 2 shorts of 100 shares
    b.broker.ltp = lambda s: 1004.0                 # each -400 gross: about -₹980 with charges, not yet
    b.tick()
    assert len(b.store.active_trades()) == 2
    b.broker.ltp = lambda s: 1006.0                 # about -₹1,380: limit hit
    b.at("11:06")
    b.tick()
    assert b.store.active_trades() == []
    assert {t["exit_reason"] for t in b.store.trades_on(DAY)} == {"daily loss limit"}
    b.at("11:20")
    res = b.alert("CCC", "1000")
    assert "daily loss limit hit" in res and not any(o["symbol"] == "CCC" for o in b.broker.orders)
    d = b.client.get(f"/api/dashboard/{SECRET}").get_json()
    assert d["loss_limit"] == {"limit": 1000, "hit": True}


def test_daily_loss_limit_survives_restart(monkeypatch):
    b = Bot(monkeypatch, daily_loss_limit=500)
    b.at("11:05")
    b.alert("AAA", "1000")
    b.at("11:20")
    b.alert("BBB", "1010")  # AAA drops out and is closed
    t = b.store.trades_on(DAY)[0]
    b.store.update_trade(t["id"], exit_price=1010.0)    # record it as closed at 1010: booked loss about -₹1,090
    cfg = b.app.engine.cfg
    b.broker = PaperBroker(cfg)
    b.app = create_app(cfg, b.broker, b.store, start_timer=False, background=False)
    b.client = b.app.test_client()
    b.at("11:35")
    assert "daily loss limit hit" in b.alert("CCC", "1000")


def test_daily_loss_limit_default_is_12_percent_of_margin(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("MARGIN_PER_TRADE", "25000")
    monkeypatch.delenv("DAILY_LOSS_LIMIT", raising=False)
    assert Config.from_env().daily_loss_limit == 3000
    monkeypatch.setenv("DAILY_LOSS_LIMIT", "0")
    assert Config.from_env().daily_loss_limit == 0


def test_day_report_text(bot):
    bot.at("11:05")
    bot.alert("ADANIGREEN", "1000")
    bot.at("11:20")
    bot.alert("INFY", "990")
    r = bot.client.get(f"/api/report/{SECRET}?day={DAY}")
    txt = r.get_data(as_text=True)
    assert r.status_code == 200 and txt.startswith(f"TRADE BOT DAY REPORT {DAY} (PAPER)")
    assert "SHORT ADANIGREEN 100 | 11:05 > 11:20" in txt and "SHORT INFY" in txt
    assert "11:05 [short] ADANIGREEN -> entered SELL ADANIGREEN x100" in txt
    assert "11:20 [short] INFY -> exited ADANIGREEN" in txt
    assert bot.client.get("/api/report/wrong").status_code == 404
    assert bot.client.get(f"/api/report/{SECRET}?day=nope").status_code == 400


def test_eight_minute_alerts(monkeypatch):
    b = Bot(monkeypatch, fresh_signal_only=True, max_open_trades=2, alert_interval_minutes=8, signal_timeout_minutes=9)
    b.at("11:00"); b.alert("AAA", "100")                 # fresh: entered
    b.at("11:08"); r = b.alert("AAA,BBB", "100,100")      # AAA held; BBB fresh (not in the 11:00 alert)
    assert "holding AAA" in r and "entered SELL BBB" in r
    b.at("11:16"); r = b.alert("AAA,BBB,CCC", "100,100,100")
    assert "fresh signal CCC was skipped" in r            # 2 already open; CCC was fresh vs 11:08
    b.at("11:24"); r = b.alert("CCC,BBB", "100,100")      # AAA gone -> exit; CCC no longer fresh (in 11:16)
    assert "exited AAA" in r and "entered SELL CCC" not in r
    b.at("11:34"); b.tick()                                # 10 min since BBB was last sent > 9-min timeout
    assert not any(t["symbol"] == "BBB" for t in b.store.active_trades())


def test_interval_defaults_timeout(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("ALERT_INTERVAL_MINUTES", "8")
    monkeypatch.delenv("SIGNAL_TIMEOUT_MINUTES", raising=False)
    cfg = Config.from_env()
    assert cfg.alert_interval_minutes == 8 and cfg.signal_timeout_minutes == 9


def test_timeout_off(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("SIGNAL_TIMEOUT_MINUTES", "off")
    assert Config.from_env().signal_timeout_minutes == 0
    b = Bot(monkeypatch, fresh_signal_only=True, signal_timeout_minutes=0)
    b.at("11:00"); b.alert("AAA", "100")
    b.at("13:00"); b.tick()                                # 2 hours with no alert: still open
    assert [t["symbol"] for t in b.store.active_trades()] == ["AAA"]
    b.at("13:15"); r = b.alert("BBB", "100")               # an alert without AAA still exits it
    assert "exited AAA" in r
    b.at("11:00", day=28); b.alert("CCC", "100")
    b.at("15:15", day=28); b.tick()                        # square-off still applies
    assert not b.store.active_trades()


def test_decision_start_ignores_earlier_alerts(monkeypatch):
    b = Bot(monkeypatch, fresh_signal_only=True, max_open_trades=2, alert_interval_minutes=8, signal_timeout_minutes=9,
            entry_start=t("10:15"), entry_end=t("12:45"), decision_start=t("10:00"), long_enabled=True)
    b.at("09:52"); b.alert("AAA", "100")
    b.at("10:00"); b.alert("AAA", "100")      # fresh at 10:00 (9:52 ignored) but before the 10:15 window
    b.at("10:08"); b.alert("AAA", "100")
    b.at("10:16"); r = b.alert("AAA,BBB", "100,100")
    assert "entered SELL BBB" in r and "entered SELL AAA" not in r   # AAA was already in the 10:08 alert
    # long: the same fresh-signal rule as the short side
    for hhmm in ("10:00", "10:08"):
        b.at(hhmm)
        b.client.post(f"/webhook-long/{SECRET}", json={"stocks": "LLL", "trigger_prices": "50", "scan_name": "L"})
    b.at("10:16")
    r = b.client.post(f"/webhook-long/{SECRET}", json={"stocks": "LLL,MMM", "trigger_prices": "50,50", "scan_name": "L"}).get_json()["result"]
    assert r == "entered BUY MMM x2000"      # LLL was already in the 10:08 alert


def test_short_second_only_after_win(monkeypatch):
    b = Bot(monkeypatch, fresh_signal_only=True, max_open_trades=1, max_trades_per_day=2, second_only_after_win=True)
    b.at("11:00"); b.alert("AAA", "100")
    b.at("11:15"); r = b.alert("AAA,BBB", "100,100")
    assert "fresh signal BBB was skipped" in r                     # one at a time
    b.broker.ltp = lambda s: 101.0                                  # AAA closes at a loss
    b.at("11:30"); r = b.alert("CCC", "100")
    assert "exited AAA" in r and "previous short trade today did not close in profit" in r
    assert [o["symbol"] for o in b.broker.orders if o["side"] == "SELL"] == ["AAA"]


def test_short_second_after_a_win(monkeypatch):
    b = Bot(monkeypatch, fresh_signal_only=True, max_open_trades=1, max_trades_per_day=2, second_only_after_win=True)
    b.at("11:00"); b.alert("AAA", "100")
    b.broker.ltp = lambda s: 99.0                                   # AAA closes in profit
    b.at("11:15"); r = b.alert("CCC", "100")
    assert "exited AAA" in r and "entered SELL CCC" in r
    b.broker.ltp = lambda s: 98.0
    b.at("11:30"); r = b.alert("DDD", "100")                       # 2 a day used
    assert "entered SELL DDD" not in r


def test_simulator_range_over_days(bot):
    import time as _t
    import simulate_day
    from datetime import datetime as _dt

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, start_time, **k):
            d = _dt.strptime(start_time[:10], "%Y-%m-%d")
            start = int(_dt(d.year, d.month, d.day, 9, 15, tzinfo=IST).timestamp())
            return {"candles": [[start + 60 * i, 1000 * (1 - 0.001 * min(i, 135)), 0, 0, 1000, 1] for i in range(375)]}

    class Data:
        def ltp(self, s): return None
        def client(self): return Client()
    bot.broker.data = Data()
    simulate_day._candles.clear()
    for day in (26, 27):
        for hhmm, stocks in (("11:00", "AAA"), ("11:15", "AAA,BBB"), ("11:30", "")):
            bot.at(hhmm, day=day)
            bot.alert(stocks, ",".join("1000" for _ in stocks.split(",")) if stocks else "")
    st = bot.client.get(f"/api/simulate/{SECRET}").get_json()
    assert st["days_available"] == ["2026-11-26", "2026-11-27"]
    bot.at("16:00")   # the Simulator only runs outside market hours
    r = bot.client.post(f"/api/simulate/{SECRET}", json={"from": "2026-11-20", "to": "2026-11-27"}).get_json()
    for _ in range(600):
        if r["state"] != "running":
            break
        _t.sleep(0.05)
        r = bot.client.get(f"/api/simulate/{SECRET}").get_json()
    assert r["state"] == "done", r
    res = r["result"]
    assert res["days"] == 2 and [d["day"] for d in res["daily"]] == ["2026-11-26", "2026-11-27"]
    assert res["daily"][1]["cum_all"] == pytest.approx(res["all"]["net"], abs=0.05)
    assert {o["day"] for o in res["opportunities"]} == {"2026-11-26", "2026-11-27"} and res["curves"] is None
    assert res["all"]["count"] == sum(d["all"]["count"] for d in res["daily"])
    bot.at("16:00")   # the Simulator only runs outside market hours
    assert bot.client.post(f"/api/simulate/{SECRET}", json={"from": "2026-11-27", "to": "2026-11-20"}).status_code == 400


def test_report_range_text(bot):
    for day in (26, 27):
        bot.at("11:05", day=day); bot.alert("AAA", "1000")
        bot.at("11:20", day=day); bot.alert("BBB", "1000")
    txt = bot.client.get(f"/api/report/{SECRET}?from=2026-11-26&to=2026-11-27").get_data(as_text=True)
    assert txt.startswith("TRADE BOT REPORT 2026-11-26 to 2026-11-27: 2 days")
    assert "TRADE BOT DAY REPORT 2026-11-26" in txt and "TRADE BOT DAY REPORT 2026-11-27" in txt



class _Market:
    """Fake market data for the quality score."""
    def __init__(self, day=27):
        from datetime import datetime as _d
        st = lambda hh, mm: _d(2026, 11, day, hh, mm, tzinfo=IST)
        self.c = {  # (start, open, high, low, close)
            "AAA": [(st(10, 30), 100, 100.1, 99.9, 99.95), (st(10, 45), 99.9, 100.0, 99.4, 99.5)],   # pushed down, wide candle
            "BBB": [(st(10, 30), 100, 100.05, 99.98, 100.0), (st(10, 45), 100, 100.02, 99.97, 99.95)],  # sagging, tiny candle
        }
        self.chg = {"AAA": -1.0, "BBB": -5.0}
        self.nifty = -0.3
    def ltp(self, s): return None
    def candles(self, s, now): return [c for c in self.c.get(s, []) if c[0].timestamp() + 900 <= now.timestamp()]
    def day_change_pct(self, s): return self.chg.get(s)
    def index_day_change(self): return self.nifty


class _LongMarket(_Market):
    def __init__(self, day=27):
        super().__init__(day)
        from datetime import datetime as _d
        st = lambda hh, mm: _d(2026, 11, day, hh, mm, tzinfo=IST)
        self.c = {  # (start, open, high, low, close, volume)
            "LLL": [(st(10, 30), 100, 100.3, 99.9, 100.2, 1000), (st(10, 45), 100.2, 100.6, 100.1, 100.5, 900)],
            "MMM": [(st(10, 30), 100, 100.1, 99.8, 99.9, 500), (st(10, 45), 99.9, 100.0, 99.5, 99.6, 300)],
        }
        self.nifty = 0.3
    def avg_volume(self, s, now): return 1000.0
    def index_change(self, minutes, now): return 0.1


def _long_bot(monkeypatch, **kw):
    b = Bot(monkeypatch, long_enabled=True, **kw)
    b.broker.data = _LongMarket()
    return b


def _long_alert(b, hhmm, stocks):
    b.at(hhmm)
    return b.client.post(f"/webhook-long/{SECRET}", json={"stocks": stocks, "trigger_prices": ",".join("100" for _ in stocks.split(",")),
                                                           "scan_name": "L"}).get_json()["result"]


def test_parse_chartink_export_times():
    import simulate_day
    txt = '﻿"Date","Symbol","Marketcapname","Sector"\n"27-11-2026 10:45 am","AAA","Largecap","X"\n"27-11-2026 10:45 am","BBB","Midcap","Y"\n"27-11-2026 11:00 am","AAA","Largecap","X"\n'
    out = simulate_day.parse_chartink_export(txt, "main")
    (day, alerts), = out.items()
    assert str(day) == "2026-11-27"
    assert [(a[0].strftime("%H:%M"), a[2]["stocks"]) for a in sorted(alerts)] == [("11:00", "AAA,BBB"), ("11:15", "AAA")]


def test_simulator_replays_uploaded_export(bot):
    import time as _t
    import simulate_day
    from datetime import datetime as _dt

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, start_time, end_time, **k):
            d = _dt.strptime(end_time[:10], "%Y-%m-%d")
            start = int(_dt(d.year, d.month, d.day, 9, 15, tzinfo=IST).timestamp())
            return {"candles": [[start + 60 * i, 1000 * (1 - 0.001 * min(i, 135)), 0, 0, 1000, 1] for i in range(375)]}

    class Data:
        def ltp(self, s): return None
        def client(self): return Client()
    bot.broker.data = Data()
    simulate_day._candles.clear()
    csv_txt = '"Date","Symbol","Marketcapname","Sector"\n' + "".join(
        f'"26-11-2026 {t}","{s}","Largecap","X"\n' for t, s in (("10:45 am", "AAA"), ("11:00 am", "AAA"), ("11:00 am", "BBB"), ("11:15 am", "BBB")))
    bot.at("16:00")   # the Simulator only runs outside market hours
    r = bot.client.post(f"/api/simulate/{SECRET}", json={"from": "2026-11-20", "to": "2026-11-30", "short_csv": csv_txt}).get_json()
    for _ in range(600):
        if r["state"] != "running":
            break
        _t.sleep(0.05)
        r = bot.client.get(f"/api/simulate/{SECRET}").get_json()
    assert r["state"] == "done", r
    res = r["result"]
    assert res["source"].startswith("Chartink export") and res["days"] == 1 and res["day_from"] == "2026-11-26"
    assert {o["symbol"] for o in res["opportunities"]} == {"AAA", "BBB"}
    assert bot.store.trades_on("2026-11-26") == []          # the real bot's records are untouched


def test_simulator_replays_one_minute_export_every_5_minutes(bot):
    """End to end: a 1-minute export with live alerts every 5 minutes is replayed at the live alert times."""
    import time as _t
    import simulate_day
    from datetime import datetime as _dt

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, start_time, end_time, **k):
            d = _dt.strptime(end_time[:10], "%Y-%m-%d")
            start = int(_dt(d.year, d.month, d.day, 9, 15, tzinfo=IST).timestamp())
            return {"candles": [[start + 60 * i, 1000 * (1 - 0.001 * min(i, 135)), 0, 0, 1000, 1] for i in range(375)]}

    class Data:
        def ltp(self, s): return None
        def client(self): return Client()
    bot.broker.data = Data()
    bot.app.engine.cfg.alert_interval_minutes = 5
    simulate_day._candles.clear()
    csv_txt = '"Date","Symbol","Marketcapname","Sector"\n' + "".join(
        f'"26-11-2026 10:{m:02d} am","AAA","Largecap","X"\n' for m in range(40, 50))
    bot.at("16:00")   # the Simulator only runs outside market hours
    r = bot.client.post(f"/api/simulate/{SECRET}", json={"from": "2026-11-20", "to": "2026-11-30", "short_csv": csv_txt}).get_json()
    for _ in range(600):
        if r["state"] != "running":
            break
        _t.sleep(0.05)
        r = bot.client.get(f"/api/simulate/{SECRET}").get_json()
    assert r["state"] == "done", r
    res = r["result"]
    assert "replayed every 5 minutes like your live alerts" in res["source"] and res["candle_minutes"] == 5
    assert res["alerts"]["short"] == 2          # 10:45 and 10:50 (the candles 10:44 and 10:49), not 10


def test_simulator_stop(bot):
    import simulate_day
    simulate_day._job.clear(); simulate_day._job.update(state="running", progress="x")
    r = bot.client.post(f"/api/simulate/{SECRET}/stop").get_json()
    assert r["progress"] == "Stopping…" and simulate_day._stop.is_set()
    simulate_day._stop.clear(); simulate_day._job.clear(); simulate_day._job.update(state="idle")


def test_history_prices_memory_light():
    import simulate_day
    from datetime import datetime as _d, timedelta as _td

    class C:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, start_time, end_time, interval_in_minutes, **k):
            a = _d.strptime(start_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
            b = _d.strptime(end_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
            out, t = [], a
            while t <= b:
                if t.weekday() < 5 and (9, 15) <= (t.hour, t.minute) < (15, 30):
                    px = 100 + (t.day - 20) + t.hour / 100
                    out.append([int(t.timestamp()), px, px + 0.5, px - 0.5, px + 0.1, 1000])
                t += _td(minutes=interval_in_minutes)
            return {"candles": out}
    clock = [_d(2026, 11, 27, 10, 15, 9, tzinfo=IST)]
    hp = simulate_day.HistoryPrices(C(), "2026-11-27", clock)
    d = hp._load("AAA")
    assert len(d["times"]) == 375 and d["prev_close"] == pytest.approx(106.25)   # only today's minutes are kept
    assert hp.ltp("AAA") == pytest.approx(107.10)                                     # the 10:15 minute's open
    assert [c[0].strftime("%H:%M") for c in hp.candles("AAA", clock[0])] == ["09:15", "09:30", "09:45", "10:00"]
    assert hp.avg_volume("AAA", clock[0]) == 15000
    simulate_day.drop_day("2026-11-27"); assert not any(k[0] == "2026-11-27" for k in simulate_day._candles)


def test_short_keeps_chartink_order(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=1)
    b.broker.candles = lambda s, now: (_ for _ in ()).throw(AssertionError("short side must not rank by volume"))
    b.at("11:05")
    assert b.alert("ZZZ,AAA", "1000,1000") == "entered SELL ZZZ x100; skipped AAA: max 1 open trades reached"


def test_short_keeps_going_until_a_loss(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2, max_trades_per_day=20, stop_after_loss=True, initial_trades=2,
            fresh_signal_only=False)
    b.broker.ltp = lambda s: 1000.0
    b.at("11:05")
    r = b.alert("AAA,BBB,CCC", "1000,1000,1000")
    assert "entered SELL AAA" in r and "entered SELL BBB" in r and "CCC" in r.split("entered SELL BBB")[1]
    assert len(b.store.active_trades("main")) == 2                 # the first 2 at once
    b.broker.ltp = lambda s: 990.0                                 # both close in profit
    b.at("11:20")
    r = b.alert("DDD,EEE", "1000,1000")
    assert "entered SELL DDD" in r and "waits until the open short closes" in r   # then one at a time
    assert len(b.store.active_trades("main")) == 1
    b.broker.ltp = lambda s: 1010.0                                # DDD closes at a loss
    b.at("11:35")
    r = b.alert("FFF", "1000")
    assert "a short trade lost today: no more shorts" in r
    rules = b.client.get(f"/api/dashboard/{SECRET}").get_json()["rules"]["books"]["main"]
    assert rules["stop_after_loss"] and rules["initial"] == 2


def test_missed_signal_reason_uses_the_long_window():
    import simulate_day as sd
    cfg = make_cfg(entry_start=t("10:15"), entry_end=t("12:00"))
    r = sd.miss_reason("no entry: outside long entry window 11:00-12:46", "2026-11-27T10:30:00+05:30", cfg)
    assert r == "Before the trade window (11:00)"


def test_history_prices_need_candles_on_the_day(monkeypatch):
    import simulate_day as sd
    monkeypatch.setattr(sd._time, "sleep", lambda *_: None)

    class G:
        EXCHANGE_NSE, SEGMENT_CASH, CANDLE_INTERVAL_MIN_1, CANDLE_INTERVAL_MIN_5, CANDLE_INTERVAL_MIN_15 = "NSE", "CASH", "1minute", "5minute", "15minute"

        def get_historical_candles(self, **k):   # a range request only returns the first days; a day request works
            if k["start_time"].startswith("2026-08-14"):
                return {"candles": [["2026-08-14T10:30:00", 100, 101, 99, 100.5, 1000, None]]}
            return {"candles": [["2026-08-08T10:30:00", 98, 98, 98, 98, 10, None]]}

        def get_historical_candle_data(self, **k):
            return {"candles": []}

    hp = sd.HistoryPrices(G(), "2026-08-14", [datetime(2026, 8, 14, 10, 31, tzinfo=IST)])
    d = hp._fetch("UPL")
    assert hp.used["UPL"] == 1 and d["times"] and d["prev_close"] == 98


def test_simulator_every_signal_includes_signals_after_a_loss(monkeypatch):
    """'Every signal' must not stop after a losing trade, even when your rules do (stop_after_loss)."""
    import simulate_day as sd
    from datetime import time as dtime, timedelta
    monkeypatch.setattr(sd._time, "sleep", lambda *_: None)

    class Flat:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"

        def get_historical_candle_data(self, end_time, **k):
            d, out = datetime.strptime(end_time[:10], "%Y-%m-%d"), []
            for back in range(7):
                m = datetime.combine(d - timedelta(days=back), dtime(9, 15))
                while m.time() <= dtime(15, 29):
                    out.append([m.isoformat(), 100, 100, 100, 100, 1000]); m += timedelta(minutes=1)
            return {"candles": out}

    csv_text = '"Date","Symbol"\n"03-12-2026 10:30 am","IDBI"\n"03-12-2026 10:45 am","NTPCGREEN"\n"03-12-2026 11:00 am","NTPCGREEN"\n'
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=2, max_trades_per_day=5,
                   fresh_signal_only=True, max_prior_move_pct=0, stop_after_loss=True, initial_trades=2)
    day, alerts = next(iter(sd.parse_chartink_export(csv_text, "main").items()))
    r = sd.simulate(cfg, sorted(alerts, key=lambda x: x[0]), Flat(), day)
    got = {o["symbol"]: (o["taken"], o["reason"]) for o in r["opportunities"]}
    assert got["IDBI"][0] is True                      # taken, closes at a loss (charges)
    assert got["NTPCGREEN"] == (False, "Stopped after a losing trade")


def test_chartink_export_every_candle_is_an_alert():
    """Each 15-min candle in the backtest file is one alert, arriving when that candle closes."""
    import simulate_day as sd
    csv_text = ('"Date","Symbol"\n"02-12-2026 10:00 am","A"\n"02-12-2026 10:15 am","A"\n'
                '"02-12-2026 10:30 am","A"\n"02-12-2026 10:30 am","B"\n"02-12-2026 11:00 am","A"\n')
    alerts = next(iter(sd.parse_chartink_export(csv_text, "main").values()))
    assert [w.strftime("%H:%M") for w, _, _ in alerts] == ["10:15", "10:30", "10:45", "11:15"]
    assert alerts[2][2]["stocks"] == "A,B"


def test_margin_from_groww_sizes_by_the_stocks_own_leverage(monkeypatch):
    b = Bot(monkeypatch, margin_per_trade=25000, leverage=5, margin_from_groww=True)
    b.broker.margin_per_share = lambda sym, side, price, qty: {"AAA": price / 2, "BBB": price / 5}.get(sym)
    r = b.alert("AAA", "100")
    assert "entered SELL AAA x500 (Groww leverage 2.0x)" in r          # 25,000 x 2 / 100
    b.at("11:15"); b.alert("", "")
    b.at("11:30"); r = b.alert("BBB", "100")
    assert "BBB x1250 (Groww leverage 5.0x)" in r                      # 25,000 x 5 / 100
    b.at("11:45"); b.alert("", "")
    b.at("12:00"); r = b.alert("CCC", "100")                           # Groww says nothing: LEVERAGE
    assert "CCC x1250 (Groww margin unavailable, used 5x)" in r


def test_groww_margin_response_parsing():
    from broker import groww_mis_margin_per_share

    class G:
        SEGMENT_CASH, ORDER_TYPE_LIMIT, PRODUCT_MIS = "CASH", "LIMIT", "MIS"

        def __init__(self, resp):
            self.resp, self.sent = resp, None

        def get_order_margin_details(self, segment, orders, timeout=None):
            self.sent = orders
            return self.resp

    g = G({"status": "SUCCESS", "payload": {"cash_mis_margin_required": 5000.0, "total_requirement": 5020.0}})
    assert groww_mis_margin_per_share(g, "AAA", "SELL", 100, 250) == 20.0     # 5,000 / 250 shares = 5x
    assert g.sent[0]["product"] == "MIS" and g.sent[0]["quantity"] == 250
    assert groww_mis_margin_per_share(G({"cash_cnc_margin_required": 100}), "AAA", "BUY", 100, 1) is None


def test_paper_capital_limits_open_trades(monkeypatch):
    # ₹60,000 of paper margin, ₹25,000 a trade at 5x: two trades fit, the third doesn't
    b = Bot(monkeypatch, margin_per_trade=25000, leverage=5, paper_capital=60000, max_open_trades=5,
            max_trades_per_day=5, fresh_signal_only=True)
    r = b.alert("AAA,BBB,CCC", "100,100,100")
    assert "entered SELL AAA" in r and "entered SELL BBB" in r
    assert "not enough margin" in r and "entered SELL CCC" not in r
    b.at("11:15"); r = b.alert("BBB,DDD", "100,100")      # AAA exits and frees its margin: DDD fits
    assert "exited AAA" in r and "entered SELL DDD" in r


def test_dashboard_capacity_is_the_paper_capital(monkeypatch):
    b = Bot(monkeypatch, margin_per_trade=25000, max_open_trades=6, long_enabled=True,
            paper_capital=180724)
    d = b.client.get(f"/api/dashboard/{SECRET}").get_json()
    assert d["today"]["capacity"] == 180724      # not 12 x 25,000 = 3,00,000


def test_groww_token_renewed_after_6am_and_on_rejection(monkeypatch):
    import broker as broker_mod
    from broker import GrowwBroker, IST

    class AuthError(Exception):
        pass
    AuthError.__name__ = "GrowwAPIAuthenticationException"

    logins = []

    class FakeGroww:
        SEGMENT_CASH = "CASH"

        def __init__(self, n):
            self.n, self.calls = n, 0

        def get_quote(self, **k):
            self.calls += 1
            if self.n == 1 and self.calls >= 2:      # the first token dies mid-session
                raise AuthError("Authentication failed. Your API token has either expired or is invalid.")
            return {"token": self.n}

    g = GrowwBroker(make_cfg())
    clock = [datetime(2026, 12, 4, 1, 0, tzinfo=IST)]
    monkeypatch.setattr(broker_mod, "now_ist", lambda: clock[0])

    def login():
        logins.append(clock[0])
        g._client, g._login_at = FakeGroww(len(logins)), clock[0]
    monkeypatch.setattr(g, "_login", login)

    assert g.client().get_quote() == {"token": 1} and len(logins) == 1     # logged in at 1 AM
    assert g.client().SEGMENT_CASH == "CASH"
    clock[0] = datetime(2026, 12, 4, 5, 59, tzinfo=IST)
    g.client()
    assert len(logins) == 1                                                # same token until 6:05
    clock[0] = datetime(2026, 12, 4, 9, 15, tzinfo=IST)
    assert g.client().get_quote() == {"token": 2} and len(logins) == 2     # a 1 AM login is renewed after 6:05
    # a token Groww rejects during the day: log in again and retry the call once
    g._client = FakeGroww(1); g._client.calls = 1
    assert g.client().get_quote() == {"token": 3} and len(logins) == 3


def test_groww_not_answering_shows_on_dashboard_and_warns(monkeypatch):
    import time as _t
    import broker as broker_mod
    from broker import GrowwBroker

    class Dead:
        def get_available_margin_details(self, **k):
            raise RuntimeError("Authentication failed. Your API token has either expired or is invalid.")

        def get_quote(self, **k):
            raise RuntimeError("Authentication failed. Your API token has either expired or is invalid.")

    g = GrowwBroker(make_cfg())
    monkeypatch.setattr(g, "_login", lambda: (setattr(g, "_client", Dead()), setattr(g, "_login_at", broker_mod.now_ist())))
    b = Bot(monkeypatch)
    b.broker.data = g
    monkeypatch.setattr(b.app.engine, "check_readiness", lambda: False)   # its morning message is tested elsewhere
    import dashboard
    monkeypatch.setitem(dashboard._probe, "at", -1e9)            # no Groww check made recently
    sent = []
    monkeypatch.setattr(b.app.engine, "notify", lambda m: sent.append(m))
    d = b.client.get(f"/api/dashboard/{SECRET}").get_json()     # nothing talked to Groww yet: the dashboard asks once
    assert d["price_feed"] == "groww-error" and "Authentication failed" in d["groww_error"]
    b.tick()
    assert not sent                                               # not yet 2 minutes
    g.health["down_since"] -= 121
    b.tick()
    assert sent and "Groww is not answering" in sent[0]
    g.record(True)                                                # Groww answers again
    b.tick()
    assert sent[-1] == "Groww is answering again."
    assert b.client.get(f"/api/dashboard/{SECRET}").get_json()["groww_error"] is None


def test_export_candle_size_is_read_from_the_file():
    import simulate_day as sd
    five = 'Date,Symbol\n"04-12-2026 9:15 am",A\n"04-12-2026 9:20 am",A\n"04-12-2026 9:35 am",B\n'
    fifteen = 'Date,Symbol\n"04-12-2026 9:15 am",A\n"04-12-2026 10:00 am",A\n"04-12-2026 1:15 pm",B\n'
    assert sd.export_candle_minutes(five) == 5
    assert sd.export_candle_minutes(fifteen) == 15
    assert sd.export_candle_minutes("Date,Symbol\n") == 15
    alerts = next(iter(sd.parse_chartink_export(five, "main").values()))
    assert [a[0].strftime("%H:%M:%S") for a in alerts] == ["09:20:09", "09:25:09", "09:40:09"]
    cfg = make_cfg(alert_interval_minutes=15, signal_timeout_minutes=16)
    c5 = sd.config_for_candle(cfg, 5)
    assert (c5.alert_interval_minutes, c5.signal_timeout_minutes) == (5, 6)
    assert sd.config_for_candle(make_cfg(signal_timeout_minutes=31), 5).signal_timeout_minutes == 31
    assert sd.config_for_candle(cfg, 15) is cfg


def test_total_limits_count_long_and_short_together(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=6, max_trades_per_day=6,
            long_enabled=True, fresh_signal_only=False, total_max_open=2, total_max_per_day=5)
    r = (b.at("10:15"), b.alert("S1,S2,S3"))[1]
    assert "entered SELL S1" in r and "entered SELL S2" in r and "skipped S3: max 2 open trades reached, long + short" in r
    r = _long_alert(b, "10:15", "L1")
    assert "entered" not in r and "long + short (max 2)" in r
    e = b.app.engine
    for tr in list(e.store.active_trades()):
        e.exit(tr, "test", {})
    _long_alert(b, "10:30", "L1,L2")          # 2 more -> 4 taken
    for tr in list(e.store.active_trades()):
        e.exit(tr, "test", {})
    r = (b.at("10:45"), b.alert("S3,S4,S5"))[1]          # only 1 more allowed today (5 in all)
    assert "entered SELL S3" in r and "skipped S4, S5: already took 5 trade(s) today, long + short" in r
    for tr in list(e.store.active_trades()):
        e.exit(tr, "test", {})
    assert "already took 5 trade(s) today, long + short" in _long_alert(b, "11:00", "L9")
    assert "outside" in (b.at("12:00"), b.alert("S9"))[1]


def test_two_in_a_row_then_one_at_a_time_until_a_loss(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:00"), entry_end=t("12:30"), max_open_trades=6, max_trades_per_day=6,
            long_enabled=True, fresh_signal_only=True,
            confirm_alerts=2, total_max_open=2, total_stop_after_loss=True, total_initial_trades=2, max_prior_move_pct=0, daily_loss_limit=0)
    e = b.app.engine
    say = lambda hhmm, s: (b.at(hhmm), b.alert(s))[1]
    shut = lambda sym, px: e.exit(next(x for x in e.store.active_trades() if x["symbol"] == sym), "test", {sym: px})
    assert "2 alerts in a row" in say("10:00", "S1,S2")
    r = say("10:15", "S1,S2")                                   # 2nd alert in a row: both enter
    assert "entered SELL S1" in r and "entered SELL S2" in r
    _long_alert(b, "10:15", "L1")
    assert "long + short (max 2)" in _long_alert(b, "10:30", "L1")   # 2 open already
    shut("S1", 990)                                             # short won
    r = _long_alert(b, "10:45", "L1,L2")
    _long_alert(b, "10:30", "L2")
    r = _long_alert(b, "10:45", "L2")
    assert "waits until the open trade closes in profit" in r   # 2 taken, S2 still open
    shut("S2", 995)                                             # won too: one more allowed
    b.at("11:00"); assert e._entry_blocked(e.now(), e.books["long"]) is None
    _long_alert(b, "10:45", "L3")
    r = _long_alert(b, "11:00", "L3")
    assert "entered BUY L3" in r
    shut("L3", 90)                                              # long lost: no more trades at all
    b.at("11:15")
    assert "lost today" in e._entry_blocked(e.now(), e.books["main"])
    assert "lost today" in e._entry_blocked(e.now(), e.books["long"])


def test_short_confirm_alerts_setting(monkeypatch):
    monkeypatch.setenv("CONFIRM_ALERTS", "2")
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    from config import Config
    assert Config.from_env().confirm_alerts == 2


def test_two_at_a_time_until_a_loss(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=6, max_trades_per_day=6,
            long_enabled=True, fresh_signal_only=False, total_max_open=2, total_stop_after_loss=True,
            total_initial_trades=0, max_prior_move_pct=0, daily_loss_limit=0)
    e = b.app.engine
    shut = lambda sym, px: e.exit(next(x for x in e.store.active_trades() if x["symbol"] == sym), "test", {sym: px})
    b.at("10:15"); assert b.alert("S1,S2").count("entered") == 2
    shut("S1", 990)                                    # won: a 3rd can go in while S2 is still open
    assert "entered BUY L1" in _long_alert(b, "10:30", "L1")
    assert "long + short (max 2)" in _long_alert(b, "10:45", "L1,L2")
    shut("L1", 110)
    assert "entered BUY L2" in _long_alert(b, "11:00", "L2")
    shut("L2", 90)                                     # a loss: nothing more today
    assert "lost today" in _long_alert(b, "11:15", "L3")
    assert "outside long entry window 10:00-12:00" in _long_alert(b, "12:00", "L9")   # longs stop at 12:00 like shorts


def test_stop_after_two_losses_with_three_open(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=6, max_trades_per_day=6,
            fresh_signal_only=False, total_max_open=3, total_stop_after_loss=True, total_initial_trades=0,
            total_losses_allowed=2, max_prior_move_pct=0, daily_loss_limit=0)
    e = b.app.engine
    shut = lambda sym, px: e.exit(next(x for x in e.store.active_trades() if x["symbol"] == sym), "test", {sym: px})
    b.at("10:15"); r = b.alert("S1,S2,S3,S4")
    assert r.count("entered") == 3 and "skipped S4: max 3 open trades reached, long + short" in r
    shut("S1", 1010)                                   # 1st loss: still trading
    b.at("10:30"); assert "entered SELL S5" in b.alert("S2,S3,S5")
    shut("S2", 1010)                                   # 2nd loss: stop
    b.at("10:45"); assert "2 trades lost today" in b.alert("S3,S5,S6")


def test_advisor_suggests_a_change_that_would_have_made_more():
    import advisor
    from engine import Book
    opps = []
    for i in range(30):   # every day: a short at 10:30 that wins, and one at 12:30 (outside 10-12) that wins more
        day = f"2026-11-{(i % 28) + 1:02d}" if i < 28 else f"2026-10-{i:02d}"
        for n, (hhmm, out, net) in enumerate((("10:30", "11:30", 100), ("12:30", "13:30", 900))):
            opps.append(dict(day=day, id=n + 1, book="main", symbol=f"S{n}", entry_time=hhmm,
                             entry_at=f"{day}T{hhmm}:09+05:30", exit_at=f"{day}T{out}:00+05:30",
                             net=net, gross=net + 90, held_min=60, exit_reason="signal no longer true",
                             taken=hhmm == "10:30"))
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"), total_max_open=2, margin_per_trade=25000)
    a = advisor.advise(cfg, {"main": Book("main", "SELL", 6, 6, 2, start=t("10:00"), end=t("12:00"))}, opps)
    assert a["ready"] and a["base"]["net"] == 3000 and a["matched"] == 30
    top = a["suggestions"][0]
    assert top["settings"] == {"ENTRY_END": "13:00"} and top["confidence"] == "strong" and top["delta"] == 27000
    assert any(p["title"].startswith("Time of entry") for p in a["perspectives"])
    assert advisor.advise(cfg, {}, opps[:4])["ready"] is False


def test_entry_exit_variants_are_valid_settings():
    import dataclasses
    import advisor
    from engine import Book
    cfg = make_cfg(confirm_alerts=2, stop_loss_pct=2, signal_timeout_minutes=16)
    books = {"main": Book("main", "SELL", 2, 6, 2), "long": Book("long", "BUY", 2, 6, 2)}
    vs = advisor.entry_exit_variants(cfg, books)
    keys = {v["key"] for v in vs}
    assert {"confirm_alerts=1", "confirm_alerts=3", "sl=1", "timeout=0", "timeout=31"} <= keys
    assert not any(k.startswith("long_") for k in keys)
    assert "sl=2" not in keys and "confirm_alerts=2" not in keys
    for v in vs:
        dataclasses.replace(cfg, **v["over"])          # every override is a real setting
        assert v["settings"]


def test_advisor_ignores_a_gain_from_one_lucky_day():
    import advisor
    from engine import Book
    opps = []
    days = [f"2026-11-{d:02d}" for d in range(1, 31)]
    for i, day in enumerate(days):
        opps.append(dict(day=day, id=1, book="main", symbol="S", entry_time="10:30",
                         entry_at=f"{day}T10:30:09+05:30", exit_at=f"{day}T11:30:00+05:30",
                         net=100, gross=190, held_min=60, exit_reason="signal no longer true", taken=True))
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"), stop_loss_pct=2, margin_per_trade=25000)
    books = {"main": Book("main", "SELL", 6, 6, 2, start=t("10:00"), end=t("12:00"))}
    base = {d: dict(net=100, count=1, wins=1) for d in days}
    lucky = dict(base, **{days[3]: dict(net=9000, count=1, wins=1)})     # +8,900, all on one day
    steady = {d: dict(net=400, count=1, wins=1) for d in days}            # +300 every day
    a = advisor.advise(cfg, books, opps, {"base": base, "sl=1": lucky, "sl=1.5": steady})
    titles = [s["title"] for s in a["suggestions"]]
    assert "Stop-loss 1.5%" in titles and "Stop-loss 1%" not in titles
    assert any("one day only" in c and days[3] in c for c in a["caveats"])
    assert next(x for x in a["exit_tests"] if x["title"] == "Stop-loss 1%")["lucky"]


def test_simulator_taken_trade_counts_as_your_rules_closed_it(monkeypatch):
    """The daily loss limit closes open trades early; the trade shown as taken must carry that result,
    not the every-signal run's (which has no loss limit)."""
    import dataclasses
    import simulate_day as sd
    from datetime import time as dtime, timedelta
    monkeypatch.setattr(sd._time, "sleep", lambda *_: None)

    class Moves:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"

        def get_historical_candle_data(self, trading_symbol, end_time, **k):
            d, out = datetime.strptime(end_time[:10], "%Y-%m-%d"), []
            for back in range(7):
                m = datetime.combine(d - timedelta(days=back), dtime(9, 15))
                while m.time() <= dtime(15, 29):
                    late = back == 0 and m.time() >= dtime(11, 0)
                    p = 110 if late and trading_symbol == "LOSER" else 100   # the short LOSER rises: stop-loss at 11:00
                    if back == 0 and trading_symbol == "WINNER" and m.time() >= dtime(11, 30):
                        p = 80
                    out.append([m.isoformat(), p, p, p, p, 1000]); m += timedelta(minutes=1)
            return {"candles": out}

    csv_text = ('"Date","Symbol"\n"03-12-2026 10:15 am","LOSER"\n"03-12-2026 10:15 am","WINNER"\n'
                + "".join(f'"03-12-2026 {h} am","LOSER"\n"03-12-2026 {h} am","WINNER"\n'
                          for h in ("10:30", "10:45", "11:00", "11:15", "11:30", "11:45")))
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=2, max_trades_per_day=5,
                   fresh_signal_only=False, max_prior_move_pct=0, stop_loss_pct=2, daily_loss_limit=1000,
                   margin_per_trade=25000, leverage=5)
    day, alerts = next(iter(sd.parse_chartink_export(csv_text, "main").items()))
    r = sd.simulate(cfg, sorted(alerts, key=lambda x: x[0]), Moves(), day)
    w = next(o for o in r["opportunities"] if o["symbol"] == "WINNER" and o["taken"])
    assert w["exit_reason"] == "daily loss limit" and w["exit_time"] == "11:00"     # closed with the loser
    clock = [datetime.combine(day, dtime(9, 15), tzinfo=IST)]
    shadow = sd.run_variant(dataclasses.replace(cfg, dry_run=True, daily_loss_limit=0, db_path=":memory:",
                                                telegram_bot_token=""), sorted(alerts, key=lambda x: x[0]),
                            sd.HistoryPrices(Moves(), day.isoformat(), clock), clock, day)[0]
    assert next(x for x in shadow if x["symbol"] == "WINNER")["net"] > w["net"] + 1000   # it would have run on
    assert r["taken"]["net"] == round(sum(x["net"] for x in r["current"]["trades_list"]), 2)


def test_trade_limits_of_zero_mean_no_limit(monkeypatch):
    import config
    for k in ("MAX_OPEN_TRADES", "MAX_TRADES_PER_DAY"):
        monkeypatch.setenv(k, "0")
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    cfg = config.Config.from_env()
    assert cfg.max_open_trades == cfg.max_trades_per_day == config.NO_LIMIT
    b = Bot(monkeypatch, max_open_trades=config.NO_LIMIT, max_trades_per_day=config.NO_LIMIT)
    r = b.alert("AAA,BBB,CCC,DDD,EEE,FFF,GGG", "100,100,100,100,100,100,100")
    assert r.count("entered SELL") == 7


def test_exit_after_two_missed_alerts(monkeypatch):
    b = Bot(monkeypatch, exit_after_missed=2, alert_interval_minutes=5, signal_timeout_minutes=6, fresh_signal_only=False)
    b.at("11:00"); assert "entered SELL AAA" in b.alert("AAA")
    b.at("11:05"); r = b.alert("BBB")
    assert "holding AAA: missing from 1 alert(s), exits after 2" in r and b.active["symbol"] == "AAA"
    b.at("11:10"); assert "holding AAA: signal still true" in b.alert("AAA,BBB")   # back: the count starts again
    b.at("11:15"); b.alert("BBB")
    b.at("11:20"); assert "exited AAA" in b.alert("BBB")
    t = [x for x in b.store.trades_on("2026-11-27") if x["symbol"] == "AAA"][0]
    assert t["exit_reason"] == "missing from 2 alerts"


def test_exit_after_two_missed_alerts_also_waits_longer_with_no_alert():
    cfg = make_cfg(exit_after_missed=2, alert_interval_minutes=5, signal_timeout_minutes=6)
    assert cfg.timeout_minutes == 11          # 6 min + one more 5-min alert
    assert make_cfg(alert_interval_minutes=5, signal_timeout_minutes=6).timeout_minutes == 6
    assert make_cfg(exit_after_missed=2, signal_timeout_minutes=0).timeout_minutes == 0   # off stays off


def test_exit_after_missed_is_tested_by_the_advisor():
    import advisor
    from engine import Book
    cfg = make_cfg(confirm_alerts=1, stop_loss_pct=2, signal_timeout_minutes=6, alert_interval_minutes=5)
    keys = {v["key"] for v in advisor.entry_exit_variants(cfg, {"main": Book("main", "SELL", 2, 6, 1)})}
    assert {"missed=2", "missed=3"} <= keys and "missed=1" not in keys


def test_two_missed_alerts_timeout_in_the_engine(monkeypatch):
    b = Bot(monkeypatch, exit_after_missed=2, alert_interval_minutes=5, signal_timeout_minutes=6)
    b.at("11:00"); b.alert("AAA")
    b.at("11:08"); b.tick(); assert b.active is not None          # one alert missing: still held
    b.at("11:12"); b.tick(); assert b.active is None
    assert b.store.trades_on("2026-11-27")[0]["exit_reason"] == "no signal for 11 min"


def test_advisor_ideas_find_patterns_no_setting_covers():
    import advisor
    from engine import Book
    opps = []
    for i in range(1, 21):
        day = f"2026-11-{i + 2:02d}"
        # a quick loser (closed after 5 min) and a long winner each day, plus a re-entry of the loser
        for n, (sym, ent, out, held, net, gross) in enumerate((("Q", "10:00", "10:05", 5, -150, -60),
                                                              ("W", "10:10", "11:40", 90, 400, 480),
                                                              ("Q", "10:30", "10:40", 10, -120, -40))):
            opps.append(dict(day=day, id=n + 1, book="main", symbol=sym, entry_time=ent, entry_price=300,
                             entry_at=f"{day}T{ent}:09+05:30", exit_at=f"{day}T{out}:00+05:30", net=net, gross=gross,
                             charges=gross - net, held_min=held, exit_reason="signal no longer true", taken=True))
    cfg = make_cfg(entry_start=t("09:30"), entry_end=t("12:00"), alert_interval_minutes=5, signal_timeout_minutes=6)
    a = advisor.advise(cfg, {"main": Book("main", "SELL", 6, 6, 1, start=t("09:30"), end=t("12:00"))}, opps)
    titles = {x["title"]: x for x in a["ideas"]}
    quick = titles["Trades that end within two alerts lose"]
    assert quick["kind"] == "setting" and quick["settings"] == {"EXIT_AFTER_MISSED_ALERTS": "2"} and quick["trades"] == 40
    assert titles["Re-entering a stock that already lost today"]["settings"] == {"NO_REENTRY_AFTER_LOSS": "true"}
    assert any(x["settings"] == {"NO_REENTRY_AFTER_LOSS": "true"} for x in a["suggestions"])   # re-picked: saves the losers
    assert any(p["title"].startswith("Same stock again") for p in a["perspectives"])


def test_no_second_trade_in_a_stock_that_lost_today(monkeypatch):
    b = Bot(monkeypatch, no_reentry_after_loss=True, fresh_signal_only=False, max_open_trades=3)
    b.at("11:00"); assert "entered SELL AAA" in b.alert("AAA", "100")
    b.at("11:15"); b.alert("BBB", "105")                 # AAA left the alert: closed
    t = [x for x in b.store.trades_on("2026-11-27") if x["symbol"] == "AAA"][0]
    assert t["status"] == "CLOSED" and not b.app.engine._won(t)       # closed with no gain: counts as lost
    b.at("11:30"); r = b.alert("AAA,BBB", "100,105")
    assert "skipped AAA: lost earlier today" in r and "AAA" not in [x["symbol"] for x in b.store.active_trades()]
    b2 = Bot(monkeypatch, fresh_signal_only=False, max_open_trades=3)      # off (the default): AAA is traded again
    b2.at("11:00"); b2.alert("AAA", "100"); b2.at("11:15"); b2.alert("BBB", "105")
    b2.at("11:30"); assert "entered SELL AAA" in b2.alert("AAA,BBB", "100,105")


def test_simulator_retries_when_groww_refuses_a_request(monkeypatch):
    """Long runs hit Groww's rate limit now and then: a refused request is tried again, not lost."""
    import simulate_day
    from datetime import datetime as _dt
    monkeypatch.setattr(simulate_day._time, "sleep", lambda s: None)

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        calls = 0
        def get_historical_candle_data(self, trading_symbol, start_time, end_time, **k):
            Client.calls += 1
            if Client.calls <= 2:
                raise RuntimeError("Rate limit exceeded")
            start = int(_dt(2026, 11, 26, 9, 15, tzinfo=IST).timestamp())
            return {"candles": [[start + 60 * i, 100.0, 100.5, 99.5, 100.2, 1000] for i in range(375)]}
    simulate_day._candles.clear()
    hp = simulate_day.HistoryPrices(Client(), "2026-11-26", [_dt(2026, 11, 26, 10, 0, tzinfo=IST)])
    assert hp.ltp("AAA") == 100.0 and hp.used["AAA"] == 1
    simulate_day._candles.clear()


def test_simulator_gives_each_day_the_same_result_in_a_long_or_short_run(monkeypatch):
    """A day's result must not depend on how many days are run with it (1 week vs months)."""
    import random as _r
    import simulate_day
    from datetime import datetime as _dt, date as _date, timedelta as _td
    monkeypatch.setattr(simulate_day._time, "sleep", lambda s: None)

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, start_time, end_time, interval_in_minutes=1, **k):
            out = []
            d = _dt.strptime(start_time[:10], "%Y-%m-%d").date()
            end = _dt.strptime(end_time[:10], "%Y-%m-%d").date()
            while d <= end:
                if d.weekday() < 5:
                    rnd = _r.Random(f"{trading_symbol}{d}")
                    p, t0 = 500.0, int(_dt(d.year, d.month, d.day, 9, 15, tzinfo=IST).timestamp())
                    for i in range(0, 375, interval_in_minutes):
                        c = p * (1 + rnd.gauss(0, 0.002))
                        out.append([t0 + 60 * i, p, max(p, c), min(p, c), c, 1000])
                        p = c
                d += _td(days=1)
            return {"candles": out}
    syms = ["AAA", "BBB", "CCC", "DDD"]
    by_day = {}
    for n in range(8):
        day = _date(2026, 11, 16) + _td(days=n)
        if day.weekday() >= 5:
            continue
        rnd = _r.Random(n)
        alerts = []
        for k in range(10):
            when = _dt(day.year, day.month, day.day, 10, 0, 9, tzinfo=IST) + _td(minutes=15 * k)
            alerts.append((when, "main", {"stocks": ",".join(rnd.sample(syms, 2)), "trigger_prices": ""}))
        by_day[day] = alerts
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=2, daily_loss_limit=3000,
                   no_reentry_after_loss=True, max_prior_move_pct=0)
    simulate_day._candles.clear()
    long_run = simulate_day.simulate_range(cfg, by_day, Client())
    last = max(by_day)
    short_run = simulate_day.simulate_range(cfg, {last: by_day[last]}, Client())
    pick = lambda R: [(o["symbol"], o["entry_at"], o["exit_at"], o["net"], o["taken"]) for o in R["opportunities"]
                      if o["day"] == last.isoformat()]
    assert long_run["days"] == 6 and pick(long_run) and pick(long_run) == pick(short_run)
    # signal model: every signal is described and learned walk-forward (a day only learns from the days before it)
    assert all(o.get("features") for o in long_run["opportunities"])
    days = long_run["model"]["days"]
    assert days[0]["signals_learned"] == 0 and all(a["signals_learned"] < b["signals_learned"] for a, b in zip(days, days[1:]))
    import scorer
    monkeypatch.setattr(scorer, "MIN_SIGNALS", 5)
    simulate_day._candles.clear()
    run = simulate_day.simulate_range(make_cfg(entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=1,
                                               pick_order="model", max_prior_move_pct=0), by_day, Client())
    assert run["model"]["active_from"] == sorted(by_day)[1].isoformat() and run["model"]["trained"]
    assert any("ranked by the signal model" in d["result"] for d in run["decisions"])
    simulate_day._candles.clear()


class _StretchData:
    """Groww stand-in: yesterday's close and normal daily range per stock (both at 100 now)."""
    prev = {"FAR": 100 / 0.97, "NEAR": 100 / 0.995}
    def ltp(self, s): return 100.0
    def day_change_pct(self, s): return None      # no quotes in the Groww plan: stretch must not need them
    def daily_stats(self, s, day): return dict(prev_close=self.prev[s], range=2.0) if s in self.prev else None




def test_stretch_off_by_default_still_records_it(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2, max_prior_move_pct=0)
    b.broker.data = _StretchData()
    b.at("11:00")
    r = b.alert("FAR,NEAR", "100,100")
    assert "entered SELL FAR" in r and "entered SELL NEAR" in r
    assert {t["symbol"]: t["stretch"] for t in b.store.active_trades()} == {"FAR": 1.5, "NEAR": 0.25}




def test_daily_range_from_groww_candles():
    from broker import daily_range_from
    from datetime import date as _date, datetime as _dt
    rows = [[int(_dt(2026, 11, d, 9, 15, tzinfo=IST).timestamp()), 100, 102, 98, 100, 1] for d in range(2, 27) if _dt(2026, 11, d).weekday() < 5]
    rows.append([int(_dt(2026, 11, 27, 9, 15, tzinfo=IST).timestamp()), 100, 120, 80, 100, 1])   # the day itself: not used
    got = daily_range_from({"candles": rows}, _date(2026, 11, 27))
    assert got["bars"][-1] == ("2026-11-26", 98.0, 102.0, 100.0) and len(got["bars"]) == 19
    got.pop("bars")
    assert got == dict(prev_close=100.0, range=4.0, run5=0.0)
    assert daily_range_from({"candles": rows[:3]}, _date(2026, 11, 27)) is None




def test_simulator_gets_yesterday_when_the_day_is_at_the_older_service_limit(monkeypatch):
    """Near Groww's ~3-month limit the 1-minute history has the day but not the days before: yesterday's
    close then comes from 15-minute candles, so 'already moved' and stretch still work."""
    import simulate_day
    from datetime import datetime as _dt
    monkeypatch.setattr(simulate_day._time, "sleep", lambda s: None)

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, start_time, end_time, interval_in_minutes=1, **k):
            day = int(_dt(2026, 11, 26, 9, 15, tzinfo=IST).timestamp())
            if interval_in_minutes == 1:
                return {"candles": [[day + 60 * i, 98.0, 98.5, 97.5, 98.0, 1000] for i in range(375)]}
            prev = int(_dt(2026, 11, 25, 15, 15, tzinfo=IST).timestamp())
            return {"candles": [[prev, 100.0, 100.0, 100.0, 100.0, 500]]}
    simulate_day._candles.clear()
    hp = simulate_day.HistoryPrices(Client(), "2026-11-26", [_dt(2026, 11, 26, 10, 0, tzinfo=IST)])
    assert round(hp.day_change_pct("AAA"), 2) == -2.0
    simulate_day._candles.clear()


class _CalmData(_StretchData):
    """Groww stand-in with Nifty's daily range too."""
    def __init__(self, nifty): self.nifty = nifty
    def daily_stats(self, s, day, days=14):
        if s == "NIFTY":
            assert days == 10
            return dict(prev_close=26000, range=self.nifty) if self.nifty is not None else None
        return super().daily_stats(s, day)












class _NiftyData(_StretchData):
    def index_day_change(self): return 0.87
    def index_since_open(self): return 0.31


def test_every_trade_records_nifty_today_and_since_open(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0)
    b.broker.data = _NiftyData()
    b.at("11:00")
    assert "entered SELL NEAR" in b.alert("NEAR", "100")
    t = b.store.active_trade()
    assert (t["nifty_day"], t["nifty_open"]) == (0.87, 0.31)


def test_nifty_record_missing_does_not_block_a_trade(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA", "100")
    t = b.store.active_trade()
    assert t["nifty_day"] is None and t["nifty_open"] is None


def test_groww_nifty_since_open_from_quote(monkeypatch):
    import broker as br
    gb = br.GrowwBroker.__new__(br.GrowwBroker)
    gb._ltp_cache, gb._nifty_hist, gb._nifty_open = {}, [], None
    class G:
        SEGMENT_CASH = "CASH"
        def get_quote(self, **k): return dict(last_price=26100.0, day_change_perc=0.5, ohlc=dict(open=26000.0, close=25970.0))
    gb.client = lambda: G()
    assert round(gb.index_since_open(), 3) == round((26100 / 26000 - 1) * 100, 3)


class _RunData(_StretchData):
    """Groww stand-in: HOT rose 12% over 5 days, CALM 3%."""
    prev = {"HOT": 100.0, "CALM": 100.0}
    run = {"HOT": 12.0, "CALM": 3.0}
    def daily_stats(self, s, day, days=14):
        return dict(prev_close=100.0, range=2.0, run5=self.run[s]) if s in self.run else None




def test_long_5_day_run_off_records_it(monkeypatch):
    b = Bot(monkeypatch, long_enabled=True, max_open_trades=2, max_prior_move_pct=0)
    b.broker.data = _RunData()
    r = _long_alert(b, "11:00", "HOT,CALM")
    assert "entered BUY HOT" in r
    assert {x["symbol"]: x["run5"] for x in b.store.active_trades()}["HOT"] == 12.0


class _MovingData(_StretchData):
    def __init__(self): self.px = 100.0
    def ltp(self, s): return self.px
    def daily_stats(self, s, day, days=14): return None




def test_breakeven_off_by_default(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, stop_loss_pct=2)
    d = _MovingData(); b.broker.data = d
    b.at("11:00")
    b.alert("AAA", "100")
    d.px = 95.0; b.app.engine._last_stop_check.clear(); b.app.engine.tick()
    assert b.store.active_trade()["sl_price"] == 102.0




class _CandleData(_StretchData):
    """Groww stand-in with the 10:45-11:00 signal candle: RED fell, GREEN rose."""
    def daily_stats(self, s, day, days=14): return None
    def candles(self, s, now, minutes=15):
        start = datetime(2026, 11, 27, 10, 45, tzinfo=IST)
        o, c = {"RED": (100, 99.5), "GREEN": (100, 100.6)}[s]
        return [(start, o, max(o, c), min(o, c), c, 1000)]




def test_red_candle_rule_off_by_default(monkeypatch):
    b = Bot(monkeypatch, long_enabled=True, max_open_trades=2,
            max_prior_move_pct=0)
    b.broker.data = _CandleData()
    r = _long_alert(b, "11:00", "RED,GREEN")
    assert "entered BUY RED" in r




def test_target_mode_off_by_default(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, stop_loss_pct=2)
    d = _MovingData(); b.broker.data = d
    b.at("11:00")
    b.alert("AAA", "100")
    d.px = 95.0; b.app.engine.tick()
    assert b.store.active_trade()["status"] == "OPEN"






def test_day_profit_target_off_by_default(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, stop_loss_pct=2)
    d = _MovingData(); b.broker.data = d
    b.at("11:00"); b.alert("AAA", "100")
    d.px = 90.0; b.app.engine.tick()
    assert b.store.active_trades()


def test_panic_button_closes_all_and_blocks_new_trades_until_resume(monkeypatch, tmp_path):
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=3, max_trades_per_day=9, fresh_signal_only=False)
    b.at("11:00")
    r = b.alert("AAA,BBB")
    assert "entered SELL AAA" in r and "entered SELL BBB" in r
    j = b.client.post(f"/api/panic/{SECRET}").get_json()
    assert j["ok"] and sorted(j["closed"]) == ["AAA", "BBB"] and j["halted_at"]
    assert not b.store.active_trades()
    assert {t["exit_reason"] for t in b.store.trades_on(b.app.engine.now().date().isoformat())} == {"panic button"}
    b.at("11:15")
    assert "stopped by the panic button" in b.alert("CCC")
    assert b.client.get(f"/api/dashboard/{SECRET}").get_json()["halted_at"]
    b.app.engine.resume()
    b.at("11:30")
    assert "entered SELL CCC" in b.alert("CCC")


def test_panic_survives_a_restart(tmp_path):
    from store import Store as S
    s = S(str(tmp_path / "db" / "j.sqlite"))
    s.set_setting("halted_at", "2026-11-27T11:00:00+05:30")
    s2 = S(str(tmp_path / "db" / "j.sqlite"))
    assert s2.get_setting("halted_at") == "2026-11-27T11:00:00+05:30"
    s2.set_setting("halted_at", None)
    assert s2.get_setting("halted_at") is None


def test_panic_needs_the_secret(bot):
    assert bot.client.post("/api/panic/wrong-secret-xxxxxxxx").status_code in (401, 403, 404)


def test_panic_waits_for_groww_cancellation_requested(monkeypatch):
    """Groww answers a stop-loss cancel with CANCELLATION_REQUESTED first, and refuses to cancel an order that is
    already cancelled. The exit must wait for CANCELLED instead of failing (and failing again on every retry)."""
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=3, max_trades_per_day=9, fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    br, e = b.app.engine.broker, b.app.engine
    e.CANCEL_WAIT_SECONDS = 2
    monkeypatch.setattr("engine.time.sleep", lambda s: None)
    oid = b.store.active_trades()[0]["sl_order_id"]
    real_state, real_cancel, seen = br.order_state, br.cancel, []

    def order_state(o):
        if o == oid and br.stops[o]["status"] == "CANCELLED" and len(seen) < 2:
            seen.append(1)
            return "CANCELLATION_REQUESTED", 0, 0.0
        return real_state(o)

    def cancel(o):
        if br.stops[o]["status"] != "OPEN":
            raise RuntimeError("order not cancellable")
        real_cancel(o)
    br.order_state, br.cancel = order_state, cancel
    j = b.client.post(f"/api/panic/{SECRET}").get_json()
    assert j["ok"] and j["closed"] == ["AAA"] and not b.store.active_trades()
    assert br.net_position("AAA") == 0


def test_exit_retry_does_not_cancel_an_already_cancelled_stop(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=3, max_trades_per_day=9, fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    br = b.app.engine.broker
    t = b.store.active_trades()[0]
    br.stops[t["sl_order_id"]]["status"] = "CANCELLED"     # cancelled by an earlier, failed attempt
    br.cancel = lambda o: (_ for _ in ()).throw(RuntimeError("order not cancellable"))
    assert b.client.post(f"/api/panic/{SECRET}").get_json()["closed"] == ["AAA"]
    assert br.net_position("AAA") == 0


def test_trade_closed_in_groww_app_is_noticed(monkeypatch):
    """Live: a trade closed by hand in the Groww app stops showing as open, even if its stop-loss can't be
    cancelled (Groww: "Cancellation not allowed")."""
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=3, max_trades_per_day=9, fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    e, br = b.app.engine, b.app.engine.broker
    br.ltp = lambda s: 990.0
    br.cancel = lambda o: (_ for _ in ()).throw(RuntimeError("Cancellation not allowed"))
    br.order_state = lambda o: ("OPEN", 0, 0.0)          # the stop looks live and can't be cancelled
    e.CANCEL_WAIT_SECONDS = 0
    e.cfg.dry_run = False
    b.tick()                                               # within a minute of entry: not checked yet
    assert b.store.active_trades()
    b.at("11:02")
    b.tick()
    assert b.store.active_trades()                         # Groww still shows the position: keep it
    br.positions["AAA"] = 0                                # you exit it in the Groww app
    b.at("11:03")
    e._last_pos_check.clear()
    b.tick()
    assert not b.store.active_trades()
    t = b.store.trades_on("2026-11-27")[0]
    assert t["exit_reason"] == "closed in Groww app" and t["exit_price"] == 990.0
    assert len(br.orders) == 1                             # no buy-back order was sent


def test_exit_after_closing_in_groww_app_does_not_get_stuck(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=3, max_trades_per_day=9, fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    br = b.app.engine.broker
    br.cancel = lambda o: (_ for _ in ()).throw(RuntimeError("Cancellation not allowed"))
    br.order_state = lambda o: ("OPEN", 0, 0.0)
    b.app.engine.CANCEL_WAIT_SECONDS = 0
    br.positions["AAA"] = 0
    j = b.client.post(f"/api/panic/{SECRET}").get_json()
    assert j["closed"] == ["AAA"] and not b.store.active_trades() and len(br.orders) == 1


def test_stop_loss_is_a_stop_limit_order_within_nse_range(monkeypatch):
    """Groww's SL-M orders were rejected by NSE (16448: limit vs trigger beyond 3%); the stop is a stop-limit
    order with its limit 2% beyond the trigger."""
    import broker as broker_mod
    from broker import GrowwBroker
    sent = {}

    class G:
        VALIDITY_DAY, SEGMENT_CASH, PRODUCT_MIS = "DAY", "CASH", "MIS"
        ORDER_TYPE_STOP_LOSS, ORDER_TYPE_STOP_LOSS_MARKET = "SL", "SL_M"

        def place_order(self, **kw):
            sent.update(kw)
            return {"groww_order_id": "X1"}
    g = GrowwBroker(make_cfg())
    monkeypatch.setattr(g, "client", lambda: G())
    assert g.stop_loss_order("CLEANMAX", "BUY", 109, 1281.4, "r", limit=1307.0) == "X1"
    assert sent["order_type"] == "SL" and sent["price"] == 1307.0 and sent["trigger_price"] == 1281.4
    b = Bot(monkeypatch)
    e = b.app.engine
    lim = e.stop_limit(1281.4, "BUY")
    assert 1281.4 < lim <= 1281.4 * 1.03 and lim == 1307.0
    assert e.stop_limit(100.0, "SELL") == 98.0


def test_rejected_stop_loss_is_replaced(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    br, e = b.app.engine.broker, b.app.engine
    old = b.store.active_trades()[0]["sl_order_id"]
    br.stops[old]["status"] = "REJECTED"                  # NSE rejected it
    e._last_stop_check.clear()
    b.tick()                                              # notices the rejection
    b.tick()                                              # places a new stop
    t = b.store.active_trades()[0]
    assert t["sl_order_id"] and t["sl_order_id"] != old


def test_alerts_tab_records_problems_and_clears_unread(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False)
    e = b.app.engine
    e.notify("BOUGHT AAA x1")                                       # normal news: not an alert
    e.notify("URGENT: could not exit AAA (boom). Retrying")
    e.notify("URGENT: could not exit AAA (boom). Retrying")         # repeat within 10 min: kept once
    import logging
    logging.getLogger("broker").error("Groww broke for %s", "BBB")
    logging.getLogger("broker").warning("only a warning")             # warnings come through notify() only
    logging.getLogger("engine.sim").error("simulator noise")        # the simulator never shows up      # the simulator never shows up
    j = b.client.get(f"/api/dashboard/{SECRET}").get_json()["issues"]
    texts = [x["text"] for x in j["log"]]
    assert texts == ["Groww broke for BBB", "URGENT: could not exit AAA (boom). Retrying"]
    assert [x["level"] for x in j["log"]] == ["critical", "critical"] and j["unseen"] == 2
    assert b.client.post(f"/api/alerts-seen/{SECRET}").get_json()["ok"]
    assert b.client.get(f"/api/dashboard/{SECRET}").get_json()["issues"]["unseen"] == 0


def test_alerts_tab_live_checks(monkeypatch):
    import dashboard as dash
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    e, cfg = b.app.engine, b.app.engine.cfg
    cfg.dry_run = False
    b.store.update_trade(b.store.active_trades()[0]["id"], sl_order_id=None)
    groww = dict(available=True, positions=[dict(symbol="AAA", net_qty=-100, product="MIS"),
                                            dict(symbol="ZZZ", net_qty=50, product="MIS")],
                 orders=[dict(symbol="AAA", bot=True, status="REJECTED", type="SL", side="BUY", time="11:00")])
    now = e.now().replace(hour=12, minute=0)
    checks = dash.live_checks(e, b.store, cfg, now, {"main": now.replace(hour=11).isoformat()}, None, groww)
    titles = " | ".join(c["title"] for c in checks)
    assert "AAA has no stop-loss order in Groww" in titles
    assert "ZZZ (+50) that the bot is not tracking" in titles
    assert "rejected the SL BUY order for AAA" in titles
    assert "SHORT scan: no Chartink alert for 60 minutes (last at 11:00)" in titles
    assert checks[0]["level"] == "critical"
    e._pending_exit[b.store.active_trades()[0]["id"]] = "panic button"
    titles = " | ".join(c["title"] for c in dash.live_checks(e, b.store, cfg, now, {}, "timeout", dict(available=False)))
    assert "could not close AAA" in titles and "Groww is not answering (timeout)" in titles
    assert "SHORT scan: no Chartink alert received today" in titles


def test_closed_in_groww_uses_grows_exit_price(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    br, e = b.app.engine.broker, b.app.engine
    br.exit_avg = lambda s, side: 1004.5 if (s, side) == ("AAA", "SELL") else None
    br.ltp = lambda s: 1020.0
    br.positions["AAA"] = 0
    e.cfg.dry_run = False
    b.at("11:05")
    b.tick()
    t = b.store.trades_on("2026-11-27")[0]
    assert t["status"] == "CLOSED" and t["exit_price"] == 1004.5 and t["exit_reason"] == "closed in Groww app"


def test_fix_trade_script(monkeypatch, tmp_path):
    import fix_trade
    from store import Store as S
    db = str(tmp_path / "t.db")
    s = S(db)
    tid = s.add_trade(day="2026-12-10", symbol="CLEANMAX", side="SELL", qty=109, scan_name="x", entry_time="2026-12-10T09:30:00+05:30",
                      entry_price=1256.18, last_signal_at="2026-12-10T09:30:00+05:30", status="OPEN", book="main")
    s.update_trade(tid, status="CLOSED", exit_price=1267.9, exit_reason="no signal for 16 min")
    monkeypatch.setattr(fix_trade.Config, "from_env", staticmethod(lambda: make_cfg(db_path=db)))
    monkeypatch.setattr(fix_trade, "now_ist", lambda: datetime(2026, 12, 10, 14, 0, tzinfo=IST))
    assert fix_trade.main(["fix_trade.py", "cleanmax", "1250"]) == 0
    t = S(db).trades_on("2026-12-10")[0]
    assert t["exit_price"] == 1250 and t["exit_reason"] == "closed in Groww app"


def test_order_flow_check_runs_the_bots_own_order_path():
    import order_flow_check as ofc
    cfg = make_cfg(margin_per_trade=27500)
    br = PaperBroker(cfg)
    br.ltp = lambda s: 800.0
    ofc.results.clear()
    assert ofc.run(cfg, br, "SBIN", datetime(2026, 11, 27, 11, 0, tzinfo=IST), wait=lambda s: None)
    sides = [(o["side"], o["qty"]) for o in br.orders]
    assert sides == [("SELL", 1), ("BUY", 1)] and br.net_position("SBIN") == 0
    assert all(s["status"] == "CANCELLED" for s in br.stops.values())


def test_reset_dashboard_backs_up_and_clears(tmp_path):
    import reset_dashboard
    from store import Store as S
    db = str(tmp_path / "data" / "trades.db")
    s = S(db)
    s.add_trade(day="2026-12-10", symbol="A", side="SELL", qty=1, scan_name="x", entry_time="2026-12-10T09:30:00+05:30",
                last_signal_at="2026-12-10T09:30:00+05:30", status="OPEN", book="main")
    s.add_event("2026-12-10T09:30:00+05:30", "warning", "x")
    s.set_setting("halted_at", "2026-12-10T10:00:00+05:30")
    s.set_setting("profit_lock_hit", "2026-12-10 4000"); s.set_setting("paper_trial", "{}")
    s.log_alert("2026-12-09T10:00:00+05:30", '{"stocks": "A"}')
    backup = reset_dashboard.reset(db)
    s2 = S(db)
    assert not s2.trades_on("2026-12-10") and not s2.events() and s2.get_setting("halted_at")
    assert not s2.alert_days() and s2.get_setting("profit_lock_hit") is None and s2.get_setting("paper_trial") is None
    assert S(backup).trades_on("2026-12-10")


def test_reset_trades_only_keeps_earlier_alerts(tmp_path):
    import reset_dashboard
    from store import Store as S
    db = str(tmp_path / "trades.db")
    s = S(db)
    s.add_trade(day="2026-12-18", symbol="A", side="SELL", qty=1, scan_name="x", entry_time="2026-12-18T09:30:00+05:30",
                last_signal_at="2026-12-18T09:30:00+05:30", status="CLOSED", book="main")
    s.log_alert("2026-12-17T10:00:00+05:30", '{"stocks": "A"}')
    s.log_alert("2026-12-18T10:00:00+05:30", '{"stocks": "A"}')
    s.set_setting("paper_trial", "{}")
    s.set_setting("halted_at", "x")
    for k in ("profit_lock_hit", "profit_lock_hit_paper", "loss_hit_live", "loss_hit_paper"):
        s.set_setting(k, "2026-12-18 4000")
    reset_dashboard.reset(db, trades_only=True, today="2026-12-18")
    s2 = S(db)
    assert not s2.trades_on("2026-12-18") and s2.alert_days() == ["2026-12-17"]
    assert s2.get_setting("paper_trial") is None and s2.get_setting("halted_at") == "x"
    assert all(s2.get_setting(k) is None for k in ("profit_lock_hit", "profit_lock_hit_paper", "loss_hit_live",
                                                   "loss_hit_paper"))   # today's locks cleared too


def test_exit_avg_skips_groww_empty_position_record(monkeypatch):
    from broker import GrowwBroker

    class G:
        SEGMENT_CASH = "CASH"

        def get_position_for_trading_symbol(self, **kw):   # what Groww really sent for SBIN on 10 Dec
            return {"positions": [
                dict(product="MIS", quantity=0, credit_quantity=0, credit_price=0.0, debit_quantity=0, debit_price=0.0),
                dict(product="MIS", quantity=0, credit_quantity=1, credit_price=1135.7, debit_quantity=1, debit_price=1135.4)]}
    g = GrowwBroker(make_cfg())
    monkeypatch.setattr(g, "client", lambda: G())
    assert g.exit_avg("SBIN", "SELL") == 1135.7 and g.exit_avg("SBIN", "BUY") == 1135.4
    assert g.net_position("SBIN") == 0


# ---------- live-money safety: Groww answering slowly or not at all ----------
def _live_bot(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False, max_open_trades=2, max_trades_per_day=9)
    b.app.engine.CANCEL_WAIT_SECONDS = 0
    monkeypatch.setattr("engine.time.sleep", lambda s: None)
    return b


def test_entry_confirmed_late_is_still_tracked_with_a_stop(monkeypatch):
    b = _live_bot(monkeypatch)
    br = b.app.engine.broker
    br.wait_for_fill = lambda oid: (_ for _ in ()).throw(RuntimeError("not filled within 15s"))  # Groww slow
    b.at("11:00")
    r = b.alert("AAA")
    t = b.store.active_trades()
    assert "entered SELL AAA" in r and t and t[0]["qty"] == 100 and t[0]["sl_order_id"]   # managed, with a stop


def test_entry_call_timed_out_but_position_exists_is_tracked(monkeypatch):
    b = _live_bot(monkeypatch)
    br = b.app.engine.broker
    real = br.market_order

    def timeout(*a):
        real(*a)                                   # Groww placed it...
        raise RuntimeError("read timeout")         # ...but the answer never arrived
    br.market_order = timeout
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    assert b.store.active_trades()[0]["qty"] == 100 and br.net_position("AAA") == -100


def test_entry_that_really_failed_is_recorded_and_its_order_cancelled(monkeypatch):
    b = _live_bot(monkeypatch)
    br = b.app.engine.broker
    cancelled = []
    br.wait_for_fill = lambda oid: (_ for _ in ()).throw(RuntimeError("not filled within 15s"))
    br.order_state = lambda oid: ("OPEN", 0, 0.0)
    br.cancel = lambda oid: cancelled.append(oid)
    br.market_order = lambda *a: "ORD-1"           # never fills, no position
    b.at("11:00")
    # the order is still live after the cancel, so it may fill later: unconfirmed, and new entries pause
    assert "entry unconfirmed" in b.alert("AAA")
    assert not b.store.active_trades() and cancelled == ["ORD-1"]


def test_exit_never_sends_a_second_order_while_the_first_may_fill(monkeypatch):
    b = _live_bot(monkeypatch)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    br, e = b.app.engine.broker, b.app.engine
    t = b.store.active_trades()[0]
    state = {"ORD-X": "OPEN"}
    real_state = br.order_state
    br.order_state = lambda oid: (state[oid], 100, 990.0) if oid in state else real_state(oid)
    br.market_order = lambda *a: "ORD-X"
    br.wait_for_fill = lambda oid: (_ for _ in ()).throw(RuntimeError("not filled within 15s"))
    sent = []
    real_mo = br.market_order
    br.market_order = lambda *a: sent.append(a) or real_mo(*a)
    assert not e.exit(t, "signal no longer true")          # exit order sent, not confirmed
    assert not e.exit(b.store.get_trade(t["id"]), "signal no longer true")   # retry: waits, no new order
    assert len(sent) == 1
    state["ORD-X"] = "EXECUTED"
    assert e.exit(b.store.get_trade(t["id"]), "signal no longer true")
    c = b.store.get_trade(t["id"])
    assert c["status"] == "CLOSED" and c["exit_price"] == 990.0 and len(sent) == 1


def test_exit_never_sends_a_blind_order_when_the_position_is_unreadable(monkeypatch):
    b = _live_bot(monkeypatch)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    br, e = b.app.engine.broker, b.app.engine
    br.net_position = lambda s: None
    before = len(br.orders)
    assert not e.exit(b.store.active_trades()[0], "panic button")
    assert len(br.orders) == before and b.store.active_trades()      # nothing sent, retried later


def test_no_reentry_into_a_stock_you_closed_yourself(monkeypatch):
    b = _live_bot(monkeypatch)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    t = b.store.active_trades()[0]
    b.store.update_trade(t["id"], status="CLOSED", exit_price=995, exit_reason="closed in Groww app")
    b.at("11:15")
    r = b.alert("AAA")
    assert "you closed it yourself" in r and not b.store.active_trades()


def test_one_trades_error_does_not_stop_the_others(monkeypatch):
    b = _live_bot(monkeypatch)
    b.at("11:00")
    r = b.alert("AAA,BBB")
    assert "entered SELL AAA" in r and "entered SELL BBB" in r
    e = b.app.engine
    real = e._tick_one
    e._tick_one = lambda t: (_ for _ in ()).throw(RuntimeError("boom")) if t["symbol"] == "AAA" else real(t)
    b.at("15:16")
    b.tick()
    assert [t["symbol"] for t in b.store.active_trades()] == ["AAA"]   # BBB was still squared off


def test_simulator_broker_matches_real_broker_calls():
    """The simulator's broker must accept every argument the engine passes (a mismatch made its stop-losses fail)."""
    import inspect
    import simulate_day
    from broker import GrowwBroker
    for name in ("market_order", "stop_loss_order"):
        real = list(inspect.signature(getattr(GrowwBroker, name)).parameters)
        sim = list(inspect.signature(getattr(simulate_day.SimBroker, name)).parameters)
        assert sim == real, name


def test_calm_day_shorts_are_taken_and_nifty_range_recorded(monkeypatch):
    """The calm-market gate is gone: shorts trade on a calm day too, and Nifty's range is still recorded."""
    b = Bot(monkeypatch, max_prior_move_pct=0)
    b.broker.data = _CalmData(0.72)
    b.at("11:00")
    assert "entered SELL NEAR" in b.alert("NEAR", "100")
    assert b.store.active_trade()["nifty_range"] == 0.72


def test_removed_rules_are_gone_and_exit_on_signal_always_on(monkeypatch):
    """Stretch, calm gate, long run/red-candle, break-even, profit targets and the exit-on-signal switch are removed:
    a trade in profit keeps its 2% stop and only closes when its stock leaves the alert."""
    import dataclasses as dc
    fields = {f.name for f in dc.fields(Config)}
    for gone in ("short_max_stretch", "long_max_stretch", "short_min_nifty_range", "long_max_run_5d",
                 "long_skip_red_candle", "breakeven_after_pct", "breakeven_lock_pct", "profit_target_pct",
                 "exit_on_signal", "day_profit_target", "stretch_scores"):
        assert gone not in fields, gone
    b = Bot(monkeypatch, max_prior_move_pct=0, stop_loss_pct=2)
    d = _MovingData(); b.broker.data = d
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA", "100")
    d.px = 97.0; b.app.engine._last_stop_check.clear(); b.app.engine.tick()   # 3% in profit
    tr = b.store.active_trade()
    assert tr and tr["sl_price"] == 102.0 and b.broker.stops[tr["sl_order_id"]]["trigger"] == 102.0
    b.at("11:15")
    assert "exited AAA" in b.alert("BBB", "100")                             # leaves the alert: exits


def test_short_skips_stock_at_lower_circuit(bot):
    """E2E/ESDS 14 Dec: stuck at the lower circuit, Groww rejected the market sell (RMS circuit breach)."""
    bot.broker.circuits["E2E"] = (438.90, 485.10, 438.90)     # at the lower circuit
    bot.broker.circuits["ESDS"] = (950.10, 1050.10, 958.0)    # within 1% of it
    bot.broker.circuits["TCS"] = (1900.0, 2100.0, 2000.0)     # far from it
    bot.at("11:05")
    r = bot.alert("E2E,ESDS,TCS", "438.9,958,2000")
    assert r.startswith("entered SELL TCS")
    assert "skipped E2E (at lower circuit (₹438.90, limit ₹438.90))" in r and "ESDS (at lower circuit" in r
    assert [o["symbol"] for o in bot.broker.orders] == ["TCS"]


def test_circuit_check_unavailable_skips_the_stock(bot):
    # review 30 Dec (R-4): fail closed. A stock whose circuit can't be checked is not traded
    bot.broker.circuits["TCS"] = (1800.0, 2200.0, 2000.0)
    real = bot.broker.circuit_limits
    bot.broker.circuit_limits = lambda s: (_ for _ in ()).throw(RuntimeError("quote failed")) if s == "INFY" else real(s)
    bot.at("11:05")
    r = bot.alert("INFY,TCS", "1000,2000")
    assert "skipped INFY (circuit check failed (RuntimeError): skipped to be safe)" in r and "entered SELL TCS" in r
    assert [o["symbol"] for o in bot.broker.orders if o.get("kind") != "stop"][:1] == ["TCS"]


def test_long_skips_stock_at_upper_circuit(bot):
    e = bot.app.engine
    bot.broker.circuits["AAA"] = (900.0, 1100.0, 1095.0)
    assert e._near_circuit("AAA", "BUY") == "at upper circuit (₹1,095.00, limit ₹1,100.00)"
    assert e._near_circuit("AAA", "SELL") is None


def test_circuit_gap_setting(bot):
    """CIRCUIT_GAP_PCT=2: ESDS 1.7% above its lower circuit is skipped (with the default 1% it was traded)."""
    e = bot.app.engine
    bot.broker.circuits["ESDS"] = (950.0, 1050.0, 966.0)          # 1.7% above the lower circuit
    assert e._near_circuit("ESDS", "SELL") is None                 # default 1%
    e.cfg.circuit_gap_pct = 2.0
    assert e._near_circuit("ESDS", "SELL") == "at lower circuit (₹966.00, limit ₹950.00)"
    e.cfg.circuit_gap_pct = 0.0                                    # 0: only when exactly at the circuit
    assert e._near_circuit("ESDS", "SELL") is None


def test_skip_stock_that_touched_lower_circuit_today(bot):
    """SKIP_CIRCUIT_TOUCHED: hit the lower circuit at 10:20, bounced 4% by 11:05: still skipped for shorts."""
    e = bot.app.engine
    bot.broker.circuits["PSB"] = (19.00, 23.00, 19.80, 19.00, 21.10)   # low = lower circuit, now 4% above it
    bot.broker.circuits["IOB"] = (27.00, 33.00, 29.54, 28.70, 30.20)   # never near it
    assert e._near_circuit("PSB", "SELL") is None                       # off by default
    e.cfg.skip_circuit_touched = True
    assert e._near_circuit("PSB", "SELL") == "touched lower circuit today (low ₹19.00, limit ₹19.00)"
    assert e._near_circuit("PSB", "BUY") is None                        # a long isn't trading into it
    bot.at("11:05")
    r = bot.alert("PSB,IOB", "19.8,29.54")
    assert "entered SELL IOB" in r and "PSB (touched lower circuit today" in r
    assert [o["symbol"] for o in bot.broker.orders] == ["IOB"]


def test_skip_stock_that_touched_upper_circuit_today_long(bot):
    e = bot.app.engine
    e.cfg.skip_circuit_touched = True
    bot.broker.circuits["UPC"] = (80.0, 120.0, 112.0, 101.0, 120.0)
    assert e._near_circuit("UPC", "BUY") == "touched upper circuit today (high ₹120.00, limit ₹120.00)"
    assert e._near_circuit("UPC", "SELL") is None


def test_circuit_settings_from_env_and_dashboard(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    monkeypatch.delenv("CIRCUIT_GAP_PCT", raising=False)
    monkeypatch.delenv("SKIP_CIRCUIT_TOUCHED", raising=False)
    c = Config.from_env()
    assert c.circuit_gap_pct == 1.0 and c.skip_circuit_touched is False
    monkeypatch.setenv("CIRCUIT_GAP_PCT", "2")
    monkeypatch.setenv("SKIP_CIRCUIT_TOUCHED", "true")
    c = Config.from_env()
    assert c.circuit_gap_pct == 2.0 and c.skip_circuit_touched is True
    monkeypatch.setenv("CIRCUIT_GAP_PCT", "25")
    with pytest.raises(ValueError):
        Config.from_env()
    b = Bot(monkeypatch, circuit_gap_pct=2.0, skip_circuit_touched=True)
    rules = b.client.get(f"/api/dashboard/{SECRET}").get_json()["rules"]
    assert rules["circuit_gap_pct"] == 2.0 and rules["skip_circuit_touched"] is True


def test_simulator_estimates_circuit_from_band_and_prev_close():
    """Groww's history has no circuit limits: the Simulator uses that day's previous close ± the band read from
    today's live quote (5%: (105 - 95) / (105 + 95)), and the day's 1-minute lows so far for 'touched'."""
    import time as _t
    import simulate_day as sd
    from datetime import datetime as _dt

    class G:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        asked = 0
        def get_quote(self, **k):
            G.asked += 1
            return {"lower_circuit_limit": 190.0, "upper_circuit_limit": 210.0}    # today: 5% around 200
    day = "2026-12-15"
    times = [_dt(2026, 12, 15, 9, 15 + i, tzinfo=IST) for i in range(30)]
    lows = [100.0 - i * 0.2 for i in range(20)] + [96.2 + i * 0.1 for i in range(10)]   # low 96.2 at 09:34
    data = dict(times=times, opens=[x + 0.1 for x in lows], closes=lows, highs=[x + 0.3 for x in lows], lows=lows,
                prev_close=101.0, avg_vol=None, slot_vol={}, c15=[], c5=[])
    sd._candles[(day, "PSB")] = (_t.monotonic(), data)
    sd._bands.pop("PSB", None)
    clock = [_dt(2026, 12, 15, 9, 44, tzinfo=IST)]
    hp = sd.HistoryPrices(G(), day, clock)
    lo, hi, price, day_lo, day_hi, est = hp.circuit_limits("PSB")
    assert (lo, hi) == (95.95, 106.05) and est is True             # 101 ± 5%
    assert day_lo == 96.2 and price == round(97.1 + 0.1, 2)
    hp.circuit_limits("PSB")
    assert G.asked == 1                                            # band asked once a day

    cfg = make_cfg(circuit_gap_pct=1.0, skip_circuit_touched=True)
    from engine import Engine
    from store import Store
    e = Engine(cfg, sd.SimBroker(cfg, data=hp, clock=clock), Store(":memory:"), clock=lambda: clock[0], quiet=True)
    assert e._near_circuit("PSB", "SELL") is None or "estimated" in e._near_circuit("PSB", "SELL")
    clock[0] = _dt(2026, 12, 15, 9, 35, tzinfo=IST)               # price 96.3: within 1% of 95.95
    assert e._near_circuit("PSB", "SELL") == "at lower circuit (₹96.30, limit ₹95.95, estimated)"
    sd._candles.pop((day, "PSB"), None)
    assert sd.miss_reason("no entry: skipped PSB (at lower circuit (₹96.30, limit ₹95.95, estimated))",
                          "2026-12-15T09:35:00+05:30", cfg, "PSB") == "Near / touched the circuit"
    assert sd.miss_reason("entered SELL IOB; skipped PSB (touched lower circuit today (low ₹19.00, limit ₹19.00))",
                          "2026-12-15T11:05:00+05:30", cfg, "PSB") == "Near / touched the circuit"


def test_simulator_band_snaps_and_handles_missing_quote():
    import simulate_day as sd
    class G:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def __init__(self, q): self.q = q
        def get_quote(self, **k):
            if isinstance(self.q, Exception):
                raise self.q
            return self.q
    for sym, q, want in (("A1", {"lower_circuit_limit": 19.0, "upper_circuit_limit": 23.05}, 0.10),
                         ("A2", {"lower_circuit_limit": 98.0, "upper_circuit_limit": 102.0}, 0.02),
                         ("A3", {}, None), ("A4", RuntimeError("down"), None)):
        sd._bands.pop(sym, None)
        assert sd.circuit_band(G(q), sym) == want, sym


def test_exit_all_in_groww_app_then_panic_gives_no_stop_warning(monkeypatch):
    """14 Dec: Exit all in the Groww app closed the position and cancelled its stop; then the panic button.
    The bot records it as closed in the Groww app, sends no order and no 'stop-loss CANCELLED' warning."""
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=3, max_trades_per_day=9, fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    br = b.app.engine.broker
    t = b.store.active_trades()[0]
    b.at("11:27")
    br.stops[t["sl_order_id"]]["status"] = "CANCELLED"    # Groww cancelled it with Exit all
    br.positions["AAA"] = 0                               # and closed the position
    sent = []
    monkeypatch.setattr(b.app.engine, "notify", lambda m: sent.append(m))
    orders = len(br.orders)
    assert b.client.post(f"/api/panic/{SECRET}").get_json()["closed"] == ["AAA"]
    assert len(br.orders) == orders                       # nothing bought back
    assert not any("CANCELLED" in m for m in sent)
    assert b.store.trades_on("2026-11-27")[0]["exit_reason"] == "closed in Groww app"
    b.tick()
    assert br.stops and all(s["status"] != "OPEN" for s in br.stops.values())   # no new stop placed


def test_stop_cancelled_while_position_open_still_warns_and_replaces(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=3, max_trades_per_day=9, fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    br, e = b.app.engine.broker, b.app.engine
    t = b.store.active_trades()[0]
    b.at("11:05")
    br.stops[t["sl_order_id"]]["status"] = "CANCELLED"
    sent = []
    monkeypatch.setattr(e, "notify", lambda m: sent.append(m))
    assert e._stop_hit(b.store.active_trades()[0]) is False
    assert any("CANCELLED" in m for m in sent)
    assert b.store.active_trades()[0]["sl_order_id"] is None    # the tick places a new one


def _telegram_bot(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=3, max_trades_per_day=9, fresh_signal_only=False)
    sent = []
    monkeypatch.setattr(b.app.engine, "notify", lambda m: sent.append(m))
    return b, sent


def test_exit_message_shows_day_pnl_so_far(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)
    b.at("11:00")
    b.alert("AAA", "1000")
    b.at("11:05")
    b.broker.ltp = lambda s: 990.0
    b.alert("BBB", "500")
    exit_msg = next(m for m in sent if m.startswith("EXITED AAA"))
    assert "Day so far: ₹" in exit_msg and "(1 closed)" in exit_msg


def test_status_text_lists_open_and_closed_with_day_pnl(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)
    b.at("11:00")
    b.alert("AAA,BBB", "1000,500")
    b.at("11:05")
    b.broker.ltp = lambda s: {"AAA": 990.0, "BBB": 495.0}[s]
    b.alert("BBB", "495")                  # AAA leaves the alert: closed at 990
    txt = b.app.engine.status_text()
    assert "Open (1):" in txt and "BBB SHORT" in txt and "now 495.00" in txt
    assert "Closed (1):" in txt and "AAA SHORT 1000.00 → 990.00" in txt and "1 won, 0 lost" in txt
    assert "Day P&L: ₹" in txt


def test_daily_summary_sent_once_after_square_off(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)
    e = b.app.engine
    b.at("15:10")
    assert e.check_daily_summary() is False
    b.at("15:21")
    assert e.check_daily_summary() is True
    assert sent[-1].startswith("🧾 Day summary") and "Open: none" in sent[-1]
    b.at("15:30")
    assert e.check_daily_summary() is False
    b.at("15:21", day=28)                    # a Saturday: no summary
    assert e.check_daily_summary() is False
    b.at("15:21", day=30)                    # Monday: again
    assert e.check_daily_summary() is True


def test_telegram_status_command_only_for_own_chat(monkeypatch):
    from app import telegram_reply
    b, _ = _telegram_bot(monkeypatch)
    cfg = b.app.engine.cfg
    cfg.telegram_chat_id = "42"
    msg = lambda chat, text: {"update_id": 1, "message": {"chat": {"id": chat}, "text": text}}
    assert telegram_reply(b.app.engine, cfg, msg(42, "/status")).startswith("📊 Today")
    assert telegram_reply(b.app.engine, cfg, msg(42, "Status")).startswith("📊 Today")
    assert telegram_reply(b.app.engine, cfg, msg(7, "/status")) is None      # a stranger gets nothing
    assert "/status" in telegram_reply(b.app.engine, cfg, msg(42, "/start"))
    assert telegram_reply(b.app.engine, cfg, msg(42, "hello")) is None


def test_status_updates_at_set_times_once_each(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)
    e = b.app.engine
    e.cfg.status_times = (t("10:05"), t("11:05"), t("12:05"))
    b.at("10:04")
    assert e.check_status_times() == 0
    b.at("10:05")
    assert e.check_status_times() == 1 and sent[-1].startswith("🕙 10:05 update")
    b.at("10:06")
    assert e.check_status_times() == 0                  # once
    b.at("11:50")                                       # bot was down at 11:05: too late, skip it
    assert e.check_status_times() == 0
    b.at("12:05")
    assert e.check_status_times() == 1 and sent[-1].startswith("🕙 12:05 update")
    b.at("10:05", day=28)                               # Saturday: none
    assert e.check_status_times() == 0


def test_status_times_setting(monkeypatch):
    monkeypatch.setenv("STATUS_TIMES", "10:05, 11:05,12:05")
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    assert Config.from_env().status_times == (t("10:05"), t("11:05"), t("12:05"))
    monkeypatch.setenv("STATUS_TIMES", "")
    assert Config.from_env().status_times == ()


def test_morning_ready_check(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)      # entry window 11:00: the check is at 10:50
    e = b.app.engine
    b.at("10:49")
    assert e.check_readiness() is False
    b.at("10:50")
    assert e.check_readiness() is True and sent[-1].startswith("✅ Ready to trade: PAPER")
    b.at("10:51")
    assert e.check_readiness() is False                       # once a day
    e.store.set_setting("halted_at", "2026-11-30T09:00:00")
    b.at("10:50", day=30)
    assert e.check_readiness() is True
    assert sent[-1].startswith("WARNING: not ready") and "panic button is ON" in sent[-1]


def test_ready_check_live_margin(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)
    e = b.app.engine
    e.cfg.dry_run, e.cfg.total_max_open, e.cfg.margin_per_trade = False, 2, 40000
    e.broker.available_margin = lambda: 50000.0
    ok, msg = e.readiness_text()
    assert not ok and "only ₹50,000 free margin in Groww (need ₹80,000 for 2 trade(s) of ₹40,000)" in msg
    e.broker.available_margin = lambda: 90000.0
    ok, msg = e.readiness_text()
    assert ok and "LIVE" in msg and "₹90,000 free margin (need ₹80,000)" in msg
    e.broker.available_margin = lambda: (_ for _ in ()).throw(RuntimeError("Authentication failed"))
    ok, msg = e.readiness_text()
    assert not ok and "Groww login/margin check failed (Authentication failed)" in msg


def test_loss_warning_at_70pct_once(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)
    e = b.app.engine
    e.cfg.daily_loss_limit = 3000
    now = e.now()
    assert e.check_loss_warning(-2000, now) is False
    assert e.check_loss_warning(-2150, now) is True and sent[-1].startswith("WARNING: day P&L ₹-2,150 is 72%")
    assert e.check_loss_warning(-2500, now) is False


def test_no_chartink_alert_warning(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)      # entry window 11:00: warns at 11:30
    e = b.app.engine
    b.at("11:29")
    assert e.check_no_alerts() is False
    b.at("11:30")
    assert e.check_no_alerts() is True and "no Chartink alert received today by 11:30" in sent[-1]
    assert e.check_no_alerts() is False
    b.at("11:00", day=30)
    b.alert("AAA")
    b.at("11:30", day=30)
    assert e.check_no_alerts() is False       # alerts came


def test_unknown_groww_position_alert(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)
    e = b.app.engine
    e.cfg.dry_run = False
    b.at("11:00")
    b.alert("AAA")
    pos = [{"trading_symbol": "AAA", "quantity": -100, "product": "MIS"},
           {"trading_symbol": "E2E", "quantity": -50, "product": "MIS"},
           {"trading_symbol": "HOLD", "quantity": 10, "product": "CNC"},
           {"trading_symbol": "DONE", "quantity": 0, "product": "MIS"}]
    e.broker.positions_today = lambda: pos
    e.POSITION_CHECK_EVERY = 0
    assert e.check_unknown_positions() == []          # first sighting: could be a trade closing just now
    assert e.check_unknown_positions() == ["E2E"]
    assert "E2E SHORT x50" in sent[-1] and sent[-1].startswith("WARNING")
    assert e.check_unknown_positions() == []          # once a day


def test_weekly_summary_on_friday(monkeypatch):
    b, sent = _telegram_bot(monkeypatch)
    e = b.app.engine
    b.at("11:00", day=24)                     # Tuesday
    b.alert("AAA", "1000")
    b.at("11:10", day=24)
    b.alert("BBB", "500")                     # AAA closed at 1000 (alert price): a small loss after charges
    b.at("15:25", day=26)                     # Thursday: nothing
    assert e.check_weekly_summary() is False
    b.at("15:25", day=27)                     # Friday
    assert e.check_weekly_summary() is True
    msg = sent[-1]
    assert msg.startswith("📅 Week of 23 Nov") and "Tue 24 Nov" in msg and "Week P&L" in msg and "Trades: " in msg
    assert e.check_weekly_summary() is False


def test_simulator_replays_groww_rejections(monkeypatch):
    """14 Dec: alert TONBO,ESDS,E2E,TFCILTD at 10:00 with 2 slots. Groww rejected ESDS and E2E live, so the bot took
    TONBO and TFCILTD. The replay must do the same, not put ESDS in TFCILTD's slot."""
    import simulate_day as sd
    from datetime import time as dtime, timedelta
    monkeypatch.setattr(sd._time, "sleep", lambda *_: None)

    class Flat:
        SEGMENT_CASH, EXCHANGE_NSE = "CASH", "NSE"

        def get_historical_candle_data(self, end_time, **k):
            d, out = datetime.strptime(end_time[:10], "%Y-%m-%d"), []
            for back in range(7):
                m = datetime.combine(d - timedelta(days=back), dtime(9, 15))
                while m.time() <= dtime(15, 29):
                    out.append([m.isoformat(), 100, 100, 100, 100, 1000]); m += timedelta(minutes=1)
            return {"candles": out}

    day = datetime(2026, 12, 14).date()
    at = datetime(2026, 12, 14, 10, 0, 9, tzinfo=IST)
    alerts = [(at, "main", {"stocks": "TONBO,ESDS,E2E,TFCILTD", "trigger_prices": "100,100,100,100"})]
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=999, max_trades_per_day=999,
                   max_prior_move_pct=0)
    cfg.total_max_open = 2
    rejects = {("ESDS", "10:00"): "RMS circuit breach", ("E2E", "10:00"): "RMS circuit breach"}
    r = sd.simulate(cfg, alerts, Flat(), day, rejects=rejects)
    assert sorted(o["symbol"] for o in r["opportunities"] if o["taken"]) == ["TFCILTD", "TONBO"]
    assert sorted(x["symbol"] for x in r["rejected"]) == ["E2E", "ESDS"]
    r = sd.simulate(cfg, alerts, Flat(), day)              # without the real rejections: the old, wrong replay
    assert sorted(o["symbol"] for o in r["opportunities"] if o["taken"]) == ["ESDS", "TONBO"]


def test_real_rejects_read_from_the_bot_store():
    import simulate_day as sd
    s = Store(":memory:")
    s.add_trade(day="2026-12-14", symbol="ESDS", side="SELL", qty=210, scan_name="x",
                entry_time="2026-12-14T10:00:09+05:30", last_signal_at="2026-12-14T10:00:09+05:30",
                status="FAILED", note="RMS:Rule: Check circuit limit", book="main")
    s.add_trade(day="2026-12-14", symbol="TONBO", side="SELL", qty=138, scan_name="x",
                entry_time="2026-12-14T10:00:09+05:30", last_signal_at="2026-12-14T10:00:09+05:30",
                status="OPEN", book="main")
    assert sd.real_rejects(s, "2026-12-14") == {("ESDS", "10:00"): "RMS:Rule: Check circuit limit"}


def test_stop_after_profit(monkeypatch):
    """14 Dec: TFCILTD booked about ₹7,000 by 10:45; with STOP_AFTER_PROFIT=5000 no new trade after that, while the
    open trade keeps its normal exit."""
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=3, max_trades_per_day=9, fresh_signal_only=False)
    e = b.app.engine
    e.cfg.stop_after_profit = 3000                   # test margin ₹20,000: TFCILTD books ~₹3,500
    b.at("11:00")
    assert "entered SELL TFCILTD" in b.alert("TFCILTD,TONBO", "161,1444")
    b.at("11:45")
    b.broker.ltp = lambda s: {"TFCILTD": 155.3, "TONBO": 1440.0, "APOLLO": 421.0}.get(s)
    r = b.alert("TONBO,APOLLO", "1440,421")          # TFCILTD leaves the alert: closed, ~₹7,000 booked
    assert "exited TFCILTD" in r and "day profit target reached" in r and "APOLLO" not in [t["symbol"] for t in b.store.active_trades()]
    assert [t["symbol"] for t in b.store.active_trades()] == ["TONBO"]   # still held
    b.at("11:50")
    r = b.alert("APOLLO", "421")
    assert "exited TONBO" in r and "no entry: day profit target reached" in r


def test_stop_after_profit_off_by_default_and_setting(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    monkeypatch.delenv("STOP_AFTER_PROFIT", raising=False)
    assert Config.from_env().stop_after_profit == 0
    monkeypatch.setenv("STOP_AFTER_PROFIT", "5000")
    assert Config.from_env().stop_after_profit == 5000


def test_simulator_reason_for_profit_target():
    import simulate_day as sd
    cfg = make_cfg()
    assert sd.miss_reason("no entry: day profit target reached (booked ₹6,962, target ₹5,000): no new trades today",
                          "2026-11-27T11:50:00+05:30", cfg, "APOLLO") == "Day profit target reached"


def test_simulator_tests_long_side_while_long_is_off_live(bot):
    """LONG_ENABLED=false live: an uploaded long export is still replayed (long book on in the simulator only), and
    the bot's own config and books stay without the long side."""
    import time as _t
    import simulate_day
    from datetime import datetime as _dt

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, start_time, end_time, **k):
            d = _dt.strptime(end_time[:10], "%Y-%m-%d")
            start = int(_dt(d.year, d.month, d.day, 9, 15, tzinfo=IST).timestamp())
            return {"candles": [[start + 60 * i, 1000 * (1 + 0.0001 * min(i, 135)), 0, 0, 1000, 1] for i in range(375)]}

    class Data:
        def ltp(self, s): return None
        def client(self): return Client()
    assert "long" not in bot.app.engine.books and not bot.app.engine.cfg.long_enabled
    bot.broker.data = Data()
    simulate_day._candles.clear()
    csv_txt = '"Date","Symbol","Marketcapname","Sector"\n' + "".join(
        f'"26-11-2026 {t}","LLL","Largecap","X"\n' for t in ("11:00 am", "11:15 am", "11:30 am", "11:45 am", "12:00 pm"))
    bot.at("16:00")   # the Simulator only runs outside market hours
    r = bot.client.post(f"/api/simulate/{SECRET}", json={"from": "2026-11-20", "to": "2026-11-30", "long_csv": csv_txt}).get_json()
    for _ in range(600):
        if r["state"] != "running":
            break
        _t.sleep(0.05)
        r = bot.client.get(f"/api/simulate/{SECRET}").get_json()
    assert r["state"] == "done", r
    res = r["result"]
    assert res["long_test"] and "stays off for live trading" in res["source"]
    longs = [o for o in res["opportunities"] if o["book"] == "long"]
    assert longs and longs[0]["side"] == "BUY" and any(o["taken"] for o in longs), (longs[0]["reason"], [d["result"] for d in res["decisions"]])
    assert "long" not in bot.app.engine.books and not bot.app.engine.cfg.long_enabled     # live: still off
    bot.client.post(f"/webhook-long/{SECRET}", json={"stocks": "LLL", "trigger_prices": "1000"})
    assert bot.store.active_trades() == [] and bot.broker.orders == []                    # no live long trade


def test_simulator_long_test_keeps_shorts_like_live(monkeypatch):
    """15 Dec: long off live, FIRST_ONE_EACH_SIDE=true, one long test alert logged. The simulator's long test must
    not cap the shorts at 1 (live took 2 shorts at 10:00), so it runs with the 1 + 1 rule off."""
    import time as _t
    import simulate_day
    b = Bot(monkeypatch, first_one_each_side=True, total_max_open=2, max_open_trades=999, max_trades_per_day=999)
    assert "long" not in b.app.engine.books
    import json as _json
    when = b.app.engine.now().replace(hour=9, minute=20).isoformat(timespec="seconds")
    b.store.log_alert(when, _json.dumps({"stocks": "LLL", "trigger_prices": "1000"}), "long")   # logged while long was on
    b.at("11:05"); b.alert("AAA,BBB,CCC", "100,100,100")
    seen = {}
    def fake_range(cfg, by_day, client, **k):
        seen["cfg"] = cfg
        raise simulate_day.Stopped()
    monkeypatch.setattr(simulate_day, "simulate_range", fake_range)
    class Data:
        def ltp(self, s): return None
        def client(self): return None
    b.broker.data = Data()
    day = b.app.engine.now().date().isoformat()
    b.at("16:00")   # the Simulator only runs outside market hours
    b.client.post(f"/api/simulate/{SECRET}", json={"from": day, "to": day})
    for _ in range(200):
        if "cfg" in seen:
            break
        _t.sleep(0.02)
    assert seen["cfg"].long_enabled and seen["cfg"].first_one_each_side is False
    assert b.app.engine.cfg.first_one_each_side is True        # the bot's own setting is untouched


def test_simulator_backtests_long_and_short_exports_with_long_on(monkeypatch):
    """LONG_ENABLED=true live: uploading a short and a long Chartink export replays both, a SELL and a BUY trade."""
    import time as _t
    import simulate_day
    from datetime import datetime as _dt
    b = Bot(monkeypatch, long_enabled=True, entry_start=t("10:00"), entry_end=t("12:00"), total_max_open=2,
            max_open_trades=999, max_trades_per_day=999, max_prior_move_pct=0, target_pct=1)

    class Client:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, start_time, end_time, **k):
            d = _dt.strptime(end_time[:10], "%Y-%m-%d")
            start = int(_dt(d.year, d.month, d.day, 9, 15, tzinfo=IST).timestamp())
            step = 0.0002 if trading_symbol == "LLL" else -0.0002     # each moves its trade's way
            return {"candles": [[start + 60 * i, 1000 * (1 + step * min(i, 135)), 0, 0, 1000, 1] for i in range(375)]}

    class Data:
        def ltp(self, s): return None
        def client(self): return Client()
    b.broker.data = Data()
    simulate_day._candles.clear()
    mk = lambda sym: '"Date","Symbol","Marketcapname","Sector"\n' + "".join(
        f'"26-11-2026 {x}","{sym}","Largecap","X"\n' for x in ("10:00 am", "10:15 am", "10:30 am", "10:45 am"))
    b.at("16:00")   # the Simulator only runs outside market hours
    r = b.client.post(f"/api/simulate/{SECRET}", json={"from": "2026-11-20", "to": "2026-11-30",
                                                       "short_csv": mk("SSS"), "long_csv": mk("LLL")}).get_json()
    for _ in range(600):
        if r["state"] != "running":
            break
        _t.sleep(0.05)
        r = b.client.get(f"/api/simulate/{SECRET}").get_json()
    assert r["state"] == "done", r
    res = r["result"]
    taken = {(o["book"], o["side"], o["symbol"]) for o in res["opportunities"] if o["taken"]}
    assert taken == {("main", "SELL", "SSS"), ("long", "BUY", "LLL")}
    assert res["alerts"]["long"] >= 1 and not res.get("long_test")


def test_long_side_copies_the_short_rules(monkeypatch):
    b = Bot(monkeypatch, long_enabled=True, max_open_trades=3, max_trades_per_day=7, confirm_alerts=2,
            second_only_after_win=True, stop_after_loss=True, initial_trades=2, entry_start=t("10:00"), entry_end=t("12:00"))
    m, L = b.app.engine.books["main"], b.app.engine.books["long"]
    assert L.side == "BUY" and m.side == "SELL"
    for f in ("max_open", "max_per_day", "confirm", "second_only_after_win", "stop_after_loss", "initial", "start", "end"):
        assert getattr(L, f) == getattr(m, f), f


def test_pick_order_ranks_stocks_ready_together(monkeypatch):
    """14 Dec 10:00: TONBO,ESDS,E2E,TFCILTD with 2 slots. PICK_ORDER decides which go first."""
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=2, max_trades_per_day=9)
    e = b.app.engine
    b.broker.day_change.update(TONBO=-1.2, ESDS=-5.0, E2E=-4.9, TFCILTD=-3.0)
    e.cfg.pick_order = "fallen_most"
    b.at("11:00")
    r = b.alert("TONBO,ESDS,E2E,TFCILTD")
    assert r.startswith("ranked by moved most our way today: ESDS +5.0%, E2E +4.9%, TFCILTD +3.0%, TONBO +1.2%")
    assert sorted(t["symbol"] for t in b.store.active_trades()) == ["E2E", "ESDS"]


def test_pick_order_least_moved_and_unknown_last(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=2, max_trades_per_day=9)
    e = b.app.engine
    b.broker.day_change.update(TONBO=-1.2, ESDS=-5.0, TFCILTD=-3.0)     # E2E: no data
    e.cfg.pick_order = "fallen_least"
    b.at("11:00")
    r = b.alert("TONBO,ESDS,E2E,TFCILTD")
    assert "TONBO +1.2%, TFCILTD +3.0%, ESDS +5.0%, E2E ?" in r
    assert sorted(t["symbol"] for t in b.store.active_trades()) == ["TFCILTD", "TONBO"]


def test_pick_order_day_volume_like_chartink_16_dec(monkeypatch):
    """16 Dec 09:55 Chartink list: UCOBANK 16.75L, IOB 13.43L, AMBUJACEM 9.59L shares. PICK_ORDER=day_volume enters
    the most traded first, whatever Chartink's order (a stock without Groww data goes last)."""
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=2, max_trades_per_day=9)
    e = b.app.engine
    vols = {"UCOBANK": 1675501, "IOB": 1342868, "AMBUJACEM": 958955, "ACC": 24502}
    def candles(sym, now, minutes=15):
        assert minutes == 5
        v = vols.get(sym)
        return None if v is None else [(now, 1, 1, 1, 1, v * 0.4), (now, 1, 1, 1, 1, v * 0.6)]
    b.broker.candles = candles
    e.cfg.pick_order = "day_volume"
    b.at("11:00")
    r = b.alert("ACC,AMBUJACEM,NEWGEN,IOB,UCOBANK")
    assert r.startswith("ranked by highest volume today: UCOBANK 16.76L, IOB 13.43L, AMBUJACEM 9.59L, ACC 24,502, NEWGEN ?"), r
    assert sorted(t["symbol"] for t in b.store.active_trades()) == ["IOB", "UCOBANK"]
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    monkeypatch.setenv("PICK_ORDER", "day_volume")
    assert Config.from_env().pick_order == "day_volume"


def test_pick_order_default_is_chartink_list(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    monkeypatch.delenv("PICK_ORDER", raising=False)
    assert Config.from_env().pick_order == "list"
    monkeypatch.setenv("PICK_ORDER", "volume")
    assert Config.from_env().pick_order == "volume"
    monkeypatch.setenv("PICK_ORDER", "best")
    with pytest.raises(ValueError):
        Config.from_env()
    b = Bot(monkeypatch, max_prior_move_pct=0, max_open_trades=2, max_trades_per_day=9)
    b.at("11:00")
    r = b.alert("TONBO,ESDS,E2E")
    assert "ranked" not in r and sorted(t["symbol"] for t in b.store.active_trades()) == ["ESDS", "TONBO"]


def test_pick_order_variants_offered_to_simulator():
    import advisor
    cfg = make_cfg()
    b = Bot.__new__(Bot)
    from engine import Book
    books = {"main": Book("main", "SELL", 2, 9, 1, False)}
    keys = {x["key"] for x in advisor.entry_exit_variants(cfg, books)}
    assert {"pick=fallen_most", "pick=fallen_least", "pick=volume"} <= keys and "pick=list" not in keys


def test_max_stretch_skips_stocks_that_already_fell_too_far(monkeypatch):
    """MAX_STRETCH=0.6: FAR has fallen 1.5 normal daily ranges (skipped), NEAR 0.25 (taken); a stock without
    Groww daily data is traded anyway."""
    b = Bot(monkeypatch, max_open_trades=3, max_prior_move_pct=0)
    b.broker.data = _StretchData()
    b.app.engine.cfg.max_stretch = 0.6
    b.at("11:00")
    r = b.alert("FAR,NEAR,NODATA", "100,100,100")
    assert "entered SELL NEAR" in r and "entered SELL NODATA" in r and "entered SELL FAR" not in r
    assert "skipped FAR (stretch 1.50, limit 0.6)" in r
    import simulate_day as sd
    assert sd.miss_reason(r, "2026-11-27T11:00:00+05:30", make_cfg(), "FAR") == "Already moved too far (MAX_STRETCH)"
    assert sd.miss_reason(r, "2026-11-27T11:00:00+05:30", make_cfg(), "NEAR") != "Already moved too far (MAX_STRETCH)"


def test_max_stretch_exactly_at_the_limit_is_skipped(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2, max_prior_move_pct=0)
    b.broker.data = _StretchData()
    b.app.engine.cfg.max_stretch = 0.25           # NEAR is exactly 0.25: "below 0.25" only
    b.at("11:00")
    r = b.alert("NEAR", "100")
    assert "entered" not in r and "stretch 0.25, limit 0.25" in r


def test_max_stretch_setting(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    monkeypatch.delenv("MAX_STRETCH", raising=False)
    assert Config.from_env().max_stretch == 0
    monkeypatch.setenv("MAX_STRETCH", "0.6")
    cfg = Config.from_env()
    assert cfg.max_stretch == 0.6
    cfg.validate()
    monkeypatch.setenv("MAX_STRETCH", "-1")
    with pytest.raises(ValueError):
        Config.from_env().validate()


def test_one_minute_export_replayed_at_live_alert_times():
    """Live alerts come every 5 minutes: a 1-minute Chartink export is replayed only at those times (the 1-min
    candle 10:04 ends at 10:05, when the live alert fires), never in between."""
    import simulate_day as sd
    rows = ['"Date","Symbol","Marketcapname","Sector"']
    for m in range(0, 11):   # 1-min candles 10:00 .. 10:10
        rows.append(f'"14-12-2026 10:{m:02d} am","AAA","Midcap","X"')
    rows.append('"14-12-2026 10:06 am","ONLYBETWEEN","Midcap","X"')
    txt = "\n".join(rows)
    assert sd.export_candle_minutes(txt) == 1
    assert sd.alert_every(1, 5) == 5 and sd.alert_every(5, 5) is None and sd.alert_every(15, 5) is None
    alerts = next(iter(sd.parse_chartink_export(txt, "main", 1, 5).values()))
    assert [a[0].strftime("%H:%M:%S") for a in alerts] == ["10:05:09", "10:10:09"]
    assert all("ONLYBETWEEN" not in a[2]["stocks"] for a in alerts)
    assert len(next(iter(sd.parse_chartink_export(txt, "main", 1).values()))) == 11   # without it: every minute


def test_advisor_no_longer_tests_stretch_limits():
    import advisor
    from engine import Engine
    from simulate_day import SimBroker
    cfg = make_cfg()
    e = Engine(cfg, SimBroker(cfg), Store(":memory:"), quiet=True)
    assert not [x for x in advisor.entry_exit_variants(cfg, e.books) if "stretch" in x["key"]]


def _long(b, stocks):
    return b.client.post(f"/webhook-long/{SECRET}", json={"stocks": stocks, "trigger_prices": ",".join(
        "100" for _ in stocks.split(",")), "scan_name": "Long scan"}).get_json()["result"]


def test_long_own_window_and_slots(monkeypatch):
    """LONG_ENTRY_START=09:15 + LONG_MAX_OPEN=3: longs enter from 09:15, up to 3 at once, outside the shorts' 2."""
    b = Bot(monkeypatch, long_enabled=True, entry_start=t("09:30"), entry_end=t("13:00"), total_max_open=2,
            max_open_trades=999, max_trades_per_day=999, long_entry_start=t("09:15"), long_max_open=3)
    e = b.app.engine
    assert e.books["long"].start == t("09:15") and e.books["main"].start == t("09:30")
    assert e.books["long"].max_open == 3 and e.books["long"].own_slots
    b.at("09:20")
    assert "outside entry window" in b.alert("SSS")                   # shorts still wait for 09:30
    r = _long(b, "L1,L2,L3,L4")
    assert all(f"entered BUY L{i}" in r for i in (1, 2, 3)) and "max 3 open trades reached" in r
    b.at("09:35")
    r = b.alert("S1,S2,S3")
    assert "entered SELL S1" in r and "entered SELL S2" in r and "max 2 open trades reached, short" in r
    assert len(b.store.active_trades()) == 5
    assert e.ready_time() == t("09:05")
    rules = b.client.get(f"/api/dashboard/{SECRET}").get_json()["rules"]
    assert rules["books"]["long"]["window"] == "09:15–13:00" and rules["books"]["long"]["own_slots"] is True
    assert rules["books"]["long"]["max_open"] == 3


def test_long_shares_total_by_default(monkeypatch):
    b = Bot(monkeypatch, long_enabled=True, entry_start=t("09:30"), entry_end=t("13:00"), total_max_open=2,
            max_open_trades=999, max_trades_per_day=999)
    b.at("10:00")
    b.alert("S1")
    r = _long(b, "L1,L2")
    assert "entered BUY L1" in r and "max 2 open trades reached, long + short" in r


def test_long_window_settings_from_env(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    for k in ("LONG_ENTRY_START", "LONG_ENTRY_END", "LONG_MAX_OPEN"):
        monkeypatch.delenv(k, raising=False)
    c = Config.from_env()
    assert c.long_entry_start is None and c.long_entry_end is None and c.long_max_open == 0
    monkeypatch.setenv("LONG_ENTRY_START", "09:15")
    monkeypatch.setenv("LONG_MAX_OPEN", "3")
    c = Config.from_env()
    assert c.long_entry_start == t("09:15") and c.long_max_open == 3
    monkeypatch.setenv("LONG_ENTRY_END", "09:10")
    with pytest.raises(ValueError):
        Config.from_env()


def test_advisor_tests_long_only_window_and_slots(monkeypatch):
    import advisor
    b = Bot(monkeypatch, long_enabled=True, entry_start=t("09:30"), entry_end=t("13:00"), total_max_open=2,
            max_open_trades=999, max_trades_per_day=999)
    rules = advisor.rules_of(b.app.engine.cfg, b.app.engine.books)
    vs = {title: (settings, r) for title, _, settings, r, _ in advisor._variants(rules)}
    s, r = vs["Long trades from 09:15"]
    assert s == {"LONG_ENTRY_START": "09:15"}
    assert r["sides"]["long"]["start"] == t("09:15") and r["sides"]["main"]["start"] == t("09:30")
    s, r = vs["Longs: max 3 open in their own slots"]
    assert s == {"LONG_MAX_OPEN": "3"} and r["sides"]["long"]["own"] and r["sides"]["long"]["open"] == 3


def test_two_short_slots_and_one_long_slot(monkeypatch):
    """TOTAL_MAX_OPEN=2 + LONG_MAX_OPEN=1: up to 2 shorts and 1 long open at once, each side in its own slots."""
    b = Bot(monkeypatch, long_enabled=True, entry_start=t("09:30"), entry_end=t("13:00"), total_max_open=2,
            max_open_trades=999, max_trades_per_day=999, long_max_open=1)
    b.at("10:00")
    r = _long(b, "L1,L2")
    assert "entered BUY L1" in r and "entered BUY L2" not in r
    r = b.alert("S1,S2,S3")
    assert "entered SELL S1" in r and "entered SELL S2" in r and "entered SELL S3" not in r
    assert len(b.store.active_trades()) == 3


class _CircuitPast(_StretchData):
    """Groww stand-in: FELL hit its 5% lower circuit 3 trading days ago; SAFE fell 4% (not the circuit)."""
    def daily_stats(self, s, day, days=14):
        bars = [("2026-11-%02d" % d, 99.0, 101.0, 100.0) for d in (16, 17, 18, 19, 20, 23)]
        if s == "FELL":
            bars[3] = ("2026-11-19", 95.0, 100.0, 95.0)     # prev close 100, 5% band -> limit 95: hit
        if s == "SAFE":
            bars[3] = ("2026-11-19", 96.0, 100.0, 96.0)     # fell 4%: not the circuit
        return dict(prev_close=100.0, range=2.0, bars=bars)


def test_skip_stock_that_hit_lower_circuit_in_last_days(monkeypatch):
    b = Bot(monkeypatch, skip_lower_circuit_days=10, max_open_trades=3)
    b.broker.data = _CircuitPast()
    for s in ("FELL", "SAFE", "NODATA"):
        b.broker.circuits[s] = (95.0, 105.0, 100.0)
    b.at("11:00")
    r = b.alert("FELL,SAFE,NODATA")
    assert "FELL (hit lower circuit on 19 Nov" in r and "entered SELL FELL" not in r
    assert "entered SELL SAFE" in r and "entered SELL NODATA" in r      # no daily candles: traded anyway
    from simulate_day import miss_reason
    assert miss_reason(r, None, b.app.engine.cfg, "FELL") == "Hit lower circuit in last days"
    assert b.client.get(f"/api/dashboard/{SECRET}").get_json()["rules"]["skip_lower_circuit_days"] == 10


def test_past_circuit_only_counts_the_last_n_days(monkeypatch):
    b = Bot(monkeypatch, skip_lower_circuit_days=2, max_open_trades=3)
    b.broker.data = _CircuitPast()
    b.broker.circuits["FELL"] = (95.0, 105.0, 100.0)
    b.at("11:00")
    assert "entered SELL FELL" in b.alert("FELL")                         # 19 Nov is 3 trading days back


def test_short_nifty_filter_pauses_shorts(monkeypatch):
    b = Bot(monkeypatch, short_nifty_below=-0.5, max_open_trades=3)
    b.broker.index_day_change = lambda: -0.8
    b.at("11:00")
    r = b.alert("AAA")
    assert "Nifty down -0.80% today, shorts paused below -0.5%" in r and not b.store.active_trades()
    from simulate_day import miss_reason
    assert miss_reason(r, "2026-11-27T11:00:00+05:30", b.app.engine.cfg, "AAA") == "Nifty down: shorts paused"
    b.broker.index_day_change = lambda: -0.2
    b.at("11:05")
    assert "entered SELL AAA" in b.alert("AAA")
    b.broker.index_day_change = lambda: None                     # unknown: not paused
    b.at("11:10")
    assert "entered SELL BBB" in b.alert("AAA,BBB")


def test_max_alert_stocks_skips_crowded_alerts_but_manages_exits(monkeypatch):
    b = Bot(monkeypatch, max_alert_stocks=3, max_open_trades=3)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA")
    b.at("11:05")
    r = b.alert("BBB,CCC,DDD,EEE")
    assert "alert lists 4 stocks, more than 3" in r and "exited AAA" in r
    assert b.client.get(f"/api/dashboard/{SECRET}").get_json()["rules"]["max_alert_stocks"] == 3


def test_new_filters_from_env(monkeypatch):
    from config import Config
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    monkeypatch.setenv("SHORT_NIFTY_BELOW", "-0.5")
    monkeypatch.setenv("MAX_ALERT_STOCKS", "10")
    c = Config.from_env()
    assert c.short_nifty_below == -0.5 and c.max_alert_stocks == 10
    monkeypatch.setenv("SHORT_NIFTY_BELOW", "")
    assert Config.from_env().short_nifty_below is None


class _Px:
    """Groww stand-in for signal tracking: one price for every stock, settable."""
    def __init__(self, px=1000.0): self.px = px
    def ltp(self, s): return self.px
    def daily_stats(self, s, day, days=14): return None


def test_regime_tracks_every_signal_and_pauses_when_the_scan_is_cold(monkeypatch):
    b = Bot(monkeypatch, regime_lookback=3, max_open_trades=1, exit_after_missed=1, stop_loss_pct=0)
    b.broker.data = _Px(1000.0)
    b.at("11:00")
    r = b.alert("A,B,C")                                    # warming up: trades as usual
    assert "entered SELL A" in r
    assert len(b.store.shadow_open("main")) == 3           # all three signals tracked, not only the trade
    b.broker.data.px = 1010.0                              # the stocks rose: every short signal lost
    b.at("11:05")
    r = b.alert("D")
    closed = b.store.shadow_closed("main")
    assert len(closed) == 3 and all(s["net"] < 0 for s in closed)
    assert "scan is cold: its last 3 signals made" in r and "entered SELL D" not in r
    from simulate_day import miss_reason
    assert miss_reason(r, "2026-11-27T11:05:00+05:30", b.app.engine.cfg, "D") == "Scan cold: its recent signals lost"
    rules = b.client.get(f"/api/dashboard/{SECRET}").get_json()["rules"]
    assert rules["regime_lookback"] == 3 and rules["regime"]["main"]["cold"] is True
    b.broker.data.px = 950.0                               # D, E, F fall: winners for shorts
    b.at("11:10")
    b.alert("E,F")                                         # D left the alert: closed as a winner
    b.at("11:15")
    b.alert("G")                                           # E, F closed as winners: last 3 = D, E, F
    b.at("11:20")
    r = b.alert("G,H")
    assert "scan is cold" not in r


def test_regime_off_tracks_nothing(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=1)
    b.at("11:00")
    b.alert("A,B")
    assert b.store.shadow_open("main") == []


def test_regime_tracked_signals_close_on_timeout_and_square_off(monkeypatch):
    b = Bot(monkeypatch, regime_lookback=3, max_open_trades=1)
    b.broker.data = _Px(1000.0)
    b.at("11:00")
    b.alert("A")
    b.at("11:30")
    b.tick()                                               # no alert for 30 min: past the timeout
    assert b.store.shadow_open("main") == [] and len(b.store.shadow_closed("main")) == 1


def test_simulator_carries_the_regime_to_the_next_day(monkeypatch):
    import simulate_day as sd
    from datetime import date
    cfg = make_cfg(regime_lookback=3, max_open_trades=1, exit_after_missed=1, stop_loss_pct=0)
    seed = {}
    class P(_Px):
        pass
    clock = [datetime(2026, 11, 26, 9, 15, tzinfo=IST)]
    def alerts(day, stocks):
        out = []
        for hm, s in stocks:
            h, m = map(int, hm.split(":"))
            out.append((datetime(2026, 11, day, h, m, tzinfo=IST), "main",
                        {"stocks": s, "trigger_prices": ",".join("1000" for _ in s.split(",")), "scan_name": "x"}))
        return out
    p = P(1010.0)                                          # every short signal loses on day 1
    sd.run_variant(cfg, alerts(26, [("11:00", "A,B,C"), ("11:05", "Z")]), p, clock, date(2026, 11, 26), seed=seed)
    assert len(seed["main"]) >= 3 and all(n < 0 for n in seed["main"][-3:])
    clock[0] = datetime(2026, 11, 27, 9, 15, tzinfo=IST)
    rows, decisions = sd.run_variant(cfg, alerts(27, [("11:00", "D")]), P(1000.0), clock, date(2026, 11, 27), seed=seed)
    assert not rows and "scan is cold" in decisions[0]["result"]   # day 2 starts cold from day 1's signals


def test_regime_from_env(monkeypatch):
    from config import Config
    monkeypatch.setenv("WEBHOOK_SECRET", "x" * 20)
    monkeypatch.setenv("REGIME_LOOKBACK", "3")
    assert Config.from_env().regime_lookback == 3


def test_regime_tracks_signals_without_trigger_prices(monkeypatch):
    """A Chartink CSV replay sends no trigger prices: the signals must still be tracked (at Groww's price)."""
    b = Bot(monkeypatch, regime_lookback=3, max_open_trades=1, exit_after_missed=1, stop_loss_pct=0)
    b.broker.data = _Px(1000.0)
    b.at("11:00")
    b.client.post(f"/webhook/{SECRET}", json={"stocks": "A,B,C", "trigger_prices": "", "scan_name": "Short scan"})
    assert len(b.store.shadow_open("main")) == 3
    b.broker.data.px = 1010.0
    b.at("11:05")
    r = b.client.post(f"/webhook/{SECRET}", json={"stocks": "D", "trigger_prices": "", "scan_name": "Short scan"}).get_json()["result"]
    assert "scan is cold" in r


def test_scorer_learns_a_simple_pattern():
    import scorer, random
    random.seed(1)
    samples = []
    for _ in range(400):
        f = {k: random.gauss(0, 1) for k in scorer.FEATURES}
        samples.append((f, 500 * f["vwap_dist"] + random.gauss(0, 200)))     # money only follows vwap_dist
    m = scorer.fit(samples)
    assert m and m["weights"]["vwap_dist"] > 300 and abs(m["weights"]["crowd"]) < 60
    good, bad = dict.fromkeys(scorer.FEATURES, 0.0), dict.fromkeys(scorer.FEATURES, 0.0)
    good["vwap_dist"], bad["vwap_dist"] = 2.0, -2.0
    assert scorer.score(m, good) > 0 > scorer.score(m, bad)
    assert scorer.fit(samples[:50]) is None                                  # too few signals: no model


def test_model_pick_orders_and_skips_by_the_model(monkeypatch, tmp_path):
    import scorer
    b = Bot(monkeypatch, pick_order="model", model_min_score=0, max_open_trades=3)
    feats = {"GOOD": 2.0, "BAD": -2.0, "OK": 0.5}
    b.app.engine.signal_features = lambda s, p, sig, now, B, prev=None: dict.fromkeys(scorer.FEATURES, 0.0) | {"vwap_dist": feats[s]}
    m = dict(features=list(scorer.FEATURES), mu=[0.0] * (len(scorer.FEATURES) + 1), sd=[1.0] * (len(scorer.FEATURES) + 1),
             w=[0.0] + [500.0 if k == "vwap_dist" else 0.0 for k in scorer.FEATURES], n=200)
    b.app.engine.model = m
    b.at("11:00")
    r = b.alert("BAD,OK,GOOD")
    assert r.index("entered SELL GOOD") < r.index("entered SELL OK")
    assert "BAD (model expects" in r and "entered SELL BAD" not in r
    t = {x["symbol"]: x for x in b.store.active_trades()}
    assert t["GOOD"]["model_score"] == 1000 and '"vwap_dist": 2.0' in t["GOOD"]["features"]


def test_scorer_learns_within_each_alert():
    import scorer, random
    random.seed(2)
    samples = []
    for g in range(150):
        nifty = random.gauss(0, 1)              # same for every stock of an alert: decides the alert's level only
        for _ in range(3):
            f = {k: random.gauss(0, 1) for k in scorer.FEATURES} | {"nifty": nifty}
            samples.append((f, 2000 * nifty + 300 * f["mom3"] + random.gauss(0, 100), f"main {g}"))
    m = scorer.fit(samples)
    assert m["within"] and m["n"] == 450
    assert m["weights"]["mom3"] > 150 and abs(m["weights"]["nifty"]) < 50   # learns what separates the stocks
    lone = [(f, y, f"x {i}") for i, (f, y, _) in enumerate(samples)]
    assert scorer.fit(lone) is None                                         # one stock per alert: nothing to compare


def test_within_alert_model_scores_against_the_others_ready(monkeypatch):
    import scorer
    b = Bot(monkeypatch, pick_order="model", max_open_trades=1)
    feats = {"AAA": -1.0, "BBB": 3.0}
    b.app.engine.signal_features = lambda s, p, sig, now, B, prev=None: dict.fromkeys(scorer.FEATURES, 0.0) | {"mom3": feats[s]}
    k = len(scorer.FEATURES) + 1
    b.app.engine.model = dict(features=list(scorer.FEATURES), mu=[0.0] * k, sd=[1.0] * k, n=200, within=True,
                              w=[0.0] + [100.0 if f == "mom3" else 0.0 for f in scorer.FEATURES])
    b.at("11:00")
    r = b.alert("AAA,BBB")
    assert "vs the others ready now: BBB +200, AAA -200" in r and "entered SELL BBB" in r and "SELL AAA" not in r


def test_model_pick_without_a_model_falls_back(monkeypatch):
    b = Bot(monkeypatch, pick_order="model", max_open_trades=1)
    b.at("11:00")
    r = b.alert("AAA,BBB")
    assert "no signal model yet" in r and "Chartink's order" in r and "entered SELL AAA" in r


def test_live_bot_reads_the_saved_model(monkeypatch, tmp_path):
    import scorer
    b = Bot(monkeypatch, pick_order="model", max_open_trades=1)
    e = b.app.engine
    e.cfg.db_path = str(tmp_path / "trades.db")
    assert e.current_model() is None
    m = dict(features=list(scorer.FEATURES), mu=[0.0] * 20, sd=[1.0] * 20, w=[1.0] * 20, n=300)
    scorer.save(m, str(tmp_path / "model.json"), trained_on="x")
    assert e.current_model()["n"] == 300
    import dashboard
    st = dashboard._model_state(e)
    assert st["ready"] and st["n"] == 300 and st["trained_on"] == "x" and len(st["top"]) == 5


def test_signal_features_from_groww_candles(monkeypatch):
    from datetime import datetime as _dt
    class D:
        def ltp(self, s): return 98.0
        def day_change_pct(self, s): return -2.0
        def index_day_change(self): return -0.5
        def daily_stats(self, s, day, days=14): return dict(prev_close=100.0, range=2.0)
        def candles(self, s, now, minutes=15):
            t = _dt(2026, 11, 27, 9, 15, tzinfo=IST)
            return [(t, 100.0, 100.5, 99.0, 99.5, 1000.0), (t, 99.5, 99.6, 98.0, 98.2, 3000.0)]
    b = Bot(monkeypatch, max_open_trades=1)
    b.broker.data = D()
    e = b.app.engine
    f = e.signal_features("AAA", 98.0, [("AAA", 98.0), ("BBB", 50.0)], _dt(2026, 11, 27, 9, 50, tzinfo=IST), e.books["main"])
    assert f["moved"] == 2.0 and f["nifty"] == 0.5 and f["rel_nifty"] == 1.5 and f["stretch"] == 1.0
    assert f["t_morning"] == 1.0 and f["list_pos"] == 0.0 and f["range_pos"] > 0.9 and f["vwap_dist"] > 0
    assert f["last_body"] > 0 and f["vol_ratio"] > 0


def test_long_paper_trades_on_paper_while_shorts_are_live(monkeypatch):
    b = both(monkeypatch, dry_run=False, long_paper=True, fresh_signal_only=False, max_open_trades=3,
             total_max_open=3, long_max_open=1, stop_loss_pct=0)
    e = b.app.engine
    b.broker.ltp = lambda s: 1000.0
    assert e.paper_books == {"long"} and e.paper_broker is not None and e.books["long"].own_slots
    b.at("10:00")
    assert "entered SELL INFY" in b.alert("INFY")
    assert "entered BUY DABUR" in b.along("DABUR")
    assert [o["symbol"] for o in b.broker.orders] == ["INFY"]              # the live broker: only the short
    assert [o["symbol"] for o in e.paper_broker.orders] == ["DABUR"]       # the long went to the paper broker
    assert e.is_paper("long") and not e.is_paper("main")
    b.at("10:15")
    b.along("")                                                            # the long leaves its alert: paper exit
    assert [o["symbol"] for o in e.paper_broker.orders] == ["DABUR", "DABUR"] and len(b.broker.orders) == 1
    assert len(b.store.active_trades("main")) == 1 and not b.store.active_trades("long")


def test_long_paper_has_its_own_day_limits(monkeypatch):
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, total_max_open=3,
             long_max_open=1, daily_loss_limit=500, total_max_per_day=1, stop_loss_pct=0)
    e = b.app.engine
    b.broker.ltp = lambda s: 1000.0
    b.at("10:00")
    assert "entered BUY DABUR" in b.along("DABUR")
    b.broker.ltp = lambda s: 990.0                       # the paper long loses ~₹1,000: beyond the ₹500 limit
    b.at("10:05"); b.tick()
    assert not b.store.active_trades("long")             # the paper long closed by its own loss limit
    assert e._loss_limit_hit(e.now(), "paper") is not None and e._loss_limit_hit(e.now(), "live") is None
    b.broker.ltp = lambda s: 1000.0
    assert "entered SELL INFY" in b.alert("INFY")        # shorts are not blocked, and the long didn't use the 1 a day
    assert "daily loss limit hit" in b.along("ITC")      # the paper longs are stopped for the day


class _CircuitPastUp(_CircuitPast):
    def daily_stats(self, s, day, days=14):
        bars = [("2026-11-%02d" % d, 99.0, 101.0, 100.0) for d in (16, 17, 18, 19, 20, 23)]
        if s == "ROSE":
            bars[3] = ("2026-11-19", 100.0, 105.0, 105.0)   # prev close 100, 5% band -> upper limit 105: hit
        if s == "FELL":
            bars[3] = ("2026-11-19", 94.5, 100.0, 99.0)     # touched the lower circuit: no reason to skip a long
        return dict(prev_close=100.0, range=2.0, bars=bars)


def test_long_side_mirrors_the_short_rules(monkeypatch):
    """Mirror: past upper circuit for longs, Nifty filter the other way, shorts' open cap, own daily caps."""
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, total_max_open=2,
             skip_lower_circuit_days=10, short_nifty_below=-0.5, total_max_per_day=2, stop_loss_pct=0)
    e = b.app.engine
    assert e.books["long"].max_open == 2 and e.books["long"].own_slots     # same cap as the shorts (2)
    b.broker.data = _CircuitPastUp()
    for s in ("ROSE", "FELL", "SAFE"):
        b.broker.circuits[s] = (95.0, 105.0, 100.0)
    b.broker.index_day_change = lambda: 0.8
    b.at("11:00")
    r = b.along("ROSE")
    assert "Nifty up 0.80% today, longs paused above +0.5%" in r and not b.store.active_trades("long")
    from simulate_day import miss_reason
    assert miss_reason(r, None, e.cfg, "ROSE") == "Nifty up: longs paused"
    b.broker.index_day_change = lambda: 0.2
    b.at("11:05")
    r = b.along("ROSE,FELL")
    assert "ROSE (hit upper circuit on 19 Nov" in r and "entered BUY FELL" in r
    assert miss_reason(r, None, e.cfg, "ROSE") == "Hit upper circuit in last days"
    b.at("11:10")
    assert "entered BUY SAFE" in b.along("FELL,SAFE")
    assert len(b.store.active_trades("long")) == 2
    b.broker.index_day_change = lambda: 0.0
    b.at("11:15")
    assert "entered SELL INFY" in b.alert("INFY")   # paper longs don't use the shorts' 2 trades a day


def test_long_profit_lock_is_separate(monkeypatch):
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, total_max_open=3,
             profit_lock=500, long_profit_lock=0, stop_loss_pct=0, daily_loss_limit=0)
    e = b.app.engine
    b.broker.ltp = lambda s: 1000.0
    b.at("10:00")
    assert "entered BUY DABUR" in b.along("DABUR")
    assert "entered SELL INFY" in b.alert("INFY")
    b.broker.ltp = lambda s: 1010.0 if s == "DABUR" else 990.0     # both up ~₹2,000
    b.at("10:05"); b.tick()
    assert b.store.active_trades("long") and not b.store.active_trades("main")   # only the shorts locked
    assert e._lock_limit("paper") == 0 and e._lock_limit("live") == 500


def test_short_profit_lock_stops_paper_longs_too(monkeypatch):
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, total_max_open=3,
             profit_lock=500, long_profit_lock=0, stop_loss_pct=0, daily_loss_limit=0, profit_lock_all=True)
    b.broker.ltp = lambda s: 1000.0
    b.at("10:00")
    assert "entered BUY DABUR" in b.along("DABUR")
    assert "entered SELL INFY" in b.alert("INFY")
    b.broker.ltp = lambda s: 990.0                                  # the short makes ~₹1,000, the long loses
    b.at("10:05"); b.tick()
    assert not b.store.active_trades("main") and not b.store.active_trades("long")   # both closed
    b.at("10:10")
    r = b.along("ITC")
    assert "short profit lock reached" in r and "entered" not in r  # no new long today


def test_short_profit_lock_leaves_longs_when_off(monkeypatch):
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, total_max_open=3,
             profit_lock=500, long_profit_lock=0, stop_loss_pct=0, daily_loss_limit=0)
    b.broker.ltp = lambda s: 1000.0
    b.at("10:00")
    b.along("DABUR"); b.alert("INFY")
    b.broker.ltp = lambda s: 990.0
    b.at("10:05"); b.tick()
    assert not b.store.active_trades("main") and b.store.active_trades("long")
    b.at("10:10")
    assert "entered BUY ITC" in b.along("DABUR,ITC")


def test_paper_longs_never_block_real_shorts(monkeypatch):
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, total_max_open=3,
             no_reentry_after_loss=True, stop_loss_pct=0, daily_loss_limit=0, paper_capital=100000)
    e = b.app.engine
    b.broker.ltp = lambda s: 1000.0
    b.at("10:00")
    assert "entered BUY DABUR" in b.along("DABUR")
    assert "entered SELL DABUR" in b.alert("DABUR")          # held as a paper long: the short is still taken
    b.broker.ltp = lambda s: 980.0                            # the long loses
    b.at("10:05")
    b.along("")                                               # long exits (missing from the alert)
    assert not b.store.active_trades("long")
    b.at("10:10")
    assert e.paper_free_margin("live") == 100000 - 1000 * b.store.active_trades("main")[0]["qty"] / e.cfg.leverage
    assert e.paper_free_margin("paper") == 100000            # paper longs have their own capital


class _Run5Data(_CircuitPast):
    def daily_stats(self, s, day, days=14):
        return dict(prev_close=100.0, range=2.0, run5={"HOT": 9.0, "OK": 3.0}.get(s))


def test_long_skips_stocks_that_rose_too_much_in_5_days(monkeypatch):
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, long_max_rise5=7)
    b.broker.data = _Run5Data()
    b.at("10:00")
    r = b.along("HOT,OK,NODATA")
    assert "HOT (rose 9.0% in the last 5 days (limit 7%))" in r and "entered BUY OK" in r and "entered BUY NODATA" in r
    from simulate_day import miss_reason
    assert miss_reason(r, None, b.app.engine.cfg, "HOT") == "Rose too much in the last 5 days"
    assert "entered SELL HOT" in b.alert("HOT")          # shorts are not affected


def test_long_breakeven_and_trailing_exits(monkeypatch):
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, long_breakeven_at=1,
             stop_loss_pct=0, daily_loss_limit=0)
    b.broker.ltp = lambda s: 1000.0
    b.at("10:00")
    assert "entered BUY DABUR" in b.along("DABUR")
    b.broker.ltp = lambda s: 1012.0; b.at("10:01"); b.tick()
    assert b.store.active_trades("long")                         # up 1.2%: still open
    b.broker.ltp = lambda s: 1000.5; b.at("10:02"); b.tick()
    t = b.store.trades_on(b.app.engine.now().date().isoformat())[0]
    assert t["status"] == "CLOSED" and t["exit_reason"].startswith("breakeven")
    e = b.app.engine
    e.cfg.long_breakeven_at, e.cfg.long_trail_pct = 0, 1
    b.broker.ltp = lambda s: 1000.0
    b.at("10:10")
    assert "entered BUY ITC" in b.along("ITC")
    b.broker.ltp = lambda s: 1030.0; b.at("10:11"); b.tick()
    b.broker.ltp = lambda s: 1021.0; b.at("10:12"); b.tick()
    assert b.store.active_trades("long")                         # 0.9% below the best: still open
    b.broker.ltp = lambda s: 1019.0; b.at("10:13"); b.tick()
    assert not b.store.active_trades("long")


def test_excursion_from_candles():
    from datetime import datetime as _dt
    from simulate_day import excursion
    t0 = _dt(2026, 11, 27, 10, 0, tzinfo=IST)
    from datetime import timedelta as _td
    class P:
        def _load(self, s):
            ts = [t0 + _td(minutes=i) for i in range(4)]
            return dict(times=ts, highs=[101, 103, 102, 100], lows=[99, 100, 98, 97])
    o = dict(symbol="X", side="BUY", entry_price=100.0, entry_at=t0.isoformat(), exit_at=(t0 + _td(minutes=2)).isoformat())
    assert excursion(P(), o) == dict(best_pct=3.0, worst_pct=-2.0)


def test_long_model_skips_longs_it_expects_to_lose(monkeypatch):
    import scorer
    b = both(monkeypatch, long_paper=True, fresh_signal_only=False, max_open_trades=3, long_model_min=0)
    e = b.app.engine
    b.at("10:00")
    assert "no long trade model yet" in b.along("AAA")                    # no model: nothing skipped
    # a model that only likes stocks low in today's range (range_pos): everything at the top is expected to lose
    feats = list(scorer.FEATURES)
    w = [0.0] * (len(feats) + 1)
    w[1 + feats.index("range_pos")] = -1000.0
    e.long_model = dict(features=feats, mu=[0.0] * (len(feats) + 1), sd=[1.0] * (len(feats) + 1), w=w)
    e.signal_features = lambda s, p, sig, now, B, prev=None: dict(range_pos=1.0 if s == "TOP" else 0.0)
    b.at("10:05")
    r = b.along("AAA,TOP,LOW")
    assert "TOP (long model expects ₹-1,000, below ₹0)" in r and "entered BUY LOW" in r
    from simulate_day import miss_reason
    assert miss_reason(r, None, e.cfg, "TOP") == "Long model expects a loss"
    b.at("10:10")
    assert "entered SELL TOP" in b.alert("TOP")                           # shorts never use the long model


def test_short_model_skips_shorts_it_expects_to_lose(monkeypatch):
    import scorer
    b = both(monkeypatch, fresh_signal_only=False, max_open_trades=3, short_model_min=0)
    e = b.app.engine
    b.at("10:00")
    assert "no short trade model yet" in b.alert("AAA")
    feats = list(scorer.FEATURES)
    w = [0.0] * (len(feats) + 1)
    w[1 + feats.index("range_pos")] = -1000.0
    e.short_model = dict(features=feats, mu=[0.0] * (len(feats) + 1), sd=[1.0] * (len(feats) + 1), w=w)
    e.signal_features = lambda s, p, sig, now, B, prev=None: dict(range_pos=1.0 if s == "BAD" else 0.0)
    b.at("10:05")
    r = b.alert("AAA,BAD,GOOD")
    assert "BAD (short model expects ₹-1,000, below ₹0)" in r and "entered SELL GOOD" in r
    from simulate_day import miss_reason
    assert miss_reason(r, None, e.cfg, "BAD") == "Short model expects a loss"
    assert "entered BUY BAD" in b.along("BAD")            # longs never use the short model


def test_day_pack_holds_the_day_and_goes_to_telegram(monkeypatch, tmp_path):
    import day_export, json
    b = Bot(monkeypatch, fresh_signal_only=False, max_prior_move_pct=0, stop_loss_pct=0)
    b.broker.ltp = lambda s: 1000.0
    b.at("11:05"); b.alert("INFY")
    b.broker.ltp = lambda s: 990.0
    b.at("11:10"); b.alert("TCS")
    from datetime import datetime as dt
    b.broker.candles = lambda s, now, m=15: [(dt(2026, 11, 27, 11, 5), 1000, 1001, 989, 990, 5000)]
    e = b.app.engine
    pack = day_export.build(e, "2026-11-27", pause=0)
    assert pack["trades"][0]["symbol"] == "INFY" and pack["trades"][0]["net"] is not None
    assert [a["stocks"] for a in pack["alerts"]] == ["INFY", "TCS"] and pack["alerts"][0]["result"]
    assert pack["candles"]["INFY"][0][:2] == ["11:05", 1000.0] and "webhook_secret" not in json.dumps(pack)
    path = day_export.save(pack, str(tmp_path))
    assert json.load(open(path))["day"] == "2026-11-27"
    sent = []
    class R:
        def raise_for_status(self): pass
    e.cfg.telegram_bot_token, e.cfg.telegram_chat_id = "x", "1"
    assert day_export.send(e, pack, path, post=lambda url, **k: sent.append(url) or R())
    assert any(u.endswith("sendDocument") for u in sent)
    b.at("15:40"); assert not day_export.check(e, background=False)       # before 15:45
    monkeypatch.setattr(day_export, "send", lambda *a, **k: True)
    monkeypatch.setattr(day_export, "save", lambda pack, data_dir=None: str(tmp_path / "x.json"))
    b.at("15:46"); assert day_export.check(e, background=False) and not day_export.check(e, background=False)


def test_simulator_run_survives_a_restart(monkeypatch, tmp_path):
    import simulate_day, json
    class E:
        class cfg: db_path = str(tmp_path / "trades.db")
    f = tmp_path / "sim_job.json"
    monkeypatch.setattr(simulate_day, "_job", {"state": "idle"})
    monkeypatch.setattr(simulate_day, "_job_file", None)
    f.write_text(json.dumps({"state": "running", "progress": "Day 7 of 26", "saved_at": "2026-12-24 16:00:00"}))
    j = simulate_day.job_status(E)                        # the bot restarted in the middle of a run
    assert j["state"] == "error" and "Day 7 of 26" in j["error"] and "restarted" in j["error"]
    monkeypatch.setattr(simulate_day, "_job", {"state": "idle"})
    f.write_text(json.dumps({"state": "done", "result": {"opportunities": []}, "finished": "16:05:00"}))
    assert simulate_day.job_status(E)["state"] == "done"  # a finished report is still there after a restart
    simulate_day._job_update(state="running", progress="Day 2 of 5")
    assert json.loads(f.read_text())["progress"] == "Day 2 of 5"


def test_no_entry_when_charges_alone_would_hit_the_loss_limit(monkeypatch):
    b = Bot(monkeypatch, fresh_signal_only=False, max_prior_move_pct=0, stop_loss_pct=0, daily_loss_limit=5000,
            max_open_trades=3, max_trades_per_day=10, exit_after_missed=1)
    b.broker.ltp = lambda s: 1000.0
    b.at("11:05"); b.alert("INFY")
    b.broker.ltp = lambda s: 1000.0 + 4860 / 100            # INFY short loses ~₹4,860 + charges
    b.at("11:10"); r = b.alert("TCS")                        # INFY missing: closed; TCS would be next
    assert "exited INFY" in r or "INFY" in r
    assert "too close to the daily loss limit" in r and not b.store.active_trades()


def test_simulator_can_replay_one_side_alone(bot, monkeypatch):
    import simulate_day
    seen = []
    monkeypatch.setattr(simulate_day, "start_job",
                        lambda engine, store, d0, d1, uploads=None, only_books=None: seen.append(only_books) or {"state": "x"})
    for sides in ("short", "long", "both", None):
        bot.at("16:00")   # the Simulator only runs outside market hours
        bot.client.post(f"/api/simulate/{SECRET}", json={"day": DAY, "sides": sides})
    assert seen == [("main",), ("long",), None, None]


def test_simulator_short_only_skips_long_alerts(bot):
    import simulate_day

    class Data:
        def ltp(self, s): return None
        def client(self): return object()
    bot.broker.data = Data()
    bot.at("11:00")
    bot.alert("AAA", "1000")   # a short-side alert only
    simulate_day.stop_job()
    r = simulate_day.start_job(bot.app.engine, bot.store, datetime(2026, 11, 27).date(), only_books=("long",))
    assert r["state"] == "error" and r["error"].startswith("No long Chartink alerts"), r


def test_silent_side_names_short_or_long_once_per_gap(monkeypatch):
    b = both(monkeypatch)                         # both windows 09:40-11:30
    sent = []
    monkeypatch.setattr(b.app.engine, "notify", lambda m: sent.append(m))
    e = b.app.engine
    b.at("09:45")
    b.alert("AAA", scan="XX_S")
    b.along("BBB", scan="XX_L")
    b.at("10:10")
    assert e.check_silent_sides() == []           # 25 minutes: not yet
    b.along("CCC", scan="XX_L")                   # long keeps coming, short goes quiet
    b.at("10:16")
    assert e.check_silent_sides() == ["main"]
    assert sent[-1].startswith("⚠️ SHORT scan XX_S: no alert for 31 min (last at 09:45)")
    assert e.check_silent_sides() == []           # once per quiet spell
    b.at("10:40")
    assert e.check_silent_sides() == ["long"] and sent[-1].startswith("⚠️ LONG scan XX_L: no alert for 30 min")
    b.alert("AAA", scan="XX_S")                   # short is back: re-armed
    b.at("11:11")
    assert e.check_silent_sides() == ["main"] and "(last at 10:40)" in sent[-1]
    b.at("11:45")
    assert e.check_silent_sides() == []           # outside the entry window


def test_silent_side_when_no_alert_today_and_dashboard_names_side(monkeypatch):
    import dashboard as dash
    b = both(monkeypatch)
    sent = []
    monkeypatch.setattr(b.app.engine, "notify", lambda m: sent.append(m))
    e = b.app.engine
    b.at("10:00")
    b.along("BBB", scan="XX_L")
    b.at("10:10")
    assert e.check_silent_sides() == ["main"] and "SHORT scan: no alert yet today (window opened 09:40)" in sent[-1]
    b.at("10:30")                                 # the dashboard warns 3 alert intervals into the window
    now = e.now()
    titles = " | ".join(c["title"] for c in dash.live_checks(e, b.store, e.cfg, now, {"long": now.isoformat()}, None, {}))
    assert "SHORT scan: no Chartink alert received today" in titles and "LONG scan" not in titles


def test_signals_tab_shows_exits_that_happen_between_alerts(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False, max_open_trades=3, alert_interval_minutes=5,
            signal_timeout_minutes=6, exit_after_missed=3)          # timeout 6 + 2 x 5 = 16 min, as on the server
    b.at("12:25")
    assert "entered SELL AAA" in b.alert("AAA,BBB")
    b.at("12:30")
    b.alert("AAA,BBB")
    b.at("12:47")
    b.tick()                                        # no alert since 12:30: the timeout closes both trades
    assert not b.store.active_trades()
    d = b.client.get(f"/api/dashboard/{SECRET}").get_json()
    exits = [a for a in d["alerts"] if a.get("kind") == "exit"]
    assert len(exits) == 1 and exits[0]["time"].startswith("12:47") and exits[0]["book"] == "main"
    assert set(exits[0]["stocks"].split(",")) == {"AAA", "BBB"} and "exited AAA:" in exits[0]["result"]
    assert d["alerts"][0] is not None and d["alerts"][0].get("kind") == "exit"     # newest first


def test_signals_tab_has_no_extra_row_for_an_exit_on_an_alert(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False)
    b.at("11:00")
    b.alert("AAA")
    b.at("11:15")
    assert "exited AAA" in b.alert("BBB")           # the alert itself closed AAA: already in that alert's row
    d = b.client.get(f"/api/dashboard/{SECRET}").get_json()
    assert not [a for a in d["alerts"] if a.get("kind") == "exit"]


def test_signals_tab_gets_every_alert_of_a_busy_day(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False)
    for n in range(100):                                    # 100 alerts, 09:15 to 14:12
        m = 9 * 60 + 15 + 3 * n
        b.at(f"{m // 60:02d}:{m % 60:02d}")
        b.alert("AAA")
    d = b.client.get(f"/api/dashboard/{SECRET}").get_json()
    times = [a["time"][:5] for a in d["alerts"] if a.get("kind") != "exit"]
    assert len(times) == 100 and "09:15" in times            # the morning alerts are still there


# ---- review of 30 Dec 2026: bug fixes ----

def test_exit_endpoint_halts_new_trades_until_resume(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False)
    b.at("11:05")
    assert "entered SELL AAA" in b.alert("AAA")
    r = b.client.post(f"/exit/{SECRET}").get_json()
    assert r["ok"] and r["closed"] == ["AAA"] and r["halted_at"]
    b.at("11:20")
    assert "entered" not in b.alert("BBB")                      # still halted: no re-entry 5 minutes later
    b.client.post(f"/api/resume/{SECRET}")
    b.at("11:35")
    assert "entered SELL BBB" in b.alert("BBB")


def test_simulator_refused_in_market_hours_even_on_paper(bot):
    bot.at("11:00")
    r = bot.client.post(f"/api/simulate/{SECRET}", json={"day": "2026-11-26"})
    assert r.status_code == 409 and "Market hours" in r.get_json()["error"]


def test_fill_without_quantity_reads_the_groww_position(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False)
    b.broker.wait_for_fill = lambda oid, seconds=15: (0, 1000.0)    # "filled", but no quantity
    b.broker.net_position = lambda s: -40                           # Groww holds 40 shares short
    b.at("11:05")
    assert "entered SELL AAA" in b.alert("AAA")
    t = b.store.active_trades()[0]
    assert t["qty"] == 40                                           # not the 100 that were sent
    stop = [o for o in b.broker.orders if o["symbol"] == "AAA" and o["side"] == "BUY"]
    assert not stop or stop[-1]["qty"] == 40


def test_fill_without_quantity_and_no_position_assumes_the_order_and_warns(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False)
    sent = []
    b.app.engine.notify = lambda msg: sent.append(msg)
    b.broker.wait_for_fill = lambda oid, seconds=15: (0, 1000.0)
    b.broker.net_position = lambda s: (_ for _ in ()).throw(RuntimeError("positions down"))
    b.at("11:05")
    assert "entered SELL AAA" in b.alert("AAA")
    assert b.store.active_trades()[0]["qty"] == 100
    assert any("not how many shares filled" in m for m in sent)


def test_paper_long_sizing_does_not_change_the_live_margin(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, fresh_signal_only=False, long_enabled=True, max_open_trades=3)
    e = b.app.engine
    e.cfg.margin_from_balance = True
    e.paper_books = {"long"}
    e.cfg.margin_per_trade = 50000.0
    e.account_free_margin = lambda B: 30000.0 if B.name == "long" else 150000.0
    m_long, _ = e.trade_margin(e.books["long"])
    assert m_long == round(30000.0 / e.slots_left(e.books["long"]), 2)
    assert e.cfg.margin_per_trade == 50000.0                        # the live side's number is untouched
    m_short, _ = e.trade_margin(e.books["main"])
    assert e.cfg.margin_per_trade == m_short == round(150000.0 / e.slots_left(e.books["main"]), 2)
    e.account_free_margin = lambda B: None                          # Groww can't say: each side keeps its own last
    assert e.trade_margin(e.books["long"])[0] == m_long
    assert e.trade_margin(e.books["main"])[0] == m_short


def test_trade_left_open_from_yesterday_already_flat_at_groww_sends_no_order(bot):
    # review R05: Groww squared it off overnight; the bot's record still says OPEN. The next morning it must close
    # the record without sending an order (a blind exit would open a new position).
    bot.at("11:05")
    assert "entered SELL INFY" in bot.alert("INFY", "1000")
    bot.broker.positions.clear()
    bot.broker.stops.clear()
    bot.app.engine.store.update_trade(bot.active["id"], sl_order_id=None)
    n = len(bot.broker.orders)
    bot.at("09:20", day=30)
    bot.tick()
    assert bot.app.engine.store.active_trades() == []
    assert len(bot.broker.orders) == n


def test_max_hold_minutes_closes_the_trade_after_30_minutes(monkeypatch):
    b = Bot(monkeypatch, exit_after_missed=999, target_pct=2.0, max_hold_minutes=30)
    b.broker.ltp = lambda s: 1000.0
    b.at("11:05")
    assert "entered SELL INFY" in b.alert("INFY", "1000")
    b.at("11:30"); b.tick()
    assert b.store.active_trades()                       # 25 minutes: still held
    b.at("11:35"); b.tick()
    t = b.store.trades_on(DAY)[0]
    assert t["status"] == "CLOSED" and t["exit_reason"] == "30 min time exit"


def test_target_still_closes_before_the_time_exit(monkeypatch):
    b = Bot(monkeypatch, exit_after_missed=999, target_pct=2.0, max_hold_minutes=30)
    b.broker.ltp = lambda s: 1000.0
    b.at("11:05")
    b.alert("INFY", "1000")
    b.broker.ltp = lambda s: 979.0
    b.at("11:15"); b.tick()
    assert "2% target" in b.store.trades_on(DAY)[0]["exit_reason"]


def test_max_hold_minutes_is_off_by_default(monkeypatch):
    b = Bot(monkeypatch, exit_after_missed=999)
    b.broker.ltp = lambda s: 1000.0
    b.at("11:05"); b.alert("INFY", "1000")
    b.at("13:05"); b.alert("INFY", "1000"); b.tick()
    assert b.store.active_trades()


def test_simulator_shows_a_circuit_skip_as_a_missed_signal_with_its_reason(monkeypatch):
    """SWIGGY / DELHIVERY 1 Jan: skipped for the circuit, but missing from 'Missed winners' because the every-signal
    run skipped them too. The every-signal run must trade them, so they show as missed with the reason."""
    import simulate_day as sd
    from datetime import time as dtime, timedelta
    monkeypatch.setattr(sd._time, "sleep", lambda *_: None)

    class Flat:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"

        def get_historical_candle_data(self, end_time, **k):
            d, out = datetime.strptime(end_time[:10], "%Y-%m-%d"), []
            for back in range(7):
                m = datetime.combine(d - timedelta(days=back), dtime(9, 15))
                while m.time() <= dtime(15, 29):
                    out.append([m.isoformat(), 100, 100, 100, 100, 1000]); m += timedelta(minutes=1)
            return {"candles": out}

    monkeypatch.setattr(sd.HistoryPrices, "circuit_limits",
                        lambda self, s: (99.5, 120.0, 100.0, 100.0, 100.0, True) if s == "SWIGGY" else None)
    csv_text = '"Date","Symbol"\n"03-12-2026 10:30 am","SWIGGY"\n"03-12-2026 10:45 am","SWIGGY"\n'
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=2, max_trades_per_day=5,
                   fresh_signal_only=False, max_prior_move_pct=0)
    day, alerts = next(iter(sd.parse_chartink_export(csv_text, "main").items()))
    r = sd.simulate(cfg, sorted(alerts, key=lambda x: x[0]), Flat(), day)
    got = {o["symbol"]: (o["taken"], o["reason"]) for o in r["opportunities"]}
    assert got.get("SWIGGY") == (False, "Near / touched the circuit")
    assert r["missed"]["count"] == 1


def test_simulator_shows_single_alert_stocks_as_missed_with_the_reason(monkeypatch):
    """1 Jan: PETRONET / SWIGGY / SHADOWFAX were in only one alert of the Chartink file, so with CONFIRM_ALERTS=2
    they were never traded, and the Simulator dropped them without a reason."""
    import simulate_day as sd
    from datetime import time as dtime, timedelta
    monkeypatch.setattr(sd._time, "sleep", lambda *_: None)

    class Flat:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"

        def get_historical_candle_data(self, end_time, **k):
            d, out = datetime.strptime(end_time[:10], "%Y-%m-%d"), []
            for back in range(7):
                m = datetime.combine(d - timedelta(days=back), dtime(9, 15))
                while m.time() <= dtime(15, 29):
                    out.append([m.isoformat(), 100, 100, 100, 100, 1000]); m += timedelta(minutes=1)
            return {"candles": out}

    csv_text = ('"Date","Symbol"\n"03-12-2026 10:30 am","AAA"\n"03-12-2026 10:45 am","AAA"\n'
                '"03-12-2026 11:00 am","ONCE"\n')
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"), max_open_trades=2, max_trades_per_day=5,
                   fresh_signal_only=False, max_prior_move_pct=0, confirm_alerts=2)
    day, alerts = next(iter(sd.parse_chartink_export(csv_text, "main").items()))
    r = sd.simulate(cfg, sorted(alerts, key=lambda x: x[0]), Flat(), day)
    got = {}
    for o in r["opportunities"]:
        got.setdefault(o["symbol"], []).append((o["taken"], o["reason"]))
    assert got["AAA"] == [(True, "")]                          # its first alert is part of the taken trade, not extra
    assert got["ONCE"] == [(False, "Only 1 alert in a row (needs 2)")]
