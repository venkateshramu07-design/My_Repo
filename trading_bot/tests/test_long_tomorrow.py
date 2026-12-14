"""A full trading day with the long side switched on, using the live settings read the way the server reads .env.

Short alerts come to /webhook, long alerts to /webhook-long. Paper broker: no orders leave the machine."""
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
LIVE_ENV = dict(   # the live .env as of a7da93a, plus LONG_ENABLED=true
    WEBHOOK_SECRET=SECRET, DRY_RUN="true", MARGIN_PER_TRADE="40000", LEVERAGE="5",
    ENTRY_START="10:00", ENTRY_END="12:00", SQUARE_OFF_TIME="15:15", STOP_LOSS_PCT="2",
    MAX_OPEN_TRADES="0", MAX_TRADES_PER_DAY="0", TOTAL_MAX_OPEN="2", DAILY_LOSS_LIMIT="3000",
    ALERT_INTERVAL_MINUTES="5", EXIT_AFTER_MISSED_ALERTS="2", CONFIRM_ALERTS="1", NO_REENTRY_AFTER_LOSS="true",
    STOP_AFTER_PROFIT="5000", MAX_PRIOR_MOVE_PCT="0", FRESH_SIGNAL_ONLY="false", LONG_ENABLED="true",
    PICK_ORDER="list", DB_PATH=":memory:", TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="",
)
DAY = 15   # Tue 15 Dec 2026


class Day:
    def __init__(self, monkeypatch, **env):
        for k, v in {**LIVE_ENV, **env}.items():
            monkeypatch.setenv(k, v)
        for k in ("MAX_STRETCH", "STATUS_TIMES", "READY_TIME", "DECISION_START", "SIGNAL_TIMEOUT_MINUTES",
                  "TOTAL_STOP_AFTER_LOSS", "SECOND_ONLY_AFTER_WIN", "STOP_AFTER_LOSS"):
            monkeypatch.delenv(k, raising=False)
        self.cfg = Config.from_env()
        self.mp = monkeypatch
        self.broker, self.store = PaperBroker(self.cfg), Store(":memory:")
        self.prices = {}
        self.broker.ltp = lambda s: self.prices.get(s)
        self.app = create_app(self.cfg, self.broker, self.store, start_timer=False, background=False)
        self.e = self.app.engine
        self.msgs = []
        real = self.e.notify
        self.e.notify = lambda text: (self.msgs.append(text), real(text))
        self.client = self.app.test_client()

    def at(self, hhmm):
        h, m = map(int, hhmm.split(":"))
        self.mp.setattr(engine_mod, "now_ist", lambda: datetime(2026, 12, DAY, h, m, 9, tzinfo=IST))

    def _post(self, path, stocks):
        prices = ",".join(str(self.prices.get(s, 100.0)) for s in stocks.split(",")) if stocks else ""
        r = self.client.post(f"/{path}/{SECRET}", json={"stocks": stocks, "trigger_prices": prices, "scan_name": path})
        assert r.status_code == 200, r.status_code
        return r.get_json()["result"]

    def short(self, stocks):
        return self._post("webhook", stocks)

    def long(self, stocks):
        return self._post("webhook-long", stocks)

    def open(self, book=None):
        return sorted((t["book"], t["symbol"]) for t in self.store.active_trades(book))

    def orders(self, sym):
        return [(o["side"], o["qty"]) for o in self.broker.orders if o["symbol"] == sym]


@pytest.fixture
def day(monkeypatch):
    return Day(monkeypatch)


def test_live_settings_with_long_on(day):
    m, L = day.e.books["main"], day.e.books["long"]
    assert (L.side, m.side) == ("BUY", "SELL")
    assert (L.start, L.end) == (m.start, m.end) and f"{L.start:%H:%M}-{L.end:%H:%M}" == "10:00-12:00"
    assert day.cfg.total_max_open == 2 and day.cfg.timeout_minutes == 11 and day.cfg.exit_after_missed == 2


def test_long_entry_order_and_stop_loss(day):
    """BUY 200 x ₹1,000 (₹40,000 margin x5); stop-loss SELL trigger 2% below (980), limit 2% below that (960.4)."""
    day.prices["LLL"] = 1000.0
    day.at("09:55")
    assert "outside long entry window 10:00-12:00" in day.long("LLL") and day.open() == []
    day.at("10:00")
    assert "entered BUY LLL x200" in day.long("LLL")
    assert day.orders("LLL") == [("BUY", 200)]
    t = day.store.active_trades("long")[0]
    assert t["side"] == "BUY" and t["sl_price"] == 980.0
    stop = day.broker.stops[t["sl_order_id"]]
    assert stop["side"] == "SELL" and stop["trigger"] == 980.0 and stop["qty"] == 200
    assert day.e.stop_limit(980.0, "SELL") == 960.4
    assert any(x.startswith("BOUGHT LLL x200 @ 1000.00") and "stop-loss 980.00" in x for x in day.msgs)


def test_long_profit_and_exit_after_two_missed_long_alerts(day):
    day.prices["LLL"] = 1000.0
    day.at("10:00"); day.long("LLL")
    day.prices["LLL"] = 1015.0
    day.at("10:05"); assert "exited" not in day.short("SSS")      # a short alert never closes a long
    day.at("10:05"); assert "exited" not in day.long("MMM,LLL")
    day.at("10:10"); r = day.long("MMM")                          # missing once: kept
    assert "exited LLL" not in r and ("long", "LLL") in day.open()
    day.at("10:15"); r = day.long("MMM")                          # missing twice: closed with a SELL
    assert "exited LLL" in r and ("long", "LLL") not in day.open()
    assert day.orders("LLL")[-1] == ("SELL", 200)
    closed = [t for t in day.store.trades_on(f"2026-12-{DAY}") if t["symbol"] == "LLL"][0]
    assert closed["exit_price"] == 1015.0
    assert "Booked: ₹2,881 (1 won, 0 lost)" in day.e.status_text(day.e.now())   # 200 x ₹15 - charges


def test_long_and_short_share_two_slots_first_alert_wins(day):
    """TOTAL_MAX_OPEN=2 counts both sides: whichever alert reaches the bot first takes the slots."""
    day.at("10:00")
    r = day.long("LLL,MMM")
    assert "entered BUY LLL" in r and "entered BUY MMM" in r
    r = day.short("TONBO,TFCILTD")
    assert "entered" not in r and day.open() == [("long", "LLL"), ("long", "MMM")]


def test_short_first_then_long_gets_the_free_slot(day):
    day.at("10:00")
    assert "entered SELL TONBO" in day.short("TONBO")
    r = day.long("LLL,MMM")
    assert "entered BUY LLL" in r and "entered BUY MMM" not in r
    assert day.open() == [("long", "LLL"), ("main", "TONBO")]


def test_long_stop_loss_hit(day):
    day.prices["LLL"] = 1000.0
    day.at("10:00"); day.long("LLL")
    t = day.store.active_trades("long")[0]
    day.broker.trigger_stop(t["sl_order_id"], 980.0)
    day.at("10:03"); day.e.tick()
    assert day.open("long") == []
    closed = [x for x in day.store.trades_on(f"2026-12-{DAY}") if x["symbol"] == "LLL"][0]
    assert closed["exit_price"] == 980.0 and closed["status"] == "CLOSED"


def test_square_off_closes_long_with_a_sell(day):
    day.prices.update(LLL=1000.0, SSS=500.0)
    day.at("11:55"); day.long("LLL"); day.short("SSS")
    day.at("12:30"); day.long("LLL"); day.short("SSS")   # still in the alerts after the window: kept
    assert len(day.open()) == 2
    day.at("15:15"); day.e.tick()
    assert day.open() == []
    assert day.orders("LLL")[-1] == ("SELL", 200) and day.orders("SSS")[-1] == ("BUY", 400)


def test_daily_loss_limit_counts_the_long_loss(day):
    """₹3,000 limit: LLL -1.6% on ₹2 lakh (-₹3,200 + charges) closes everything, the short too."""
    day.prices.update(LLL=1000.0, SSS=500.0)
    day.at("10:00"); day.long("LLL"); day.short("SSS")
    day.at("10:05"); day.long("LLL"); day.short("SSS")   # both still signalled
    day.prices["LLL"] = 984.0
    day.at("10:06"); day.e.tick()
    assert day.open() == []
    assert any("DAILY LOSS LIMIT" in x for x in day.msgs)
    day.at("10:30")
    assert "entered" not in day.long("NNN")


def test_stop_after_profit_counts_the_long_profit(day):
    day.prices["LLL"] = 1000.0
    day.at("10:00"); day.long("LLL")
    day.prices["LLL"] = 1030.0                          # +₹6,000 gross
    day.at("10:05"); day.long("MMM")
    day.at("10:10"); r = day.long("MMM")
    assert "exited LLL" in r
    day.at("10:15")
    assert "day profit target reached" in day.short("SSS")


def test_long_upper_circuit_is_skipped(day):
    day.prices["UPC"] = 120.0
    day.broker.circuits["UPC"] = (80.0, 120.0, 120.0)
    day.at("10:00")
    r = day.long("UPC")
    assert "entered" not in r and "circuit" in r


def test_dashboard_and_telegram_status_with_long(day):
    day.prices.update(LLL=1000.0, SSS=500.0)
    day.at("10:00"); day.long("LLL"); day.short("SSS")
    day.prices.update(LLL=1010.0, SSS=495.0)            # both in profit
    d = day.client.get(f"/api/dashboard/{SECRET}").get_json()
    rows = {r["symbol"]: r for r in d["open_trades"]}
    assert rows["LLL"]["side"] == "BUY" and rows["LLL"]["net"] > 0 and rows["LLL"]["stop"] == 980.0
    assert rows["SSS"]["side"] == "SELL" and rows["SSS"]["net"] > 0
    assert "long" in d["rules"]["books"]
    assert day.client.get(f"/dashboard/{SECRET}").status_code == 200
    text = day.e.status_text(day.e.now())
    assert "LLL" in text and "SSS" in text


def test_unknown_position_check_knows_long_trades(day, monkeypatch):
    day.prices["LLL"] = 1000.0
    day.at("10:00"); day.long("LLL")
    import dataclasses
    day.e.cfg = dataclasses.replace(day.cfg, dry_run=False)
    day.broker.positions_today = lambda: [dict(trading_symbol="LLL", quantity=200, product="MIS"),
                                          dict(trading_symbol="XYZ", quantity=50, product="MIS")]
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: 10_000.0)
    day.e.check_unknown_positions()
    monkeypatch.setattr(engine_mod.time, "monotonic", lambda: 20_000.0)
    assert day.e.check_unknown_positions() == ["XYZ"]


@pytest.fixture
def one_each(monkeypatch):
    monkeypatch.setenv("FIRST_ONE_EACH_SIDE", "true")
    d = Day(monkeypatch)
    assert d.cfg.first_one_each_side
    return d


def test_first_trades_are_one_short_and_one_long(one_each):
    d = one_each
    d.at("10:00")
    r = d.short("TONBO,TFCILTD")                 # 14 Dec 10:00: only the first short goes in
    assert "entered SELL TONBO" in r and "TFCILTD" not in [t["symbol"] for t in d.store.active_trades()]
    assert "the 2nd short waits until a trade of the day has closed" in r
    assert "entered BUY LLL" in d.long("LLL,MMM") and d.open() == [("long", "LLL"), ("main", "TONBO")]


def test_long_alert_first_still_leaves_a_slot_for_the_short(one_each):
    d = one_each
    d.at("10:00")
    r = d.long("LLL,MMM")
    assert "entered BUY LLL" in r and "entered BUY MMM" not in r
    assert "entered SELL TONBO" in d.short("TONBO")


def test_only_shorts_signalling_means_one_trade_until_a_close(one_each):
    d = one_each
    d.at("10:00")
    d.short("TONBO,TFCILTD")
    d.at("10:05"); r = d.short("TONBO,TFCILTD")
    assert d.open() == [("main", "TONBO")] and "1 short trade already open" in r


def test_after_a_trade_closes_either_side_fills_the_free_slots(one_each):
    d = one_each
    d.prices.update(TONBO=1443.0, LLL=1000.0, TFCILTD=160.0, NNN=50.0)
    d.at("10:00"); d.short("TONBO"); d.long("LLL")
    d.at("10:05"); d.short("TONBO"); d.long("")
    d.at("10:10"); d.short("TONBO"); r = d.long("")
    assert "exited LLL" in r                     # LLL missing from 2 long alerts: closed, no long waiting
    d.at("10:15"); r = d.short("TONBO,TFCILTD")
    assert "entered SELL TFCILTD" in r           # the free slot goes to the 2nd short
    assert d.open() == [("main", "TFCILTD"), ("main", "TONBO")]
    d.at("10:20"); assert "entered" not in d.long("NNN")   # total 2 still holds


def test_one_each_side_off_by_default_and_ignored_without_long(day, monkeypatch):
    assert day.cfg.first_one_each_side is False
    monkeypatch.setenv("FIRST_ONE_EACH_SIDE", "true")
    d = Day(monkeypatch, LONG_ENABLED="false")
    assert "long" not in d.e.books
    d.at("10:00")
    r = d.short("TONBO,TFCILTD")                 # short only: both slots as before
    assert "entered SELL TONBO" in r and "entered SELL TFCILTD" in r


def test_closed_trade_refills_from_the_same_alert(one_each):
    """The long that closes frees the slot at once: the next long in that same alert takes it."""
    d = one_each
    d.at("10:00"); d.short("TONBO"); d.long("LLL")
    d.at("10:05"); d.short("TONBO"); d.long("MMM")
    d.at("10:10"); d.short("TONBO"); r = d.long("MMM")
    assert "exited LLL" in r and "entered BUY MMM" in r


def test_one_each_side_on_the_dashboard_and_advisor(one_each):
    import advisor
    d = one_each
    rules = d.client.get(f"/api/dashboard/{SECRET}").get_json()["rules"]
    assert rules["first_one_each_side"] is True
    keys = {x["key"]: x for x in advisor.entry_exit_variants(d.cfg, d.e.books)}
    assert keys["one_each"]["settings"] == {"FIRST_ONE_EACH_SIDE": "false"}
