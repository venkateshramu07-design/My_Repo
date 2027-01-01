"""Replay one day's real Chartink alerts (as the bot logged them) through the bot's own code, with Groww 1-minute prices.

Shows every signal of the day: the ones your rules took, the ones they missed and why, and what each missed signal
would have made if traded on its own (same entry, exit and stop-loss rules). Paper only: it sends no orders, never touches the
bot's trades, and runs in its own engine with its own clock (so it can run while the bot is trading).

Dashboard: the Simulator tab.  Command line:
    .venv/bin/python simulate_day.py              # today: every signal, taken or missed (and why)
    .venv/bin/python simulate_day.py 2026-11-30
"""
import dataclasses
import json
import os
import re
import sqlite3
import sys
import threading
import time as _time
from collections import defaultdict
from datetime import datetime, time, timedelta

import dashboard
import scorer
from broker import IST, GrowwBroker, PaperBroker, daily_range_from, groww_mis_margin_per_share, now_ist
from config import Config
from engine import Engine
from store import Store

_candles = {}           # (day, symbol) -> (fetched monotonic, {minute: (o, h, l, c)})
_ranges = {}            # (day, symbol) -> dict(prev_close, range): daily candles before that day
_candles_lock = threading.Lock()


class SimBroker(PaperBroker):
    """Paper broker that doesn't write to the bot's log. `rejects`: {(symbol, "HH:MM"): reason} of entry orders Groww
    really rejected that day (live alerts only): the replay rejects them at the same minute too, so it frees the slot
    for the next stock just like the bot did live."""

    def __init__(self, cfg, data=None, rejects=None, clock=None):
        super().__init__(cfg, data=data)
        self.rejects, self.clock = rejects or {}, clock

    def market_order(self, symbol, side, qty, ref):
        if self.rejects and self.clock and not self.positions.get(symbol):   # an entry, not an exit
            why = self.rejects.get((symbol, self.clock[0].strftime("%H:%M")))
            if why:
                raise RuntimeError(f"rejected by Groww live: {why}")
        oid = f"SIM-{len(self.orders) + 1}"
        self.orders.append({"id": oid, "symbol": symbol, "side": side, "qty": qty})
        self.positions[symbol] = self.positions.get(symbol, 0) + (qty if side == "BUY" else -qty)
        return oid

    def stop_loss_order(self, symbol, side, qty, trigger, ref, limit=None):
        oid = f"PAPER-SL-{len(self.stops) + 1}"
        self.stops[oid] = dict(symbol=symbol, side=side, qty=qty, trigger=trigger, status="OPEN",
                               limit=limit, since=self.clock[0] if self.clock else None)
        return oid

    def order_state(self, order_id):
        """OHLC approximation. Only count full bars that started after the stop was active."""
        import bisect
        stop = self.stops.get(order_id)
        if not stop or not stop.get("since") or not isinstance(self.data, HistoryPrices):
            return super().order_state(order_id)
        if stop["status"] != "OPEN":
            return super().order_state(order_id)
        sym, trigger = stop["symbol"], stop["trigger"]
        buy, limit = stop["side"] == "BUY", stop["limit"]
        data = self.data._load(sym)
        times = data["times"]
        now = self.clock[0]
        step = timedelta(minutes=self.data.used.get(sym) or 1)
        start = bisect.bisect_left(times, stop["since"])
        end = bisect.bisect_right(times, now - step)
        for i in range(start, end):
            stop["since"] = times[i] + step
            extreme = data["highs" if buy else "lows"][i]
            if extreme is None or extreme <= 0:
                self.data._note(f"{sym}: missing bar extreme, stop crossing unknown")
                continue
            if not stop.get("triggered") and (extreme < trigger if buy else extreme > trigger):
                continue
            opening = data["opens"][i]
            px = opening if stop.get("triggered") else (max(opening, trigger) if buy else min(opening, trigger))
            stop["triggered"] = True
            if limit and (px > limit if buy else px < limit):
                self.data._note(f"{sym}: gap beyond stop limit, awaiting executable quote")
                continue
            self.data._note(f"{sym}: stop fill estimated from completed bar at {times[i]:%H:%M}")
            self.trigger_stop(order_id, px)
            return super().order_state(order_id)
        px = self.data.ltp(sym)
        if px and (stop.get("triggered") or (px >= trigger if buy else px <= trigger)):
            stop["triggered"] = True
            if not limit or (px <= limit if buy else px >= limit):
                self.trigger_stop(order_id, px)
        return stop["status"], stop["qty"] if stop["status"] == "EXECUTED" else 0, stop.get("price", 0.0)


_leverage = {}   # (symbol, side) -> Groww's intraday leverage today (price / margin per share), shared by runs
_bands = {}      # symbol -> (date asked, circuit band as a fraction, e.g. 0.05), from Groww's live quote
_bands_lock = threading.Lock()
BANDS = (0.02, 0.05, 0.10, 0.20)   # NSE's price bands
_live_circuits = {}   # (day, symbol) -> (lower, upper) the live bot saw that day: replays use these, not estimates


def use_live_circuits(store, days):
    """Replays of days the live bot traded use the circuit limits it really saw (store.circuits)."""
    _live_circuits.clear()
    for d in days:
        day = d if isinstance(d, str) else d.isoformat()
        try:
            for sym, lh in store.circuits_on(day).items():
                _live_circuits[(day, sym)] = lh
        except Exception:
            pass


_frozen = {}    # symbol -> band kept from the first run that read it (setting "sim_bands"), so runs agree


def load_bands(store):
    """Simulator runs reuse the band each stock had the first time a run read it: Groww's quote changes from day
    to day (and after the close), which made the same CSV give different results on different evenings."""
    try:
        saved = json.loads(store.get_setting("sim_bands") or "{}")
    except (ValueError, TypeError):
        saved = {}
    with _bands_lock:
        _frozen.clear()
        _frozen.update({k: float(v) for k, v in saved.items() if v})


def save_bands(store):
    with _bands_lock:
        data = dict(_frozen)
    try:
        store.set_setting("sim_bands", json.dumps(data, sort_keys=True))
    except Exception:
        pass


def circuit_band(client, sym, today=None):
    """The stock's circuit band, as a fraction (0.05 = 5%): the one kept from earlier runs, else from Groww's live
    quote: (upper - lower) / (upper + lower), snapped to NSE's 2/5/10/20% bands when close. None if Groww doesn't
    say. Asked once a day."""
    with _bands_lock:
        if _frozen.get(sym):
            return _frozen[sym]
    today = today or now_ist().date().isoformat()
    with _bands_lock:
        hit = _bands.get(sym)
    if hit and hit[0] == today:
        return hit[1]
    band = None
    try:
        q = client.get_quote(trading_symbol=sym, exchange=client.EXCHANGE_NSE, segment=client.SEGMENT_CASH, timeout=5)
        lo, hi = (q or {}).get("lower_circuit_limit"), (q or {}).get("upper_circuit_limit")
        if lo and hi and float(hi) > float(lo) > 0:
            raw = (float(hi) - float(lo)) / (float(hi) + float(lo))
            near = min(BANDS, key=lambda b: abs(b - raw))
            band = near if abs(near - raw) < 0.006 else round(raw, 4)
    except Exception:
        band = None
    with _bands_lock:
        _bands[sym] = (today, band)
        if band:
            _frozen[sym] = band
    return band


def _widen_past(lo, hi, lows, highs):
    """A price can't be past its circuit. When the day's low / high went past (lo, hi), NSE had widened the band (F&O
    stocks flex in steps of half the band: CUPID 30 Dec, 10% -> 20% -> 30%): widen the limits in those steps until the
    day's low / high fits. Returns (lo, hi, widened)."""
    step = (hi - lo) / 4                   # half the band, in rupees (band = (hi - lo) / 2)
    widened = False
    if step > 0:
        while lows and min(lows) < lo * 0.999 and lo - step > 0:      # 0.1%: rounding of the band
            lo, widened = round(lo - step, 2), True
        while highs and max(highs) > hi * 1.001:
            hi, widened = round(hi + step, 2), True
    return lo, hi, widened


class HistoryPrices:
    """Prices at the simulated time, from Groww's history. Memory-light: per stock it keeps only the simulated
    day's candles (plus yesterday's close and normal 15-minute volume), and a run clears each day when done."""

    def __init__(self, client, day, clock, progress=None):
        self.g, self.day, self.clock, self.progress = client, day, clock, progress
        self.fetched = 0
        self.used = {}    # symbol -> candle size Groww returned (1, 5, 15 minutes, or 0 = none)
        self.method = {}  # "new"/"old" Groww call -> stocks it supplied
        self.notes = []   # a few examples of what went wrong, shown with the result
        self._new_fails = 0
        d = datetime.strptime(day, "%Y-%m-%d").date()
        self._date = d
        self._from = (d - timedelta(days=6)).isoformat()   # a few days back, for yesterday's close and volume

    def _call(self, how, sym, interval, start, end):
        """One Groww history request. how: "new" = get_historical_candles (data back to 2020),
        "old" = get_historical_candle_data (1- and 5-minute candles only for about the last 3 months)."""
        if how == "new":
            const = getattr(self.g, f"CANDLE_INTERVAL_MIN_{interval}", None)
            if not hasattr(self.g, "get_historical_candles") or const is None:
                return None
            return self.g.get_historical_candles(exchange=self.g.EXCHANGE_NSE, segment=self.g.SEGMENT_CASH,
                                                 groww_symbol=f"NSE-{sym}", start_time=start, end_time=end,
                                                 candle_interval=const, timeout=15)
        return self.g.get_historical_candle_data(
            trading_symbol=sym, exchange=self.g.EXCHANGE_NSE, segment=self.g.SEGMENT_CASH,
            start_time=start, end_time=end, interval_in_minutes=interval, timeout=15)

    @staticmethod
    def _parse(r):
        if isinstance(r, dict) and "candles" not in r and isinstance(r.get("payload"), dict):
            r = r["payload"]
        out = []
        for c in (r or {}).get("candles") or []:
            if isinstance(c, dict):
                c = [c.get(k) for k in ("timestamp", "open", "high", "low", "close", "volume")]
            if not c or len(c) < 5 or any(v is None for v in c[:5]):
                continue   # Groww sometimes sends a candle with missing prices: skip that one candle, keep the rest
            ts = c[0]
            if isinstance(ts, str) and ts.strip().isdigit():
                ts = int(ts)
            if isinstance(ts, str):
                t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                t = t.astimezone(IST) if t.tzinfo else t.replace(tzinfo=IST)
            else:
                t = datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, IST)
            out.append((t.replace(second=0, microsecond=0), float(c[1]), float(c[2]), float(c[3]), float(c[4]),
                        float(c[5]) if len(c) > 5 and c[5] is not None else 0.0))
        return out

    def _note(self, text):
        if len(self.notes) < 8 and text not in self.notes:
            self.notes.append(text)

    def _fetch(self, sym):
        """The simulated day's candles (plus a few days before, for yesterday's close and normal volume).
        A request only counts when it really returned candles ON the simulated day."""
        day0, day1 = f"{self.day} 09:15:00", f"{self.day} 15:30:00"
        rng0 = f"{self._from} 09:15:00"
        prev1 = f"{(self._date - timedelta(days=1)).isoformat()} 15:30:00"
        # the older call first: it is what the Simulator always used and is proven for recent months;
        # the newer call is only tried when the older one has nothing for that day (older than ~3 months)
        attempts = [("old", 1, rng0), ("old", 1, rng0), ("new", 1, day0), ("new", 1, rng0),
                    ("old", 5, rng0), ("new", 5, day0), ("old", 15, rng0), ("new", 15, day0)]
        raw, used = [], 0
        tried = []   # what went wrong on the way; only reported if the stock ends up with no prices at all
        for how, interval, start in attempts:
            if how == "new" and self._new_fails >= 3:
                continue
            got, err = None, None
            for wait in (0.5, 1.5, 3.0):    # Groww refuses some requests on long runs (rate limit): try again
                try:
                    got = self._parse(self._call(how, sym, interval, start, day1))
                    break
                except Exception as e:
                    err = e
                    _time.sleep(wait)
            if got is None:
                if how == "new":
                    self._new_fails += 1
                tried.append(f"{how} {interval}-min {sym}: {type(err).__name__}: {str(err)[:120]}")
                continue
            if any(x[0].date() == self._date for x in got):
                raw, used = got, interval
                self.method[f"{how}"] = self.method.get(how, 0) + 1
                if start == day0:   # day-only request: add the days before (15-min is enough for close/volume)
                    try:
                        raw = self._parse(self._call(how, sym, 15, rng0, prev1)) + raw
                    except Exception:
                        pass
                break
            if got:
                ds = sorted({x[0].date().isoformat() for x in got})
                tried.append(f"{how} {interval}-min {sym}: {len(got)} candles on {ds[0]}..{ds[-1]}, none on {self.day}")
            elif how != "new" or hasattr(self.g, "get_historical_candles"):
                tried.append(f"{how} {interval}-min {sym}: no candles")
        if not used:
            for t in tried:
                self._note(t)
        self.used[sym] = used
        if raw and not any(x[0].date() < self._date for x in raw):
            # near the older service's ~3-month limit it can have the day but not the days before it:
            # get yesterday's close and normal volume from the newer service (15-min candles are enough)
            for how in ("new", "old"):
                try:
                    more = [x for x in self._parse(self._call(how, sym, 15, rng0, prev1)) if x[0].date() < self._date]
                except Exception as e:
                    self._note(f"{how} 15-min {sym} (days before): {type(e).__name__}: {str(e)[:100]}")
                    continue
                if more:
                    raw = more + raw
                    break
        raw.sort(key=lambda x: x[0])
        today = [x for x in raw if x[0].date() == self._date]
        before = [x for x in raw if x[0].date() < self._date]
        prev_close = before[-1][4] if before else None
        buckets = {}
        for x in before:
            k = x[0].replace(minute=x[0].minute - x[0].minute % 15)
            buckets[k] = buckets.get(k, 0.0) + x[5]
        days = sorted({k.date() for k in buckets})[-5:]
        vols = [v for k, v in buckets.items() if k.date() in days]
        slots = {}
        for k, v in buckets.items():
            if k.date() in days:
                slots.setdefault(f"{k:%H:%M}", []).append(v)
        def bucket(size):
            out = {}
            for t, o, h, l, c, v in today:
                start = t.replace(minute=t.minute - t.minute % size)
                k = out.get(start)
                if k is None:
                    out[start] = [start, o, h, l, c, v]
                else:
                    k[2], k[3], k[4], k[5] = max(k[2], h), min(k[3], l), c, k[5] + v
            return [tuple(v) for v in out.values()]
        return dict(times=[x[0] for x in today], opens=[x[1] for x in today], closes=[x[4] for x in today],
                    highs=[x[2] for x in today], lows=[x[3] for x in today],
                    prev_close=prev_close, avg_vol=(sum(vols) / len(vols)) if vols else None,
                    slot_vol={k: sum(v) / len(v) for k, v in slots.items()},
                    c15=bucket(15), c5=bucket(5) if used in (1, 5) else None)

    def _load(self, sym):
        key = (self.day, sym)
        today_open = self.day == now_ist().date().isoformat() and now_ist().time() < time(15, 31)
        with _candles_lock:
            hit = _candles.get(key)
        if hit and not (today_open and _time.monotonic() - hit[0] > 300):
            return hit[1]
        data = self._fetch(sym)
        _time.sleep(0.15)  # stay well inside Groww's rate limits
        with _candles_lock:
            _candles[key] = (_time.monotonic(), data)
        self.fetched += 1
        if self.progress:
            self.progress(f"Loaded Groww prices for {self.fetched} stock(s)… ({sym})")
        return data

    def _price_at(self, data, when, use_open=True):
        """Price at `when`: that minute's open if there's a candle starting then, else the last close before."""
        import bisect
        ts = data["times"]
        if not ts:
            return None
        minute = when.replace(second=0, microsecond=0)
        i = bisect.bisect_left(ts, minute)
        if use_open and i < len(ts) and ts[i] == minute:
            return data["opens"][i]
        j = bisect.bisect_right(ts, minute) - 1 if not use_open else i - 1
        return data["closes"][j] if j >= 0 else None

    def ltp(self, sym):
        return self._price_at(self._load(sym), self.clock[0])

    def circuit_limits(self, sym):
        """ESTIMATED circuit limits on the simulated day: that day's previous close ± the stock's band today (Groww's
        history has no circuit limits), plus the day's low / high so far. (lower, upper, price, low, high, True)."""
        live = _live_circuits.get((str(self.day)[:10], sym))
        if live:   # the limits the live bot really saw that day
            d = self._load(sym)
            price = self._price_at(d, self.clock[0])
            if not price:
                return None
            import bisect
            minute = self.clock[0].replace(second=0, microsecond=0)
            n = bisect.bisect_left(d["times"], minute)
            lows, highs = d.get("lows", [])[:n] + [price], d.get("highs", [])[:n] + [price]
            # The live bot keeps the FIRST limits of the day; a stock that went past them had its band widened later.
            lo, hi, widened = _widen_past(live[0], live[1], lows, highs)
            return lo, hi, price, min(lows), max(highs), widened
        if not hasattr(self.g, "get_quote"):
            return None
        band = circuit_band(self.g, sym)
        d = self._load(sym)
        prev, price = d.get("prev_close"), self._price_at(d, self.clock[0])
        if not (band and prev and price):
            self._note(f"{sym}: circuit not checked ("
                       + ("Groww's quote gave no circuit limits" if not band else "no previous close") + ")")
            return None
        import bisect
        minute = self.clock[0].replace(second=0, microsecond=0)
        n = bisect.bisect_left(d["times"], minute)            # candles finished before this minute
        lows, highs = d.get("lows", [])[:n] + [price], d.get("highs", [])[:n] + [price]
        # the band Groww shows now may be narrower than the one that held on the simulated day: SWIGGY / DELHIVERY
        # 1 Jan were skipped as "at lower circuit" while trading 4% BELOW that estimate. Widen it the same way.
        lo, hi, _ = _widen_past(round(prev * (1 - band), 2), round(prev * (1 + band), 2), lows, highs)
        return lo, hi, price, min(lows), max(highs), True

    def margin_per_share(self, sym, side, price, qty):
        """Groww's intraday margin per share, from its margin calculator. Groww only knows today's leverage,
        so past days are sized with today's leverage for that stock."""
        key = (sym, side)
        if key not in _leverage:
            if not hasattr(self.g, "get_order_margin_details"):
                return None
            try:
                per_share = groww_mis_margin_per_share(self.g, sym, side, price, qty)
            except Exception as e:
                self._note(f"Groww margin for {sym}: {str(e)[:120]}")
                per_share = None
            _leverage[key] = price / per_share if per_share else None
        lev = _leverage[key]
        return price / lev if lev else None

    def day_change_pct(self, sym):
        d = self._load(sym)
        p = self._price_at(d, self.clock[0])
        return (p / d["prev_close"] - 1) * 100 if p and d["prev_close"] else None

    def candles(self, sym, now, minutes=15):
        """Today's finished 15- (or 5-) minute candles up to the simulated time. 5-minute candles need Groww's
        1- or 5-minute history for that day; without it there are none."""
        d = self._load(sym)
        rows = d.get("c5") if minutes == 5 else d["c15"]
        size = 5 if minutes == 5 else 15
        return [c for c in (rows or []) if c[0] + timedelta(minutes=size) <= now] if rows is not None else None

    def index_day_change(self):
        return self.day_change_pct("NIFTY")

    def index_since_open(self):
        d = self._load("NIFTY")
        p = self._price_at(d, self.clock[0])
        o = d["opens"][0] if d["opens"] else None
        return (p / o - 1) * 100 if p and o else None

    def daily_stats(self, sym, day=None, days=14):
        """Yesterday's close and the stock's normal daily range before the simulated day (see broker.daily_range_from)."""
        key = (self.day, sym, days)
        if key in _ranges:
            return _ranges[key]
        start = f"{self._date - timedelta(days=40):%Y-%m-%d} 09:15:00"
        end = f"{self._date - timedelta(days=1):%Y-%m-%d} 15:30:00"
        value = None
        for how in ("old", "new"):
            for wait in (0.5, 1.5):
                try:
                    if how == "new":
                        const = getattr(self.g, "CANDLE_INTERVAL_DAY", None)
                        if const is None or not hasattr(self.g, "get_historical_candles"):
                            break
                        r = self.g.get_historical_candles(exchange=self.g.EXCHANGE_NSE, segment=self.g.SEGMENT_CASH,
                                                          groww_symbol=f"NSE-{sym}", start_time=start, end_time=end,
                                                          candle_interval=const, timeout=15)
                    else:
                        r = self._call("old", sym, 1440, start, end)
                    if isinstance(r, dict) and "candles" not in r and isinstance(r.get("payload"), dict):
                        r = r["payload"]
                    value = daily_range_from(r, self._date, days)
                    break
                except Exception as e:
                    self._note(f"{how} daily {sym}: {type(e).__name__}: {str(e)[:100]}")
                    _time.sleep(wait)
            if value:
                break
        with _candles_lock:
            _ranges[key] = value
        return value

    def index_change(self, minutes, now):
        d = self._load("NIFTY")
        a = self._price_at(d, now - timedelta(minutes=minutes), use_open=False)
        b = self._price_at(d, now, use_open=False)
        return (b / a - 1) * 100 if a and b else None

    def avg_volume(self, sym, now):
        return self._load(sym)["avg_vol"]

    def slot_volume(self, sym, slot_start, now):
        return self._load(sym).get("slot_vol", {}).get(f"{slot_start:%H:%M}")


def drop_day(day):
    """Free the price data of one simulated day (a long run calls this after each day)."""
    with _candles_lock:
        for k in [k for k in _candles if k[0] == day]:
            del _candles[k]
        for k in [k for k in _ranges if k[0] == day]:
            del _ranges[k]


class Stopped(Exception):
    pass


_stop = threading.Event()


def run_variant(cfg, alerts, prices, clock, day, rejects=None, seed=None, model=None):
    """seed: {book: [nets of the scan's tracked signals on earlier days, oldest first]} for REGIME_LOOKBACK; this
    day's finished signals are appended to it."""
    store = Store(":memory:")
    eng = Engine(cfg, SimBroker(cfg, data=prices, rejects=rejects, clock=clock), store, clock=lambda: clock[0], quiet=True)
    if seed is not None:
        eng.regime_seed = seed
    if isinstance(model, dict):   # {"main": signal model, "long": long trade model}
        eng.model, eng.long_model, eng.short_model = model.get("main"), model.get("long"), model.get("short")
    else:
        eng.model = model
    t = datetime.combine(day, time(9, 15), tzinfo=IST)
    end = datetime.combine(day, time(15, 20), tzinfo=IST)
    i, decisions = 0, []
    while t <= end:
        if _stop.is_set():
            raise Stopped()
        while i < len(alerts) and alerts[i][0] <= t:
            when, book, payload = alerts[i]
            i += 1
            if book not in eng.books:
                continue
            clock[0] = when
            aid = store.log_alert(when.isoformat(timespec="seconds"), json.dumps(payload), book)
            res = eng.handle_alert(payload, aid, book)
            decisions.append(dict(time=when.strftime("%H:%M"), at=when.isoformat(timespec="seconds"), book=book,
                                  stocks=str(payload.get("stocks") or ""), result=str(res)))
        clock[0] = t
        eng._last_stop_check.clear()  # check stops every simulated minute
        eng.tick()
        t += timedelta(minutes=1)
    rows = [dashboard._trade_row(x) for x in store.trades_on(day.isoformat()) if x["status"] != "FAILED"]
    if seed is not None:
        for book in eng.books:
            done = sorted(store.shadow_closed(book, 10000), key=lambda s: (s["exit_time"], s["id"]))
            seed.setdefault(book, []).extend(s["net"] for s in done)
            del seed[book][:-50]
    return rows, decisions


def summarize(result, cfg):
    rows, decisions = result
    done = [r for r in rows if r["net"] is not None]
    wins = sum(1 for r in done if r["net"] > 0)
    peak = 0
    for r in rows:
        peak = max(peak, sum(1 for o in rows if o["entry_time"] <= r["entry_time"] < (o["exit_time"] or "99")))
    hours = defaultdict(lambda: dict(trades=0, wins=0, net=0.0))
    for r in done:
        h = hours[r["entry_time"][:2] + ":00"]
        h["trades"] += 1
        h["wins"] += r["net"] > 0
        h["net"] = round(h["net"] + r["net"], 2)
    curve, cum = [dict(t="09:15", v=0.0)], 0.0
    for r in sorted(done, key=lambda r: r["exit_time"] or "99"):
        cum += r["net"]
        curve.append(dict(t=r["exit_time"], v=round(cum, 2)))
    return dict(
        trades=len(rows), wins=wins, losses=len(done) - wins,
        win_rate=round(wins / len(done) * 100) if done else None,
        net=round(sum(r["net"] for r in done), 2), gross=round(sum(r["gross"] for r in done), 2),
        charges=round(sum(r["charges"] for r in done), 2),
        best=max((r["net"] for r in done), default=None), worst=min((r["net"] for r in done), default=None),
        peak_open=peak, margin_needed=peak * cfg.margin_per_trade,
        by_hour=dict(sorted(hours.items())), curve=curve,
        trades_list=sorted(rows, key=lambda r: (r["entry_time"], r["symbol"])), decisions=decisions,
    )


REASONS = [  # (text in the bot's decision, reason shown to you) — checked in this order
    ("day profit target", "Day profit target reached"),
    ("profit lock", "Profit lock reached"),
    ("daily loss limit", "Daily loss limit hit"),
    ("did not close in profit", "2nd trade only after a profit"),
    ("trade lost today", "Stopped after a losing trade"),
    ("trades lost today", "Stopped after losing trades"),
    ("waits until the open", "Waiting for the open trade to close in profit"),
    ("already took", "Daily trade limit used"),
    ("already open", "A trade was already open"),
    ("open trades reached", "A trade was already open"),
    ("trading disabled", "Trading switched off"),
    ("weekend", "Weekend"),
    ("shorts paused below", "Nifty down: shorts paused"),
    ("longs paused above", "Nifty up: longs paused"),
    ("in the last 5 days (limit", "Rose too much in the last 5 days"),
    ("long model expects", "Long model expects a loss"),
    ("short model expects", "Short model expects a loss"),
    ("scan is cold", "Scan cold: its recent signals lost"),
    ("market-wide move", "Too many stocks in the alert"),
]


def window_text(cfg):
    """The trade window (long and short share it)."""
    return f"{cfg.entry_start:%H:%M}–{cfg.entry_end:%H:%M}"


def miss_reason(decision, entry_at, cfg, symbol=None):
    """Why your rules didn't take a signal, from the bot's own decision on that alert."""
    text = (decision or "").lower()
    if symbol and "lost earlier today" in text:
        for part in text.split(";"):
            if "lost earlier today" in part and f" {symbol.lower()} " in f" {part.replace(',', ' ').replace(':', ' ')} ":
                return "Stock lost earlier today"
        if "every signal is a stock that lost" in text:
            return "Stock lost earlier today"
    if symbol and "stretch " in text:
        for part in text.split(";"):
            for piece in part.split("), "):
                piece = piece.strip()
                for head in ("no entry: skipped ", "skipped "):
                    if piece.startswith(head):
                        piece = piece[len(head):]
                if piece.split(" ")[0] == symbol.lower() and "(stretch " in piece:
                    return "Already moved too far (MAX_STRETCH)"
    if symbol and ("already fallen" in text or "already risen" in text):
        for part in text.split(";"):
            for piece in part.split("), "):
                if piece.strip().startswith("no entry: skipped "):
                    piece = piece.strip()[len("no entry: skipped "):]
                elif piece.strip().startswith("skipped "):
                    piece = piece.strip()[len("skipped "):]
                if piece.strip().split(" ")[0] == symbol.lower():
                    if "already fallen" in piece or "already risen" in piece:
                        return "Already moved more than MAX_PRIOR_MOVE_PCT"
    if symbol and "hit lower circuit on" in text and re.search(
            rf"(^|[ ,]){re.escape(symbol.lower())} \(hit lower circuit on", text):
        return "Hit lower circuit in last days"
    if symbol and "hit upper circuit on" in text and re.search(
            rf"(^|[ ,]){re.escape(symbol.lower())} \(hit upper circuit on", text):
        return "Hit upper circuit in last days"
    if symbol and "circuit" in text:
        for w in ("at lower circuit", "at upper circuit", "touched lower circuit", "touched upper circuit"):
            if re.search(rf"(^|[ ,]){re.escape(symbol.lower())} \({w}", text):
                return "Near / touched the circuit"
    m = re.search(r"outside (?:long )?entry window (\d\d:\d\d)-(\d\d:\d\d)", text)
    if m or "outside entry window" in text:
        start, end = (time.fromisoformat(m.group(1)), time.fromisoformat(m.group(2))) if m else (cfg.entry_start, cfg.entry_end)
        t = datetime.fromisoformat(entry_at).time()
        return (f"Before the trade window ({start:%H:%M})" if t < start
                else f"After the trade window ({end:%H:%M})")
    for key, label in REASONS:
        if key in text:
            return label
    return "Not traded (no entry that alert)"


def _curve(rows):
    pts, cum = [dict(t="09:15", v=0.0)], 0.0
    for r in sorted((r for r in rows if r["net"] is not None), key=lambda r: r["exit_time"] or "99"):
        cum += r["net"]
        pts.append(dict(t=r["exit_time"], v=round(cum, 2)))
    return pts


def _sum(rows):
    done = [r for r in rows if r["net"] is not None]
    wins = sum(1 for r in done if r["net"] > 0)
    return dict(count=len(rows), wins=wins, losses=len(done) - wins, net=round(sum(r["net"] for r in done), 2),
                win_rate=round(wins / len(done) * 100) if done else None)


def real_rejects(store, day):
    """{(symbol, "HH:MM"): reason} of the bot's entry orders Groww rejected live on that day."""
    out = {}
    for t in store.trades_on(day):
        if t["status"] == "FAILED" and t.get("entry_time"):
            out[(t["symbol"], t["entry_time"][11:16])] = (t.get("note") or "rejected")[:120]
    return out


def simulate(base, alerts, client, day, start=None, stop=None, progress=None, tests=None, rejects=None, seeds=None,
             model=None):
    """Your rules vs every signal of the day: which signals you took, which you missed and why, and what the
    missed ones would have made. Returns a dict for the dashboard."""
    quiet = dict(dry_run=True, trading_enabled=True, telegram_bot_token="", telegram_chat_id="", db_path=":memory:",
                 record_features=True)   # every signal described with the model's numbers, to learn from
    current = dataclasses.replace(base, **quiet)   # your rules, incl. the 'already moved' limit
    # shadow: every signal all day, each traded on its own with the same entry and exit rules
    shadow = dataclasses.replace(base, **quiet, entry_start=time(9, 15), entry_end=time(15, 1), max_open_trades=999,
                                 max_trades_per_day=999,
                                 total_max_open=0, total_max_per_day=0, total_stop_after_loss=False,
                                 first_one_each_side=False, profit_lock=0,
                                 no_reentry_after_loss=False,
                                 second_only_after_win=False, daily_loss_limit=0,
                                 stop_after_loss=False,   # every signal, even after a loss
                                 max_prior_move_pct=0,                                 # even ones that already moved,
                                 stop_after_profit=0,                                  # even after the day's target,
                                 max_stretch=0, skip_lower_circuit_days=0,             # even too-stretched ones,
                                 circuit_checks=False,       # and near-circuit ones (shown as missed, with why)
                                 short_nifty_below=None, max_alert_stocks=0, regime_lookback=0,
                                 paper_capital=0,                                 # and no capital limit
                                 long_model_min=None, short_model_min=None)       # the trade models learn from every signal
    clock = [datetime.combine(day, time(9, 15), tzinfo=IST)]
    prices = HistoryPrices(client, day.isoformat(), clock, progress)
    if progress:
        progress("Replaying with your rules…")
    seeds = {} if seeds is None else seeds
    a = summarize(run_variant(current, alerts, prices, clock, day, rejects, seeds.setdefault("current", {}), model), base)
    if progress:
        progress("Replaying every signal of the day…")
    all_rows, _ = run_variant(shadow, alerts, prices, clock, day, rejects, model=model)
    # signals that never reached CONFIRM_ALERTS in a row: the every-signal run never enters them either, so they'd
    # vanish without a reason. Replay them entered on their first alert and show them as missed, with why.
    need = max(getattr(base, "confirm_alerts", 1) or 1, 1)
    short_of = []
    if need > 1 or getattr(base, "fresh_signal_only", False):
        once, _ = run_variant(dataclasses.replace(shadow, confirm_alerts=1, fresh_signal_only=False), alerts, prices,
                              clock, day, rejects)
        spans = defaultdict(list)
        for r in all_rows:
            spans[(r["book"], r["symbol"])].append((r["entry_at"] or "", r["exit_at"] or "99"))
        for r in once:
            a0, a1 = r["entry_at"] or "", r["exit_at"] or "99"
            if not any(b0 <= a1 and a0 <= b1 for b0, b1 in spans[(r["book"], r["symbol"])]):
                short_of.append(dict(r, features=None))   # not fed to the trade models: it was never a real signal
    # other entry / exit rules, each a full replay of the day with the prices already loaded
    def day_total(rows):
        done = [r for r in rows if r["net"] is not None]
        return dict(net=round(sum(r["net"] for r in done), 2), count=len(done), wins=sum(1 for r in done if r["net"] > 0))
    tested = {}
    if tests:
        tested["base"] = day_total(a["trades_list"])
        for n, t in enumerate(tests, 1):
            if progress:
                progress(f"Testing other entry/exit rules ({n} of {len(tests)})…")
            tested[t["key"]] = day_total(run_variant(dataclasses.replace(current, **t["over"]), alerts, prices, clock, day,
                                                     rejects, seeds.setdefault(t["key"], {}), model)[0])
    # a trade your rules took counts as it ended in YOUR run: e.g. the daily loss limit can close it early,
    # which the every-signal run (no loss limit) doesn't do
    taken = {(r["book"], r["symbol"], r["entry_at"]): r for r in a["trades_list"]}
    decision_at = {(d["book"], d["at"]): d["result"] for d in a["decisions"]}
    opps = []
    for r in sorted(all_rows, key=lambda r: (r["entry_at"], r["symbol"])):
        took = (r["book"], r["symbol"], r["entry_at"]) in taken
        if took:
            r = taken[(r["book"], r["symbol"], r["entry_at"])]
        opps.append(dict(r, exit_reason=r["reason"], taken=took,
                         reason="" if took else miss_reason(decision_at.get((r["book"], r["entry_at"])), r["entry_at"], base,
                                                            r["symbol"])))
    for r in short_of:
        opps.append(dict(r, exit_reason=r["reason"], taken=False,
                         reason=f"Only 1 alert in a row (needs {need})" if need > 1 else "Not a fresh signal"))
    # trades your rules took that the all-signals run didn't (rare: e.g. a re-entry) still count as taken
    opp_keys = {(o["book"], o["symbol"], o["entry_at"]) for o in opps}
    for r in a["trades_list"]:
        if (r["book"], r["symbol"], r["entry_at"]) not in opp_keys:
            opps.append(dict(r, exit_reason=r["reason"], taken=True, reason=""))
    opps.sort(key=lambda r: (r["entry_at"] or "", r["symbol"]))
    for o in opps:   # how far each trade went for and against you while it was open (1-minute highs and lows)
        o.update(excursion(prices, o))
    missed = [o for o in opps if not o["taken"]]
    by_reason = defaultdict(list)
    for o in missed:
        by_reason[o["reason"]].append(o)
    reasons = sorted(({"reason": k, **_sum(v)} for k, v in by_reason.items()), key=lambda x: x["net"])
    return dict(
        day=day.isoformat(),
        alerts=dict(short=sum(1 for x in alerts if x[1] == "main"), long=sum(1 for x in alerts if x[1] == "long")),
        rules=window_text(base),
        current=dict(label="Your rules", **a),
        taken=_sum([o for o in opps if o["taken"]]), missed=_sum(missed), all=_sum(opps),
        missed_winners=round(sum(o["net"] for o in missed if (o["net"] or 0) > 0), 2),
        missed_losers=round(sum(o["net"] for o in missed if (o["net"] or 0) <= 0 and o["net"] is not None), 2),
        reasons=reasons, opportunities=opps,
        curves=dict(taken=a["curve"], missed=_curve(missed), all=_curve(opps)),
        margin_per_trade=base.margin_per_trade,
        price_data={k: sum(1 for v in prices.used.values() if v == k) for k in (1, 5, 15, 0)},
        price_method=dict(prices.method), price_notes=list(prices.notes), tests=tested,
        rejected=[dict(symbol=k[0], time=k[1], reason=v) for k, v in sorted((rejects or {}).items(), key=lambda x: x[0][1])],
    )


def excursion(prices, o):
    """{best_pct, worst_pct}: the best and worst price reached between entry and exit, in % from the entry
    (positive = your way), from Groww's 1-minute candles. Empty when unknown."""
    import bisect
    try:
        if not (o.get("entry_at") and o.get("exit_at") and o.get("entry_price")):
            return {}
        data = prices._load(o["symbol"])
        ts = data.get("times") or []
        a = datetime.fromisoformat(o["entry_at"]).replace(second=0, microsecond=0)
        b = datetime.fromisoformat(o["exit_at"])
        i, j = bisect.bisect_left(ts, a), bisect.bisect_right(ts, b)
        if i >= j:
            return {}
        hi, lo, e = max(data["highs"][i:j]), min(data["lows"][i:j]), o["entry_price"]
        if o.get("side") == "SELL":
            return dict(best_pct=round((e / lo - 1) * 100, 2), worst_pct=round((e / hi - 1) * 100, 2))
        return dict(best_pct=round((hi / e - 1) * 100, 2), worst_pct=round((lo / e - 1) * 100, 2))
    except Exception:
        return {}


def parse_alerts(rows):
    out = []
    for when, payload, book in rows:
        try:
            out.append((datetime.fromisoformat(when), book or "main", json.loads(payload)))
        except (ValueError, TypeError):
            pass
    return out


# ---------- several days ----------
MAX_RANGE_DAYS = 90   # about 4 months of trading days


def _add(a, b):
    out = dict(count=a["count"] + b["count"], wins=a["wins"] + b["wins"], losses=a["losses"] + b["losses"],
               net=round(a["net"] + b["net"], 2))
    done = out["wins"] + out["losses"]
    out["win_rate"] = round(out["wins"] / done * 100) if done else None
    return out


def load_long_memory(path):
    """The long trade model's memory: {day: [[features, net], ...]}, every long signal of every Simulator run."""
    try:
        with open(path) as fh:
            m = json.load(fh)
        return m if isinstance(m, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_long_memory(path, memory, opportunities, book="long"):
    """Adds a run's signals of one side (book "long" or "main") to that side's memory (a day replayed again replaces
    that day's signals) and saves it."""
    days = {}
    for o in opportunities:
        if (o.get("book") or "main") == book and o.get("features") and o.get("net") is not None and o.get("day"):
            days.setdefault(o["day"], []).append([o["features"], o["net"]])
    memory.update(days)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(memory, fh)
    os.replace(tmp, path)
    return sum(len(v) for v in memory.values())


def simulate_range(base, alerts_by_day, client, progress=None, tests=None, rejects_by_day=None, prior_long=None,
                   prior_short=None):
    """simulate() for each day with logged alerts, plus totals across the days. alerts_by_day: {date: [alerts]}.
    prior_long: the long model's memory from earlier runs ({day: [[features, net]]}): each day's long model also
    learns from the remembered days BEFORE it (never the day itself or later)."""
    days = sorted(alerts_by_day)
    if getattr(base, "margin_from_balance", False):   # a replay never asks Groww: it uses the bot's latest margin per trade
        base = dataclasses.replace(base, margin_from_balance=False)
    run_days = {d.isoformat() for d in days}
    def _prior(mem):
        return sorted(((dd, (f, y)) for dd, v in (mem or {}).items() if dd not in run_days for f, y in v
                       if f and y is not None), key=lambda x: x[0])
    prior, prior_s = _prior(prior_long), _prior(prior_short)
    per = []
    seeds = {}   # each rule set's tracked signals carry over to the next day (REGIME_LOOKBACK)
    learned, model, model_days = [], None, []   # signal model, trained walk-forward: each day only sees earlier days
    learned_long, long_days = [], []            # long trade model: each long signal's own result (absolute, not within alert)
    learned_short, short_days = [], []          # short trade model: the same for shorts
    for n, d in enumerate(days, 1):
        if _stop.is_set():
            raise Stopped()
        say = (lambda msg, n=n, d=d: progress(f"Day {n} of {len(days)} ({d:%d %b}): {msg}")) if progress else None
        model = scorer.fit(learned)
        long_model = scorer.fit([x for dd, x in prior if dd < d.isoformat()] + learned_long,
                                min_signals=scorer.LONG_MIN_SIGNALS)
        short_model = scorer.fit([x for dd, x in prior_s if dd < d.isoformat()] + learned_short,
                                 min_signals=scorer.LONG_MIN_SIGNALS)
        short_days.append(dict(day=d.isoformat(), model=bool(short_model),
                               signals_learned=len(learned_short) + sum(1 for dd, _ in prior_s if dd < d.isoformat())))
        model_days.append(dict(day=d.isoformat(), signals_learned=len(learned), model=bool(model)))
        long_days.append(dict(day=d.isoformat(), signals_learned=len(learned_long) + sum(1 for dd, _ in prior if dd < d.isoformat()),
                              model=bool(long_model)))
        per.append(simulate(base, alerts_by_day[d], client, d, progress=say, tests=tests,
                            rejects=(rejects_by_day or {}).get(d), seeds=seeds,
                            model=dict(main=model, long=long_model, short=short_model)))
        done = [o for o in per[-1]["opportunities"] if o.get("features") and o.get("net") is not None]
        learned += [(o["features"], o["net"], f'{o.get("book", "main")} {o.get("entry_at")}')
                    for o in done if o.get("book", "main") == "main"]   # the short side's model learns from shorts only
        learned_long += [(o["features"], o["net"]) for o in done if o.get("book") == "long"]
        learned_short += [(o["features"], o["net"]) for o in done if (o.get("book") or "main") == "main"]
        if len(days) > 1:
            drop_day(d.isoformat())     # keep memory flat on long runs
    def _kept(mem, book):
        """The final model's remembered signals: every memory day except the days this run replaced (the days
        it has signals of that side for), so a short-only run never drops long days and the other way round."""
        replaced = {r["day"] for r in per for o in r["opportunities"] if (o.get("book") or "main") == book
                    and o.get("features") and o.get("net") is not None}
        return [(f, y) for dd, v in sorted((mem or {}).items()) if dd not in replaced for f, y in v
                if f and y is not None]
    zero = dict(count=0, wins=0, losses=0, net=0.0, win_rate=None)
    tot = {k: zero for k in ("taken", "missed", "all")}
    reasons, opps, decisions, daily = {}, [], [], []
    cum = dict(taken=0.0, missed=0.0, all=0.0)
    for r in per:
        for k in tot:
            tot[k] = _add(tot[k], r[k])
            cum[k] += r[k]["net"]
        for x in r["reasons"]:
            reasons[x["reason"]] = _add(reasons.get(x["reason"], zero), x)
        opps += [dict(o, day=r["day"]) for o in r["opportunities"]]
        decisions += [dict(d, day=r["day"]) for d in r["current"]["decisions"]]
        daily.append(dict(day=r["day"], alerts=r["alerts"], taken=r["taken"], missed=r["missed"], all=r["all"],
                          cum_taken=round(cum["taken"], 2), cum_missed=round(cum["missed"], 2), cum_all=round(cum["all"], 2)))
    missed = [o for o in opps if not o["taken"]]
    single = per[0] if len(per) == 1 else None
    return dict(
        day_from=days[0].isoformat(), day_to=days[-1].isoformat(), days=len(days), daily=daily,
        rules=per[-1]["rules"], margin_per_trade=base.margin_per_trade,
        alerts=dict(short=sum(r["alerts"]["short"] for r in per), long=sum(r["alerts"]["long"] for r in per)),
        taken=tot["taken"], missed=tot["missed"], all=tot["all"],
        missed_winners=round(sum(o["net"] for o in missed if (o["net"] or 0) > 0), 2),
        missed_losers=round(sum(o["net"] for o in missed if o["net"] is not None and o["net"] <= 0), 2),
        reasons=sorted(({"reason": k, **v} for k, v in reasons.items()), key=lambda x: x["net"]),
        opportunities=opps, decisions=decisions,
        curves=single["curves"] if single else None,   # intraday curves only for a single day
        price_data={k: sum(r.get("price_data", {}).get(k, 0) for r in per) for k in (1, 5, 15, 0)},
        price_method={k: sum(r.get("price_method", {}).get(k, 0) for r in per) for k in ("new", "old")},
        price_notes=[f"{r['day']}: {n}" for r in per for n in r.get("price_notes", [])][:12],
        rejected=[dict(x, day=r["day"]) for r in per for x in r.get("rejected", [])],
        tests={k: {r["day"]: r["tests"][k] for r in per if k in r.get("tests", {})}
               for k in {k for r in per for k in r.get("tests", {})}},
        model=_model_report(learned, model_days),
        long_model=_model_report(_kept(prior_long, "long") + learned_long, long_days, scorer.LONG_MIN_SIGNALS),
        short_model=_model_report(_kept(prior_short, "main") + learned_short, short_days, scorer.LONG_MIN_SIGNALS),
    )


def _model_report(learned, model_days, min_signals=None):
    """The signal model trained on every signal of the run (saved for the live bot), and on which days the
    walk-forward model was already active."""
    final = scorer.fit(learned, min_signals=min_signals)
    return dict(signals=len(learned), trained=bool(final), final=final, days=model_days,
                active_from=next((d["day"] for d in model_days if d["model"]), None))


# ---------- dashboard jobs (one simulation at a time, in the background) ----------
_job = {"state": "idle"}
_job_lock = threading.Lock()
_job_file = None   # data/sim_job.json: the run's progress and result survive a page refresh and a bot restart


def _job_path(engine):
    db = getattr(engine.cfg, "db_path", "") or ""
    return os.path.join(os.path.dirname(os.path.abspath(db)), "sim_job.json") if db and db != ":memory:" else None


def _save_job():
    """Write the job to disk (small while running; the full report once at the end)."""
    if not _job_file:
        return
    try:
        tmp = _job_file + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(dict(_job, saved_at=now_ist().strftime("%Y-%m-%d %H:%M:%S")), fh, default=str)
        os.replace(tmp, _job_file)
    except Exception as e:
        import logging; logging.getLogger("simulator").warning("Could not save the simulator job: %s", e)


def _job_update(**kw):
    _job.update(**kw)
    _save_job()


CANDLE_SIZES = (1, 2, 3, 5, 10, 15, 30, 60, 75)


def export_candle_minutes(text):
    """The candle size of a Chartink backtest export, in minutes, read from its row times.

    The market opens at 9:15, so every candle starts a whole number of candles after it: the biggest
    size that divides every row's distance from 9:15 is the scan's candle (15 when it can't be told)."""
    import csv as _csv
    import io
    from math import gcd
    g = 0
    for r in _csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        try:
            t = datetime.strptime((r.get("Date") or "").strip(), "%d-%m-%Y %I:%M %p")
        except ValueError:
            continue
        g = gcd(g, (t.hour * 60 + t.minute - 555) % 1440)
        if g == 1:
            break
    if g == 0:
        return 15
    return max((c for c in CANDLE_SIZES if g % c == 0), default=1)


def alert_every(candle, interval):
    """Minutes between replayed alerts for an export on `candle`-minute candles when live alerts come every
    `interval` minutes: a smaller candle that fits the interval (1-min export, 5-min alerts) is replayed only at the
    live alert times, like the bot really gets it. None = every candle."""
    if candle and interval and candle < interval and interval % candle == 0:
        return interval
    return None


def parse_chartink_export(text, book, candle=None, every=None):
    """A Chartink backtest export (Date, Symbol, ...) as alerts: {date: [(alert time, book, payload)]}.
    Chartink labels each candle by its start; the alert for it arrives when it closes (+1 candle).
    candle: the scan's candle in minutes (read from the file when not given).
    every: keep only the alerts that land on a live alert time (every `every` minutes from 9:15); None = all."""
    import csv as _csv
    import io
    candle = candle or export_candle_minutes(text)
    slots = defaultdict(list)
    for r in _csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        try:
            t = datetime.strptime((r.get("Date") or "").strip(), "%d-%m-%Y %I:%M %p")
        except ValueError:
            continue
        sym = (r.get("Symbol") or "").strip().upper()
        if sym and sym not in slots[t]:
            slots[t].append(sym)
    out = defaultdict(list)
    for t, syms in sorted(slots.items()):
        if every and (t.hour * 60 + t.minute + candle - 555) % every:
            continue   # between live alerts: the bot never sees this candle's result
        when = (t + timedelta(minutes=candle, seconds=9)).replace(tzinfo=IST)
        out[when.date()].append((when, book, {"stocks": ",".join(syms), "trigger_prices": "",
                                              "scan_name": "Chartink export (long)" if book == "long" else "Chartink export"}))
    return out


def config_for_candle(cfg, candle):
    """The rules for replaying a scan on `candle`-minute candles: alerts that many minutes apart, and the
    no-alert timeout scaled with them when it is the usual one candle + 1 minute (a timeout you set to
    something else, or switched off, is kept)."""
    if candle == cfg.alert_interval_minutes:
        return cfg
    timeout = cfg.signal_timeout_minutes
    if timeout == cfg.alert_interval_minutes + 1:
        timeout = candle + 1
    return dataclasses.replace(cfg, alert_interval_minutes=candle, signal_timeout_minutes=timeout)


def code_version():
    """The bot's git commit, so an export shows which code produced it."""
    import subprocess
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=os.path.dirname(os.path.abspath(__file__)),
                              capture_output=True, text=True, timeout=5).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def start_job(engine, store, day_from, day_to=None, uploads=None, only_books=None):
    """uploads: {"main": csv_text, "long": csv_text} to replay Chartink exports instead of the logged live alerts."""
    global _job_file
    _job_file = _job_path(engine)
    from dashboard import _groww
    day_to = day_to or day_from
    with _job_lock:
        if _job.get("state") == "running":
            return dict(_job)
        g = _groww(engine)
        if g is None:
            _job.clear()
            _job.update(state="error", error="Groww keys aren't set, so price history can't be loaded.")
            return dict(_job)
        by_day, rejects_by_day = {}, {}
        cfg, candle, every = engine.cfg, None, None
        if uploads:
            texts = {b: t for b, t in uploads.items() if t and b in ("main", "long") and (not only_books or b in only_books)}
            sizes = {export_candle_minutes(t) for t in texts.values()}
            if len(sizes) > 1:
                _job.clear()
                _job.update(state="error", error="The two files use different candle sizes ("
                            + " and ".join(f"{c}-min" for c in sorted(sizes)) + "). Upload scans with the same candle.")
                return dict(_job)
            candle = sizes.pop() if sizes else 15
            every = alert_every(candle, engine.cfg.alert_interval_minutes)
            cfg = engine.cfg if every else config_for_candle(engine.cfg, candle)
            merged = defaultdict(list)
            for book, text in texts.items():
                for day, alerts in parse_chartink_export(text, book, candle, every).items():
                    merged[day] += alerts
            for day, alerts in merged.items():
                if day_from <= day <= day_to and day.weekday() < 5:
                    by_day[day] = sorted(alerts, key=lambda a: (a[0], a[1]))
        else:
            for d in store.alert_days():
                day = datetime.strptime(d, "%Y-%m-%d").date()
                if day_from <= day <= day_to:
                    a = parse_alerts(store.alerts_on(d))
                    if only_books:
                        a = [x for x in a if x[1] in only_books]
                    if a:
                        by_day[day] = a
                        rejects_by_day[day] = real_rejects(store, d)
        # the long side can be tested here even while it is off for live trading (LONG_ENABLED=false): the
        # simulator's own config turns it on, the bot's real config is never changed
        books = engine.books
        long_test = "long" not in engine.books and any(a[1] == "long" for v in by_day.values() for a in v)
        if long_test:
            # the long side is off live, so live shorts have no "1 short + 1 long" cap: don't add one here either,
            # or the short trades replayed would differ from what the bot really does
            cfg = dataclasses.replace(cfg, long_enabled=True, first_one_each_side=False)
            books = Engine(cfg, SimBroker(cfg), Store(":memory:"), quiet=True).books
        use_live_circuits(store, list(by_day))
        load_bands(store)
        if not by_day:
            _job.clear()
            where = "in the uploaded files" if uploads else "logged by the bot"
            side = {("main",): " short", ("long",): " long"}.get(tuple(only_books or ()), "")
            _job.update(state="error", error=f"No{side} Chartink alerts {where} between {day_from} and {day_to}.")
            return dict(_job)
        if len(by_day) > MAX_RANGE_DAYS:
            _job.clear()
            _job.update(state="error", error=f"That's {len(by_day)} trading days; pick {MAX_RANGE_DAYS} or fewer.")
            return dict(_job)
        _job.clear()
        _job.update(state="running", progress="Starting…",
                    params=dict(day_from=day_from.isoformat(), day_to=day_to.isoformat(),
                                source=("Chartink export, every candle" if uploads else "live alerts")
                                + {("main",): ", short only", ("long",): ", long only"}.get(tuple(only_books or ()), "")))

    def work():
        try:
            _stop.clear()
            import advisor
            try:
                tests = advisor.entry_exit_variants(
                    cfg, books, long_only=not any(x[1] == "main" for v in by_day.values() for x in v)) if len(by_day) >= 5 else None
            except Exception:
                tests = None
            base_path = engine.model_path() if hasattr(engine, "model_path") else None
            mem_path = base_path.replace("model.json", "long_signals.json") if base_path else None
            smem_path = base_path.replace("model.json", "short_signals.json") if base_path else None
            memory = load_long_memory(mem_path) if mem_path else {}
            smemory = load_long_memory(smem_path) if smem_path else {}
            res = simulate_range(cfg, by_day, g.client(), progress=lambda msg: _job_update(progress=msg), tests=tests,
                                 rejects_by_day=rejects_by_day, prior_long=memory, prior_short=smemory)
            # every signal is remembered per side, so the trade models keep learning run after run
            for book, p, mem, key in (("long", mem_path, memory, "long_model"), ("main", smem_path, smemory, "short_model")):
                if p and any((o.get("book") or "main") == book for o in res["opportunities"]):
                    try:
                        res[key]["memory"] = save_long_memory(p, mem, res["opportunities"], book)
                    except Exception as e:
                        res[key]["memory_error"] = str(e)[:200]
            save_bands(store)
            if uploads and every:
                res["source"] = (f"Chartink export (uploaded), {candle}-min candles, replayed every {every} minutes "
                                 f"like your live alerts (only the candles that end at a live alert time)")
            elif uploads:
                res["source"] = (f"Chartink export (uploaded), {candle}-min candles: an alert every candle the stock is in the file"
                                 + (f", so alerts {candle} min apart and the no-alert timeout {cfg.timeout_minutes:g} min"
                                    if candle != engine.cfg.alert_interval_minutes else ""))
            else:
                res["source"] = "live alerts logged by the bot"
            res["candle_minutes"] = every or candle or engine.cfg.alert_interval_minutes
            try:
                import advisor
                res["advice"] = advisor.advise(cfg, books, res["opportunities"], res.get("tests"))
            except Exception as e:   # suggestions are extra: never lose the run over them
                res["advice"] = dict(ready=False, why=f"Suggestions failed: {type(e).__name__}: {str(e)[:200]}")
            res["code_version"] = code_version()
            try:   # the model trained on every signal of this run: the live bot uses it with PICK_ORDER=model
                m = (res.get("model") or {}).get("final")
                path = engine.model_path() if hasattr(engine, "model_path") else None
                if m and path and len(by_day) >= 10:
                    scorer.save(m, path, trained_on=f"{res['day_from']} to {res['day_to']}", saved=now_ist().isoformat(timespec="seconds"))
                    res["model"]["saved"] = True
                lm = (res.get("long_model") or {}).get("final")
                if lm and path:   # the long trade model (all remembered long signals), for LONG_MODEL_MIN
                    scorer.save(lm, path.replace("model.json", "model_long.json"),
                                trained_on=f"{res['day_from']} to {res['day_to']}", saved=now_ist().isoformat(timespec="seconds"))
                    res["long_model"]["saved"] = True
                sm = (res.get("short_model") or {}).get("final")
                if sm and path:   # the short trade model (all remembered short signals), for SHORT_MODEL_MIN
                    scorer.save(sm, path.replace("model.json", "model_short.json"),
                                trained_on=f"{res['day_from']} to {res['day_to']}", saved=now_ist().isoformat(timespec="seconds"))
                    res["short_model"]["saved"] = True
            except Exception as e:
                res.setdefault("model", {})["save_error"] = str(e)[:200]
            if long_test:
                res["long_test"] = True
                res["source"] += " · long side tested in the simulator only (it stays off for live trading)"
            _job_update(state="done", result=res, finished=now_ist().strftime("%H:%M:%S"))
        except Stopped:
            _job_update(state="error", error="Simulation stopped.")
        except Exception as e:
            _job_update(state="error", error=str(e)[:300])
        finally:
            for k in [k for k in _candles if len(by_day) > 1]:
                _candles.pop(k, None)
            if len(by_day) > 1:
                _ranges.clear()

    _save_job()
    threading.Thread(target=work, daemon=True, name="simulator").start()
    return dict(_job)


def stop_job():
    """Ask a running simulation to stop (it stops within about a second)."""
    if _job.get("state") == "running":
        _stop.set()
        _job.update(progress="Stopping…")
    return dict(_job)


def job_status(engine=None):
    """The current run. After a bot restart the last run comes back from disk: a finished report as it was, a run
    that was still going when the bot restarted as an error that says where it stopped."""
    global _job_file
    if engine is not None and _job_file is None:
        _job_file = _job_path(engine)
    if _job.get("state") == "idle" and _job_file and os.path.exists(_job_file):
        try:
            with open(_job_file) as fh:
                saved = json.load(fh)
        except Exception:
            saved = None
        if saved and saved.get("state") == "running":
            saved = dict(state="error", error=f"The last simulation was cut off at \"{saved.get('progress', '')}\" "
                         f"(saved {saved.get('saved_at', '')}) because the bot restarted or ran out of memory. "
                         "Press Run again; a shorter date range uses less memory.")
        if saved:
            with _job_lock:
                if _job.get("state") == "idle":
                    _job.clear(); _job.update(saved)
    return dict(_job)


# ---------- command line ----------
def _print(res):
    print(f"\nYOUR RULES: {res['taken']['count']} trades, net Rs{res['taken']['net']:+,.0f}")
    print(f"MISSED SIGNALS: {res['missed']['count']}, would have made Rs{res['missed']['net']:+,.0f} "
          f"(winners Rs{res['missed_winners']:+,.0f}, losers Rs{res['missed_losers']:+,.0f})")
    print(f"EVERY SIGNAL: {res['all']['count']} trades, net Rs{res['all']['net']:+,.0f}")
    print("\nMissed, by reason:")
    for r in res["reasons"]:
        print(f"  {r['reason']}: {r['count']} signals, {r['wins']} would have won, would-be net Rs{r['net']:+,.0f}")
    print("\nEvery signal:")
    for o in res["opportunities"]:
        net = "-" if o["net"] is None else f"{o['net']:+,.0f}"
        print(f"  {o['entry_time']} {'SHORT' if o['side'] == 'SELL' else 'LONG ':5} {o['symbol']:<12} "
              f"{'TAKEN ' if o['taken'] else 'MISSED'} {net:>8}  {o['reason']}")


def main():
    day = datetime.strptime(sys.argv[1], "%Y-%m-%d").date() if len(sys.argv) > 1 else now_ist().date()
    base = Config.from_env()
    db = sqlite3.connect(f"file:{base.db_path}?mode=ro", uri=True)
    alerts = parse_alerts(db.execute(
        "SELECT received_at, payload, COALESCE(book,'main') FROM alerts WHERE received_at LIKE ? ORDER BY id", (f"{day}%",)))
    if not alerts:
        print(f"No alerts logged on {day}.")
        return 1
    print(f"{day}: {sum(1 for a in alerts if a[1] == 'main')} short-scan alerts, {sum(1 for a in alerts if a[1] == 'long')} "
          f"long-scan alerts (Groww 1-minute prices; paper only, no orders)")
    rejects = {(sym, (t or "")[11:16]): (note or "rejected")[:120] for sym, t, note in db.execute(
        "SELECT symbol, entry_time, note FROM trades WHERE day = ? AND status = 'FAILED'", (str(day),))}
    res = simulate(base, alerts, GrowwBroker(base).client(), day, progress=print, rejects=rejects)
    _print(res)
    print("Note: prices are 1-minute candles, so fills and stop-losses are close to, not exactly, what live trading gets.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
