"""Trading rules.

* A Chartink alert containing a stock = signal is TRUE for that stock.
* Enter (up to MAX_OPEN_TRADES at the same time, at most MAX_TRADES_PER_DAY a day) when a signal arrives
  between ENTRY_START and ENTRY_END. With FRESH_SIGNAL_ONLY, only a stock that was not
  in the previous alert from the same scan (one candle earlier) can be entered.
* Skip a stock that has already moved more than MAX_PRIOR_MOVE_PCT in the trade's direction
  since yesterday's close (for a short: already fallen more than 3%); wait for the next one.
* Stay in while Chartink keeps sending the same stock.
* Exit as soon as an alert from the same scan arrives WITHOUT the stock, or no alert has
  included it for SIGNAL_TIMEOUT_MINUTES (SIGNAL_TIMEOUT_MINUTES=off: no timeout exit).
* At SQUARE_OFF_TIME, exit no matter what.
* Emergency stop-loss: right after entry, a stop-loss order sits at STOP_LOSS_PCT against
  the entry price. It is cancelled before any normal exit, so shares are never bought back twice.

Two independent "books" share these rules:
* main: the original scan (SIDE, MAX_OPEN_TRADES, MAX_TRADES_PER_DAY), entering on the first
  fresh alert. Alerts arrive at /webhook/<secret>.
* long (LONG_ENABLED): a second scan that BUYS. It enters only once a fresh stock has stayed in
  LONG_CONFIRM_ALERTS alerts in a row (3 = 30 minutes), at most LONG_MAX_OPEN open and
  LONG_MAX_PER_DAY a day; with LONG_SECOND_ONLY_AFTER_WIN a further long needs the previous long
  of the day to have closed in profit. Alerts arrive at /webhook-long/<secret>.
Each book only looks at its own alerts and its own trades.
"""
from dataclasses import dataclass
import json
import logging
import math
import threading
import time
import uuid
from datetime import datetime, timedelta

import requests

from broker import DEAD, FILLED, now_ist

log = logging.getLogger("engine")


@dataclass
class Book:
    name: str
    side: str
    max_open: int
    max_per_day: int
    confirm: int = 1
    second_only_after_win: bool = False
    stop_after_loss: bool = False   # after `initial` trades: one more at a time, none once a trade lost today
    initial: int = 1
    start: object = None   # entry window of this side (None = the shared ENTRY_START / ENTRY_END)
    end: object = None


class Engine:
    def __init__(self, cfg, broker, store, clock=None, quiet=False):
        """clock: optional function returning the current time (used by the simulator).
        quiet: no messages and no INFO logging (used by the simulator, so it never mixes with the real bot)."""
        self._clock = clock
        self.quiet = quiet
        self.log = logging.getLogger("engine.sim") if quiet else log
        if quiet:
            self.log.setLevel(logging.ERROR)
        self.cfg = cfg
        self.broker = broker
        self.store = store
        self.lock = threading.RLock()  # alerts and the timer never act at the same moment
        self._warned_exit_fail = set()
        self._warned_stop_fail = set()
        self._pending_exit = {}  # trade id -> reason, for exits that failed and must be retried
        self._exit_orders = {}   # trade id -> exit order id sent to Groww but not yet confirmed filled
        self._last_stop_try = {}  # trade id -> monotonic seconds of the last attempt to place a stop-loss
        self._groww_warned = False
        self._loss_hit = None  # (day, P&L) once today's loss limit was hit
        self._day_won = None   # (day, P&L) once today's day profit target was reached
        self._last_pos_check = {}   # trade id -> monotonic seconds of the last Groww position check
        self._last_stop_check = {}  # trade id -> monotonic seconds of the last stop-loss check
        if hasattr(broker, "restore"):  # paper mode: rebuild pretend orders after a restart
            broker.restore(store.active_trades())
        self.books = {"main": Book("main", cfg.side, cfg.max_open_trades, cfg.max_trades_per_day,
                                   getattr(cfg, "confirm_alerts", 1),
                                   second_only_after_win=getattr(cfg, "second_only_after_win", False),
                                   stop_after_loss=getattr(cfg, "stop_after_loss", False),
                                   initial=getattr(cfg, "initial_trades", 2),
                                   start=cfg.entry_start, end=cfg.entry_end)}
        if getattr(cfg, "p2_enabled", False):   # second short scan: same rules, picked after scan 1
            m = self.books["main"]
            self.books["p2"] = Book("p2", "SELL", m.max_open, m.max_per_day, m.confirm,
                                    second_only_after_win=m.second_only_after_win, stop_after_loss=m.stop_after_loss,
                                    initial=m.initial, start=m.start, end=m.end)
        if cfg.long_enabled:
            self.books["long"] = Book("long", "BUY", cfg.long_max_open, cfg.long_max_per_day,
                                      cfg.long_confirm_alerts, cfg.long_second_only_after_win,
                                      stop_after_loss=getattr(cfg, "long_stop_after_loss", False),
                                      initial=getattr(cfg, "long_initial_trades", 1),
                                      start=getattr(cfg, "long_entry_start", None) or cfg.entry_start,
                                      end=getattr(cfg, "long_entry_end", None) or cfg.entry_end)

    def last_alert_price(self, book, symbol, before=None):
        """The most recent Chartink trigger price of a stock in this book's alerts (optionally before a time)."""
        for a in self.store.recent_alerts(200):
            if a["book"] != book or (before and a["received_at"] > before):
                continue
            try:
                for sym, px in self.parse_alert(json.loads(a["payload"])):
                    if sym == symbol and px:
                        return px
            except (ValueError, AttributeError):
                pass
        return None

    def now(self):
        return self._clock() if self._clock else now_ist()

    @staticmethod
    def problem_level(text):
        """'critical' / 'warning' for messages about something going wrong, None for normal trade news."""
        t = text.upper()
        if t.startswith(("URGENT", "PANIC", "ENTRY FAILED")) or "COULD NOT" in t or "NOT ANSWERING" in t:
            return "critical"
        if t.startswith(("WARNING", "SKIPPED", "DAILY LOSS")) or "REJECTED" in t or "FAILED" in t:
            return "warning"
        return None

    def notify(self, text):
        if self.quiet:
            return
        log.info(text)
        level = self.problem_level(text)
        if level:
            try:
                self.store.add_event(self.now().isoformat(timespec="seconds"), level, text)
            except Exception as e:
                self.log.warning("Could not record alert: %s", e)
        if self.cfg.telegram_bot_token and self.cfg.telegram_chat_id:
            try:
                requests.post(
                    f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/sendMessage",
                    json={"chat_id": self.cfg.telegram_chat_id, "text": text},
                    timeout=5,
                )
            except requests.RequestException as e:
                self.log.warning("Telegram failed: %s", e)

    @staticmethod
    def parse_alert(payload):
        """Chartink sends comma-separated 'stocks' and 'trigger_prices'. Returns [(symbol, price)]."""
        stocks = [s.strip().upper() for s in str(payload.get("stocks", "")).split(",") if s.strip()]
        prices = [p.strip() for p in str(payload.get("trigger_prices", "")).split(",")]
        out = []
        for i, sym in enumerate(stocks):
            try:
                price = float(prices[i])
            except (IndexError, ValueError):
                price = None
            out.append((sym, price))
        return out

    def earlier_alerts(self, alert_id, book, scan, now, count):
        """Stocks in this book's alerts 1, 2 ... `count` alerts (ALERT_INTERVAL_MINUTES apart) before now.

        Chartink sends nothing when a scan run finds no stocks, so a candle with no alert
        counts as an empty set."""
        out = [set() for _ in range(count)]
        if alert_id is None:
            return out
        interval = getattr(self.cfg, "alert_interval_minutes", 15) or 15
        step = timedelta(minutes=interval)
        tolerance = timedelta(minutes=interval) * 0.47  # alerts can arrive a little early or late
        for received_at, raw in self.store.alerts_before(alert_id, book, limit=40):
            try:
                when = datetime.fromisoformat(received_at)
                old = json.loads(raw)
            except ValueError:
                continue
            start = getattr(self.cfg, "decision_start", None)
            if start and when.time() < start:
                break  # alerts before DECISION_START don't count (older ones even less)
            old_scan = str(old.get("scan_name") or old.get("alert_name") or "")
            if scan and old_scan and old_scan != scan:
                continue
            k = round((now - when) / step)          # how many alerts ago
            if k < 1 or abs((now - when) - k * step) > tolerance:
                continue
            if k > count:
                break
            if not out[k - 1]:
                out[k - 1] = {s for s, _ in self.parse_alert(old)}
        return out

    def previous_symbols(self, alert_id, scan, now, book="main"):
        """Stocks in the previous alert (one candle earlier) of the same book and scan."""
        return self.earlier_alerts(alert_id, book, scan, now, 1)[0]

    # ---------- alerts ----------
    def handle_alert(self, payload, alert_id=None, book="main"):
        now = self.now()
        scan = str(payload.get("scan_name") or payload.get("alert_name") or "")
        signals = self.parse_alert(payload)
        symbols = [s for s, _ in signals]
        B = self.books.get(book)
        if B is None:
            return f"ignored: {book} book is not enabled"

        with self.lock:
            results = []
            open_trades = self.store.active_trades(book)
            mine = [t for t in open_trades if not t["scan_name"] or not scan or t["scan_name"] == scan]
            if open_trades and not mine:
                return f"ignored: alert from another scan ({scan})"

            # 1) Manage the open trades: hold while the stock is still in the alert, else exit.
            need = max(1, getattr(self.cfg, "exit_after_missed", 1))
            for trade in mine:
                if not getattr(self.cfg, "exit_on_signal", True):
                    results.append(f"holding {trade['symbol']}: until target, stop-loss or square-off")
                    continue
                if trade["symbol"] in symbols:
                    self.store.update_trade(trade["id"], last_signal_at=now.isoformat(timespec="seconds"), missed=0)
                    results.append(f"holding {trade['symbol']}: signal still true")
                    continue
                missed = (trade.get("missed") or 0) + 1
                if missed < need:
                    self.store.update_trade(trade["id"], missed=missed)
                    results.append(f"holding {trade['symbol']}: missing from {missed} alert(s), exits after {need}")
                elif self.exit(trade, "signal no longer true" if need == 1 else f"missing from {need} alerts",
                               dict(signals)):
                    results.append(f"exited {trade['symbol']}")
                else:
                    results.append(f"exit of {trade['symbol']} failed")

            # 2) New entries, up to MAX_OPEN_TRADES at the same time and MAX_TRADES_PER_DAY a day.
            def done(msg=None):
                if msg:
                    results.append(msg)
                return "; ".join(results) if results else "nothing to do"

            full = self._open_full(B)
            if full:
                missed = self._fresh_now(signals, alert_id, book, scan, now, B)
                note = f"no entry: {full}"
                return done(note + (f", so fresh signal {', '.join(missed)} was skipped" if missed else ""))
            reason = self._entry_blocked(now, B)
            if reason:
                return done(f"no entry: {reason}")
            if not signals:
                return done("no stocks in alert")
            held = {t["symbol"] for t in self.store.active_trades()}
            candidates = [(s, p) for s, p in signals if s not in held]
            if self.cfg.fresh_signal_only or B.confirm > 1:
                # the stock must be in the last `confirm` alerts in a row and NOT in the one before
                hist = self.earlier_alerts(alert_id, book, scan, now, B.confirm)
                candidates = [(s, p) for s, p in candidates
                              if all(s in hist[k] for k in range(B.confirm - 1))
                              and (s not in hist[B.confirm - 1] or not self.cfg.fresh_signal_only)]
                if not candidates:
                    if B.confirm > 1:
                        return done(f"no entry: no stock has been a fresh signal for {B.confirm} alerts in a row yet")
                    return done("no entry: no fresh signal (all stocks were already in the previous alert)")
            if getattr(self.cfg, "profit_target_pct", 0):
                hit = {t["symbol"] for t in self.store.trades_on(now.date().isoformat())
                       if t["status"] == "CLOSED" and "profit target" in (t.get("exit_reason") or "")}
                again = [s for s, _ in candidates if s in hit]
                if again:
                    results.append(f"skipped {', '.join(again)}: took its profit target earlier today")
                    candidates = [(s, p) for s, p in candidates if s not in hit]
                    if not candidates:
                        return done("no entry: every signal is a stock that hit its profit target earlier today")
            manual = {t["symbol"] for t in self.store.trades_on(now.date().isoformat())
                      if t["status"] == "CLOSED" and t.get("exit_reason") in ("closed in Groww app", "panic button")}
            again = [s for s, _ in candidates if s in manual]
            if again:   # you closed it yourself today: the bot won't open it again
                results.append(f"skipped {', '.join(again)}: you closed it yourself earlier today")
                candidates = [(s, p) for s, p in candidates if s not in manual]
                if not candidates:
                    return done("no entry: every signal is a stock you closed yourself earlier today")
            if getattr(self.cfg, "no_reentry_after_loss", False):
                lost = {t["symbol"] for t in self.store.trades_on(now.date().isoformat())
                        if t["status"] == "CLOSED" and not self._won(t)}
                again = [s for s, _ in candidates if s in lost]
                if again:
                    results.append(f"skipped {', '.join(again)}: lost earlier today")
                    candidates = [(s, p) for s, p in candidates if s not in lost]
                    if not candidates:
                        return done("no entry: every signal is a stock that lost earlier today")
            if B.name == "long" and getattr(self.cfg, "long_pick_by_volume", False) and len(candidates) > 1:
                surge = {s: self.volume_surge(s, now) for s, _ in candidates}
                candidates = sorted(candidates, key=lambda c: -(surge[c[0]] or 0))  # biggest first (stable)
                results.append("picked by volume surge: " + ", ".join(
                    f"{s} {surge[s]:.1f}x" if surge[s] is not None else f"{s} ?" for s, _ in candidates))
            calm = None
            if B.side == "SELL":
                floor = getattr(self.cfg, "short_min_nifty_range", 0)
                calm = self.nifty_range() if floor or getattr(self.cfg, "stretch_scores", True) else None
                if floor and calm is None:
                    self.log.warning("No Nifty daily range (calm-market gate): shorting anyway")
                if floor and calm is not None and calm < floor:
                    return done(f"no entry: calm market (Nifty's 10-day average daily range {calm:.2f}% is below "
                                f"{floor:g}%), no shorts today")
            skipped = []
            entered = 0
            for n, (symbol, price) in enumerate(candidates):  # first eligible stocks, in order
                rest = [s for s, _ in candidates[n:]]
                full = self._open_full(B, during=True)
                if full:
                    results.append(f"skipped {', '.join(rest)}: {full}")
                    break
                if self._entry_blocked(now, B):  # daily limit reached after an entry
                    results.append(f"skipped {', '.join(rest)}: {self._entry_blocked(now, B)}")
                    break
                most = getattr(self.cfg, "short_max_stretch" if B.side == "SELL" else "long_max_stretch", 0)
                st = self.stretch(symbol, B.side, price) if most or getattr(self.cfg, "stretch_scores", True) else None
                run5 = self.run5(symbol) if B.side == "BUY" else None
                run_limit = getattr(self.cfg, "long_max_run_5d", 0) if B.side == "BUY" else 0
                if run_limit and run5 is not None and run5 >= run_limit:
                    skipped.append(f"{symbol} (already up {run5:.1f}% in 5 days, limit {run_limit:g}%)")
                    continue
                candle = self.signal_candle(symbol, now) if B.side == "BUY" else None
                if B.side == "BUY" and getattr(self.cfg, "long_skip_red_candle", False) and candle is not None and candle < 0:
                    skipped.append(f"{symbol} (red signal candle {candle:+.2f}%)")
                    continue
                if most and st is None:
                    self.log.warning("No stretch for %s (no daily range): trading it anyway", symbol)
                reason = self._already_moved(symbol, B.side, st)
                if reason:
                    skipped.append(f"{symbol} ({reason})")
                    continue
                results.append(self.enter(symbol, price, scan, now, B, stretch=st, nifty_range=calm, run5=run5,
                                           signal_candle=candle))
                entered += 1
            if skipped:
                results.append(("no entry: " if not entered else "") + "skipped " + ", ".join(skipped))
            return done()

    def signal_candle(self, symbol, now):
        """% move (close vs open) of the 15-minute candle that just closed, i.e. the one that triggered this alert.
        None if Groww doesn't have it yet."""
        b = self.broker
        if not hasattr(b, "candles"):
            return None
        try:
            start = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0) - timedelta(minutes=15)
            c = next((c for c in (b.candles(symbol, now) or []) if c[0] == start), None)
            return (c[4] / c[1] - 1) * 100 if c and c[1] else None
        except Exception as e:
            self.log.warning("Signal candle unavailable for %s: %s", symbol, e)
            return None

    def volume_surge(self, symbol, now):
        """Volume of the 15-minute candle that just closed, as a multiple of its normal volume at that time of day
        (previous 5 days). None if Groww data isn't available."""
        b = self.broker
        if not (hasattr(b, "candles") and hasattr(b, "slot_volume")):
            return None
        try:
            start = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0) - timedelta(minutes=15)
            sig = next((c for c in (b.candles(symbol, now) or []) if c[0] == start and len(c) > 5), None)
            normal = b.slot_volume(symbol, start, now)
            return sig[5] / normal if sig and normal else None
        except Exception as e:
            self.log.warning("Volume check failed for %s: %s", symbol, e)
            return None

    def _fresh_now(self, signals, alert_id, book, scan, now, B):
        """Stocks in this alert that would qualify for entry by the signal rules (only used to explain a skip)."""
        try:
            held = {t["symbol"] for t in self.store.active_trades()}
            cands = [s for s, _ in signals if s not in held]
            if self.cfg.fresh_signal_only or B.confirm > 1:
                hist = self.earlier_alerts(alert_id, book, scan, now, B.confirm)
                cands = [s for s in cands if all(s in hist[k] for k in range(B.confirm - 1))
                         and (s not in hist[B.confirm - 1] or not self.cfg.fresh_signal_only)]
            return cands
        except Exception:
            return []

    def _open_full(self, B, during=False):
        """Why no more trades can be open now (this side's MAX_OPEN, or TOTAL_MAX_OPEN for long + short), or None.
        during: worded for slots that filled up during this alert."""
        mine = len(self.store.active_trades(B.name))
        if mine >= B.max_open:
            return f"max {B.max_open} open trades reached" if during else f"{mine} trade(s) already open (max {B.max_open})"
        total = getattr(self.cfg, "total_max_open", 0)
        if total and len(self.store.active_trades()) >= total:
            return (f"max {total} open trades reached, long + short" if during
                    else f"{len(self.store.active_trades())} trade(s) already open, long + short (max {total})")
        return None

    def _entry_blocked(self, now, B=None):
        B = B or self.books["main"]
        if not self.cfg.trading_enabled:
            return "trading disabled"
        if self.halted():
            return "stopped by the panic button (press Resume on the dashboard)"
        if now.weekday() >= 5:
            return "weekend"
        start, end = B.start or self.cfg.entry_start, B.end or self.cfg.entry_end
        if not (start <= now.time() < end):
            word = "long " if B.name == "long" else ""
            return f"outside {word}entry window {start:%H:%M}-{end:%H:%M}"
        day = now.date().isoformat()
        hit = self._loss_limit_hit(now)
        if hit is not None:
            return f"daily loss limit hit (today ₹{hit:,.0f}, limit −₹{self.cfg.daily_loss_limit:,.0f})"
        won = self._day_target_hit(now)
        if won is not None:
            return f"day profit target reached (today ₹{won:,.0f}, target ₹{self.cfg.day_profit_target:,.0f})"
        taken = self.store.count_trades(day, B.name)
        if taken >= B.max_per_day:
            return f"already took {B.max_per_day} trade(s) today"
        total = getattr(self.cfg, "total_max_per_day", 0)
        if total and self.store.count_trades(day) >= total:
            return f"already took {total} trade(s) today, long + short"
        if getattr(self.cfg, "total_stop_after_loss", False):
            closed = [t for t in self.store.trades_on(day) if t["status"] == "CLOSED"]
            allowed = getattr(self.cfg, "total_losses_allowed", 1) or 1
            lost = sum(1 for t in closed if not self._won(t))
            if lost >= allowed:
                return ("a trade lost today: no more trades (long + short)" if allowed == 1
                        else f"{lost} trades lost today: no more trades (long + short)")
            first = self.cfg.total_initial_trades
            if first and self.store.count_trades(day) >= first and self.store.active_trades():
                return f"first {first} trades taken: the next one waits until the open trade closes in profit (long + short)"
        if B.stop_after_loss:
            word = "long" if B.name == "long" else "short"
            closed = [t for t in self.store.trades_on(day) if (t.get("book") or "main") == B.name and t["status"] == "CLOSED"]
            if any(not self._won(t) for t in closed):
                return f"a {word} trade lost today: no more {word}s"
            if taken >= B.initial and self.store.active_trades(B.name):
                return f"first {B.initial} {word}(s) taken: the next one waits until the open {word} closes in profit"
        if taken and B.second_only_after_win:
            last = self.store.last_closed(day, B.name)
            if not last or not self._won(last):
                return f"previous {'long' if B.name == 'long' else 'short'} trade today did not close in profit"
        return None

    @staticmethod
    def _won(trade):
        if not trade.get("exit_price") or not trade.get("entry_price"):
            return False
        sign = -1 if trade["side"] == "SELL" else 1
        return sign * (trade["exit_price"] - trade["entry_price"]) > 0

    def stretch(self, symbol, side=None, price=None):
        """How far the stock already moved our way today (yesterday's close to the entry price), in units of its
        normal daily range (average high-low of the last 14 days): 0.5 = half a normal day's range. None without data."""
        side = side or self.cfg.side
        try:
            d = self.broker.daily_stats(symbol, self.now().date()) if hasattr(self.broker, "daily_stats") else None
            price = self.broker.ltp(symbol) or price
        except Exception as e:
            self.log.warning("Stretch unavailable for %s: %s", symbol, e)
            return None
        if not d or not d.get("range") or not d.get("prev_close") or not price:
            return None
        change = (price / d["prev_close"] - 1) * 100
        return round((-change if side == "SELL" else change) / d["range"], 2)

    def run5(self, symbol):
        """The stock's % change over the last 5 trading days (to yesterday's close), or None without daily candles."""
        try:
            d = self.broker.daily_stats(symbol, self.now().date()) if hasattr(self.broker, "daily_stats") else None
        except Exception as e:
            self.log.warning("5-day change unavailable for %s: %s", symbol, e)
            return None
        return d.get("run5") if d else None

    def nifty_now(self):
        """(Nifty's % change today, Nifty's % move since today's open) at this moment, for the record; None when
        unknown. Only recorded, never used to decide."""
        out = []
        for f in ("index_day_change", "index_since_open"):
            try:
                v = getattr(self.broker, f)() if hasattr(self.broker, f) else None
            except Exception as e:
                self.log.warning("Nifty %s unavailable: %s", f, e)
                v = None
            out.append(round(v, 2) if v is not None else None)
        return tuple(out)

    def nifty_range(self):
        """Nifty 50's average daily range (high - low) / close in % over the 10 trading days before today: a calm
        market reads below about 1%. None without data."""
        try:
            d = self.broker.daily_stats("NIFTY", self.now().date(), 10) if hasattr(self.broker, "daily_stats") else None
        except Exception as e:
            self.log.warning("Nifty daily range unavailable: %s", e)
            return None
        return round(d["range"], 2) if d and d.get("range") else None

    def _already_moved(self, symbol, side=None, stretch=None):
        """Reason to skip if the stock already moved too far our way today, else None."""
        side = side or self.cfg.side
        limit = self.cfg.max_prior_move_pct
        if limit:
            try:
                change = self.broker.day_change_pct(symbol)
            except Exception as e:
                change = None
                self.log.warning("Day change unavailable for %s: %s", symbol, e)
            if change is None:
                self.log.warning("Can't check the %g%% rule for %s (no previous close); trading it anyway", limit, symbol)
            else:
                moved = -change if side == "SELL" else change
                if moved > limit:
                    word = "fallen" if side == "SELL" else "risen"
                    return f"already {word} {abs(change):.1f}% today"
        most = getattr(self.cfg, "short_max_stretch" if side == "SELL" else "long_max_stretch", 0)
        if most and stretch is not None and stretch > most:
            return f"stretched {stretch:.2f}x its normal daily range, limit {most:g}x"
        return None

    def quantity(self, price):
        """Fixed margin per trade: qty = margin x leverage / price, rounded down."""
        return math.floor(self.cfg.margin_per_trade * self.cfg.leverage / price)

    def paper_free_margin(self):
        """Paper mode with PAPER_CAPITAL: that capital minus the margin the open paper trades hold, like Groww's
        free intraday margin. None (no limit) when PAPER_CAPITAL isn't set."""
        cap = getattr(self.cfg, "paper_capital", 0) or 0
        if cap <= 0:
            return None
        used = sum((t.get("entry_price") or 0) * (t.get("qty") or 0) / self.cfg.leverage
                   for t in self.store.active_trades())
        return cap - used

    def sizing(self, symbol, side, price):
        """(qty, margin per share, how). With MARGIN_FROM_GROWW, Groww's margin calculator says what one share
        of this stock really needs intraday (its own leverage); otherwise, or if Groww can't say, LEVERAGE is used."""
        if getattr(self.cfg, "margin_from_groww", False):
            guess = max(1, self.quantity(price))
            try:
                per_share = self.broker.margin_per_share(symbol, side, price, guess)
            except Exception as e:
                self.log.warning("Groww margin check failed for %s (%s); using leverage %g", symbol, e, self.cfg.leverage)
                per_share = None
            if per_share and per_share > 0:
                return (math.floor(self.cfg.margin_per_trade / per_share), per_share,
                        f"Groww leverage {price / per_share:.1f}x")
            return (self.quantity(price), price / self.cfg.leverage,
                    f"Groww margin unavailable, used {self.cfg.leverage:g}x")
        return self.quantity(price), price / self.cfg.leverage, f"{self.cfg.leverage:g}x"

    @staticmethod
    def tick_size(price):
        """A step that is valid on NSE for this price (multiples of the exchange tick)."""
        return 0.1 if price < 5000 else 0.5 if price < 10000 else 1.0 if price < 20000 else 5.0

    def breakeven_price(self, entry, side):
        """The moved stop: entry + BREAKEVEN_LOCK_PCT in the trade's favour, rounded to a valid tick (so it locks at
        least that much)."""
        step = self.tick_size(entry)
        lock = getattr(self.cfg, "breakeven_lock_pct", 0) / 100
        if side == "SELL":  # short: stop below entry
            return round(math.floor(round(entry * (1 - lock) / step, 6)) * step, 2)
        return round(math.ceil(round(entry * (1 + lock) / step, 6)) * step, 2)

    def stop_price(self, entry, side):
        step = self.tick_size(entry)
        if side == "SELL":  # short: stop above entry, rounded up
            return round(math.ceil(round(entry * (1 + self.cfg.stop_loss_pct / 100) / step, 6)) * step, 2)
        return round(math.floor(round(entry * (1 - self.cfg.stop_loss_pct / 100) / step, 6)) * step, 2)

    SL_LIMIT_PCT = 2.0   # stop-limit price this far beyond the trigger (NSE allows at most 3%)

    def stop_limit(self, trigger, exit_side):
        """Limit price of the stop-loss order: SL_LIMIT_PCT beyond the trigger, rounded towards the trigger."""
        step = self.tick_size(trigger)
        pct = self.SL_LIMIT_PCT / 100
        if exit_side == "BUY":   # short's stop: buy back at up to trigger + 2%
            return round(math.floor(round(trigger * (1 + pct) / step, 6)) * step, 2)
        return round(math.ceil(round(trigger * (1 - pct) / step, 6)) * step, 2)

    def place_stop(self, trade):
        """Place the emergency stop-loss for an open trade. Returns True if it is in place."""
        if not self.cfg.stop_loss_pct or trade.get("sl_order_id"):
            return True
        exit_side = "BUY" if trade["side"] == "SELL" else "SELL"
        trigger = (self.breakeven_price if trade.get("be_moved") else self.stop_price)(trade["entry_price"], trade["side"])
        try:
            oid = self.broker.stop_loss_order(trade["symbol"], exit_side, trade["qty"], trigger, uuid.uuid4().hex[:12],
                                              limit=self.stop_limit(trigger, exit_side))
        except Exception as e:
            self.log.exception("Stop-loss order failed for %s", trade["symbol"])
            if trade["id"] not in self._warned_stop_fail:
                self._warned_stop_fail.add(trade["id"])
                self.notify(f"WARNING: stop-loss order for {trade['symbol']} failed ({e}). Retrying; "
                            f"the signal exit still works.")
            return False
        self.store.update_trade(trade["id"], sl_order_id=oid, sl_price=trigger)
        trade.update(sl_order_id=oid, sl_price=trigger)
        return True

    def enter(self, symbol, alert_price, scan, now, B=None, note=None, stretch=None, nifty_range=None, run5=None,
              signal_candle=None):
        B = B or self.books["main"]
        side = B.side
        try:
            price = self.broker.ltp(symbol) or alert_price
        except Exception as e:
            self.log.warning("Live price failed for %s (%s); using Chartink price", symbol, e)
            price = alert_price
        if not price:
            return f"no entry: no price for {symbol}"
        qty, per_share, how = self.sizing(symbol, side, price)
        if qty < 1:
            return f"no entry: margin too small for 1 share of {symbol} @ {price} ({how})"
        need = per_share * qty
        try:
            free = (self.paper_free_margin() if self.cfg.dry_run and getattr(self.cfg, "paper_capital", 0)
                    else self.broker.available_margin())
        except Exception as e:  # can't read it: let Groww decide
            self.log.warning("Margin check failed (%s); placing the order anyway", e)
            free = None
        if free is not None and free < need:
            where = "your paper account" if self.cfg.dry_run and getattr(self.cfg, "paper_capital", 0) else "Groww"
            self.notify(f"SKIPPED {symbol}: not enough margin in {where} (needs ~₹{need:,.0f}, free ₹{free:,.0f})")
            return f"no entry: not enough margin for {symbol} (needs ~₹{need:,.0f}, free ₹{free:,.0f})"
        order_id = None
        try:
            order_id = self.broker.market_order(symbol, side, qty, uuid.uuid4().hex[:12])
            filled, avg = self.broker.wait_for_fill(order_id)
            filled = filled or qty   # Groww didn't say how many: the whole order
        except Exception as e:
            late = self._late_entry(symbol, side, order_id, qty)
            if late:   # Groww answered slowly but the order DID fill: track it like any trade (with a stop-loss)
                filled, avg = late
                self.notify(f"WARNING: Groww was slow to confirm the {symbol} entry ({e}); the order filled "
                            f"(x{filled}), so the bot is managing it with a stop-loss.")
            else:
                return self._entry_failed(symbol, side, qty, scan, now, B, e)
        return self._record_entry(symbol, side, filled, avg or price, scan, now, B, note, stretch, nifty_range,
                                  run5, signal_candle, per_share, how)

    def _late_entry(self, symbol, side, order_id, qty):
        """After an entry error: (filled qty, avg price) if the order filled anyway, else None. An order still
        waiting is cancelled, so it can't fill later without a stop-loss."""
        status = ""
        if order_id:
            try:
                status, done, avg = self.broker.order_state(order_id)
                if status in FILLED:
                    return done or qty, avg or None
                if status and status not in DEAD:
                    self.broker.cancel(order_id)
                    time.sleep(1)
                    status, done, avg = self.broker.order_state(order_id)
                    if status in FILLED:
                        return done or qty, avg or None
            except Exception as e:
                self.log.warning("Could not check the %s entry order: %s", symbol, e)
        try:   # the order id may be unknown (e.g. the place-order call timed out): ask for the position
            net = self.broker.net_position(symbol)
        except Exception:
            net = None
        if net and ((side == "SELL" and net < 0) or (side == "BUY" and net > 0)):
            avg = None
            if hasattr(self.broker, "exit_avg"):
                try:
                    avg = self.broker.exit_avg(symbol, "BUY" if side == "SELL" else "SELL")  # = the entry side's avg
                except Exception:
                    avg = None
            return abs(net), avg
        return None

    def _entry_failed(self, symbol, side, qty, scan, now, B, e):
        self.store.add_trade(
            day=now.date().isoformat(), symbol=symbol, side=side, qty=qty, scan_name=scan,
            entry_time=now.isoformat(timespec="seconds"), last_signal_at=now.isoformat(timespec="seconds"),
            status="FAILED", note=str(e)[:500], book=B.name,
        )
        self.notify(f"Entry FAILED for {symbol}: {e}")
        return f"entry failed: {e}"

    def _record_entry(self, symbol, side, filled, entry, scan, now, B, note, stretch, nifty_range, run5,
                      signal_candle, per_share, how):
        nifty_day, nifty_open = self.nifty_now()
        trade_id = self.store.add_trade(
            day=now.date().isoformat(), symbol=symbol, side=side, qty=filled, scan_name=scan,
            nifty_day=nifty_day, nifty_open=nifty_open,
            entry_time=now.isoformat(timespec="seconds"), entry_price=entry,
            last_signal_at=now.isoformat(timespec="seconds"), status="OPEN", book=B.name, note=note, stretch=stretch,
            nifty_range=nifty_range, run5=None if run5 is None else round(run5, 2),
            signal_candle=None if signal_candle is None else round(signal_candle, 2),
        )
        trade = self.store.get_trade(trade_id)
        self.place_stop(trade)
        word = "SHORT SOLD" if side == "SELL" else "BOUGHT"
        margin = per_share * filled
        sl = f" | stop-loss {trade['sl_price']:.2f}" if trade.get("sl_price") else ""
        self.notify(f"{word} {symbol} x{filled} @ {entry:.2f} (margin ~ ₹{margin:,.0f}, {how}){sl}"
                    + (" [PAPER]" if self.cfg.dry_run else ""))
        return f"entered {side} {symbol} x{filled}" + (f" ({how})" if getattr(self.cfg, "margin_from_groww", False) else "")

    # ---------- exits ----------
    def _stop_hit(self, trade):
        """If the stop-loss order has filled, record the exit and return True."""
        status, _, avg = self.broker.order_state(trade["sl_order_id"])
        if status in FILLED:
            why = "break-even stop" if trade.get("be_moved") else f"{self.cfg.stop_loss_pct:g}% stop-loss"
            self._close(trade, why, avg or trade["sl_price"])
            return True
        if status in DEAD:   # rejected (or cancelled outside the bot): the trade has no stop; place a new one
            self.log.warning("Stop-loss order of %s is %s: placing a new one", trade["symbol"], status)
            if trade["id"] not in self._warned_stop_fail:
                self._warned_stop_fail.add(trade["id"])
                self.notify(f"WARNING: Groww shows the stop-loss of {trade['symbol']} as {status}. "
                            f"Placing a new one; the signal exit still works.")
            self.store.update_trade(trade["id"], sl_order_id=None)
            trade["sl_order_id"] = None
        return False

    def _breakeven(self, trade):
        """Once a trade is BREAKEVEN_AFTER_PCT in profit, move its stop-loss to entry + BREAKEVEN_LOCK_PCT.
        Returns True if the trade was closed here."""
        after = getattr(self.cfg, "breakeven_after_pct", 0)
        if not after or trade.get("be_moved") or not trade.get("entry_price") or not self.cfg.stop_loss_pct:
            return False
        try:
            px = self.broker.ltp(trade["symbol"])
        except Exception:
            px = None
        if not px:
            return False
        sign = -1 if trade["side"] == "SELL" else 1
        if sign * (px / trade["entry_price"] - 1) * 100 < after:
            return False
        new = self.breakeven_price(trade["entry_price"], trade["side"])
        self.store.update_trade(trade["id"], be_moved=1)
        trade["be_moved"] = 1
        if trade.get("sl_order_id"):
            if self._stop_hit(trade):
                return True
        if trade.get("sl_order_id"):   # (a rejected stop was just cleared: nothing to cancel)
            try:
                status = self._cancel_stop(trade["sl_order_id"])
            except Exception as e:  # couldn't cancel: keep the old stop, try again later
                self.log.warning("Break-even: could not cancel the stop of %s: %s", trade["symbol"], e)
                self.store.update_trade(trade["id"], be_moved=0)
                trade["be_moved"] = 0
                return False
            if status in FILLED:
                return self._stop_hit(trade)
            if status not in DEAD:   # old stop still live: undo, retry later (never two stops at once)
                self.store.update_trade(trade["id"], be_moved=0)
                trade["be_moved"] = 0
                return False
            self.store.update_trade(trade["id"], sl_order_id=None)
            trade["sl_order_id"] = None
        self.place_stop(trade)   # at the break-even price (retried every tick if it fails)
        self.log.info("Break-even stop for %s moved to %.2f", trade["symbol"], new)
        self.notify(f"{trade['symbol']}: {after:g}% in profit, stop-loss moved to {new:.2f} (break-even)"
                    + (" [PAPER]" if self.cfg.dry_run else ""))
        return False

    def target_price(self, entry, side):
        pct = getattr(self.cfg, "profit_target_pct", 0) / 100
        return entry * (1 - pct) if side == "SELL" else entry * (1 + pct)

    def _target_hit(self, trade):
        """Close the trade once its live price reaches PROFIT_TARGET_PCT in profit. Returns True if it closed."""
        pct = getattr(self.cfg, "profit_target_pct", 0)
        if not pct or not trade.get("entry_price"):
            return False
        try:
            px = self.broker.ltp(trade["symbol"])
        except Exception:
            px = None
        if not px:
            return False
        target = self.target_price(trade["entry_price"], trade["side"])
        if (px <= target) if trade["side"] == "SELL" else (px >= target):
            return bool(self.exit(trade, f"{pct:g}% profit target"))
        return False

    CANCEL_WAIT_SECONDS = 8

    def _cancel_stop(self, oid):
        """Cancel a stop-loss order and wait until Groww confirms it is gone (or filled). Returns its final status.
        Groww first answers "CANCELLATION_REQUESTED", so the status is polled for a few seconds. An order that is
        already cancelled/rejected is not cancelled again (Groww refuses that, which used to block every retry)."""
        status, _, _ = self.broker.order_state(oid)
        if status in FILLED or status in DEAD:
            return status
        try:
            self.broker.cancel(oid)
        except Exception as e:   # e.g. it was cancelled or filled a moment ago: the status below decides
            self.log.warning("Cancel of stop-loss %s: %s", oid, e)
        deadline = time.monotonic() + self.CANCEL_WAIT_SECONDS
        while True:
            status, _, _ = self.broker.order_state(oid)
            if status in FILLED or status in DEAD or time.monotonic() >= deadline:
                return status
            time.sleep(0.5)

    def _flat_in_groww(self, trade):
        """True if Groww shows no position left in this trade's direction (e.g. it was closed in the Groww app)."""
        net = self.broker.net_position(trade["symbol"])
        if net is None:
            return False
        return not ((trade["side"] == "SELL" and net < 0) or (trade["side"] == "BUY" and net > 0))

    def _closed_in_groww(self, trade):
        """Record a trade you closed in the Groww app, at the price Groww filled it (live price if Groww won't say)."""
        price = None
        if hasattr(self.broker, "exit_avg"):
            try:
                price = self.broker.exit_avg(trade["symbol"], trade["side"])
            except Exception as e:
                self.log.warning("Could not read the Groww exit price of %s: %s", trade["symbol"], e)
        if not price:
            try:
                price = self.broker.ltp(trade["symbol"])
            except Exception:
                price = None
        price = price or self.last_alert_price(trade.get("book") or "main", trade["symbol"])
        self._pending_exit.pop(trade["id"], None)
        self._close(trade, "closed in Groww app", price)
        return True

    POSITION_CHECK_SECONDS = 20

    def exit(self, trade, reason, prices=None):
        symbol, side = trade["symbol"], trade["side"]
        exit_side = "BUY" if side == "SELL" else "SELL"
        try:
            sent = self._exit_orders.get(trade["id"])
            if sent:   # an exit order from an earlier attempt: never send a second one while it may still fill
                status, _, avg = self.broker.order_state(sent)
                if status in FILLED:
                    self._exit_orders.pop(trade["id"], None)
                    self._pending_exit.pop(trade["id"], None)
                    self._close(trade, reason, avg or self._price_now(trade, prices))
                    return True
                if status not in DEAD:
                    raise RuntimeError(f"exit order {sent} still {status or 'pending'} at Groww")
                self._exit_orders.pop(trade["id"], None)   # rejected/cancelled: try again below
            if trade.get("sl_order_id"):
                # Cancel the stop-loss first, so the position is never bought back twice.
                if self._stop_hit(trade):
                    return True
            if self._flat_in_groww(trade):
                # closed by hand in the Groww app: nothing to buy back, just tidy up the stop-loss and record it
                if trade.get("sl_order_id"):
                    try:
                        self._cancel_stop(trade["sl_order_id"])
                    except Exception as e:
                        self.log.warning("Stop-loss of %s (closed in Groww): %s", symbol, e)
                return self._closed_in_groww(trade)
            if trade.get("sl_order_id"):
                status = self._cancel_stop(trade["sl_order_id"])
                if status in FILLED:  # it filled just before the cancel
                    return self._stop_hit(trade)
                if status not in DEAD:
                    raise RuntimeError(f"stop-loss order still {status or 'pending'} after cancel")
            net = self.broker.net_position(symbol)
            if net is None:  # couldn't read it: don't guess (a blind order could open a new position); retry
                raise RuntimeError("couldn't read the Groww position")
            if (side == "SELL" and net < 0) or (side == "BUY" and net > 0):
                qty = min(abs(net), trade["qty"])  # never flip into a new position
            else:
                qty = 0  # already flat (e.g. closed by hand in the app)
            avg = None
            if qty:
                order_id = self.broker.market_order(symbol, exit_side, qty, uuid.uuid4().hex[:12])
                self._exit_orders[trade["id"]] = order_id
                _, avg = self.broker.wait_for_fill(order_id)
                self._exit_orders.pop(trade["id"], None)
        except Exception as e:
            self.log.exception("Exit failed for %s", symbol)
            self._pending_exit[trade["id"]] = reason
            if trade["id"] not in self._warned_exit_fail:
                self._warned_exit_fail.add(trade["id"])
                self.notify(f"URGENT: could not exit {symbol} ({e}). Retrying; close it in the Groww app if needed.")
            return False
        self._pending_exit.pop(trade["id"], None)
        self._close(trade, reason, avg or self._price_now(trade, prices))
        return True

    def _price_now(self, trade, prices=None):
        """Price to record when Groww gave no fill price: the alert's, Groww's live price, or the last Chartink price."""
        symbol = trade["symbol"]
        price = (prices or {}).get(symbol)
        if not price:
            try:
                price = self.broker.ltp(symbol)
            except Exception:
                price = None
        return price or self.last_alert_price(trade.get("book") or "main", symbol)

    def _close(self, trade, reason, exit_price):
        symbol, side = trade["symbol"], trade["side"]
        self.store.update_trade(
            trade["id"], status="CLOSED", exit_time=self.now().isoformat(timespec="seconds"),
            exit_price=exit_price, exit_reason=reason,
        )
        pnl = ""
        if exit_price and trade["entry_price"]:
            sign = -1 if side == "SELL" else 1
            pnl = f" | P&L ~ ₹{sign * (exit_price - trade['entry_price']) * trade['qty']:.0f}"
        self.notify(f"EXITED {symbol} ({reason}){pnl}" + (" [PAPER]" if self.cfg.dry_run else ""))

    # ---------- daily loss limit ----------
    def day_pnl(self, now=None, live=True):
        """Today's P&L after estimated charges: closed trades + (if live) open trades at the current price."""
        from dashboard import charges
        now = now or self.now()
        total = 0.0
        for t in self.store.trades_on(now.date().isoformat()):
            if t["status"] == "CLOSED":
                price = t.get("exit_price")
            elif t["status"] == "OPEN" and live:
                try:
                    price = self.broker.ltp(t["symbol"])
                except Exception:
                    price = None
            else:
                continue
            if not (price and t.get("entry_price")):
                continue
            sign = -1 if t["side"] == "SELL" else 1
            total += sign * (price - t["entry_price"]) * t["qty"] - charges(t["side"], t["entry_price"], price, t["qty"])
        return total

    def _loss_limit_hit(self, now):
        """Today's P&L if the daily loss limit has been hit, else None. Survives restarts (booked losses count)."""
        limit = self.cfg.daily_loss_limit
        if not limit:
            return None
        day = now.date().isoformat()
        if self._loss_hit and self._loss_hit[0] == day:
            return self._loss_hit[1]
        booked = self.day_pnl(now, live=False)
        return booked if booked <= -limit else None

    def _day_target_hit(self, now):
        """Today's P&L if the day profit target was reached today, else None. Survives restarts."""
        target = getattr(self.cfg, "day_profit_target", 0)
        if not target:
            return None
        day = now.date().isoformat()
        if self._day_won and self._day_won[0] == day:
            return self._day_won[1]
        booked = self.day_pnl(now, live=False)
        if booked >= target or any(t.get("exit_reason") == "day profit target" for t in self.store.trades_on(day)):
            self._day_won = (day, booked)
            return booked
        return None

    def halted(self):
        """When the panic button was pressed (ISO time), else None. Stays until Resume, also across restarts."""
        return self.store.get_setting("halted_at")

    def panic(self):
        """Panic button: stop all new trades and close every open trade now (failed exits are retried every tick).
        Returns (closed symbols, symbols still being retried)."""
        with self.lock:
            when = self.now().isoformat(timespec="seconds")
            if not self.halted():
                self.store.set_setting("halted_at", when)
            closed, failed = [], []
            for t in self.store.active_trades():
                (closed if self.exit(t, "panic button") else failed).append(t["symbol"])
        msg = "PANIC BUTTON pressed: no new trades until you press Resume. "
        msg += (f"Closed {', '.join(closed)}. " if closed else "No open trades. " if not failed else "")
        if failed:
            msg += f"Could NOT close {', '.join(failed)} yet (retrying; check the Groww app). "
        self.notify(msg.strip() + (" [PAPER]" if self.cfg.dry_run else ""))
        return closed, failed

    def resume(self):
        with self.lock:
            was = self.halted()
            self.store.set_setting("halted_at", None)
        if was:
            self.notify("Trading resumed from the dashboard." + (" [PAPER]" if self.cfg.dry_run else ""))
        return bool(was)

    def check_day_target(self):
        """Close everything and stop for the day once today's P&L (booked + open) reaches DAY_PROFIT_TARGET."""
        target = getattr(self.cfg, "day_profit_target", 0)
        now = self.now()
        if not target or (self._day_won and self._day_won[0] == now.date().isoformat()):
            return False
        pnl = self.day_pnl(now)
        if pnl < target:
            return False
        self._day_won = (now.date().isoformat(), pnl)
        open_trades = self.store.active_trades()
        self.notify(f"DAY PROFIT TARGET reached: today ₹{pnl:,.0f} (target ₹{target:,.0f}). "
                    f"Closing {len(open_trades)} open trade(s); no new trades today."
                    + (" [PAPER]" if self.cfg.dry_run else ""))
        for t in open_trades:
            self.exit(t, "day profit target")
        return True

    def check_loss_limit(self):
        """Close everything and stop for the day once today's P&L (booked + open) reaches −DAILY_LOSS_LIMIT."""
        limit = self.cfg.daily_loss_limit
        now = self.now()
        if not limit or (self._loss_hit and self._loss_hit[0] == now.date().isoformat()):
            return False
        pnl = self.day_pnl(now)
        if pnl > -limit:
            return False
        self._loss_hit = (now.date().isoformat(), pnl)
        open_trades = self.store.active_trades()
        self.notify(f"DAILY LOSS LIMIT hit: today ₹{pnl:,.0f} (limit −₹{limit:,.0f}). "
                    f"Closing {len(open_trades)} open trade(s); no new trades today.")
        for t in open_trades:
            self.exit(t, "daily loss limit")
        return True

    def tick(self):
        """Run every few seconds for every open trade: stop-loss, timeout, end-of-day exit, daily loss limit."""
        with self.lock:
            self._watch_groww()
            for active in self.store.active_trades():
                try:   # one trade's error must never stop the checks of the others
                    self._tick_one(active)
                except Exception:
                    self.log.exception("Check of %s failed", active["symbol"])
            if self.store.active_trades():
                self.check_loss_limit()
            if self.store.active_trades():
                self.check_day_target()

    GROWW_DOWN_WARN_SECONDS = 120

    def _watch_groww(self):
        """Telegram warning when Groww has stopped answering for 2 minutes, and again when it is back."""
        b = self.broker if hasattr(self.broker, "groww_down") else getattr(self.broker, "data", None)
        if not hasattr(b, "groww_down"):
            return
        down = b.groww_down()
        if down is not None and down >= self.GROWW_DOWN_WARN_SECONDS and not self._groww_warned:
            self._groww_warned = True
            self.notify(f"WARNING: Groww is not answering ({b.health.get('error') or 'unknown error'}). "
                        + ("Paper prices fall back to Chartink's." if self.cfg.dry_run
                           else "Orders and stop-loss checks may fail: watch your positions in the Groww app."))
        elif down is None and self._groww_warned:
            self._groww_warned = False
            self.notify("Groww is answering again.")

    def _tick_one(self, active):
        now = self.now()
        if active.get("sl_order_id") and time.monotonic() - self._last_stop_check.get(active["id"], float("-inf")) >= 15:
            self._last_stop_check[active["id"]] = time.monotonic()
            try:
                if self._stop_hit(active):
                    return
            except Exception as e:
                self.log.warning("Could not check stop-loss for %s: %s", active["symbol"], e)
        elif not active.get("sl_order_id") and \
                time.monotonic() - self._last_stop_try.get(active["id"], float("-inf")) >= 15:
            self._last_stop_try[active["id"]] = time.monotonic()
            self.place_stop(active)  # retry if placing it failed at entry (or Groww rejected it)
        if not self.cfg.dry_run and active.get("entry_time") and time.monotonic() - self._last_pos_check.get(active["id"], float("-inf")) >= self.POSITION_CHECK_SECONDS \
                and now - datetime.fromisoformat(active["entry_time"]) >= timedelta(seconds=60):
            # a trade closed by hand in the Groww app: stop showing it as open (Groww needs a moment after entry)
            self._last_pos_check[active["id"]] = time.monotonic()
            try:
                if self._flat_in_groww(active):
                    self.exit(active, "closed in Groww app")
                    return
            except Exception as e:
                self.log.warning("Could not check the Groww position of %s: %s", active["symbol"], e)
        if active["id"] in self._pending_exit:  # an earlier exit failed: keep trying
            self.exit(active, self._pending_exit[active["id"]])
            return
        if self._breakeven(active):
            return
        if self._target_hit(active):
            return
        if now.time() >= self.cfg.square_off_time or active["day"] != now.date().isoformat():
            self.exit(active, f"{self.cfg.square_off_time:%H:%M} square-off")
            return
        if not getattr(self.cfg, "exit_on_signal", True):
            return
        last = datetime.fromisoformat(active["last_signal_at"])
        timeout = self.cfg.timeout_minutes
        if timeout and now - last > timedelta(minutes=timeout):
            self.exit(active, f"no signal for {timeout:g} min")
