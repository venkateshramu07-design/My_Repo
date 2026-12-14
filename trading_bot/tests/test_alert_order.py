import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import alert_order_check as aoc
import simulate_day as sd
from broker import IST

REAL_PRICE_AT = sd.HistoryPrices._price_at


def _db(tmp_path, alerts):
    path = str(tmp_path / "t.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY, received_at TEXT, payload TEXT, book TEXT)")
    for when, stocks, prices, book in alerts:
        db.execute("INSERT INTO alerts (received_at, payload, book) VALUES (?, ?, ?)",
                   (when, json.dumps(dict(stocks=stocks, trigger_prices=prices, scan_name="s")), book))
    db.commit()
    db.close()
    return path


def test_pair_tally_and_verdict():
    alerts = [[dict(x=3), dict(x=2), dict(x=1)], [dict(x=5), dict(x=None), dict(x=5)]]
    assert aoc.pair_tally(alerts, "x") == (3, 3)          # ties and missing values are skipped
    assert aoc.verdict(95, 50) == "YES, high first"
    assert aoc.verdict(5, 50) == "YES, low first"
    assert aoc.verdict(50, 50) == "no"
    assert aoc.verdict(95, 5) == "too few"


def test_load_alerts_reads_short_scan_only(tmp_path):
    path = _db(tmp_path, [("2026-12-14T10:00:09+05:30", "AAA,BBB", "100,50", "main"),
                          ("2026-12-14T10:00:09+05:30", "LLL", "10", "long"),
                          ("2026-12-15T10:00:09+05:30", "CCC", "x", "main")])
    got = aoc.load_alerts(path, end="2026-12-14")
    assert [(w[:10], [r["symbol"] for r in rows]) for w, _, rows in got] == [("2026-12-14", ["AAA", "BBB"])]
    assert got[0][2][0]["trigger"] == 100.0


def test_order_facts():
    alerts = [("2026-12-14T10:00", "s", [dict(symbol="ZED"), dict(symbol="ABC")]),
              ("2026-12-14T10:05", "s", [dict(symbol="NEW"), dict(symbol="ZED")]),
              ("2026-12-14T10:10", "s", [dict(symbol="ABC"), dict(symbol="NEW")])]
    aoc.add_order_facts(alerts)
    r = alerts[1][2]
    assert (r[0]["seen_earlier"], r[1]["seen_earlier"]) == (0, 1)
    assert (r[0]["in_last_alert"], r[1]["in_last_alert"]) == (0, 1)
    r = alerts[2][2]
    assert (r[0]["seen_earlier"], r[0]["in_last_alert"]) == (1, 0)
    assert r[0]["name_az"] > r[1]["name_az"]               # ABC comes before NEW in A-Z


class FakePrices:
    """Each stock opens at 100 (yesterday 100), then moves `slope` per minute; volume `vol` per minute."""
    spec = {"AAA": (-0.05, 1000), "BBB": (-0.01, 3000)}

    def __init__(self, client, day, clock, progress=None):
        self.notes = []

    def _load(self, sym):
        slope, vol = self.spec[sym]
        t0 = datetime(2026, 12, 14, 9, 15, tzinfo=IST)
        times = [t0 + timedelta(minutes=i) for i in range(375)]
        closes = [100 + slope * (i + 1) for i in range(375)]
        opens = [100 + slope * i for i in range(375)]
        c5 = []
        for k in range(0, 375, 5):
            c5.append((times[k], opens[k], max(opens[k:k + 5]), min(closes[k:k + 5]), closes[k + 4], vol * 5))
        return dict(times=times, opens=opens, closes=closes, prev_close=100.0, avg_vol=vol * 15,
                    slot_vol={f"{t:%H:%M}": vol * 15 for t in times[::15]}, c15=[], c5=c5)

    def _price_at(self, data, when, use_open=True):
        return REAL_PRICE_AT(None, data, when, use_open)

    def daily_stats(self, sym, day=None, days=14):
        return dict(prev_close=100.0, range=2.0)


def test_groww_facts_and_report(monkeypatch):
    monkeypatch.setattr(sd, "HistoryPrices", FakePrices)
    alerts = [("2026-12-14T10:00:09+05:30", "s", [dict(symbol="AAA", trigger=None), dict(symbol="BBB", trigger=None)])]
    aoc.add_order_facts(alerts)
    notes = []
    aoc.add_groww_facts(alerts, None, notes, progress=lambda m: None)
    a, b = alerts[0][2]
    assert round(a["fall_today"], 2) == 2.25 and round(b["fall_today"], 2) == 0.45   # 45 minutes after 9:15
    assert round(a["stretch"], 3) == 1.125
    assert a["volume"] == 45000 and b["volume"] == 135000
    assert round(a["vol_surge"], 2) == 1.0
    assert round(a["fell_30m"], 2) == round((1 - 96.25 / 97.75) * 100, 2)
    assert a["fell_close"] > b["fell_close"] > 0
    short, full = aoc.report(alerts, ["2026-12-14"], notes)
    assert "Fallen most today" in short and "1st +" in short and "EVERY ALERT" in full


def test_send_telegram(tmp_path):
    from types import SimpleNamespace
    sent = []

    class Ok:
        def raise_for_status(self):
            pass

    def post(url, **kw):
        sent.append((url.rsplit("/", 1)[1], kw.get("json", {}).get("text"), "files" in kw))
        return Ok()

    f = tmp_path / "x.txt"
    f.write_text("details")
    cfg = SimpleNamespace(telegram_bot_token="T", telegram_chat_id="1")
    assert aoc.send_telegram(cfg, "summary", str(f), post=post)
    assert sent == [("sendMessage", "summary", False), ("sendDocument", None, True)]
    assert not aoc.send_telegram(SimpleNamespace(telegram_bot_token="", telegram_chat_id=""), "s", str(f), post=post)
