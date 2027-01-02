import csv, gzip, io, os, sys, types, zipfile
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import history_download as hd
from broker import IST


def days(d1, d2):
    d = d1
    while d <= d2:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


class FakeGroww:
    EXCHANGE_NSE, SEGMENT_CASH, CANDLE_INTERVAL_MIN_5, CANDLE_INTERVAL_MIN_1 = "NSE", "CASH", "5minute", "1minute"

    def __init__(self, max_days=None, fail_new=False, broken=()):
        self.calls, self.max_days, self.fail_new, self.broken = [], max_days, fail_new, set(broken)

    def _candles(self, sym, start, end, step=5):
        d1, d2 = date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
        if self.max_days and (d2 - d1).days + 1 > self.max_days:
            raise ValueError("range too long")
        if sym in self.broken:
            raise ConnectionError("down")
        out = []
        for d in days(d1, d2):
            for k in range(375 // step):
                t = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST) + timedelta(minutes=step * k)
                out.append([int(t.timestamp()), 100 + k, 101 + k, 99 + k, 100.5 + k, 1000])
        return {"candles": out}

    def get_historical_candles(self, groww_symbol, start_time, end_time, candle_interval="5minute", **k):
        self.calls.append(("new", groww_symbol, start_time, end_time, candle_interval))
        if self.fail_new:
            raise RuntimeError("no new service")
        return self._candles(groww_symbol[4:], start_time, end_time, int(candle_interval[0]))

    def get_historical_candle_data(self, trading_symbol, start_time, end_time, **k):
        self.calls.append(("old", trading_symbol, start_time, end_time))
        return self._candles(trading_symbol, start_time, end_time)


def cfg():
    return types.SimpleNamespace(telegram_bot_token="t", telegram_chat_id="c")


def run(tmp_path, g, argv=(), now=datetime(2026, 12, 26, 18, 0, tzinfo=IST), syms=("AAA", "BBB")):
    (tmp_path / "s.txt").write_text("\n".join(syms) + "\n")
    sent, msgs = [], []
    def post(url, json=None, data=None, files=None, timeout=None):
        sent.append(files["document"][0] if files else json["text"])
        return types.SimpleNamespace(raise_for_status=lambda: None)
    rc = hd.main(["--months", "2", "--to", "2026-12-24", "--symbols", str(tmp_path / "s.txt"),
                  "--folder", str(tmp_path / "h"), *argv], client=g, cfg=cfg(), out=msgs.append, now=now,
                 post=post, sleep=lambda s: None)
    return rc, sent, msgs


def test_downloads_months_into_monthly_zips_with_groww600_layout(tmp_path):
    g = FakeGroww()
    rc, sent, msgs = run(tmp_path, g)
    assert rc == 0
    names = sorted(p for p in os.listdir(tmp_path / "h") if p.endswith(".zip"))
    assert names == ["history_5min_2026-10.zip", "history_5min_2026-11.zip", "history_5min_2026-12.zip"]
    with zipfile.ZipFile(tmp_path / "h" / "history_5min_2026-12.zip") as z:
        rows = list(csv.reader(io.TextIOWrapper(z.open("candles.csv"))))
        cover = list(csv.DictReader(io.TextIOWrapper(z.open("coverage.csv"))))
    assert rows[0] == ["symbol", "bar_start_IST", "open", "high", "low", "close", "volume_raw"]
    assert rows[1][:2] == ["AAA", "2026-12-01 09:15"] and float(rows[1][-1]) == 1000
    assert {r["bars"] for r in cover} == {"75"}
    assert len(cover) == 2 * len(list(days(date(2026, 12, 1), date(2026, 12, 24))))
    assert all(r[1][:10] <= "2026-12-24" for r in rows[1:])
    assert "history_5min_2026-12.zip" in sent and any("2 of 2 stocks downloaded" in s for s in sent if isinstance(s, str))


def test_a_stopped_run_carries_on_without_downloading_again(tmp_path):
    g = FakeGroww()
    run(tmp_path, g, syms=("AAA",))
    first = len(g.calls)
    run(tmp_path, g, syms=("AAA", "BBB"))
    assert not any(c[1] in ("AAA", "NSE-AAA") for c in g.calls[first:])   # AAA was already saved
    assert any(c[1] in ("BBB", "NSE-BBB") for c in g.calls[first:])


def test_halves_the_range_when_groww_refuses_and_falls_back_to_the_older_service(tmp_path):
    g = FakeGroww(max_days=10, fail_new=True)
    rc, sent, msgs = run(tmp_path, g)
    assert rc == 0 and any("now asking" in m for m in msgs)
    with gzip.open(tmp_path / "h" / "5min" / "AAA.csv.gz", "rt") as fh:
        assert sum(1 for _ in fh) - 1 == 75 * len(list(days(date(2026, 10, 25), date(2026, 12, 24))))
    assert sum(1 for c in g.calls if c[0] == "new") <= 3 * 3      # newer service dropped after 3 failures


def test_a_failed_stock_is_reported_and_the_rest_still_packed(tmp_path):
    rc, sent, msgs = run(tmp_path, FakeGroww(broken=("BBB",)))
    assert rc == 1 and any("Failed (1)" in m and "BBB" in m for m in msgs)
    assert any("1 of 2 stocks downloaded" in m for m in msgs)


def test_refuses_to_start_in_market_hours(tmp_path):
    g = FakeGroww()
    rc, sent, msgs = run(tmp_path, g, now=datetime(2026, 12, 24, 11, 0, tzinfo=IST))
    assert rc == 2 and not g.calls and "Market hours" in msgs[0]


def test_one_minute_candles_from_a_start_date(tmp_path):
    g = FakeGroww(max_days=7)
    rc, sent, msgs = run(tmp_path, g, argv=("--interval", "1", "--from", "2026-12-21"))
    assert rc == 0
    assert all(c[4] == "1minute" for c in g.calls)
    assert all((date.fromisoformat(c[3][:10]) - date.fromisoformat(c[2][:10])).days < 7 for c in g.calls)
    with zipfile.ZipFile(tmp_path / "h" / "history_1min_2026-12.zip") as z:
        rows = list(csv.reader(io.TextIOWrapper(z.open("candles.csv"))))
        cover = list(csv.DictReader(io.TextIOWrapper(z.open("coverage.csv"))))
    assert rows[1][:2] == ["AAA", "2026-12-21 09:15"] and rows[2][1] == "2026-12-21 09:16"
    assert {r["bars"] for r in cover} == {"375"}                 # 09:15 .. 15:29, every minute
    assert min(r[1] for r in rows[1:])[:10] == "2026-12-21"
    assert "history_1min_2026-12.zip" in sent
    assert not os.path.exists(tmp_path / "h" / "progress.json")   # the 5-minute run's progress is untouched
