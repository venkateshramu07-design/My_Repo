"""Groww 5-minute (or 1-minute) candle history for research: months of prices for a list of stocks, in monthly zip files.

Run on the server after market hours (it refuses 09:00-15:40 IST on weekdays, so it never competes with the
trading bot's own Groww requests):

    nohup .venv/bin/python history_download.py --months 6 > data/history/run.log 2>&1 &

  --months N      how far back (default 6)
  --from DAY      first day, YYYY-MM-DD (instead of --months)
  --to DAY        last day, YYYY-MM-DD (default: the last finished trading day)
  --interval 1    1-minute candles instead of 5-minute (zips named history_1min_YYYY-MM.zip)
  --symbols FILE  one NSE symbol per line (default history_symbols.txt, the 600 research stocks)
  --no-telegram   don't send the files to Telegram
  --force         run even during market hours

It saves each stock in data/history/5min/<SYMBOL>.csv.gz as it goes, so a stopped run carries on where it
stopped. At the end it writes one zip per month, data/history/history_5min_YYYY-MM.zip (candles.csv +
coverage.csv, the same layout as groww600.zip), and sends them with a short summary to Telegram.
Only reads prices: no orders, no account changes.
"""
import argparse
import csv
import gzip
import io
import json
import os
import sys
import time as _time
import zipfile
from datetime import date, datetime, time, timedelta

from broker import IST, now_ist

HERE = os.path.dirname(os.path.abspath(__file__))
TELEGRAM_MAX = 49 * 1024 * 1024   # Telegram bots can send files up to 50 MB


def parse(r):
    """[(datetime IST, o, h, l, c, volume)] from a Groww candle reply."""
    import simulate_day as sd
    return sd.HistoryPrices._parse(r)


class Downloader:
    def __init__(self, client, folder, out=print, pause=0.15, sleep=_time.sleep, interval=5):
        self.g, self.folder, self.out, self.pause, self.sleep = client, folder, out, pause, sleep
        self.interval = interval
        self.sub = f"{interval}min"
        # days per request; halves if Groww refuses the range (1-minute ranges are short at Groww)
        self.chunk, self.min_chunk = (28, 5) if interval == 5 else (7, 1)
        self.calls = 0
        self.new_fails = 0        # the newer Groww service is skipped after it failed 3 times
        os.makedirs(os.path.join(folder, self.sub), exist_ok=True)
        self.state_path = os.path.join(folder, "progress.json" if interval == 5 else f"progress_{self.sub}.json")
        try:
            with open(self.state_path) as fh:
                self.state = json.load(fh)
        except (OSError, ValueError):
            self.state = {}

    def _save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.state_path)

    def path(self, sym):
        return os.path.join(self.folder, self.sub, sym.replace("/", "_") + ".csv.gz")

    def _request(self, sym, d1, d2):
        """Candles (self.interval minutes) d1..d2. Newer Groww service first (history back to 2020), then the older one."""
        s, e = f"{d1} 09:15:00", f"{d2} 15:30:00"
        last = None
        for how in ("new", "old"):
            if how == "new" and (self.new_fails >= 3 or not hasattr(self.g, "get_historical_candles")):
                continue
            for wait in (1.0, 3.0, 8.0):   # Groww refuses some requests on long runs (rate limit): wait and retry
                try:
                    self.calls += 1
                    if how == "new":
                        r = self.g.get_historical_candles(
                            exchange=self.g.EXCHANGE_NSE, segment=self.g.SEGMENT_CASH, groww_symbol=f"NSE-{sym}",
                            start_time=s, end_time=e,
                            candle_interval=getattr(self.g, f"CANDLE_INTERVAL_MIN_{self.interval}",
                                                    f"{self.interval}minute"), timeout=20)
                    else:
                        r = self.g.get_historical_candle_data(
                            trading_symbol=sym, exchange=self.g.EXCHANGE_NSE, segment=self.g.SEGMENT_CASH,
                            start_time=s, end_time=e, interval_in_minutes=self.interval, timeout=20)
                    self.sleep(self.pause)
                    rows = parse(r)
                    if how == "new" and not rows:
                        break          # nothing from the newer service for this range: ask the older one
                    return rows, None
                except Exception as err:
                    last = err
                    self.sleep(wait)
            if how == "new" and last is not None:
                self.new_fails += 1
        return ([], None) if last is None else (None, last)

    def stock(self, sym, d1, d2):
        """Download one stock d1..d2 into its csv.gz. Returns (candles, error text or None)."""
        done = self.state.get(sym)
        if done and done["from"] <= d1.isoformat() and done["to"] >= d2.isoformat() and os.path.exists(self.path(sym)):
            return done["candles"], None
        rows, d = {}, d1
        while d <= d2:
            e = min(d2, d + timedelta(days=self.chunk - 1))
            part, err = self._request(sym, d, e)
            if part is None and self.chunk > self.min_chunk:
                self.chunk = max(self.min_chunk, self.chunk // 2)
                self.out(f"  Groww refused {sym} {d}..{e} ({type(err).__name__}); now asking {self.chunk} days at a time")
                continue
            if part is None:
                return 0, f"{sym} {d}..{e}: {type(err).__name__}: {str(err)[:100]}"
            for t, o, h, l, c, v in part:
                if d1 <= t.date() <= d2 and time(9, 15) <= t.time() <= time(15, 30 - self.interval):
                    rows[t] = (o, h, l, c, v)
            d = e + timedelta(days=1)
        tmp = self.path(sym) + ".tmp"
        with gzip.open(tmp, "wt", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["bar_start_IST", "open", "high", "low", "close", "volume_raw"])
            for t in sorted(rows):
                w.writerow([t.strftime("%Y-%m-%d %H:%M"), *rows[t]])
        os.replace(tmp, self.path(sym))
        self.state[sym] = {"from": d1.isoformat(), "to": d2.isoformat(), "candles": len(rows)}
        self._save_state()
        return len(rows), None

    def run(self, symbols, d1, d2):
        errors, empty, t0 = [], [], _time.monotonic()
        for k, sym in enumerate(symbols, 1):
            n, err = self.stock(sym, d1, d2)
            if err:
                errors.append(err)
            elif not n:
                empty.append(sym)
            if k % 25 == 0 or k == len(symbols):
                self.out(f"{k}/{len(symbols)} stocks, {self.calls} Groww requests, {_time.monotonic() - t0:.0f} s, "
                         f"{len(errors)} failed")
        return errors, empty


def pack(folder, symbols, d1, d2, interval=5):
    """One zip per month: candles.csv + coverage.csv (groww600.zip layout). Returns [(path, candles, stocks, days)]."""
    out = []
    m = date(d1.year, d1.month, 1)
    while m <= d2:
        nxt = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
        lo, hi = max(m, d1), min(nxt - timedelta(days=1), d2)
        path = os.path.join(folder, f"history_{interval}min_{m:%Y-%m}.zip")
        tmp = path + ".tmp"
        n, stocks, days = 0, set(), set()
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
            cover = io.StringIO()
            cw = csv.writer(cover)
            cw.writerow(["symbol", "day", "bars"])
            with z.open("candles.csv", "w", force_zip64=True) as raw:
                fh = io.TextIOWrapper(raw, newline="")
                w = csv.writer(fh)
                w.writerow(["symbol", "bar_start_IST", "open", "high", "low", "close", "volume_raw"])
                for sym in symbols:
                    p = os.path.join(folder, f"{interval}min", sym.replace("/", "_") + ".csv.gz")
                    if not os.path.exists(p):
                        continue
                    per_day = {}
                    with gzip.open(p, "rt", newline="") as src:
                        r = csv.reader(src)
                        next(r, None)
                        for row in r:
                            day = row[0][:10]
                            if lo.isoformat() <= day <= hi.isoformat():
                                w.writerow([sym, *row])
                                per_day[day] = per_day.get(day, 0) + 1
                    for day in sorted(per_day):
                        cw.writerow([sym, day, per_day[day]])
                        n += per_day[day]
                        stocks.add(sym)
                        days.add(day)
                fh.flush()
                fh.detach()
            z.writestr("coverage.csv", cover.getvalue())
        os.replace(tmp, path)
        out.append((path, n, len(stocks), len(days)))
        m = nxt
    return out


def last_trading_day(now=None):
    now = now or now_ist()
    d = now.date() if now.time() >= time(15, 35) else now.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def market_hours(now=None):
    now = now or now_ist()
    return now.weekday() < 5 and time(9, 0) <= now.time() <= time(15, 40)


def main(argv=None, client=None, cfg=None, out=print, now=None, post=None, sleep=_time.sleep):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--months", type=int, default=6)
    ap.add_argument("--from", dest="start")
    ap.add_argument("--to")
    ap.add_argument("--interval", type=int, choices=(1, 5), default=5)
    ap.add_argument("--symbols", default=os.path.join(HERE, "history_symbols.txt"))
    ap.add_argument("--folder", default=os.path.join(HERE, "data", "history"))
    ap.add_argument("--no-telegram", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    if market_hours(now) and not a.force:
        out("Market hours: not started, so the trading bot keeps Groww to itself. Run it after 15:40.")
        return 2
    if cfg is None:
        from config import Config
        cfg = Config.from_env()
    if client is None:
        from broker import GrowwBroker
        client = GrowwBroker(cfg).client()
    d2 = date.fromisoformat(a.to) if a.to else last_trading_day(now)
    d1 = date.fromisoformat(a.start) if a.start else d2 - timedelta(days=round(a.months * 30.44))
    with open(a.symbols) as fh:
        symbols = list(dict.fromkeys(s.strip().upper() for s in fh if s.strip() and not s.startswith("#")))
    out(f"Downloading {a.interval}-minute candles for {len(symbols)} stocks, {d1} to {d2}")
    dl = Downloader(client, a.folder, out, sleep=sleep, interval=a.interval)
    errors, empty = dl.run(symbols, d1, d2)
    files = pack(a.folder, symbols, d1, d2, a.interval)
    lines = [f"📈 Groww {a.interval}-min history {d1:%d %b %Y} to {d2:%d %b %Y}",
             f"{len(symbols) - len(errors) - len(empty)} of {len(symbols)} stocks downloaded, {dl.calls} Groww requests"]
    for path, n, st, dy in files:
        mb = os.path.getsize(path) / 1e6
        lines.append(f"{os.path.basename(path)}: {n:,} candles, {st} stocks, {dy} days, {mb:.1f} MB")
    if empty:
        lines.append(f"No candles: {', '.join(empty[:20])}" + (" …" if len(empty) > 20 else ""))
    if errors:
        lines.append(f"Failed ({len(errors)}): " + "; ".join(errors[:5]) + (" … run it again to retry" if errors else ""))
    text = "\n".join(lines)
    out(text)
    if not a.no_telegram:
        import scan_rebuild
        send = [p for p, *_ in files if os.path.getsize(p) <= TELEGRAM_MAX]
        big = [os.path.basename(p) for p, *_ in files if os.path.getsize(p) > TELEGRAM_MAX]
        if big:
            text += "\nToo big for Telegram (kept on the server): " + ", ".join(big)
        scan_rebuild.send_telegram(cfg, text, send, post=post)
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
