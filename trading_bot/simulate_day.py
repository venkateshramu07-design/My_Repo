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
import sqlite3
import sys
import threading
import time as _time
from collections import defaultdict
from datetime import datetime, time, timedelta

import dashboard
from broker import IST, GrowwBroker, PaperBroker, now_ist
from config import Config
from engine import Engine
from store import Store

_candles = {}           # (day, symbol) -> (fetched monotonic, {minute: (o, h, l, c)})
_candles_lock = threading.Lock()


class SimBroker(PaperBroker):
    """Paper broker that doesn't write to the bot's log."""

    def market_order(self, symbol, side, qty, ref):
        oid = f"SIM-{len(self.orders) + 1}"
        self.orders.append({"id": oid, "symbol": symbol, "side": side, "qty": qty})
        self.positions[symbol] = self.positions.get(symbol, 0) + (qty if side == "BUY" else -qty)
        return oid

    def stop_loss_order(self, symbol, side, qty, trigger, ref):
        oid = f"PAPER-SL-{len(self.stops) + 1}"
        self.stops[oid] = {"symbol": symbol, "side": side, "qty": qty, "trigger": trigger, "status": "OPEN"}
        return oid


class HistoryPrices:
    """Prices at the simulated time, from Groww 1-minute candles (fetched once per stock and cached)."""

    def __init__(self, client, day, clock, progress=None):
        self.g, self.day, self.clock, self.progress = client, day, clock, progress
        self.fetched = 0
        self.used = {}    # symbol -> candle size Groww returned (1, 5, 15 minutes, or 0 = none)
        d = datetime.strptime(day, "%Y-%m-%d").date()
        self._date = d
        self._from = (d - timedelta(days=6)).isoformat()   # a few days back, for yesterday's close

    def _load(self, sym):
        key = (self.day, sym)
        today_open = self.day == now_ist().date().isoformat() and now_ist().time() < time(15, 31)
        with _candles_lock:
            hit = _candles.get(key)
        if hit and not (today_open and _time.monotonic() - hit[0] > 300):
            return hit[1]
        rows = {}
        for attempt, interval in enumerate((1, 1, 5, 15)):   # 1-minute first; older days may only have 5/15-minute
            if rows:
                break
            self.used[sym] = interval
            try:
                r = self.g.get_historical_candle_data(
                    trading_symbol=sym, exchange=self.g.EXCHANGE_NSE, segment=self.g.SEGMENT_CASH,
                    start_time=f"{self._from} 09:15:00", end_time=f"{self.day} 15:30:00", interval_in_minutes=interval, timeout=15)
                for c in (r or {}).get("candles") or []:
                    ts = c[0]
                    if isinstance(ts, str):
                        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        t = t.astimezone(IST) if t.tzinfo else t.replace(tzinfo=IST)
                    else:
                        t = datetime.fromtimestamp(ts / 1000 if ts > 1e11 else ts, IST)
                    rows[t.replace(second=0, microsecond=0)] = (float(c[1]), float(c[2]), float(c[3]), float(c[4]),
                                                                float(c[5]) if len(c) > 5 and c[5] is not None else 0.0)
            except Exception:
                _time.sleep(1.5)
        if not rows:
            self.used[sym] = 0
        _time.sleep(0.15)  # stay well inside Groww's rate limits
        with _candles_lock:
            _candles[key] = (_time.monotonic(), rows)
        self.fetched += 1
        if self.progress:
            self.progress(f"Loaded Groww prices for {self.fetched} stock(s)… ({sym})")
        return rows

    def ltp(self, sym):
        rows = self._load(sym)
        if not rows:
            return None
        minute = self.clock[0].replace(second=0, microsecond=0)
        if minute in rows:
            return rows[minute][0]          # this minute's open
        earlier = [t for t in rows if t < minute]
        return rows[max(earlier)][3] if earlier else None

    def _prev_close(self, sym):
        rows = self._load(sym)
        before = [t for t in rows if t.date() < self._date]
        return rows[max(before)][3] if before else None

    def day_change_pct(self, sym):
        p, pc = self.ltp(sym), self._prev_close(sym)
        return (p / pc - 1) * 100 if p and pc else None

    def candles(self, sym, now):
        """Today's finished 15-minute candles up to the simulated time, built from 1-minute data."""
        rows = self._load(sym)
        out = {}
        for t in sorted(rows):
            if t.date() != self._date:
                continue
            start = t.replace(minute=t.minute - t.minute % 15)
            if start + timedelta(minutes=15) > now:
                break
            o, h, l, c, v = rows[t]
            if start not in out:
                out[start] = [start, o, h, l, c, v]
            else:
                k = out[start]
                k[2], k[3], k[4], k[5] = max(k[2], h), min(k[3], l), c, k[5] + v
        return [tuple(v) for v in out.values()]

    def index_day_change(self):
        return self.day_change_pct("NIFTY")

    def index_change(self, minutes, now):
        rows = self._load("NIFTY")
        at = lambda t: next((rows[k][3] for k in sorted(rows, reverse=True) if k <= t), None)
        a, b = at(now - timedelta(minutes=minutes)), at(now)
        return (b / a - 1) * 100 if a and b else None

    def avg_volume(self, sym, now):
        """Average 15-minute volume over the previous trading days loaded (up to 5)."""
        rows = self._load(sym)
        buckets = {}
        for t, r in rows.items():
            if t.date() < self._date:
                k = t.replace(minute=t.minute - t.minute % 15)
                buckets[k] = buckets.get(k, 0.0) + r[4]
        days = sorted({k.date() for k in buckets})[-5:]
        vals = [v for k, v in buckets.items() if k.date() in days]
        return sum(vals) / len(vals) if vals else None


def run_variant(cfg, alerts, prices, clock, day):
    store = Store(":memory:")
    eng = Engine(cfg, SimBroker(cfg, data=prices), store, clock=lambda: clock[0], quiet=True)
    t = datetime.combine(day, time(9, 15), tzinfo=IST)
    end = datetime.combine(day, time(15, 20), tzinfo=IST)
    i, decisions = 0, []
    while t <= end:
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
    ("daily loss limit", "Daily loss limit hit"),
    ("did not close in profit", "2nd trade only after a profit"),
    ("already took", "Daily trade limit used"),
    ("already open", "A trade was already open"),
    ("open trades reached", "A trade was already open"),
    ("trading disabled", "Trading switched off"),
    ("weekend", "Weekend"),
]


def miss_reason(decision, entry_at, cfg, symbol=None):
    """Why your rules didn't take a signal, from the bot's own decision on that alert."""
    text = (decision or "").lower()
    if symbol and "skipped (quality below" in text:
        part = text.split("skipped (quality below", 1)[1].split(";")[0]
        if f" {symbol.lower()} " in f" {part.replace(',', ' ').replace(':', ' ')} ":
            return "Quality score too low"
    if "outside entry window" in text:
        t = datetime.fromisoformat(entry_at).time()
        return (f"Before the trade window ({cfg.entry_start:%H:%M})" if t < cfg.entry_start
                else f"After the trade window ({cfg.entry_end:%H:%M})")
    for key, label in REASONS:
        if key in text:
            return label
    return "Not traded (no entry that alert)"


def _by_score(opps):
    """How every signal did, grouped by side and quality score (signals without a score are left out)."""
    g = defaultdict(list)
    for o in opps:
        if o.get("qscore") is not None:
            g[(o["side"], o["qscore"])].append(o)
    return [dict(side=k[0], score=k[1], taken=sum(1 for o in v if o["taken"]), **_sum(v),
                 avg=round(sum(o["net"] or 0 for o in v) / len(v), 2) if v else 0)
            for k, v in sorted(g.items(), key=lambda kv: (kv[0][0] != "SELL", kv[0][1]))]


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


def simulate(base, alerts, client, day, start=None, stop=None, progress=None):
    """Your rules vs every signal of the day: which signals you took, which you missed and why, and what the
    missed ones would have made. Returns a dict for the dashboard."""
    quiet = dict(dry_run=True, trading_enabled=True, telegram_bot_token="", telegram_chat_id="", db_path=":memory:",
                 max_prior_move_pct=0)
    current = dataclasses.replace(base, **quiet)
    # shadow: every signal all day, each traded on its own with the same entry and exit rules
    shadow = dataclasses.replace(base, **quiet, entry_start=time(9, 15), entry_end=time(15, 1), max_open_trades=999,
                                 max_trades_per_day=999, long_max_open=999, long_max_per_day=999,
                                 long_second_only_after_win=False, second_only_after_win=False, daily_loss_limit=0,
                                 min_quality_score=0, min_quality_score_long=0)   # every signal, weak ones included
    clock = [datetime.combine(day, time(9, 15), tzinfo=IST)]
    prices = HistoryPrices(client, day.isoformat(), clock, progress)
    if progress:
        progress("Replaying with your rules…")
    a = summarize(run_variant(current, alerts, prices, clock, day), base)
    if progress:
        progress("Replaying every signal of the day…")
    all_rows, _ = run_variant(shadow, alerts, prices, clock, day)
    taken = {(r["book"], r["symbol"], r["entry_at"]) for r in a["trades_list"]}
    decision_at = {(d["book"], d["at"]): d["result"] for d in a["decisions"]}
    opps = []
    for r in sorted(all_rows, key=lambda r: (r["entry_at"], r["symbol"])):
        took = (r["book"], r["symbol"], r["entry_at"]) in taken
        opps.append(dict(r, exit_reason=r["reason"], taken=took,
                         reason="" if took else miss_reason(decision_at.get((r["book"], r["entry_at"])), r["entry_at"], base,
                                                            r["symbol"])))
    # trades your rules took that the all-signals run didn't (rare: e.g. a re-entry) still count as taken
    opp_keys = {(o["book"], o["symbol"], o["entry_at"]) for o in opps}
    for r in a["trades_list"]:
        if (r["book"], r["symbol"], r["entry_at"]) not in opp_keys:
            opps.append(dict(r, exit_reason=r["reason"], taken=True, reason=""))
    opps.sort(key=lambda r: (r["entry_at"] or "", r["symbol"]))
    missed = [o for o in opps if not o["taken"]]
    by_reason = defaultdict(list)
    for o in missed:
        by_reason[o["reason"]].append(o)
    reasons = sorted(({"reason": k, **_sum(v)} for k, v in by_reason.items()), key=lambda x: x["net"])
    by_score = _by_score(opps)
    return dict(
        day=day.isoformat(),
        alerts=dict(short=sum(1 for x in alerts if x[1] == "main"), long=sum(1 for x in alerts if x[1] == "long")),
        rules=f"{base.entry_start:%H:%M}–{base.entry_end:%H:%M}",
        current=dict(label="Your rules", **a),
        taken=_sum([o for o in opps if o["taken"]]), missed=_sum(missed), all=_sum(opps),
        missed_winners=round(sum(o["net"] for o in missed if (o["net"] or 0) > 0), 2),
        missed_losers=round(sum(o["net"] for o in missed if (o["net"] or 0) <= 0 and o["net"] is not None), 2),
        reasons=reasons, opportunities=opps, by_score=by_score,
        curves=dict(taken=a["curve"], missed=_curve(missed), all=_curve(opps)),
        margin_per_trade=base.margin_per_trade,
        price_data={k: sum(1 for v in prices.used.values() if v == k) for k in (1, 5, 15, 0)},
    )


def parse_alerts(rows):
    out = []
    for when, payload, book in rows:
        try:
            out.append((datetime.fromisoformat(when), book or "main", json.loads(payload)))
        except (ValueError, TypeError):
            pass
    return out


# ---------- several days ----------
MAX_RANGE_DAYS = 31


def _add(a, b):
    out = dict(count=a["count"] + b["count"], wins=a["wins"] + b["wins"], losses=a["losses"] + b["losses"],
               net=round(a["net"] + b["net"], 2))
    done = out["wins"] + out["losses"]
    out["win_rate"] = round(out["wins"] / done * 100) if done else None
    return out


def simulate_range(base, alerts_by_day, client, progress=None):
    """simulate() for each day with logged alerts, plus totals across the days. alerts_by_day: {date: [alerts]}."""
    days = sorted(alerts_by_day)
    per = []
    for n, d in enumerate(days, 1):
        say = (lambda msg, n=n, d=d: progress(f"Day {n} of {len(days)} ({d:%d %b}): {msg}")) if progress else None
        per.append(simulate(base, alerts_by_day[d], client, d, progress=say))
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
        opportunities=opps, decisions=decisions, by_score=_by_score(opps),
        curves=single["curves"] if single else None,   # intraday curves only for a single day
        price_data={k: sum(r.get("price_data", {}).get(k, 0) for r in per) for k in (1, 5, 15, 0)},
    )


# ---------- dashboard jobs (one simulation at a time, in the background) ----------
_job = {"state": "idle"}
_job_lock = threading.Lock()


def parse_chartink_export(text, book):
    """A Chartink backtest export (Date, Symbol, ...) as alerts: {date: [(alert time, book, payload)]}.
    Chartink labels each 15-minute candle by its start; the alert for it arrives when it closes (+15 min)."""
    import csv as _csv
    import io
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
    for t, syms in slots.items():
        when = (t + timedelta(minutes=15, seconds=9)).replace(tzinfo=IST)
        out[when.date()].append((when, book, {"stocks": ",".join(syms), "trigger_prices": "",
                                              "scan_name": "Chartink export (long)" if book == "long" else "Chartink export"}))
    return out


def start_job(engine, store, day_from, day_to=None, uploads=None):
    """uploads: {"main": csv_text, "long": csv_text} to replay Chartink exports instead of the logged live alerts."""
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
        by_day = {}
        if uploads:
            merged = defaultdict(list)
            for book, text in uploads.items():
                if text and book in engine.books:
                    for day, alerts in parse_chartink_export(text, book).items():
                        merged[day] += alerts
            for day, alerts in merged.items():
                if day_from <= day <= day_to and day.weekday() < 5:
                    by_day[day] = sorted(alerts, key=lambda a: (a[0], a[1]))
        else:
            for d in store.alert_days():
                day = datetime.strptime(d, "%Y-%m-%d").date()
                if day_from <= day <= day_to:
                    a = parse_alerts(store.alerts_on(d))
                    if a:
                        by_day[day] = a
        if not by_day:
            _job.clear()
            where = "in the uploaded files" if uploads else "logged by the bot"
            _job.update(state="error", error=f"No Chartink alerts {where} between {day_from} and {day_to}.")
            return dict(_job)
        if len(by_day) > MAX_RANGE_DAYS:
            _job.clear()
            _job.update(state="error", error=f"That's {len(by_day)} trading days; pick {MAX_RANGE_DAYS} or fewer.")
            return dict(_job)
        _job.clear()
        _job.update(state="running", progress="Starting…",
                    params=dict(day_from=day_from.isoformat(), day_to=day_to.isoformat(),
                                source="Chartink export" if uploads else "live alerts"))

    def work():
        try:
            res = simulate_range(engine.cfg, by_day, g.client(), progress=lambda msg: _job.update(progress=msg))
            res["source"] = "Chartink export (uploaded)" if uploads else "live alerts logged by the bot"
            _job.update(state="done", result=res, finished=now_ist().strftime("%H:%M:%S"))
        except Exception as e:
            _job.update(state="error", error=str(e)[:300])

    threading.Thread(target=work, daemon=True).start()
    return dict(_job)


def job_status():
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
    res = simulate(base, alerts, GrowwBroker(base).client(), day, progress=print)
    _print(res)
    print("Note: prices are 1-minute candles, so fills and stop-losses are close to, not exactly, what live trading gets.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
