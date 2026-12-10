import sys
import dataclasses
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
    assert bot.client.post(f"/exit/{SECRET}").get_json() == {"ok": True}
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
    bot.at("11:06")
    bot.tick()
    assert bot.active["sl_price"] == 1020.0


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
    assert b.client.post(f"/exit/{SECRET}").get_json() == {"ok": True}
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
              fresh_signal_only=True, max_prior_move_pct=0, long_enabled=True, long_confirm_alerts=3,
              long_max_open=1, long_max_per_day=1)
    kw.update(over)
    b = Bot(monkeypatch, **kw)
    def along(stocks, prices=None, scan="Long scan"):
        prices = prices or ",".join("1000" for _ in stocks.split(",")) if stocks else ""
        r = b.client.post(f"/webhook-long/{SECRET}", json={"stocks": stocks, "trigger_prices": prices, "scan_name": scan})
        return r.get_json()["result"]
    b.along = along
    return b


def test_long_webhook_is_off_unless_enabled(bot):
    assert bot.client.post(f"/webhook-long/{SECRET}", json={"stocks": "INFY"}).status_code == 404


def test_long_enters_only_after_30_minutes(monkeypatch):
    b = both(monkeypatch)
    b.at("10:00"); assert "for 3 alerts in a row" in b.along("DABUR")
    b.at("10:15"); assert "for 3 alerts in a row" in b.along("DABUR")
    b.at("10:30"); assert "entered BUY DABUR" in b.along("DABUR")
    tr = b.store.active_trades("long")[0]
    assert tr["side"] == "BUY" and tr["sl_price"] == 980.0          # stop-loss 2% BELOW the buy price
    b.at("10:45"); assert "holding DABUR" in b.along("DABUR")
    b.at("11:00"); r = b.along("OTHER")
    assert "exited DABUR" in r
    assert ("SELL", "DABUR", 100) in b.sides


def test_long_streak_must_start_fresh_and_be_unbroken(monkeypatch):
    b = both(monkeypatch)
    b.at("9:30"); b.along("A"); b.at("9:45"); b.along("A")
    b.at("10:00"); assert "entered BUY A" in b.along("A")   # 3 alerts in a row (9:30, 9:45, 10:00)
    b = both(monkeypatch, entry_start=t("10:10"))
    b.at("9:30"); b.along("A"); b.at("9:45"); b.along("A"); b.at("10:00"); b.along("A")  # 3rd alert before the window
    b.at("10:15"); assert "no entry" in b.along("A")         # 4th alert in a row: no longer a fresh streak
    b.at("10:15"); b.along("B")
    b.at("10:30"); b.along("X")           # B missing: streak broken
    b.at("10:45"); assert "no entry" in b.along("B")
    assert b.store.active_trades("long") == []


def test_long_and_short_are_independent(monkeypatch):
    b = both(monkeypatch)
    b.at("9:45"); b.along("DABUR"); assert "entered SELL INFY" in b.alert("INFY,TCS")
    b.at("10:00"); b.along("DABUR"); b.alert("INFY,TCS,WIPRO")
    b.at("10:15"); assert "entered BUY DABUR" in b.along("DABUR")
    assert len(b.store.active_trades("main")) == 2 and len(b.store.active_trades("long")) == 1
    b.at("10:30"); b.alert("INFY,TCS")      # short alert without DABUR must NOT close the long
    assert len(b.store.active_trades("long")) == 1


def test_only_one_long_a_day_by_default(monkeypatch):
    b = both(monkeypatch)
    for tm in ("9:45", "10:00", "10:15"): b.at(tm); b.along("A")
    b.at("10:30"); b.along("B")             # A exits (profit or not), B first seen
    b.at("10:45"); b.along("B"); b.at("11:00"); assert "already took 1 trade(s) today" in b.along("B")


def test_second_long_only_after_a_winning_long(monkeypatch):
    b = both(monkeypatch, long_max_per_day=2, long_second_only_after_win=True)
    for tm in ("9:45", "10:00", "10:15"): b.at(tm); b.along("A", "1000")
    b.at("10:30"); b.along("B", "990")      # A sold; paper fill uses alert price -> loss
    b.store.db.execute("UPDATE trades SET exit_price = 990 WHERE symbol='A'"); b.store.db.commit()
    b.at("10:45"); b.along("B"); b.at("11:00")
    assert "did not close in profit" in b.along("B")
    b2 = both(monkeypatch, long_max_per_day=2, long_second_only_after_win=True)
    for tm in ("9:45", "10:00", "10:15"): b2.at(tm); b2.along("A", "1000")
    b2.at("10:30"); b2.along("B")
    b2.store.db.execute("UPDATE trades SET exit_price = 1010 WHERE symbol='A'"); b2.store.db.commit()
    b2.at("10:45"); b2.along("B"); b2.at("11:00")
    assert "entered BUY B" in b2.along("B")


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


def test_margin_check_failure_still_trades(bot):
    def boom():
        raise RuntimeError("timeout")
    bot.broker.available_margin = boom
    bot.at("11:05")
    assert bot.alert("ADANIGREEN", "1000") == "entered SELL ADANIGREEN x100"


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
    # long: 3 alerts in a row counted only from 10:00
    for hhmm in ("09:44", "09:52", "10:00", "10:08"):
        b.at(hhmm)
        b.client.post(f"/webhook-long/{SECRET}", json={"stocks": "LLL", "trigger_prices": "50", "scan_name": "L"})
    b.at("10:16")
    r = b.client.post(f"/webhook-long/{SECRET}", json={"stocks": "LLL", "trigger_prices": "50", "scan_name": "L"}).get_json()["result"]
    assert r == "entered BUY LLL x2000"      # 10:00, 10:08, 10:16 in a row; 9:52 doesn't count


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
    b = Bot(monkeypatch, long_enabled=True, long_confirm_alerts=3, long_max_open=1, long_max_per_day=1, **kw)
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


def test_long_picks_biggest_volume_surge(monkeypatch):
    from datetime import timedelta as _td
    b = Bot(monkeypatch, long_enabled=True, long_confirm_alerts=1, long_max_open=1, long_max_per_day=2,
            fresh_signal_only=False)
    start = datetime(2026, 11, 27, 10, 45, tzinfo=IST)
    vols = {"AAA": 1000.0, "BBB": 9000.0, "CCC": 4000.0}
    b.broker.candles = lambda s, now: [(start, 100, 101, 99, 100, vols[s])]
    b.broker.slot_volume = lambda s, slot, now: 2000.0 if slot == start else None
    b.at("11:00")
    r = b.client.post(f"/webhook-long/{SECRET}", json={"stocks": "AAA,BBB,CCC", "trigger_prices": "100,100,100",
                                                       "scan_name": "L"}).get_json()["result"]
    assert "picked by volume surge: BBB 4.5x, CCC 2.0x, AAA 0.5x" in r
    assert "entered BUY BBB" in r
    rules = b.client.get(f"/api/dashboard/{SECRET}").get_json()["rules"]["books"]
    assert rules["long"]["pick"] == "volume" and rules["main"]["pick"] == "list"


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


def test_long_keeps_going_until_a_loss(monkeypatch):
    b = Bot(monkeypatch, long_enabled=True, long_confirm_alerts=1, long_max_open=1, long_max_per_day=20,
            long_second_only_after_win=False, long_stop_after_loss=True, long_initial_trades=1,
            fresh_signal_only=False, long_pick_by_volume=False)
    post = lambda st: b.client.post(f"/webhook-long/{SECRET}", json={"stocks": st, "trigger_prices": ",".join("100" for _ in st.split(",")),
                                                                    "scan_name": "L"}).get_json()["result"]
    b.broker.ltp = lambda s: 100.0
    b.at("11:05")
    assert "entered BUY AAA" in post("AAA")
    b.broker.ltp = lambda s: 102.0
    b.at("11:20")
    assert "entered BUY BBB" in post("BBB")                        # AAA won: next one
    b.broker.ltp = lambda s: 99.0
    b.at("11:35")
    r = post("CCC")                                                # BBB lost: stop
    assert "a long trade lost today: no more longs" in r


def test_long_side_has_its_own_entry_window(monkeypatch):
    b = both(monkeypatch, entry_start=t("9:30"), entry_end=t("10:30"),
             long_entry_start=t("10:15"), long_entry_end=t("11:00"))
    b.at("9:30"); b.along("A"); b.at("9:45"); b.along("A")
    b.at("10:00"); assert "outside long entry window 10:15-11:00" in b.along("A")   # long too early
    assert "entered SELL INFY" in b.alert("INFY")                                    # short is fine at 10:00
    b.at("10:15"); b.along("C"); b.at("10:30"); b.along("C")
    b.at("10:45"); assert "entered BUY C" in b.along("C")                            # long inside its window
    assert "outside entry window 09:30-10:30" in b.alert("TCS")                      # short window is over


def test_long_window_defaults_to_the_shared_one(monkeypatch):
    b = both(monkeypatch, entry_start=t("9:30"), entry_end=t("10:30"))
    assert (b.app.engine.books["long"].start, b.app.engine.books["long"].end) == (t("9:30"), t("10:30"))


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
    b = Bot(monkeypatch, margin_per_trade=25000, max_open_trades=6, long_enabled=True, long_max_open=6,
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
            long_enabled=True, long_confirm_alerts=1, long_max_open=6, long_max_per_day=6, fresh_signal_only=False,
            total_max_open=2, total_max_per_day=5)
    r = (b.at("10:15"), b.alert("S1,S2,S3"))[1]
    assert "entered SELL S1" in r and "entered SELL S2" in r and "skipped S3: max 2 open trades reached, long + short" in r
    r = _long_alert(b, "10:15", "L1")
    assert "entered" not in r and "long + short (max 2)" in r
    e = b.app.engine
    for tr in list(e.store.active_trades()):
        e.exit(tr, "test", {})
    _long_alert(b, "10:30", "L1,L2")          # 2 more -> 3 taken
    for tr in list(e.store.active_trades()):
        e.exit(tr, "test", {})
    r = (b.at("10:45"), b.alert("S3,S4,S5"))[1]          # only 2 more allowed today (5 in all)
    assert "entered SELL S3" in r and "entered SELL S4" in r and "S5" in r and "long + short" in r
    for tr in list(e.store.active_trades()):
        e.exit(tr, "test", {})
    assert "already took 5 trade(s) today, long + short" in _long_alert(b, "11:00", "L9")
    assert "outside" in (b.at("12:00"), b.alert("S9"))[1]


def test_two_in_a_row_then_one_at_a_time_until_a_loss(monkeypatch):
    b = Bot(monkeypatch, entry_start=t("10:00"), entry_end=t("12:30"), max_open_trades=6, max_trades_per_day=6,
            long_enabled=True, long_confirm_alerts=2, long_max_open=6, long_max_per_day=6, fresh_signal_only=True,
            confirm_alerts=2, total_max_open=2, total_stop_after_loss=True, total_initial_trades=2, long_pick_by_volume=False, max_prior_move_pct=0, daily_loss_limit=0)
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
            long_enabled=True, long_confirm_alerts=1, long_max_open=6, long_max_per_day=6, fresh_signal_only=False,
            long_entry_start=t("10:00"), long_entry_end=t("14:00"), total_max_open=2, total_stop_after_loss=True,
            total_initial_trades=0, long_pick_by_volume=False, max_prior_move_pct=0, daily_loss_limit=0)
    e = b.app.engine
    shut = lambda sym, px: e.exit(next(x for x in e.store.active_trades() if x["symbol"] == sym), "test", {sym: px})
    b.at("10:15"); assert b.alert("S1,S2").count("entered") == 2
    shut("S1", 990)                                    # won: a 3rd can go in while S2 is still open
    assert "entered BUY L1" in _long_alert(b, "10:30", "L1")
    assert "long + short (max 2)" in _long_alert(b, "10:45", "L1,L2")
    shut("L1", 110)
    b.at("12:00"); assert "outside entry window" in b.alert("S2,S3")   # shorts stop at 12:00
    assert "entered BUY L2" in _long_alert(b, "13:00", "L2")         # longs go on until 14:00
    shut("L2", 90)                                     # a loss: nothing more today
    assert "lost today" in _long_alert(b, "13:15", "L3")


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
    cfg = make_cfg(confirm_alerts=2, long_confirm_alerts=2, stop_loss_pct=2, signal_timeout_minutes=16)
    books = {"main": Book("main", "SELL", 2, 6, 2), "long": Book("long", "BUY", 2, 6, 2)}
    vs = advisor.entry_exit_variants(cfg, books)
    keys = {v["key"] for v in vs}
    assert {"confirm_alerts=1", "confirm_alerts=3", "long_confirm_alerts=1", "sl=1", "timeout=0", "timeout=31"} <= keys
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
    for k in ("MAX_OPEN_TRADES", "MAX_TRADES_PER_DAY", "LONG_MAX_OPEN", "LONG_MAX_PER_DAY"):
        monkeypatch.setenv(k, "0")
    monkeypatch.setenv("WEBHOOK_SECRET", SECRET)
    cfg = config.Config.from_env()
    assert cfg.max_open_trades == cfg.max_trades_per_day == cfg.long_max_open == cfg.long_max_per_day == config.NO_LIMIT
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
    simulate_day._candles.clear()


class _StretchData:
    """Groww stand-in: yesterday's close and normal daily range per stock (both at 100 now)."""
    prev = {"FAR": 100 / 0.97, "NEAR": 100 / 0.995}
    def ltp(self, s): return 100.0
    def day_change_pct(self, s): return None      # no quotes in the Groww plan: stretch must not need them
    def daily_stats(self, s, day): return dict(prev_close=self.prev[s], range=2.0) if s in self.prev else None


def test_stretch_limit_skips_a_short_that_already_fell_too_far(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2, short_max_stretch=0.6, max_prior_move_pct=0)
    b.broker.data = _StretchData()
    b.at("11:00")
    r = b.alert("FAR,NEAR", "100,100")
    assert "entered SELL NEAR" in r and "skipped FAR (stretched 1.50x its normal daily range, limit 0.6x)" in r
    t = b.store.active_trade()
    assert t["symbol"] == "NEAR" and t["stretch"] == 0.25
    import simulate_day
    assert simulate_day.miss_reason(r, "2026-11-27T11:00:09+05:30", b.app.engine.cfg, "FAR") == "Stretched: already moved too far today"
    assert simulate_day.miss_reason(r, "2026-11-27T11:00:09+05:30", b.app.engine.cfg, "NEAR") != "Stretched: already moved too far today"


def test_stretch_off_by_default_still_records_it(monkeypatch):
    b = Bot(monkeypatch, max_open_trades=2, max_prior_move_pct=0)
    b.broker.data = _StretchData()
    b.at("11:00")
    r = b.alert("FAR,NEAR", "100,100")
    assert "entered SELL FAR" in r and "entered SELL NEAR" in r
    assert {t["symbol"]: t["stretch"] for t in b.store.active_trades()} == {"FAR": 1.5, "NEAR": 0.25}


def test_stretch_without_data_trades_anyway(monkeypatch):
    b = Bot(monkeypatch, short_max_stretch=0.6, max_prior_move_pct=0)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA", "100")


def test_daily_range_from_groww_candles():
    from broker import daily_range_from
    from datetime import date as _date, datetime as _dt
    rows = [[int(_dt(2026, 11, d, 9, 15, tzinfo=IST).timestamp()), 100, 102, 98, 100, 1] for d in range(2, 27) if _dt(2026, 11, d).weekday() < 5]
    rows.append([int(_dt(2026, 11, 27, 9, 15, tzinfo=IST).timestamp()), 100, 120, 80, 100, 1])   # the day itself: not used
    assert daily_range_from({"candles": rows}, _date(2026, 11, 27)) == dict(prev_close=100.0, range=4.0, run5=0.0)
    assert daily_range_from({"candles": rows[:3]}, _date(2026, 11, 27)) is None


def test_advisor_suggests_a_stretch_limit_when_stretched_shorts_lose():
    import advisor
    from engine import Book
    opps = []
    for i in range(1, 26):
        day = f"2026-11-{i + 1:02d}"
        for n, (sym, st, net) in enumerate((("FAR", 1.4, -600), ("NEAR", 0.3, 500))):   # Chartink lists FAR first
            opps.append(dict(day=day, id=n + 1, book="main", side="SELL", symbol=sym, entry_time="10:30", entry_price=300,
                             stretch=st, entry_at=f"{day}T10:30:09+05:30", exit_at=f"{day}T11:30:00+05:30", net=net,
                             gross=net + 60, charges=60, held_min=60, exit_reason="signal no longer true",
                             taken=sym == "FAR"))
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"))
    a = advisor.advise(cfg, {"main": Book("main", "SELL", 1, 6, 1, start=t("10:00"), end=t("12:00"))}, opps)
    top = a["suggestions"][0]
    assert top["settings"]["SHORT_MAX_STRETCH"] in ("0.5", "0.6", "0.8", "1") and top["delta"] == 25 * 1100
    assert any(p["title"].startswith("Stretch at entry, shorts") for p in a["perspectives"])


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


def test_calm_market_gate_blocks_shorts_on_a_calm_day(monkeypatch):
    b = Bot(monkeypatch, short_min_nifty_range=1.0, max_prior_move_pct=0)
    b.broker.data = _CalmData(0.72)
    b.at("11:00")
    r = b.alert("NEAR", "100")
    assert "calm market" in r and "0.72%" in r and not b.store.active_trades()
    import simulate_day
    assert simulate_day.miss_reason(r, "2026-11-27T11:00:09+05:30", b.app.engine.cfg, "NEAR") == "Calm market: no shorts today"


def test_calm_market_gate_lets_shorts_through_on_a_lively_day_and_records_it(monkeypatch):
    b = Bot(monkeypatch, short_min_nifty_range=1.0, max_prior_move_pct=0)
    b.broker.data = _CalmData(1.35)
    b.at("11:00")
    assert "entered SELL NEAR" in b.alert("NEAR", "100")
    assert b.store.active_trade()["nifty_range"] == 1.35


def test_calm_market_gate_without_nifty_data_shorts_anyway(monkeypatch):
    b = Bot(monkeypatch, short_min_nifty_range=1.0, max_prior_move_pct=0)
    b.broker.data = _CalmData(None)
    b.at("11:00")
    assert "entered SELL NEAR" in b.alert("NEAR", "100")


def test_calm_market_gate_rejects_negative():
    import pytest as _pt
    with _pt.raises(ValueError):
        make_cfg(short_min_nifty_range=-1).validate()


def test_advisor_suggests_the_calm_market_gate_when_calm_days_lose():
    import advisor
    from engine import Book
    opps = []
    for i in range(1, 26):
        day = f"2026-11-{i + 1:02d}"
        calm = i % 2 == 0
        opps.append(dict(day=day, id=1, book="main", side="SELL", symbol="AAA", entry_time="10:30", entry_price=300,
                         nifty_range=0.7 if calm else 1.3, entry_at=f"{day}T10:30:09+05:30",
                         exit_at=f"{day}T11:30:00+05:30", net=-400 if calm else 500, gross=0, charges=60, held_min=60,
                         exit_reason="signal no longer true", taken=True))
    cfg = make_cfg(entry_start=t("10:00"), entry_end=t("12:00"))
    a = advisor.advise(cfg, {"main": Book("main", "SELL", 1, 6, 1, start=t("10:00"), end=t("12:00"))}, opps)
    top = a["suggestions"][0]
    assert top["settings"] == {"SHORT_MIN_NIFTY_RANGE": "0.8"} or top["settings"]["SHORT_MIN_NIFTY_RANGE"] in ("0.8", "0.9", "1")
    assert top["delta"] == 12 * 400
    assert any(p["title"].startswith("Nifty's 10-day daily range, shorts") for p in a["perspectives"])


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


def test_long_5_day_run_limit_skips_a_stock_that_already_ran(monkeypatch):
    b = Bot(monkeypatch, long_enabled=True, long_max_open=2, long_confirm_alerts=1, long_max_run_5d=10, max_prior_move_pct=0,
            long_entry_start=t("10:00"), long_entry_end=t("14:00"))
    b.broker.data = _RunData()
    r = _long_alert(b, "11:00", "HOT,CALM")
    assert "entered BUY CALM" in r and "skipped HOT (already up 12.0% in 5 days, limit 10%)" in r
    assert b.store.active_trade()["run5"] == 3.0
    import simulate_day
    assert simulate_day.miss_reason(r, "2026-11-27T11:00:09+05:30", b.app.engine.cfg, "HOT") == "Already ran up too much in 5 days"


def test_long_5_day_run_off_records_it(monkeypatch):
    b = Bot(monkeypatch, long_enabled=True, long_max_open=2, long_max_per_day=2, long_confirm_alerts=1, max_prior_move_pct=0,
            long_entry_start=t("10:00"), long_entry_end=t("14:00"))
    b.broker.data = _RunData()
    r = _long_alert(b, "11:00", "HOT,CALM")
    assert "entered BUY HOT" in r
    assert {x["symbol"]: x["run5"] for x in b.store.active_trades()}["HOT"] == 12.0


class _MovingData(_StretchData):
    def __init__(self): self.px = 100.0
    def ltp(self, s): return self.px
    def daily_stats(self, s, day, days=14): return None


def test_breakeven_moves_the_stop_once_in_profit_and_exits_there(monkeypatch):
    b = Bot(monkeypatch, breakeven_after_pct=1.0, breakeven_lock_pct=0.05, max_prior_move_pct=0, stop_loss_pct=2)
    d = _MovingData(); b.broker.data = d
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA", "100")
    tr = b.store.active_trade()
    assert tr["sl_price"] == 102.0 and not tr["be_moved"]
    d.px = 99.5; b.app.engine._last_stop_check.clear(); b.app.engine.tick()
    assert b.store.active_trade()["sl_price"] == 102.0          # only 0.5% up: unchanged
    d.px = 98.9; b.app.engine._last_stop_check.clear(); b.app.engine.tick()
    tr = b.store.active_trade()
    assert tr["be_moved"] == 1 and tr["sl_price"] == 99.9        # short: stop now just below entry
    assert b.broker.stops[tr["sl_order_id"]]["trigger"] == 99.9
    old = [k for k, v in b.broker.stops.items() if v.get("status") == "CANCELLED"]
    assert len(old) == 1                                         # the 2% stop was cancelled, never two at once
    d.px = 100.0; b.app.engine._last_stop_check.clear(); b.app.engine.tick()
    t2 = b.store.trades_on(b.app.engine.now().date().isoformat())[0]
    assert t2["status"] == "CLOSED" and t2["exit_reason"] == "break-even stop"


def test_breakeven_off_by_default(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, stop_loss_pct=2)
    d = _MovingData(); b.broker.data = d
    b.at("11:00")
    b.alert("AAA", "100")
    d.px = 95.0; b.app.engine._last_stop_check.clear(); b.app.engine.tick()
    assert b.store.active_trade()["sl_price"] == 102.0


def test_breakeven_lock_must_be_below_trigger():
    import pytest as _pt
    with _pt.raises(ValueError):
        make_cfg(breakeven_after_pct=0.5, breakeven_lock_pct=0.5).validate()


class _CandleData(_StretchData):
    """Groww stand-in with the 10:45-11:00 signal candle: RED fell, GREEN rose."""
    def daily_stats(self, s, day, days=14): return None
    def candles(self, s, now, minutes=15):
        start = datetime(2026, 11, 27, 10, 45, tzinfo=IST)
        o, c = {"RED": (100, 99.5), "GREEN": (100, 100.6)}[s]
        return [(start, o, max(o, c), min(o, c), c, 1000)]


def test_long_skips_a_red_signal_candle(monkeypatch):
    b = Bot(monkeypatch, long_enabled=True, long_max_open=2, long_max_per_day=2, long_confirm_alerts=1,
            long_skip_red_candle=True, max_prior_move_pct=0, long_entry_start=t("10:00"), long_entry_end=t("14:00"))
    b.broker.data = _CandleData()
    r = _long_alert(b, "11:00", "RED,GREEN")
    assert "entered BUY GREEN" in r and "skipped RED (red signal candle -0.50%)" in r
    assert b.store.active_trade()["signal_candle"] == 0.6
    import simulate_day
    assert simulate_day.miss_reason(r, "2026-11-27T11:00:09+05:30", b.app.engine.cfg, "RED") == "Long: red signal candle"


def test_red_candle_rule_off_by_default(monkeypatch):
    b = Bot(monkeypatch, long_enabled=True, long_max_open=2, long_max_per_day=2, long_confirm_alerts=1,
            max_prior_move_pct=0, long_entry_start=t("10:00"), long_entry_end=t("14:00"))
    b.broker.data = _CandleData()
    r = _long_alert(b, "11:00", "RED,GREEN")
    assert "entered BUY RED" in r


def test_profit_target_exits_and_holds_through_signal_loss(monkeypatch):
    b = Bot(monkeypatch, profit_target_pct=0.5, exit_on_signal=False, max_prior_move_pct=0, stop_loss_pct=1,
            fresh_signal_only=False)
    d = _MovingData(); b.broker.data = d
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA", "100")
    assert b.store.active_trade()["sl_price"] == 101.0
    b.at("11:15")
    r = b.alert("BBB", "50")                                     # AAA left the alert: still held
    assert "holding AAA: until target" in r
    b.at("11:40"); d.px = 99.7; b.app.engine.tick()
    aaa = [x for x in b.store.active_trades() if x["symbol"] == "AAA"]
    assert aaa                                                   # 0.3%: no target yet, no signal timeout
    d.px = 99.5; b.app.engine.tick()
    t2 = [x for x in b.store.trades_on(b.app.engine.now().date().isoformat()) if x["symbol"] == "AAA"][0]
    assert t2["status"] == "CLOSED" and t2["exit_reason"] == "0.5% profit target"
    b.at("11:45")
    r = b.alert("AAA", "99")
    assert "took its profit target earlier today" in r and "entered SELL AAA" not in r


def test_target_mode_off_by_default(monkeypatch):
    b = Bot(monkeypatch, max_prior_move_pct=0, stop_loss_pct=2)
    d = _MovingData(); b.broker.data = d
    b.at("11:00")
    b.alert("AAA", "100")
    d.px = 95.0; b.app.engine.tick()
    assert b.store.active_trade()["status"] == "OPEN"


def test_no_signal_exit_needs_a_target_or_stop():
    import pytest as _pt
    with _pt.raises(ValueError):
        make_cfg(exit_on_signal=False, stop_loss_pct=0, profit_target_pct=0).validate()
    with _pt.raises(ValueError):
        make_cfg(profit_target_pct=-1).validate()


def test_day_profit_target_closes_all_and_stops_for_the_day(monkeypatch):
    b = Bot(monkeypatch, day_profit_target=500, max_prior_move_pct=0, stop_loss_pct=2, fresh_signal_only=False,
            max_open_trades=2, max_trades_per_day=5)
    d = _MovingData(); b.broker.data = d
    b.at("11:00")
    r = b.alert("AAA", "100")
    assert "entered SELL AAA" in r
    qty = b.store.active_trade()["qty"]
    d.px = 99.9; b.app.engine.tick()
    assert b.store.active_trades()                                # small profit: keep going
    d.px = 100 - 600 / qty; b.app.engine.tick()                   # ~₹600 open profit before charges
    if b.app.engine.day_pnl() < 500:
        d.px = 100 - 800 / qty; b.app.engine.tick()
    assert not b.store.active_trades()
    t2 = b.store.trades_on(b.app.engine.now().date().isoformat())[0]
    assert t2["exit_reason"] == "day profit target"
    b.at("11:15")
    r = b.alert("BBB", "50")
    assert "day profit target reached" in r and "entered" not in r
    b.app.engine._day_won = None                                  # a restart still remembers it
    assert "day profit target reached" in b.alert("CCC", "50")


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
    assert "No Chartink alert for 60 minutes" in titles
    assert checks[0]["level"] == "critical"
    e._pending_exit[b.store.active_trades()[0]["id"]] = "panic button"
    titles = " | ".join(c["title"] for c in dash.live_checks(e, b.store, cfg, now, {}, "timeout", dict(available=False)))
    assert "could not close AAA" in titles and "Groww is not answering (timeout)" in titles
    assert "No Chartink alert received today" in titles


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
    backup = reset_dashboard.reset(db)
    s2 = S(db)
    assert not s2.trades_on("2026-12-10") and not s2.events() and s2.get_setting("halted_at")
    assert S(backup).trades_on("2026-12-10")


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
    assert "entry failed" in b.alert("AAA")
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


# ---------- two scans: scan 1 (priority 1) on /webhook, scan 2 (priority 2) on /webhook-p2 ----------
def _p2(b, stocks, prices=None, scan="Scan 2"):
    prices = prices or ",".join("1000" for _ in stocks.split(","))
    return b.client.post(f"/webhook-p2/{SECRET}", json={"stocks": stocks, "trigger_prices": prices,
                                                         "scan_name": scan}).get_json()["result"]


def test_scan2_webhook_is_off_unless_enabled(monkeypatch):
    b = Bot(monkeypatch)
    assert b.client.post(f"/webhook-p2/{SECRET}", json={"stocks": "AAA"}).status_code == 404


def test_scan1_picks_first_and_scan2_only_fills_a_free_slot(monkeypatch):
    b = Bot(monkeypatch, p2_enabled=True, total_max_open=1, max_open_trades=1, max_prior_move_pct=0,
            fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA,BBB", scan="Scan 1")      # scan 1 first (scan 2 waits 30 s live)
    assert "no entry" in _p2(b, "CCC")                                    # slot taken: scan 2 waits
    assert [t["symbol"] for t in b.store.active_trades()] == ["AAA"]
    b.at("11:17")
    b.tick()                                                              # scan 1 went quiet: AAA times out
    assert not b.store.active_trades()
    b.at("11:30")
    r = _p2(b, "CCC")                                                     # nothing from scan 1: scan 2 trades
    assert "entered SELL CCC" in r
    assert b.store.active_trades()[0]["book"] == "p2"


def test_open_scan2_trade_is_kept_when_scan1_fires(monkeypatch):
    b = Bot(monkeypatch, p2_enabled=True, total_max_open=1, max_open_trades=1, max_prior_move_pct=0,
            fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL CCC" in _p2(b, "CCC")
    b.at("11:15")
    r = b.alert("AAA", scan="Scan 1")
    assert "no entry" in r and [t["symbol"] for t in b.store.active_trades()] == ["CCC"]   # kept, no switch


def test_each_trade_exits_only_on_its_own_scan(monkeypatch):
    b = Bot(monkeypatch, p2_enabled=True, total_max_open=2, max_open_trades=2, max_prior_move_pct=0,
            fresh_signal_only=False)
    b.at("11:00")
    assert "entered SELL AAA" in b.alert("AAA", scan="Scan 1")
    assert "entered SELL CCC" in _p2(b, "CCC")
    b.at("11:15")
    r = b.alert("ZZZ", scan="Scan 1")                       # scan 1 drops AAA: only AAA exits
    assert "exited AAA" in r and "CCC" not in r
    assert "CCC" in [t["symbol"] for t in b.store.active_trades()] and "AAA" not in [t["symbol"] for t in b.store.active_trades()]
    assert "holding CCC" in _p2(b, "CCC")                   # scan 2 still lists CCC
    b.at("11:30")
    assert "exited CCC" in _p2(b, "DDD")                    # scan 2 drops it
    rules = b.client.get(f"/api/dashboard/{SECRET}").get_json()["rules"]["books"]
    assert rules["p2"]["side"] == "SELL"


def test_simulator_replays_scan2_after_its_wait():
    import simulate_day as sd
    rows = [("2026-12-10T11:00:05+05:30", '{"stocks": "CCC"}', "p2"),
            ("2026-12-10T11:00:20+05:30", '{"stocks": "AAA"}', "main")]
    out = sd.parse_alerts(rows)
    assert [b for _, b, _ in out] == ["main", "p2"]


def test_simulator_two_scans_with_priority(bot):
    """Upload scan 1 and scan 2 exports (scan 2 not switched on live): both replay, scan 1 picks first
    on the same candle, and the result splits by scan."""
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
    bot.app.engine.cfg = dataclasses.replace(bot.app.engine.cfg, total_max_open=1, max_open_trades=1,
                                             max_prior_move_pct=0, short_max_stretch=0, short_min_nifty_range=0)
    simulate_day._candles.clear()
    head = '"Date","Symbol","Marketcapname","Sector"\n'
    s1 = head + "".join(f'"26-11-2026 {t}","AAA","Largecap","X"\n' for t in ("10:45 am", "11:00 am"))
    s2 = head + "".join(f'"26-11-2026 {t}","CCC","Largecap","X"\n' for t in ("10:45 am", "11:00 am"))
    assert [a[0].strftime("%H:%M:%S") for a in simulate_day.parse_chartink_export(s2, "p2", 15)[_dt(2026, 11, 26).date()]] \
        == ["11:00:39", "11:15:39"]                                   # scan 2 acts 30 s after its alert
    r = bot.client.post(f"/api/simulate/{SECRET}", json={"from": "2026-11-26", "to": "2026-11-26",
                                                         "short_csv": s1, "p2_csv": s2}).get_json()
    for _ in range(600):
        if r["state"] != "running":
            break
        _t.sleep(0.05)
        r = bot.client.get(f"/api/simulate/{SECRET}").get_json()
    assert r["state"] == "done", r
    res = r["result"]
    taken = [(o["book"], o["symbol"]) for o in res["opportunities"] if o["taken"]]
    assert taken and taken[0] == ("main", "AAA")                     # scan 1 picks first
    assert ("p2", "CCC") in [(o["book"], o["symbol"]) for o in res["opportunities"]]
    assert [x["book"] for x in res["by_scan"]] == ["main", "p2"]
    assert res["priority_wait"] == 30
    p2 = next(o for o in res["opportunities"] if o["book"] == "p2")
    assert not p2["taken"] and p2["reason"]                         # slot was full: scan 2 missed, with a reason
    assert not bot.app.engine.cfg.p2_enabled                             # live setting untouched


def test_simulator_broker_matches_real_broker_calls():
    """The simulator's broker must accept every argument the engine passes (a mismatch made its stop-losses fail)."""
    import inspect
    import simulate_day
    from broker import GrowwBroker
    for name in ("market_order", "stop_loss_order"):
        real = list(inspect.signature(getattr(GrowwBroker, name)).parameters)
        sim = list(inspect.signature(getattr(simulate_day.SimBroker, name)).parameters)
        assert sim == real, name


def test_smi_study_runs(monkeypatch, tmp_path, capsys):
    """smi_study: SMI is deeply negative in a steady fall, and the report runs end to end on fake data."""
    import smi_study
    from datetime import datetime as _dt, timedelta as _td
    bars = [(100 - i, 100.5 - i, 99 - i, 99.2 - i) for i in range(60)]
    k, d = smi_study.smi(bars)
    assert k[-1] < -60 and d[-1] < -40

    class C:
        EXCHANGE_NSE, SEGMENT_CASH = "NSE", "CASH"
        def get_historical_candle_data(self, trading_symbol, start_time, end_time, interval_in_minutes, **kw):
            a = _dt.strptime(start_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
            b = _dt.strptime(end_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
            out, t, px = [], a, 500.0
            while t <= b:
                if t.weekday() < 5 and (9, 15) <= (t.hour, t.minute) < (15, 30):
                    px *= 0.999 if trading_symbol == "AAA" else 1.0005
                    out.append([int(t.timestamp()), px, px * 1.002, px * 0.997, px * 0.999, 1000])
                t += _td(minutes=15)
            return {"candles": out}

    class GB:
        def __init__(self, cfg): pass
        def client(self): return C()
    opps = [dict(side="SELL", symbol=s, net=n, taken=False, exit_reason="x", entry_time=t,
                 entry_at=f"2026-12-10T{t}:08+05:30") for s, n, t in
            [("AAA", 300, "10:00"), ("BBB", -200, "10:15"), ("AAA", 100, "11:00"), ("BBB", -50, "14:00")] * 3]
    monkeypatch.setattr(smi_study.simulate_day, "simulate", lambda *a, **k: {"opportunities": opps})
    monkeypatch.setattr(smi_study, "GrowwBroker", GB)
    db = tmp_path / "t.db"
    s = Store(str(db)); s.log_alert("2026-12-10T10:00:08+05:30", '{"stocks": "AAA"}', "main")
    monkeypatch.setattr(smi_study.Config, "from_env", classmethod(lambda cls: make_cfg(db_path=str(db))))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["x", "2026-12-10"])
    assert smi_study.main() == 0
    out = capsys.readouterr().out
    saved = tmp_path / "smi_study_2026-12-10.txt"                    # next to the database
    assert saved.exists() and "15-min SMI %K" in saved.read_text() and "EVERY SIGNAL (CSV)" in saved.read_text()
    assert "Download SMI study" in out and "15-min SMI %K" not in out   # the terminal stays short
    b = Bot(monkeypatch, db_path=str(db))
    r = b.client.get(f"/smi-study/{SECRET}")
    assert r.status_code == 200 and "SMI STUDY" in r.get_data(as_text=True)
    assert "attachment" in r.headers["Content-Disposition"]
    assert b.client.get("/smi-study/wrong").status_code == 404
