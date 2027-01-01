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
* long (LONG_ENABLED): a second scan that BUYS, with exactly the short side's rules (window,
  CONFIRM_ALERTS, MAX_OPEN_TRADES, MAX_TRADES_PER_DAY, ...). Alerts arrive at /webhook-long/<secret>.
Each book only looks at its own alerts and its own trades.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime, timedelta

import requests

from broker import DEAD, FILLED, now_ist
import scorer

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
    own_slots: bool = False   # LONG_MAX_OPEN: this side has its own open limit, outside TOTAL_MAX_OPEN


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
        self.model = None          # signal model (scorer.py): the Simulator sets it, the live bot reads data/model.json
        self.long_model = None     # long trade model (LONG_MODEL_MIN): the Simulator sets it, live reads data/model_long.json
        self._long_model_seen = None
        self.short_model = None    # short trade model (SHORT_MODEL_MIN): the Simulator sets it, live reads data/model_short.json
        self._short_model_seen = None
        self._model_seen = None
        self._feat = {}
        self.lock = threading.RLock()  # alerts and the timer never act at the same moment
        self._warned_exit_fail = set()
        self._warned_stop_fail = set()
        self._pending_exit = {}  # trade id -> reason, for exits that failed and must be retried
        self._exit_orders = {}   # trade id -> exit order id sent to Groww but not yet confirmed filled
        self._last_stop_try = {}  # trade id -> monotonic seconds of the last attempt to place a stop-loss
        self._groww_warned = False
        self._loss_hit = None  # (day, P&L) once today's loss limit was hit
        self._last_pos_check = {}   # trade id -> monotonic seconds of the last Groww position check
        self._last_stop_check = {}  # trade id -> monotonic seconds of the last stop-loss check
        self._peak = {}  # trade id -> best price seen since entry (LONG_BREAKEVEN_AT / LONG_TRAIL_PCT; kept in memory)
        self.books = {"main": Book("main", cfg.side, cfg.max_open_trades, cfg.max_trades_per_day,
                                   getattr(cfg, "confirm_alerts", 1),
                                   second_only_after_win=getattr(cfg, "second_only_after_win", False),
                                   stop_after_loss=getattr(cfg, "stop_after_loss", False),
                                   initial=getattr(cfg, "initial_trades", 2),
                                   start=cfg.entry_start, end=cfg.entry_end)}
        if cfg.long_enabled:   # the long side follows exactly the short side's rules
            m = self.books["main"]
            own = int(getattr(cfg, "long_max_open", 0) or 0)
            self.books["long"] = Book("long", "BUY", own or m.max_open, m.max_per_day, m.confirm, m.second_only_after_win,
                                      stop_after_loss=m.stop_after_loss, initial=m.initial,
                                      start=getattr(cfg, "long_entry_start", None) or m.start,
                                      end=getattr(cfg, "long_entry_end", None) or m.end, own_slots=bool(own))
        # LONG_PAPER: the long side trades on paper (pretend orders, Groww prices) beside the short side, live or
        # paper, with its own slots and its own day limits (profit lock, loss limit, trades per day)
        self.paper_books, self.paper_broker = set(), None
        if getattr(cfg, "long_paper", False) and "long" in self.books:
            self.paper_books = {"long"}
            if not own:   # mirror the shorts: as many longs open as shorts may be open
                cap = self.books["main"].max_open
                tot = int(getattr(cfg, "total_max_open", 0) or 0)
                self.books["long"].max_open = min(cap, tot) if tot else cap
            self.books["long"].own_slots = True
            if cfg.dry_run:
                from copy import copy
                self.paper_broker = copy(broker)
                self.paper_broker.positions = {}
                self.paper_broker.stops = {}
                self.paper_broker.orders = []
                self.paper_broker.ltp = lambda symbol: broker.ltp(symbol)
            else:
                from broker import PaperBroker
                self.paper_broker = PaperBroker(cfg, data=broker)
            self.paper_broker.restore(store.active_trades("long"))
        opened = store.active_trades() if store is not None else []
        if store is not None and hasattr(store, "expire_unhandled"):
            # alerts saved but never handled (the bot stopped in between): stale now, so never traded late;
            # recorded with the reason so every alert has a decision
            store.expire_unhandled(self.now().date().isoformat(), list(self.books),
                                   "not handled: the bot stopped before deciding (stale alert, no trade)")
        if hasattr(broker, "restore"):
            broker.restore(self._in_group(opened, "live"))
        for t in opened:
            if t.get("pending_reason"):
                self._pending_exit[t["id"]] = t["pending_reason"]
            if t.get("pending_order"):
                self._exit_orders[t["id"]] = t["pending_order"]

    def is_paper(self, book):
        """True when this book's trades are pretend (DRY_RUN, or the long side with LONG_PAPER)."""
        return bool(self.cfg.dry_run) or (book or "main") in getattr(self, "paper_books", ())

    def group(self, book):
        """Day limits are kept per group: "paper" (LONG_PAPER's long side) or "live" (everything else)."""
        return "paper" if (book or "main") in getattr(self, "paper_books", ()) else "live"

    def _groups(self):
        return ["live"] + (["paper"] if getattr(self, "paper_books", None) else [])

    def _in_group(self, trades, group):
        return [t for t in trades if group is None or self.group(t.get("book")) == group]

    @contextmanager
    def _on(self, book):
        """Orders of a LONG_PAPER book go to the paper broker while the rest of the bot trades live."""
        pb = getattr(self, "paper_broker", None)
        if pb is not None and (book or "main") in self.paper_books and self.broker is not pb:
            if self.cfg.dry_run:
                pb.data = self.broker.data
            saved, self.broker = self.broker, pb
            try:
                yield
            finally:
                self.broker = saved
        else:
            yield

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

    def redact(self, text):
        """Text with the Telegram bot token hidden (network errors quote the URL, which holds the token)."""
        text = str(text)
        token = getattr(self.cfg, "telegram_bot_token", "")
        return text.replace(token, "<telegram-token>") if token else text

    def start_notifier(self):
        """Live server: Telegram messages go out from their own thread, in order, so a slow Telegram never holds up
        the stop-loss, exit and loss-limit checks (they run under the same lock as the code that sends messages)."""
        import queue
        if getattr(self, "_tg_queue", None) is not None:
            return
        self._tg_queue = queue.Queue()

        def worker():
            while True:
                text = self._tg_queue.get()
                self._send_telegram(text)
        threading.Thread(target=worker, daemon=True, name="telegram").start()

    def _send_telegram(self, text):
        try:
            requests.post(
                f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/sendMessage",
                json={"chat_id": self.cfg.telegram_chat_id, "text": text},
                timeout=10,
            )
        except requests.RequestException as e:
            self.log.warning("Telegram failed: %s", self.redact(e))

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
            q = getattr(self, "_tg_queue", None)
            if q is not None:
                q.put(text)
            else:
                self._send_telegram(text)

    @staticmethod
    def parse_alert(payload):
        """Chartink sends comma-separated 'stocks' and 'trigger_prices'. Returns [(symbol, price)]."""
        raw = [s.strip().upper() for s in str(payload.get("stocks", "")).split(",")]
        prices = [p.strip() for p in str(payload.get("trigger_prices", "")).split(",")]
        if prices == [""]:
            prices = []
        if prices and len(prices) != len(raw):
            prices = []   # stocks and prices don't line up: use no Chartink price (the live price is read instead)
        out, seen = [], set()
        for i, sym in enumerate(raw):   # blanks are skipped AFTER pairing, so a blank never shifts the prices
            if not sym or sym in seen:  # a stock listed twice is one signal (never two orders)
                continue
            seen.add(sym)
            try:
                price = float(prices[i])
                if not math.isfinite(price) or price <= 0:
                    price = None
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
                if trade["symbol"] in symbols:
                    self.store.update_trade(trade["id"], last_signal_at=now.isoformat(timespec="seconds"), missed=0)
                    results.append(f"holding {trade['symbol']}: signal still true")
                    continue
                slot = int(now.timestamp() // (60 * self.cfg.alert_interval_minutes))
                if need > 1 and trade.get("last_miss_slot") is not None and slot <= trade["last_miss_slot"]:
                    results.append(f"holding {trade['symbol']}: already counted this interval")
                    continue
                missed = (trade.get("missed") or 0) + 1
                if missed < need:
                    self.store.update_trade(trade["id"], missed=missed, last_miss_slot=slot)
                    results.append(f"holding {trade['symbol']}: missing from {missed} alert(s), exits after {need}")
                elif self.exit(trade, "signal no longer true" if need == 1 else f"missing from {need} alerts",
                               dict(signals)):
                    results.append(f"exited {trade['symbol']}")
                else:
                    results.append(f"exit of {trade['symbol']} failed")

            # 1b) Track every signal as if traded on its own (no orders): the scan's regime
            try:
                self.track_signals(B, signals, now)
            except Exception:
                self.log.exception("Signal tracking failed")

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
            cold = self.regime_cold(B)
            if cold:
                return done(f"no entry: {cold}")
            crowd = int(getattr(self.cfg, "max_alert_stocks", 0) or 0)
            if crowd and len(signals) > crowd:
                return done(f"no entry: alert lists {len(signals)} stocks, more than {crowd} (market-wide move)")
            floor = getattr(self.cfg, "short_nifty_below", None)
            if floor is not None:   # shorts pause while Nifty is down more than this; longs (mirror) while it is up more
                try:
                    nifty = self.broker.index_day_change() if hasattr(self.broker, "index_day_change") else None
                except Exception as e:
                    self.log.warning("Nifty change unavailable: %s", e)
                    nifty = None
                if nifty is None:
                    self.log.warning("Can't read Nifty's change today; %s not paused", "shorts" if B.side == "SELL" else "longs")
                elif B.side == "SELL" and nifty < floor:
                    return done(f"no entry: Nifty down {nifty:.2f}% today, shorts paused below {floor:g}%")
                elif B.side == "BUY" and nifty > -floor:
                    return done(f"no entry: Nifty up {nifty:.2f}% today, longs paused above {-floor:+g}%")
            held = {t["symbol"] for t in self._in_group(self.store.active_trades(), self.group(B.name))}   # paper longs and real trades apart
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
            manual = {t["symbol"] for t in self.store.trades_on(now.date().isoformat())
                      if t["status"] == "CLOSED" and t.get("exit_reason") in ("closed in Groww app", "panic button")}
            again = [s for s, _ in candidates if s in manual]
            if again:   # you closed it yourself today: the bot won't open it again
                results.append(f"skipped {', '.join(again)}: you closed it yourself earlier today")
                candidates = [(s, p) for s, p in candidates if s not in manual]
                if not candidates:
                    return done("no entry: every signal is a stock you closed yourself earlier today")
            failed = {}
            for t in self.store.trades_on(now.date().isoformat()):
                if t["status"] == "FAILED" and (t.get("book") or "main") == book:
                    failed[t["symbol"]] = failed.get(t["symbol"], 0) + 1
            again = [s for s, _ in candidates if failed.get(s, 0) >= self.MAX_FAILED_ENTRIES]
            if again:   # Groww keeps refusing it (e.g. not allowed intraday today): stop sending orders for it
                results.append(f"skipped {', '.join(again)}: entry failed {self.MAX_FAILED_ENTRIES} times today")
                candidates = [(s, p) for s, p in candidates if s not in again]
                if not candidates:
                    return done("no entry: every signal is a stock whose entry kept failing today")
            if getattr(self.cfg, "no_reentry_after_loss", False):
                lost = {t["symbol"] for t in self._in_group(self.store.trades_on(now.date().isoformat()), self.group(B.name))
                        if t["status"] == "CLOSED" and not self._won(t)}
                again = [s for s, _ in candidates if s in lost]
                if again:
                    results.append(f"skipped {', '.join(again)}: lost earlier today")
                    candidates = [(s, p) for s, p in candidates if s not in lost]
                    if not candidates:
                        return done("no entry: every signal is a stock that lost earlier today")
            order = getattr(self.cfg, "pick_order", "list") or "list"
            self._feat, self._scores = {}, {}
            use_long_model = getattr(self.cfg, "long_model_min" if B.side == "BUY" else "short_model_min", None) is not None
            if order == "model" or use_long_model or getattr(self.cfg, "record_features", False):
                prev = self.earlier_alerts(alert_id, book, scan, now, 1)
                for s, p in candidates:
                    try:
                        self._feat[s] = self.signal_features(s, p, signals, now, B, prev)
                    except Exception as e:
                        self.log.warning("Signal numbers unavailable for %s: %s", s, e)
            if use_long_model:
                candidates, note, low = self.long_model_filter(candidates, B.side)
                if note:
                    results.append(note)
                if low:
                    results.append("skipped " + ", ".join(low))
                    if not candidates:
                        return done(f"no entry: the {'long' if B.side == 'BUY' else 'short'} model expects every signal to lose")
            if order == "model":
                candidates, note, low = self.model_pick(candidates)
                results.append(note)
                if low:
                    results.append("skipped " + ", ".join(low))
                    if not candidates:
                        return done("no entry: the model expects every signal to lose")
            elif order != "list" and len(candidates) > 1:
                candidates, note = self.rank(candidates, order, B.side, now)
                results.append(note)
            calm = self.nifty_range() if B.side == "SELL" else None   # recorded with the trade, for analysis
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
                st = self.stretch(symbol, B.side, price)    # recorded with the trade, for analysis
                run5 = self.run5(symbol) if B.side == "BUY" else None
                candle = self.signal_candle(symbol, now) if B.side == "BUY" else None
                reason = (self._too_stretched(symbol, st) or self._risen_5days(symbol, run5)
                          or self._already_moved(symbol, B.side)
                          or self._near_circuit(symbol, B.side) or self._past_lower_circuit(symbol, now, B.side))
                if reason:
                    skipped.append(f"{symbol} ({reason})")
                    continue
                results.append(self.enter(symbol, price, scan, now, B, stretch=st, nifty_range=calm, run5=run5,
                                           signal_candle=candle))
                entered += 1
            if skipped:
                results.append(("no entry: " if not entered else "") + "skipped " + ", ".join(skipped))
            return done()

    # ---------- scan regime: every signal tracked as if traded on its own ----------
    def _shadow_close(self, s, now, price, why=""):
        from dashboard import charges
        price = price or s["entry_price"]
        sign = -1 if s["side"] == "SELL" else 1
        net = sign * (price - s["entry_price"]) * s["qty"] - charges(s["side"], s["entry_price"], price, s["qty"])
        self.store.shadow_update(s["id"], exit_time=now.isoformat(timespec="seconds"), exit_price=price, net=round(net, 2))

    def _shadow_price(self, symbol):
        try:
            return self.broker.ltp(symbol)
        except Exception as e:
            self.log.warning("Price for signal tracking of %s unavailable: %s", symbol, e)
            return None

    def track_signals(self, B, signals, now):
        """REGIME_LOOKBACK: follow every stock of the scan from its alert until it leaves the alert (the same
        EXIT_AFTER_MISSED_ALERTS rule), the no-alert timeout or the square-off, as if it were traded on its own with
        MARGIN_PER_TRADE. No orders, no stop-loss. Only recorded when the regime is switched on."""
        if not getattr(self.cfg, "regime_lookback", 0):
            return
        if now.time() >= self.cfg.square_off_time:
            return
        need = max(1, getattr(self.cfg, "exit_after_missed", 1))
        price = dict(signals)
        seen = set()
        for s in self.store.shadow_open(B.name):
            seen.add(s["symbol"])
            if s["symbol"] in price:
                self.store.shadow_update(s["id"], last_seen=now.isoformat(timespec="seconds"), missed=0)
            elif (s["missed"] or 0) + 1 >= need:
                self._shadow_close(s, now, self._shadow_price(s["symbol"]))
            else:
                self.store.shadow_update(s["id"], missed=(s["missed"] or 0) + 1)
        for symbol, p in price.items():
            if symbol in seen:
                continue
            p = p or self._shadow_price(symbol)   # a Chartink CSV replay has no trigger prices: use Groww's price
            if not p:
                continue
            qty = self.quantity(p)
            if qty > 0:
                self.store.shadow_add(day=now.date().isoformat(), book=B.name, symbol=symbol, side=B.side, qty=qty,
                                      entry_time=now.isoformat(timespec="seconds"), entry_price=p,
                                      last_seen=now.isoformat(timespec="seconds"))

    def tick_signals(self):
        """Close tracked signals after the no-alert timeout and at the square-off."""
        if not getattr(self.cfg, "regime_lookback", 0):
            return
        now = self.now()
        timeout = getattr(self.cfg, "timeout_minutes", 0) or 0
        for B in self.books.values():
            for s in self.store.shadow_open(B.name):
                old_day = s["day"] != now.date().isoformat()
                stale = timeout and now - datetime.fromisoformat(s["last_seen"]) >= timedelta(minutes=timeout)
                if old_day or now.time() >= self.cfg.square_off_time or stale:
                    self._shadow_close(s, now, None if old_day else self._shadow_price(s["symbol"]))

    def regime(self, B):
        """(net of the scan's last REGIME_LOOKBACK finished signals, how many) for this book, or None when off."""
        n = int(getattr(self.cfg, "regime_lookback", 0) or 0)
        if not n:
            return None
        nets = [s["net"] for s in self.store.shadow_closed(B.name, n)]
        nets += list(reversed(getattr(self, "regime_seed", {}).get(B.name, [])))[: n - len(nets)]   # Simulator: earlier days
        return sum(nets), len(nets)

    def regime_cold(self, B):
        """Why new entries wait (the scan is cold), or None."""
        r = self.regime(B)
        if not r:
            return None
        total, count = r
        n = self.cfg.regime_lookback
        if count >= n and total <= 0:
            return f"scan is cold: its last {n} signals made ₹{total:,.0f} together (waits until they make money)"
        return None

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

    PICK_WORDS = {"fallen_most": "moved most our way today", "fallen_least": "moved least our way today",
                  "volume": "biggest volume surge", "day_volume": "highest volume today",
                  "model": "the signal model's expected ₹"}

    # ---------- signal model ----------
    def signal_features(self, symbol, price, signals, now, B, hist=None):
        """The numbers that describe this signal right now (see scorer.FEATURES). Each comes from the alert or
        Groww; one that can't be read is 0 (the average after scaling has no effect then)."""
        sign = -1 if B.side == "SELL" else 1          # "our way": down for a short, up for a long
        names = [s for s, _ in signals]
        m = (now.hour * 60 + now.minute) - 555
        f = dict(t_open30=float(m < 30), t_morning=float(30 <= m < 75), t_midday=float(165 <= m < 255),
                 t_after1330=float(m >= 255), crowd=math.log1p(len(names)),
                 list_pos=(names.index(symbol) / max(1, len(names) - 1)) if symbol in names else 0.5)
        prev = (hist or [set()])[0] if hist else set()
        f["fresh"] = float(symbol not in prev)
        f["seen_today"] = math.log1p(self._seen_today(symbol, B, now))
        b = self.broker
        try:
            ch = b.day_change_pct(symbol)
        except Exception:
            ch = None
        moved = sign * ch if ch is not None else None
        f["moved"] = moved or 0.0
        try:
            nifty = b.index_day_change() if hasattr(b, "index_day_change") else None
        except Exception:
            nifty = None
        f["nifty"] = sign * nifty if nifty is not None else 0.0
        f["rel_nifty"] = (moved - f["nifty"]) if moved is not None and nifty is not None else 0.0
        try:
            d = b.daily_stats(symbol, now.date()) if hasattr(b, "daily_stats") else None
        except Exception:
            d = None
        rng = (d or {}).get("range")
        prev_close = (d or {}).get("prev_close")
        f["day_range"] = rng or 0.0
        f["stretch"] = min(3.0, moved / rng) if moved is not None and rng else 0.0
        try:
            cs = b.candles(symbol, now, 15) if hasattr(b, "candles") else None
        except Exception:
            cs = None
        if cs:
            o0, hi, lo = cs[0][1], max(c[2] for c in cs), min(c[3] for c in cs)
            last = cs[-1][4]
            px = price or last
            f["gap"] = sign * (o0 / prev_close - 1) * 100 if prev_close else 0.0
            pos = (px - lo) / (hi - lo) if hi > lo else 0.5
            f["range_pos"] = pos if B.side == "BUY" else 1 - pos      # 1 = at the day's extreme our way
            vol = sum(c[5] for c in cs)
            vwap = sum((c[2] + c[3] + c[4]) / 3 * c[5] for c in cs) / vol if vol else None
            f["vwap_dist"] = sign * (px / vwap - 1) * 100 if vwap else 0.0
            f["last_body"] = sign * (cs[-1][4] / cs[-1][1] - 1) * 100 if cs[-1][1] else 0.0
            base = cs[-4][4] if len(cs) >= 4 else cs[0][1]
            f["mom3"] = sign * (last / base - 1) * 100 if base else 0.0
            avg = vol / len(cs)
            f["vol_ratio"] = math.log((cs[-1][5] or 1) / avg) if avg else 0.0
        return {k: round(float(v), 4) for k, v in f.items()}

    def model_path(self):
        db = getattr(self.cfg, "db_path", "") or ""
        return os.path.join(os.path.dirname(db), "model.json") if db and db != ":memory:" else None

    def current_model(self):
        """The signal model: set by the Simulator, or (live) data/model.json, re-read when the file changes."""
        path = self.model_path()
        if path:
            try:
                stamp = os.path.getmtime(path)
            except OSError:
                stamp = None
            if stamp != self._model_seen:
                self._model_seen = stamp
                self.model = scorer.load(path) if stamp else None
        return self.model

    def current_long_model(self):
        """The long trade model: set by the Simulator, or (live) data/model_long.json, re-read when the file changes."""
        path = self.model_path()
        if path:
            path = path.replace("model.json", "model_long.json")
            try:
                stamp = os.path.getmtime(path)
            except OSError:
                stamp = None
            if stamp != self._long_model_seen:
                self._long_model_seen = stamp
                self.long_model = scorer.load(path) if stamp else None
        return self.long_model

    def current_short_model(self):
        """The short trade model: set by the Simulator, or (live) data/model_short.json, re-read when the file changes."""
        path = self.model_path()
        if path:
            path = path.replace("model.json", "model_short.json")
            try:
                stamp = os.path.getmtime(path)
            except OSError:
                stamp = None
            if stamp != self._short_model_seen:
                self._short_model_seen = stamp
                self.short_model = scorer.load(path) if stamp else None
        return self.short_model

    def long_model_filter(self, candidates, side="BUY"):
        """LONG_MODEL_MIN / SHORT_MODEL_MIN: skip trades that side's trade model expects to make less than that ₹
        (trained only on earlier days' signals of that side, each as if traded on its own). Without a model yet:
        nothing skipped. Returns (kept candidates, note or None, skipped texts)."""
        word = "long" if side == "BUY" else "short"
        floor = getattr(self.cfg, f"{word}_model_min", None)
        if floor is None:
            return list(candidates), None, []
        model = self.current_long_model() if side == "BUY" else self.current_short_model()
        if not model:
            return list(candidates), f"no {word} trade model yet (it needs a Simulator run with enough {word} signals)", []
        keep, low = [], []
        for s, p in candidates:
            sc = scorer.score(model, self._feat.get(s))
            if sc is not None:
                self._scores[s] = sc
            if sc is not None and sc < floor:
                low.append(f"{s} ({word} model expects ₹{sc:,.0f}, below ₹{floor:g})")
            else:
                keep.append((s, p))
        return keep, None, low

    def model_pick(self, candidates):
        """PICK_ORDER=model: candidates by the signal model, best first (ties keep Chartink's order). The model learns
        within alerts, so its score is ₹ more or less than the other stocks ready now (their average = 0);
        MODEL_MIN_SCORE skips the ones below it. Without a model (too few signals learned yet): Chartink's order."""
        model = self.current_model()
        if not model:
            return list(candidates), "no signal model yet (it needs a Simulator run): Chartink's order", []
        sc = {s: scorer.score(model, self._feat.get(s)) for s, _ in candidates}
        known = [v for v in sc.values() if v is not None]
        if model.get("within") and known:
            avg = sum(known) / len(known)
            sc = {s: (v - avg if v is not None else None) for s, v in sc.items()}
        ranked = sorted(candidates, key=lambda c: (sc[c[0]] is None, -(sc[c[0]] or 0)))
        floor = getattr(self.cfg, "model_min_score", None)
        low = []
        if floor is not None:
            low = [f"{s} (model expects ₹{sc[s]:,.0f}, below ₹{floor:g})" for s, _ in ranked
                   if sc[s] is not None and sc[s] < floor]
            ranked = [c for c in ranked if sc[c[0]] is None or sc[c[0]] >= floor]
        self._scores = sc
        what = "₹ vs the others ready now" if model.get("within") else "expected ₹"
        note = f"ranked by the signal model's {what}: " + ", ".join(
            f"{s} {sc[s]:+,.0f}" if sc[s] is not None else f"{s} ?" for s in sorted(sc, key=lambda s: -(sc[s] or -1e9)))
        return ranked, note, low

    def _seen_today(self, symbol, B, now):
        """How many of today's earlier alerts of this book listed the stock."""
        day, stamp = now.date().isoformat(), now.isoformat(timespec="seconds")
        n = 0
        for received_at, payload, book in self.store.alerts_on(day):
            if book != B.name or received_at >= stamp:
                continue
            try:
                if symbol in [s.strip().upper() for s in str(json.loads(payload).get("stocks", "")).split(",")]:
                    n += 1
            except (TypeError, ValueError, AttributeError):
                pass
        return n

    def rank(self, candidates, order, side, now):
        """PICK_ORDER: the stocks ready in this alert, best first, and a note for the decisions log. A stock whose
        number can't be read goes last, in Chartink's order."""
        if order == "volume":
            score = {s: self.volume_surge(s, now) for s, _ in candidates}
            fmt = lambda v: f"{v:.1f}x"
        elif order == "day_volume":
            score = {s: self.day_volume(s, now) for s, _ in candidates}
            fmt = lambda v: f"{v / 1e5:.2f}L" if v >= 1e5 else f"{v:,.0f}"
        else:
            score = {}
            for s, _ in candidates:
                try:
                    ch = self.broker.day_change_pct(s)
                except Exception:
                    ch = None
                score[s] = None if ch is None else (-ch if side == "SELL" else ch)   # % moved our way
            fmt = lambda v: f"{v:+.1f}%"
        sign = 1 if order == "fallen_least" else -1
        ranked = sorted(candidates, key=lambda c: (score[c[0]] is None, sign * (score[c[0]] or 0)))
        note = f"ranked by {self.PICK_WORDS[order]}: " + ", ".join(
            f"{s} {fmt(score[s])}" if score[s] is not None else f"{s} ?" for s, _ in ranked)
        return ranked, note

    def day_volume(self, symbol, now):
        """Shares traded today so far: the sum of today's finished 5-minute candles (Groww). None if unavailable."""
        b = self.broker
        if not hasattr(b, "candles"):
            return None
        try:
            rows = b.candles(symbol, now, 5) or []
            total = sum(c[5] for c in rows if len(c) > 5 and c[5])
            return total or None
        except Exception as e:
            self.log.warning("Day volume unavailable for %s: %s", symbol, e)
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
            held = {t["symbol"] for t in self._in_group(self.store.active_trades(), self.group(B.name))}   # paper longs and real trades apart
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
        if mine >= 1 and self._one_each_side_now():
            word = "long" if B.name == "long" else "short"
            return (f"first trades: 1 short + 1 long, so the 2nd {word} waits until a trade of the day has closed"
                    if during else f"1 {word} trade already open (1 per side until a trade of the day has closed)")
        total = getattr(self.cfg, "total_max_open", 0)
        if total and not B.own_slots:
            pooled = [t for t in self.store.active_trades()
                      if not getattr(self.books.get(t.get("book") or "main"), "own_slots", False)]
            if len(pooled) >= total:
                word = "short" if any(b.own_slots for b in self.books.values()) else "long + short"
                return (f"max {total} open trades reached, {word}" if during
                        else f"{len(pooled)} trade(s) already open, {word} (max {total})")
        return None

    def _one_each_side_now(self):
        """FIRST_ONE_EACH_SIDE with the long side on: until any trade of today has closed, each side holds at most 1
        trade (the first trades are 1 short + 1 long); after that, a free slot goes to whichever side signals."""
        if not getattr(self.cfg, "first_one_each_side", False) or len(self.books) < 2:
            return False
        today = self.now().date().isoformat()
        return not any(t["status"] == "CLOSED" for t in self.store.trades_on(today))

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
        grp = self.group(B.name)
        if any(t.get("pending_reason") for t in self._in_group(self.store.active_trades(), grp)):
            return "pending exit needs reconciliation"
        unsure = self._unconfirmed_entries(grp, day)
        if unsure:
            return (f"waiting for Groww to confirm the earlier {', '.join(t['symbol'] for t in unsure)} entry "
                    f"order (new entries paused)")
        target = getattr(self.cfg, "stop_after_profit", 0) or 0
        if target:
            booked = self.day_pnl(now, live=False, group=grp)
            if booked >= target:
                return f"day profit target reached (booked ₹{booked:,.0f}, target ₹{target:,.0f}): no new trades today"
        locked = self._profit_locked(now, grp)
        if locked is not None:
            return (f"profit lock reached (today ₹{locked:,.0f}, lock ₹{self._lock_limit(grp):,.0f}): "
                    f"no new trades today")
        if grp == "paper" and getattr(self.cfg, "profit_lock_all", False):
            locked = self._profit_locked(now, "live")
            if locked is not None:
                return (f"short profit lock reached (today ₹{locked:,.0f}, lock ₹{self._lock_limit('live'):,.0f}): "
                        f"no new long trades today")
        hit = self._loss_limit_hit(now, grp)
        if hit is not None:
            return f"daily loss limit hit (today ₹{hit:,.0f}, limit −₹{self.cfg.daily_loss_limit:,.0f})"
        limit = self.cfg.daily_loss_limit
        if limit:
            # a new trade costs its charges the moment it opens: no entry when that alone would hit the limit
            from dashboard import charges
            notional = self.cfg.margin_per_trade * self.cfg.leverage
            cost = charges(B.side if B else "SELL", 1000.0, 1000.0, notional / 1000.0)
            today = self.day_pnl(now, live=True, group=grp)
            if today - cost <= -limit:
                return (f"too close to the daily loss limit (today ₹{today:,.0f}, limit −₹{limit:,.0f}): "
                        f"a new trade's charges (~₹{cost:,.0f}) alone would hit it")
        taken = self.store.count_trades(day, B.name)
        if taken >= B.max_per_day:
            return f"already took {B.max_per_day} trade(s) today"
        total = getattr(self.cfg, "total_max_per_day", 0)
        if total and self._group_count(day, grp) >= total:
            return f"already took {total} trade(s) today" + (" (paper longs)" if grp == "paper" else ", long + short")
        if getattr(self.cfg, "total_stop_after_loss", False):
            closed = [t for t in self._in_group(self.store.trades_on(day), grp) if t["status"] == "CLOSED"]
            allowed = getattr(self.cfg, "total_losses_allowed", 1) or 1
            lost = sum(1 for t in closed if not self._won(t))
            if lost >= allowed:
                return ("a trade lost today: no more trades (long + short)" if allowed == 1
                        else f"{lost} trades lost today: no more trades (long + short)")
            first = self.cfg.total_initial_trades
            if first and self._group_count(day, grp) >= first and self._in_group(self.store.active_trades(), grp):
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

    QUOTE_STALE_SECONDS = 120   # an open trade without a Groww price for this long blocks new entries

    def _unpriced_open(self, group, now, live=False):
        """Open trades of the group whose live price can't be read now and whose last good price is older than
        QUOTE_STALE_SECONDS (unknown, e.g. after a restart: counted from the entry): the daily loss limit can't see
        their real P&L. Skipped only when there is no live price feed at all (paper without Groww keys).
        live: a price was just read for another stock (the feed is working)."""
        seen = self.__dict__.setdefault("_last_px", {})
        when = self.__dict__.setdefault("_last_px_at", {})
        feed = live or bool(when) or getattr(self.broker, "live_feed", True)
        blind = []
        for t in self._in_group(self.store.active_trades(), group):
            try:
                with self._on(t.get("book")):
                    px = self.broker.ltp(t["symbol"])
            except Exception:
                px = None
            if px and math.isfinite(px) and px > 0:
                seen[t["id"]], when[t["id"]] = px, now
                continue
            at = when.get(t["id"])
            if at is None and not feed:
                continue   # no live prices at all (paper without Groww keys): nothing to compare with
            if at is None and t.get("entry_time"):
                at = datetime.fromisoformat(t["entry_time"])
            if at is None or (now - at).total_seconds() > self.QUOTE_STALE_SECONDS:
                blind.append(t["symbol"])
        return blind

    def _group_count(self, day, grp):
        """Trades taken today by the books of this group (paper longs and live trades count apart)."""
        return sum(self.store.count_trades(day, b) for b in self.books if self.group(b) == grp)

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

    def _risen_5days(self, symbol, run5):
        """LONG_MAX_5DAY_RISE: reason to skip a long whose stock already rose that % or more over the last 5 trading
        days, else None. Without daily candles (run5 None) it is traded, as the other price checks do."""
        limit = getattr(self.cfg, "long_max_rise5", 0) or 0
        if not limit or run5 is None:
            if limit:
                self.log.warning("Can't check the 5-day rise of %s (no daily candles); trading it anyway", symbol)
            return None
        return f"rose {run5:.1f}% in the last 5 days (limit {limit:g}%)" if run5 >= limit else None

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

    def _too_stretched(self, symbol, st):
        """Reason to skip if the stock already moved MAX_STRETCH or more normal daily ranges our way today, else None.
        Unknown stretch (Groww has no daily data): trade it anyway, as the other price checks do."""
        limit = getattr(self.cfg, "max_stretch", 0) or 0
        if not limit:
            return None
        if st is None:
            self.log.warning("Can't check MAX_STRETCH for %s (no daily data from Groww); trading it anyway", symbol)
            return None
        return f"stretch {st:.2f}, limit {limit:g}" if st >= limit else None

    def _already_moved(self, symbol, side=None):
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
        return None

    CIRCUIT_GAP_PCT = 1.0

    def _near_circuit(self, symbol, side):
        """Reason to skip a stock within CIRCUIT_GAP_PCT of the circuit we'd trade into (lower for a short, upper
        for a long), or (SKIP_CIRCUIT_TOUCHED) whose price touched that circuit today, else None. There it often can't fill, and Groww rejects the market order (RMS circuit breach)."""
        f = getattr(self.broker, "circuit_limits", None)
        if not f or not getattr(self.cfg, "circuit_checks", True):
            return None
        try:
            c = f(symbol)
        except Exception as e:   # fail closed: never trade a stock whose circuit couldn't be checked
            self.log.warning("Circuit limits unavailable for %s: %s; skipping it", symbol, e)
            return f"circuit check failed ({type(e).__name__}): skipped to be safe"
        if not c:
            return None
        self._remember_circuit(symbol, c)
        lo, hi, last = c[:3]
        day_lo, day_hi = (tuple(c[3:5]) + (None, None))[:2]
        est = ", estimated" if len(c) > 5 and c[5] else ""   # Simulator: limits worked out from the band
        gap = getattr(self.cfg, "circuit_gap_pct", self.CIRCUIT_GAP_PCT) / 100
        touched = getattr(self.cfg, "skip_circuit_touched", False)
        if side == "SELL":
            if last <= lo * (1 + gap):
                return f"at lower circuit (₹{last:,.2f}, limit ₹{lo:,.2f}{est})"
            if touched and day_lo and day_lo <= lo * 1.0005:
                return f"touched lower circuit today (low ₹{day_lo:,.2f}, limit ₹{lo:,.2f}{est})"
        if side == "BUY":
            if last >= hi * (1 - gap):
                return f"at upper circuit (₹{last:,.2f}, limit ₹{hi:,.2f}{est})"
            if touched and day_hi and day_hi >= hi * 0.9995:
                return f"touched upper circuit today (high ₹{day_hi:,.2f}, limit ₹{hi:,.2f}{est})"
        return None

    BANDS = (0.02, 0.05, 0.10, 0.20)   # NSE's price bands

    def _remember_circuit(self, symbol, c):
        """Keep the real circuit limits Groww gave the live bot, so a Simulator replay of this day uses the same
        ones (Groww's history has none, and its quote after the close can differ)."""
        if self.quiet or not c or (len(c) > 5 and c[5]):
            return
        try:
            if c[1] > c[0] > 0:
                self.store.save_circuit(self.now().date().isoformat(), symbol, c[0], c[1])
        except Exception as e:
            self.log.warning("Could not keep circuit limits of %s: %s", symbol, e)

    def _past_lower_circuit(self, symbol, now, side="SELL"):
        """SKIP_LOWER_CIRCUIT_DAYS: reason to skip a short that hit its lower circuit (a long: its upper circuit, the
        mirror) on any of the last
        N trading days, else None. Groww's history has no circuit limits, so each day's limit is ESTIMATED as that day's
        previous close minus the stock's band today. Without daily candles or a band the stock is traded (logged)."""
        n = int(getattr(self.cfg, "skip_lower_circuit_days", 0) or 0)
        if not n:
            return None
        try:
            stats = self.broker.daily_stats(symbol, now.date())
            c = self.broker.circuit_limits(symbol) if hasattr(self.broker, "circuit_limits") else None
            self._remember_circuit(symbol, c)
        except Exception as e:   # fail closed, like the circuit check
            self.log.warning("Past circuit check failed for %s: %s; skipping it", symbol, e)
            return f"past-circuit check failed ({type(e).__name__}): skipped to be safe"
        bars = (stats or {}).get("bars") or []
        if len(bars) < 2 or not c or not (c[1] > c[0] > 0):
            self.log.warning("Can't check past lower circuits for %s (no daily candles or circuit band); trading it anyway",
                             symbol)
            return None
        raw = (c[1] - c[0]) / (c[1] + c[0])
        near = min(self.BANDS, key=lambda b: abs(b - raw))
        band = near if abs(near - raw) < 0.006 else raw
        for i in range(max(1, len(bars) - n), len(bars)):
            if side == "BUY":
                day, high = bars[i][0], bars[i][2]
                limit = bars[i - 1][3] * (1 + band)
                if high >= limit * 0.999 - 0.05:
                    d = datetime.strptime(day, "%Y-%m-%d")
                    return f"hit upper circuit on {d:%d %b} (high ₹{high:,.2f}, limit about ₹{limit:,.2f})"
                continue
            day, low = bars[i][0], bars[i][1]
            limit = bars[i - 1][3] * (1 - band)
            if low <= limit * 1.001 + 0.05:
                d = datetime.strptime(day, "%Y-%m-%d")
                return f"hit lower circuit on {d:%d %b} (low ₹{low:,.2f}, limit about ₹{limit:,.2f})"
        return None

    def quantity(self, price, margin=None):
        """Fixed margin per trade: qty = margin x leverage / price, rounded down."""
        return math.floor((margin or self.cfg.margin_per_trade) * self.cfg.leverage / price)

    def account_free_margin(self, B):
        """Rupees free in the Groww account for this side's next trade. A real (live) side: Groww's free intraday
        margin now. A paper side: the Groww balance (paper trades don't touch it) minus the margin its open paper
        trades hold. None if Groww can't say."""
        if not self.is_paper(B.name):
            return self.broker.available_margin()
        src = getattr(self.broker, "data", None) or self.broker   # paper: the Groww login used for prices
        f = getattr(src, "available_margin", None)
        bal = f() if f else None
        if bal is None:
            return None
        used = sum((t.get("entry_price") or 0) * (t.get("qty") or 0) / (self.cfg.leverage or 1)
                   for t in self._in_group(self.store.active_trades(), self.group(B.name)))
        return bal - used

    def groww_balance(self, max_age=60):
        """MARGIN_FROM_BALANCE: the Groww account's intraday margin (free + what the bot's real open trades hold),
        read at most once a minute. Paper: Groww's free margin as it is (paper trades don't touch it). None if
        Groww can't say."""
        c = getattr(self, "_balance_cache", None)
        if c and time.time() - c[0] < max_age:
            return c[1]
        src = self.broker if not self.cfg.dry_run else (getattr(self.broker, "data", None) or self.broker)
        f = getattr(src, "available_margin", None)
        try:
            bal = f() if f else None
        except Exception as e:
            self.log.warning("Groww balance check failed (%s)", type(e).__name__)
            bal = None
        if bal is not None and not self.cfg.dry_run:
            bal += sum((t.get("entry_price") or 0) * (t.get("qty") or 0) / (self.cfg.leverage or 1)
                       for t in self._in_group(self.store.active_trades(), "live"))
        self._balance_cache = (time.time(), bal)
        return bal

    def slots_left(self, B):
        """Trades this side may still open now (at least 1)."""
        left = B.max_open - len(self.store.active_trades(B.name))
        total = getattr(self.cfg, "total_max_open", 0)
        if total and not B.own_slots:
            pooled = [t for t in self.store.active_trades()
                      if not getattr(self.books.get(t.get("book") or "main"), "own_slots", False)]
            left = min(left, total - len(pooled))
        return max(1, left if left < 999 else 1)   # 999 = no limit on open trades: one trade's worth

    def trade_margin(self, B):
        """(margin for this side's next trade, note). MARGIN_FROM_BALANCE: Groww free margin / slots left, so the
        account's money is spread evenly over the open-trade slots. The result is kept as the margin per trade
        (dashboard, Simulator and trial replay use it too). Groww can't say: the last known margin per trade."""
        if not getattr(self.cfg, "margin_from_balance", False):
            return self.cfg.margin_per_trade, ""
        # Only the live group keeps its result in cfg.margin_per_trade (dashboard, charges estimate, replays use it).
        # The paper longs (LONG_PAPER) keep theirs apart, so their sizing never changes the live side's numbers.
        live = self.group(B.name) == "live"
        if not hasattr(self, "_paper_margin"):
            self._paper_margin = {}
        last = self.cfg.margin_per_trade if live else self._paper_margin.get(B.name, self.cfg.margin_per_trade)
        try:
            free = self.account_free_margin(B)
        except Exception as e:
            self.log.warning("Groww balance check failed (%s); using ₹%s a trade", e, f"{last:,.0f}")
            free = None
        if not free or free <= 0:
            return last, "Groww balance unavailable: last margin per trade"
        left = self.slots_left(B)
        margin = round(free / left, 2)
        if live:
            self.cfg.margin_per_trade = margin
        else:
            self._paper_margin[B.name] = margin
        return margin, f"Groww free ₹{free:,.0f} ÷ {left} slot(s)"

    def paper_free_margin(self, group="live"):
        """Paper mode with PAPER_CAPITAL: that capital minus the margin the open paper trades hold, like Groww's
        free intraday margin. None (no limit) when PAPER_CAPITAL isn't set."""
        cap = getattr(self.cfg, "paper_capital", 0) or 0
        if cap <= 0:
            return None
        used = sum((t.get("entry_price") or 0) * (t.get("qty") or 0) / self.cfg.leverage
                   for t in self._in_group(self.store.active_trades(), group))   # paper longs: their own capital
        return cap - used

    def sizing(self, symbol, side, price, margin=None):
        """(qty, margin per share, how). With MARGIN_FROM_GROWW, Groww's margin calculator says what one share
        of this stock really needs intraday (its own leverage); otherwise, or if Groww can't say, LEVERAGE is used."""
        margin = margin or self.cfg.margin_per_trade
        if getattr(self.cfg, "margin_from_groww", False):
            guess = max(1, self.quantity(price, margin))
            try:
                per_share = self.broker.margin_per_share(symbol, side, price, guess)
            except Exception as e:
                self.log.warning("Groww margin check failed for %s (%s); using leverage %g", symbol, e, self.cfg.leverage)
                per_share = None
            if per_share and per_share > 0:
                return (math.floor(margin / per_share), per_share,
                        f"Groww leverage {price / per_share:.1f}x")
            return (self.quantity(price, margin), price / self.cfg.leverage,
                    f"Groww margin unavailable, used {self.cfg.leverage:g}x")
        return self.quantity(price, margin), price / self.cfg.leverage, f"{self.cfg.leverage:g}x"

    @staticmethod
    def tick_size(price):
        """A step that is valid on NSE for this price (multiples of the exchange tick)."""
        return 0.1 if price < 5000 else 0.5 if price < 10000 else 1.0 if price < 20000 else 5.0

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
        with self._on(trade.get("book")):
            return self._place_stop(trade)

    def _place_stop(self, trade):
        """Place the emergency stop-loss for an open trade. Returns True if it is in place."""
        if not self.cfg.stop_loss_pct or trade.get("sl_order_id"):
            return True
        exit_side = "BUY" if trade["side"] == "SELL" else "SELL"
        trigger = self.stop_price(trade["entry_price"], trade["side"])
        if trade.get("sl_ref"):
            # an earlier stop-loss order got no answer: Groww may have it anyway. Look it up by its reference
            # before sending another one, so the position never gets two stop-losses (both firing = a new position)
            found = self._sent_stop(trade)
            if found is None:
                return False   # not sure yet: look again on the next check
            if found:
                self.store.update_trade(trade["id"], sl_order_id=found, sl_price=trigger, sl_ref=None)
                trade.update(sl_order_id=found, sl_price=trigger, sl_ref=None)
                self.log.info("Stop-loss of %s found at Groww by its reference (%s)", trade["symbol"], found)
                return True
        qty = trade["qty"]
        try:   # never protect more shares than are really held (e.g. after a part fill)
            net = self.broker.net_position(trade["symbol"])
        except Exception:
            net = None
        if net and ((trade["side"] == "SELL" and net < 0) or (trade["side"] == "BUY" and net > 0)):
            qty = min(qty, abs(net))
        ref = uuid.uuid4().hex[:12]
        self.store.update_trade(trade["id"], sl_ref=ref)   # saved BEFORE sending: survives a lost reply and a restart
        trade["sl_ref"] = ref
        try:
            oid = self.broker.stop_loss_order(trade["symbol"], exit_side, qty, trigger, ref,
                                              limit=self.stop_limit(trigger, exit_side))
        except Exception as e:
            self.log.exception("Stop-loss order failed for %s", trade["symbol"])
            if trade["id"] not in self._warned_stop_fail:
                self._warned_stop_fail.add(trade["id"])
                self.notify(f"WARNING: stop-loss order for {trade['symbol']} failed ({e}). Retrying; "
                            f"the signal exit still works.")
            return False
        self.store.update_trade(trade["id"], sl_order_id=oid, sl_price=trigger, sl_ref=None)
        trade.update(sl_order_id=oid, sl_price=trigger, sl_ref=None)
        return True

    def _watch_orphan_stop(self, trade):
        refs = json.loads(self.store.get_setting("orphan_stops") or "[]")
        if any(o["ref"] == trade["sl_ref"] for o in refs):
            return
        refs.append(dict(ref=trade["sl_ref"], symbol=trade["symbol"], book=trade.get("book") or "main",
                         day=self.now().date().isoformat()))
        self.store.set_setting("orphan_stops", json.dumps(refs))

    def _check_orphan_stops(self):
        """Every 15 s, today: stop-loss orders whose reply was lost and that were never found. If one shows up at
        Groww after its trade closed, cancel it (if it fired, it opened a position: warn)."""
        raw = self.store.get_setting("orphan_stops")
        if not raw or time.monotonic() - self.__dict__.get("_orphan_at", float("-inf")) < 15:
            return
        self._orphan_at = time.monotonic()
        today, keep = self.now().date().isoformat(), []
        for o in json.loads(raw):
            if o["day"] != today:
                continue
            try:
                with self._on(o["book"]):
                    oid = self.broker.resolve_reference(o["ref"])
                    if not oid:
                        keep.append(o)
                        continue
                    status = self._cancel_stop(oid)
            except Exception as e:
                self.log.warning("Check of the lost stop-loss of %s failed: %s", o["symbol"], e)
                keep.append(o)
                continue
            if status in FILLED:
                self.notify(f"URGENT: a lost stop-loss order of {o['symbol']} showed up at Groww and FILLED after "
                            f"the trade was closed: check the Groww app for an open {o['symbol']} position.")
            elif status in DEAD:
                self.notify(f"A lost stop-loss order of {o['symbol']} showed up at Groww after the trade closed: "
                            f"cancelled it.")
            else:
                keep.append(o)
        self.store.set_setting("orphan_stops", json.dumps(keep) if keep else "")

    STOP_LOOKUP_GRACE_SECONDS = 15   # how long a stop-loss with no answer is looked up before it counts as never sent
    ENTRY_LOOKUP_GRACE_SECONDS = 60  # the same for an entry order with no answer (new entries pause meanwhile)

    def _sent_stop(self, trade):
        """The stop-loss sent earlier with trade["sl_ref"]: its order id if Groww has it (and it is not cancelled or
        rejected), False if it was never placed, None if that can't be told yet (lookup failed, or Groww may still be
        catching up: an order that is not found counts as never sent only after STOP_LOOKUP_GRACE_SECONDS)."""
        ref = trade["sl_ref"]
        resolve = getattr(self.broker, "resolve_reference", None)
        if not resolve:
            return False
        try:
            oid = resolve(ref)
            status = self.broker.order_state(oid)[0] if oid else ""
        except Exception as e:
            self.log.warning("Could not look up the stop-loss %s of %s: %s", ref, trade["symbol"], e)
            return None
        if oid:
            return False if status in DEAD else oid
        first = self.__dict__.setdefault("_stop_lookups", {}).setdefault(ref, time.monotonic())
        if time.monotonic() - first < self.STOP_LOOKUP_GRACE_SECONDS:
            return None
        # counted as never placed; but it may only be hidden: keep watching its reference all day and cancel it if
        # it shows up, so a replacement stop never leaves two stop-losses on one position
        self._watch_orphan_stop(trade)
        return False

    def enter(self, symbol, alert_price, scan, now, B=None, **kw):
        with self._on((B or self.books["main"]).name):
            return self._enter(symbol, alert_price, scan, now, B, **kw)

    def _enter(self, symbol, alert_price, scan, now, B=None, note=None, stretch=None, nifty_range=None, run5=None,
               signal_candle=None):
        B = B or self.books["main"]
        side = B.side
        try:
            live = self.broker.ltp(symbol)
        except Exception as e:
            self.log.warning("Live price failed for %s (%s); using Chartink price", symbol, e)
            live = None
        price = live or alert_price
        blind = self._unpriced_open(self.group(B.name), now, live=bool(live))
        if blind:   # the loss limit can't see these trades' real P&L: don't add more risk on top
            return (f"no entry: no fresh Groww price for open {', '.join(blind)} for over "
                    f"{self.QUOTE_STALE_SECONDS}s (new entries wait until prices are back)")
        if not price or not math.isfinite(price) or price <= 0:
            return f"no entry: no price for {symbol}"
        bare = self._unprotected_open(self.group(B.name))
        if bare:   # a stop-loss was rejected / failed: protect what is open before adding more risk
            return (f"no entry: open {', '.join(bare)} has no stop-loss at Groww yet "
                    f"(new entries wait until it is in place)")
        margin, note = self.trade_margin(B)
        qty, per_share, how = self.sizing(symbol, side, price, margin)
        if note:
            how = f"{how}, ₹{margin:,.0f} margin: {note}"
        if qty < 1:
            return f"no entry: margin too small for 1 share of {symbol} @ {price} ({how})"
        need = per_share * qty
        if not self.is_paper(B.name) and not getattr(self.cfg, "margin_from_groww", False) \
                and hasattr(self.broker, "margin_per_share"):
            # the size stays MARGIN_PER_TRADE x LEVERAGE, but Groww gives many stocks less than 5x: check the margin
            # Groww will really block for this stock, so a short account skips cleanly instead of being rejected
            try:
                real = self.broker.margin_per_share(symbol, side, price, qty)
            except Exception as e:
                self.log.warning("Groww margin check failed for %s (%s); using leverage %g", symbol, e, self.cfg.leverage)
                real = None
            if real and real > 0:
                need = real * qty
        try:
            free = (self.paper_free_margin(self.group(B.name)) if self.cfg.dry_run and getattr(self.cfg, "paper_capital", 0)
                    else self.broker.available_margin())
        except Exception as e:  # can't read it: don't guess with real money
            self.log.warning("Margin check failed (%s); entry skipped", e)
            return f"no entry: margin check failed ({type(e).__name__}): skipped to be safe"
        if free is not None and free < need:
            where = "your paper account" if self.cfg.dry_run and getattr(self.cfg, "paper_capital", 0) else "Groww"
            self.notify(f"SKIPPED {symbol}: not enough margin in {where} (needs ~₹{need:,.0f}, free ₹{free:,.0f})")
            return f"no entry: not enough margin for {symbol} (needs ~₹{need:,.0f}, free ₹{free:,.0f})"
        over = self._risk_over_limit(B, price, qty, now)
        if over:
            return f"no entry: {over}"
        late = self._entry_blocked(self.now(), B)
        if late:   # the checks above took time (prices, margin): e.g. the entry window may have closed meanwhile
            return f"no entry: {late}"
        order_id = None
        ref = uuid.uuid4().hex[:12]
        # saved BEFORE the order is sent: if the bot dies right after Groww takes it, the restart finds this
        # unconfirmed entry (by its reference) instead of forgetting a live position
        intent = self.store.add_trade(
            day=now.date().isoformat(), symbol=symbol, side=side, qty=qty, scan_name=scan,
            entry_time=now.isoformat(timespec="seconds"), last_signal_at=now.isoformat(timespec="seconds"),
            status="FAILED", note="order being sent to Groww", book=B.name, entry_ref=ref, entry_price=price)
        try:
            order_id = self.broker.market_order(symbol, side, qty, ref)
            filled, avg = self.broker.wait_for_fill(order_id)
            if not filled:   # Groww said "filled" without a quantity: never assume, read the position instead
                filled = self._filled_from_position(symbol, side, qty)
        except Exception as e:
            late = self._late_entry(symbol, side, order_id, qty, ref, err=e)
            if late and late[0] == "UNSURE":   # can't tell if Groww has it: pause new entries until it is found out
                return self._entry_failed(symbol, side, qty, scan, now, B, e, ref=ref, order_id=late[1], price=price,
                                          intent=intent)
            if late:   # Groww answered slowly but the order DID fill: track it like any trade (with a stop-loss)
                filled, avg = late
                self.notify(f"WARNING: Groww was slow to confirm the {symbol} entry ({e}); the order filled "
                            f"(x{filled}), so the bot is managing it with a stop-loss.")
            else:
                return self._entry_failed(symbol, side, qty, scan, now, B, e, intent=intent)
        return self._record_entry(symbol, side, filled, avg or price, scan, now, B, note, stretch, nifty_range,
                                  run5, signal_candle, per_share, how, intent=intent)

    def _unprotected_open(self, group):
        """Symbols of the group's open trades that should have a stop-loss order at Groww and don't."""
        if not self.cfg.stop_loss_pct:
            return []
        return [t["symbol"] for t in self._in_group(self.store.active_trades(), group)
                if t.get("status") == "OPEN" and not t.get("sl_order_id")]

    def _risk_over_limit(self, B, price, qty, now):
        """RISK_WITHIN_LOSS_LIMIT: the reason to skip when the stop-losses of the group's open trades plus this new
        one could together lose more than what is left of the daily loss limit (today's P&L counted)."""
        limit = self.cfg.daily_loss_limit
        if not (getattr(self.cfg, "risk_within_loss_limit", False) and limit and self.cfg.stop_loss_pct):
            return None
        pct = self.cfg.stop_loss_pct / 100.0
        grp = self.group(B.name)
        open_risk = sum(t["entry_price"] * t["qty"] * pct for t in self._in_group(self.store.active_trades(), grp)
                        if t.get("status") == "OPEN")
        new_risk = price * qty * pct
        left = limit + min(0.0, self.day_pnl(now, live=True, group=grp))
        if open_risk + new_risk > left:
            return (f"stop-losses could lose ₹{open_risk + new_risk:,.0f} (open ₹{open_risk:,.0f} + this "
                    f"₹{new_risk:,.0f}), more than the ₹{left:,.0f} left of the daily loss limit")
        return None

    def _filled_from_position(self, symbol, side, qty):
        """Groww reported the entry as filled but gave no quantity. Take the shares from its open position (capped at
        the order size), so the stop-loss never covers more than we hold. If Groww can't say either, assume the whole
        order (the stop then matches what was sent) and warn."""
        try:
            net = abs(int(self.broker.net_position(symbol) or 0))
        except Exception as e:
            net = None
            self.log.warning("Position check after %s entry failed: %s", symbol, e)
        if net:
            if net < qty:
                self.notify(f"WARNING: Groww filled only {net} of {qty} {symbol} (it didn't say the quantity); "
                            f"the bot manages {net} shares.")
            return min(net, qty)
        self.notify(f"WARNING: Groww confirmed the {symbol} entry but not how many shares filled, and its position "
                    f"can't be read: the bot assumes all {qty}. Check the Groww app.")
        return qty

    MAX_FAILED_ENTRIES = 2   # a stock whose entry failed this many times today is skipped for the rest of the day

    @staticmethod
    def _lost_reply(e):
        """True unless the order error is an explicit refusal (e.g. Groww's "RMS: not allowed intraday"): a
        timeout, a broken or interrupted response or a Groww server error means the order may have been placed."""
        name = type(e).__name__
        if name == "GrowwAPITimeoutException" or "No order id in Groww response" in str(e):
            return True
        if name.startswith("GrowwAPI") and name.endswith("Exception"):   # Groww answered with an error
            return str(getattr(e, "code", "")).startswith("5")           # ...except a Groww server error
        from broker import BrokerError
        if type(e) in (RuntimeError, BrokerError):   # an explicit refusal (paper broker, or Groww's order status)
            return False
        return True   # anything else (broken / interrupted response, network error): not an explicit refusal

    def _late_entry(self, symbol, side, order_id, qty, ref=None, err=None):
        """After an entry error: (filled qty, avg price) if the order filled anyway, None if it surely did not, or
        ("UNSURE", order id) when that can't be told (the order is still live after a cancel, or neither the order nor
        the position can be read): new entries then pause until _reconcile_entries finds out. An order still
        waiting is cancelled, so it can't fill later without a stop-loss. When Groww's reply was lost (no order id),
        the order is looked up by its reference first, so a pending order can still be cancelled."""
        status = ""
        dead = False
        resolve = getattr(self.broker, "resolve_reference", None)
        if not order_id and ref and resolve:
            for wait in (0, 2):
                time.sleep(wait)
                try:
                    order_id = resolve(ref)
                except Exception as e:
                    self.log.warning("Could not look up the %s entry order %s: %s", symbol, ref, e)
                if order_id:
                    break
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
                dead = status in DEAD and not done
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
        if dead or (not order_id and err is not None and not self._lost_reply(err)):
            return None   # Groww said the order was rejected / cancelled with nothing filled
        # the order is still live, its state is unknown, or the reply was lost and nothing found by reference:
        # a zero (or unreadable) position right now doesn't prove it was never placed (Groww can show it late)
        return "UNSURE", order_id

    def _entry_failed(self, symbol, side, qty, scan, now, B, e, ref=None, order_id=None, price=None, intent=None):
        """Record a failed entry. With ref: Groww's answer was lost and it can't be told whether the order was
        placed: the trade is kept with its reference (entry_ref) and new entries in this group pause until
        _reconcile_entries finds the order (then the trade is managed) or confirms there is none."""
        f = dict(day=now.date().isoformat(), symbol=symbol, side=side, qty=qty, scan_name=scan,
                 entry_time=now.isoformat(timespec="seconds"), last_signal_at=now.isoformat(timespec="seconds"),
                 status="FAILED", note=str(e)[:500], book=B.name, entry_ref=ref, entry_order=order_id,
                 entry_price=price if ref else None)   # the price it was sent at: used if the order turns out filled
        if intent:
            self.store.update_trade(intent, **f)
        else:
            self.store.add_trade(**f)
        if ref:
            self.notify(f"URGENT: the {symbol} entry got no clear answer from Groww ({e}). The bot can't tell yet "
                        f"whether the order was placed, so NEW ENTRIES ARE PAUSED until it finds out (it keeps "
                        f"checking). Look at Groww orders and positions for {symbol}.")
            return f"entry unconfirmed: {e} (new entries paused until Groww confirms)"
        self.notify(f"Entry FAILED for {symbol}: {e}")
        return f"entry failed: {e}"

    def _unconfirmed_entries(self, group=None, day=None):
        day = day or self.now().date().isoformat()
        return [t for t in self._in_group(self.store.trades_on(day), group)
                if t["status"] == "FAILED" and t.get("entry_ref")]

    def _reconcile_entries(self):
        """Every 15 s: find out what happened to entries Groww gave no clear answer to (see _entry_failed). Found
        filled: the trade becomes OPEN and gets its stop-loss. Surely not placed: new entries resume."""
        last = self.__dict__.setdefault("_last_recon", {})
        for t in self._unconfirmed_entries():
            if time.monotonic() - last.get(t["id"], float("-inf")) < 15:
                continue
            last[t["id"]] = time.monotonic()
            try:
                with self._on(t.get("book")):
                    self._reconcile_entry(t)
            except Exception:
                self.log.exception("Check of the unconfirmed %s entry failed", t["symbol"])

    def _reconcile_entry(self, t):
        symbol, side = t["symbol"], t["side"]
        oid = t.get("entry_order")
        resolve = getattr(self.broker, "resolve_reference", None)
        try:
            if not oid and resolve:
                oid = resolve(t["entry_ref"])
                if oid:
                    self.store.update_trade(t["id"], entry_order=oid)
            status, done, avg = self.broker.order_state(oid) if oid else ("", 0, 0.0)
        except Exception as e:
            self.log.warning("Unconfirmed %s entry: Groww lookup failed (%s); checking again soon", symbol, e)
            return
        if oid:
            if status in FILLED or (status in DEAD and done):
                return self._adopt_entry(t, done or t["qty"], avg)
            if status in DEAD:
                return self._entry_cleared(t, f"Groww says the order was {status.lower()}")
            try:   # still waiting at Groww: cancel it, so it can't fill without a stop-loss
                self.broker.cancel(oid)
            except Exception as e:
                self.log.warning("Cancel of the unconfirmed %s entry %s: %s", symbol, oid, e)
            return
        try:
            net = self.broker.net_position(symbol)
        except Exception:
            net = None
        if net is None:
            return
        if (side == "SELL" and net < 0) or (side == "BUY" and net > 0):
            avg = None
            if hasattr(self.broker, "exit_avg"):
                try:
                    avg = self.broker.exit_avg(symbol, "BUY" if side == "SELL" else "SELL")
                except Exception:
                    avg = None
            return self._adopt_entry(t, min(abs(net), t["qty"]), avg)
        first = self.__dict__.setdefault("_recon_first", {}).setdefault(t["id"], time.monotonic())
        if time.monotonic() - first >= self.ENTRY_LOOKUP_GRACE_SECONDS:
            self._entry_cleared(t, "Groww has no such order and no position")

    def _adopt_entry(self, t, qty, avg):
        price = avg or None
        if not price:
            try:
                price = self.broker.ltp(t["symbol"])
            except Exception:
                price = None
        price = price or t.get("entry_price")
        self.store.update_trade(t["id"], status="OPEN", qty=qty, entry_price=price, entry_ref=None,
                                note=f"entry confirmed late at Groww ({t.get('note') or ''})"[:500])
        trade = self.store.get_trade(t["id"])
        self.place_stop(trade)
        self.notify(f"FOUND the {t['symbol']} entry at Groww after all (x{qty} @ {price or 0:.2f}): the bot is now "
                    f"managing it with a stop-loss. New entries resume."
                    + (" [PAPER]" if self.is_paper(t.get("book")) else ""))

    def _entry_cleared(self, t, why):
        self.store.update_trade(t["id"], entry_ref=None)
        self.notify(f"The unconfirmed {t['symbol']} entry was NOT placed ({why}). New entries resume.")

    def _record_entry(self, symbol, side, filled, entry, scan, now, B, note, stretch, nifty_range, run5,
                      signal_candle, per_share, how, intent=None):
        nifty_day, nifty_open = self.nifty_now()
        f = dict(
            day=now.date().isoformat(), symbol=symbol, side=side, qty=filled, scan_name=scan,
            nifty_day=nifty_day, nifty_open=nifty_open,
            entry_time=now.isoformat(timespec="seconds"), entry_price=entry,
            last_signal_at=now.isoformat(timespec="seconds"), status="OPEN", book=B.name, note=note, stretch=stretch,
            nifty_range=nifty_range, run5=None if run5 is None else round(run5, 2),
            signal_candle=None if signal_candle is None else round(signal_candle, 2),
            features=json.dumps(self._feat[symbol]) if self._feat.get(symbol) else None,
            model_score=(round(getattr(self, "_scores", {}).get(symbol), 2)
                         if getattr(self, "_scores", {}).get(symbol) is not None else None),
        )
        if intent:   # the saved order intent becomes the trade (one update: never two records of one order)
            self.store.update_trade(intent, entry_ref=None, **f)
            trade_id = intent
        else:
            trade_id = self.store.add_trade(**f)
        trade = self.store.get_trade(trade_id)
        self.place_stop(trade)
        word = "SHORT SOLD" if side == "SELL" else "BOUGHT"
        margin = per_share * filled
        sl = f" | stop-loss {trade['sl_price']:.2f}" if trade.get("sl_price") else ""
        self.notify(f"{word} {symbol} x{filled} @ {entry:.2f} (margin ~ ₹{margin:,.0f}, {how}){sl}"
                    + (" [PAPER]" if self.is_paper(B.name) else ""))
        return f"entered {side} {symbol} x{filled}" + (f" ({how})" if getattr(self.cfg, "margin_from_groww", False) else "")

    # ---------- exits ----------
    def _stop_hit(self, trade):
        """If the stop-loss order has filled, record the exit and return True."""
        status, done, avg = self.broker.order_state(trade["sl_order_id"])
        if status in FILLED:
            why = f"{self.cfg.stop_loss_pct:g}% stop-loss"
            self._close(trade, why, avg or trade["sl_price"])
            return True
        if status in DEAD and done and 0 < done < trade["qty"]:
            self._split_partial(trade, done, avg or trade.get("sl_price"))
        if status in DEAD:   # rejected (or cancelled outside the bot): the trade has no stop; place a new one
            self.log.warning("Stop-loss order of %s is %s: placing a new one", trade["symbol"], status)
            # Groww cancels the stop itself when you close the position in the app: record that, no warning
            # (only a minute after entry: Groww needs a moment to show a new position)
            settled = not trade.get("entry_time") or \
                self.now() - datetime.fromisoformat(trade["entry_time"]) >= timedelta(seconds=60)
            try:
                flat = settled and self._flat_in_groww(trade)
            except Exception:
                flat = False
            if flat:
                self.store.update_trade(trade["id"], sl_order_id=None)
                trade["sl_order_id"] = None
                return self._closed_in_groww(trade)
            if trade["id"] not in self._warned_stop_fail:
                self._warned_stop_fail.add(trade["id"])
                self.notify(f"WARNING: Groww shows the stop-loss of {trade['symbol']} as {status}. "
                            f"Placing a new one; the signal exit still works.")
            self.store.update_trade(trade["id"], sl_order_id=None)
            trade["sl_order_id"] = None
        return False

    def _split_partial(self, trade, done, price):
        """The stop-loss filled `done` shares and was then cancelled / rejected: record those shares as closed
        (so the day's P&L and loss limit include them) and keep the trade open for the rest only, so the new
        stop-loss covers the remaining shares, never more."""
        keep = ("day", "symbol", "side", "scan_name", "entry_time", "entry_price", "last_signal_at", "book",
                "nifty_day", "nifty_open")
        self.store.add_trade(**{k: trade.get(k) for k in keep}, qty=done, status="CLOSED",
                             exit_time=self.now().isoformat(timespec="seconds"), exit_price=price,
                             exit_reason=f"{self.cfg.stop_loss_pct:g}% stop-loss (part filled)",
                             note=f"part of trade {trade['id']}")
        rest = trade["qty"] - done
        self.store.update_trade(trade["id"], qty=rest)
        trade["qty"] = rest
        self.notify(f"WARNING: the stop-loss of {trade['symbol']} filled {done} shares and was then cancelled; "
                    f"recorded those, and the bot is protecting the other {rest}.")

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
        with self.lock, self._on(trade.get("book")):
            current = self.store.get_trade(trade["id"])
            if current["status"] != "OPEN":
                return True
            if not current.get("pending_reason"):
                self.store.update_trade(current["id"], pending_reason=reason)
            return self._exit(current, current.get("pending_reason") or reason, prices)

    def _flat_now(self, symbol):
        """True when the broker shows no position left in `symbol`: the exit order did its job even if the order's
        reported filled quantity looks odd, so the trade can close instead of freezing new entries for the day."""
        try:
            return self.broker.net_position(symbol) == 0
        except Exception:
            return False

    def _exit(self, trade, reason, prices=None):
        symbol, side = trade["symbol"], trade["side"]
        exit_side = "BUY" if side == "SELL" else "SELL"
        try:
            sent = trade.get("pending_order") or self._exit_orders.get(trade["id"])
            ref = trade.get("exit_ref")
            if ref and not sent:
                resolve = getattr(self.broker, "resolve_reference", None)
                sent = resolve(ref) if resolve else None
                if not sent:
                    raise RuntimeError(f"exit {ref} unresolved, verify broker orders before intervening")
                self.store.update_trade(trade["id"], pending_order=sent)
                self._exit_orders[trade["id"]] = sent
            if sent:   # an exit order from an earlier attempt: never send a second one while it may still fill
                status, done, avg = self.broker.order_state(sent)
                if status in FILLED:
                    if done != trade.get("exit_qty") and not self._flat_now(symbol):
                        raise RuntimeError(f"exit {sent} filled quantity needs reconciliation")
                    self._exit_orders.pop(trade["id"], None)
                    self._pending_exit.pop(trade["id"], None)
                    self._close(trade, reason, avg or self._price_now(trade, prices))
                    return True
                if status not in DEAD:
                    raise RuntimeError(f"exit order {sent} still {status or 'pending'} at Groww")
                if done:
                    raise RuntimeError(f"partial exit {sent} requires manual reconciliation")
                self.store.update_trade(trade["id"], pending_order=None, exit_ref=None, exit_qty=None)
                self._exit_orders.pop(trade["id"], None)
            if trade.get("sl_ref") and not trade.get("sl_order_id"):
                # a stop-loss whose reply was lost may be live at Groww: find it, so it gets cancelled below
                found = self._sent_stop(trade)
                if found is None:   # not sure yet (lookup failed, or Groww may still be catching up): retry soon
                    raise RuntimeError(f"stop-loss {trade['sl_ref']} unconfirmed at Groww; checking again")
                if found:
                    self.store.update_trade(trade["id"], sl_order_id=found, sl_ref=None)
                    trade.update(sl_order_id=found, sl_ref=None)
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
                ref = uuid.uuid4().hex[:12]
                self.store.update_trade(trade["id"], exit_ref=ref, exit_qty=qty)
                try:
                    order_id = self.broker.market_order(symbol, exit_side, qty, ref)
                except RuntimeError:
                    # Only a synchronous local paper rejection can be retried without a broker lookup.
                    from broker import PaperBroker
                    if (self.is_paper(trade.get("book")) and isinstance(self.broker, PaperBroker)
                            and self.broker.net_position(symbol) == net):
                        self.store.update_trade(trade["id"], exit_ref=None, exit_qty=None)
                    raise
                self._exit_orders[trade["id"]] = order_id
                self.store.update_trade(trade["id"], pending_order=order_id)
                done, avg = self.broker.wait_for_fill(order_id)
                if done != qty and not self._flat_now(symbol):
                    raise RuntimeError(f"exit {order_id} filled quantity needs reconciliation")
                self._exit_orders.pop(trade["id"], None)
        except Exception as e:
            self.log.exception("Exit failed for %s", symbol)
            self._pending_exit[trade["id"]] = reason
            if trade["id"] not in self._warned_exit_fail:
                self._warned_exit_fail.add(trade["id"])
                self.notify(f"URGENT: could not exit {symbol} ({e}). Check Groww orders and net quantity before intervening.")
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
        try:
            day = self.day_pnl(live=False)
            closed = sum(1 for t in self.store.trades_on(self.now().date().isoformat()) if t["status"] == "CLOSED")
            pnl += f"\nDay so far: ₹{day:,.0f} after charges ({closed} closed)"
        except Exception as e:
            self.log.warning("Day P&L unavailable: %s", e)
        self.notify(f"EXITED {symbol} ({reason}){pnl}" + (" [PAPER]" if self.is_paper(trade.get("book")) else ""))

    # ---------- daily loss limit ----------
    def day_pnl(self, now=None, live=True, group=None):
        """Today's P&L after estimated charges: closed trades + (if live) open trades at the current price.
        group: only that group's trades ("live" / "paper", see group())."""
        from dashboard import charges
        now = now or self.now()
        total = 0.0
        for t in self._in_group(self.store.trades_on(now.date().isoformat()), group):
            if t["status"] == "CLOSED":
                price = t.get("exit_price")
            elif t["status"] == "OPEN" and live:
                try:
                    price = self.broker.ltp(t["symbol"])
                except Exception:
                    price = None
                # a failed price must not hide an open loss from the daily loss limit: use the last good one
                seen = self.__dict__.setdefault("_last_px", {})
                if price:
                    seen[t["id"]] = price
                    self.__dict__.setdefault("_last_px_at", {})[t["id"]] = self.now()
                else:
                    price = seen.get(t["id"])
            else:
                continue
            if not (price and t.get("entry_price")):
                continue
            sign = -1 if t["side"] == "SELL" else 1
            total += sign * (price - t["entry_price"]) * t["qty"] - charges(t["side"], t["entry_price"], price, t["qty"])
        return total

    def status_text(self, now=None, title="📊 Today"):
        """Open positions (live P&L) and closed trades of today, with the day's P&L after charges: the Telegram
        /status reply and the end-of-day summary."""
        from dashboard import charges
        now = now or self.now()
        day = now.date().isoformat()
        every = self.store.trades_on(day)
        trades = self._in_group(every, "live") if self.paper_books else every   # paper longs: one line below
        live = [t for t in trades if t["status"] == "OPEN"]
        closed = [t for t in trades if t["status"] == "CLOSED" and t.get("exit_price") and t.get("entry_price")]

        def net(t, price):
            sign = -1 if t["side"] == "SELL" else 1
            return sign * (price - t["entry_price"]) * t["qty"] - charges(t["side"], t["entry_price"], price, t["qty"])

        def word(t):
            return "SHORT" if t["side"] == "SELL" else "LONG"

        lines = [f"{title} {now:%d %b %H:%M}" + (" [PAPER]" if self.cfg.dry_run else "")]
        total, open_total = 0.0, 0.0
        lines.append(f"\nOpen ({len(live)}):" if live else "\nOpen: none")
        for t in live:
            try:
                px = self.broker.ltp(t["symbol"])
            except Exception:
                px = None
            if px and t.get("entry_price"):
                n = net(t, px)
                open_total += n
                lines.append(f"• {t['symbol']} {word(t)} x{t['qty']} @ {t['entry_price']:.2f}, now {px:.2f}: ₹{n:,.0f}")
            else:
                lines.append(f"• {t['symbol']} {word(t)} x{t['qty']} @ {t.get('entry_price') or 0:.2f} (no live price)")
        lines.append(f"\nClosed ({len(closed)}):" if closed else "\nClosed: none")
        wins = 0
        for t in closed:
            n = net(t, t["exit_price"])
            total += n
            wins += n > 0
            when = (t.get("exit_time") or "")[11:16]
            lines.append(f"• {t['symbol']} {word(t)} {t['entry_price']:.2f} → {t['exit_price']:.2f}: ₹{n:,.0f}"
                         + (f" ({t.get('exit_reason')}, {when})" if t.get("exit_reason") else ""))
        lines.append("")
        if closed:
            lines.append(f"Booked: ₹{total:,.0f} ({wins} won, {len(closed) - wins} lost)")
        if live:
            lines.append(f"Open P&L: ₹{open_total:,.0f}")
        lines.append(f"Day P&L: ₹{total + open_total:,.0f} after charges")
        if self.paper_books:
            pt = [t for t in self._in_group(every, "paper") if t["status"] in ("OPEN", "CLOSED")]
            lines.append(f"Paper longs (no real orders): ₹{self.day_pnl(now, group='paper'):,.0f} on "
                         f"{len(pt)} trade(s)")
        return "\n".join(lines)

    SUMMARY_DELAY_MINUTES = 5

    # ---------- monitoring: morning check, unknown positions, loss warning, no alerts, weekly summary ----------
    def _once(self, key, now):
        """True the first time today for this key (stored, so a restart doesn't repeat a message)."""
        day = now.date().isoformat()
        if self.store.get_setting(key) == day:
            return False
        self.store.set_setting(key, day)
        return True

    @staticmethod
    def _due(now, at, late_minutes=30):
        due = datetime.combine(now.date(), at)
        clock = now.replace(tzinfo=None)
        return now.weekday() < 5 and due <= clock < due + timedelta(minutes=late_minutes)

    def ready_time(self):
        at = getattr(self.cfg, "ready_time", None)
        if at:
            return at
        first = min(b.start or self.cfg.entry_start for b in self.books.values())   # the earlier side's window
        return (datetime.combine(datetime(2000, 1, 3), first) - timedelta(minutes=10)).time()

    def readiness_text(self, now=None):
        """The morning check: (all good?, message)."""
        now = now or self.now()
        problems, good = [], []
        good.append("PAPER (no real orders)" if self.cfg.dry_run else "LIVE")
        if not self.cfg.trading_enabled:
            problems.append("trading is disabled (TRADING_ENABLED=false)")
        if self.halted():
            problems.append("the panic button is ON: press ▶ RESUME on the dashboard")
        else:
            good.append("panic OFF")
        if self.cfg.dry_run and getattr(self.cfg, "margin_from_balance", False):
            B = self.books["main"]
            try:
                free = self.account_free_margin(B)
            except Exception as e:
                free = None
                problems.append(f"Groww balance check failed ({type(e).__name__}): trades use ₹{self.cfg.margin_per_trade:,.0f}")
            if free and free > 0:
                self.cfg.margin_per_trade = round(free / self.slots_left(B), 2)
                good.append(f"Groww balance ₹{free:,.0f}: ₹{self.cfg.margin_per_trade:,.0f} margin a trade")
        if not self.cfg.dry_run:
            try:
                free = self.broker.available_margin()
            except Exception as e:
                free = None
                problems.append(f"Groww login/margin check failed ({str(e)[:80]})")
            slots = getattr(self.cfg, "total_max_open", 0) or 1
            if getattr(self.cfg, "margin_from_balance", False) and free:
                self.cfg.margin_per_trade = round(free / max(1, min(slots, self.books["main"].max_open)), 2)
            need = self.cfg.margin_per_trade * slots
            if free is not None:
                if free < need:
                    problems.append(f"only ₹{free:,.0f} free margin in Groww (need ₹{need:,.0f} for {slots} "
                                    f"trade(s) of ₹{self.cfg.margin_per_trade:,.0f})")
                else:
                    good.append(f"Groww OK, ₹{free:,.0f} free margin (need ₹{need:,.0f})")
        good.append(f"window {self.cfg.entry_start:%H:%M}–{self.cfg.entry_end:%H:%M}")
        if self.cfg.daily_loss_limit:
            good.append(f"loss limit ₹{self.cfg.daily_loss_limit:,.0f}")
        if problems:
            return False, "WARNING: not ready to trade today:\n• " + "\n• ".join(problems) + "\n(" + " · ".join(good) + ")"
        return True, "✅ Ready to trade: " + " · ".join(good)

    def check_readiness(self):
        now = self.now()
        if not self._due(now, self.ready_time()) or not self._once("ready_sent", now):
            return False
        self.notify(self.readiness_text(now)[1])
        return True

    LOSS_WARN_SHARE = 0.7

    def check_loss_warning(self, pnl, now):
        limit = self.cfg.daily_loss_limit
        if not limit or pnl > -self.LOSS_WARN_SHARE * limit or not self._once("loss_warned", now):
            return False
        self.notify(f"WARNING: day P&L ₹{pnl:,.0f} is {-pnl / limit:.0%} of the ₹{limit:,.0f} daily loss limit. "
                    f"At −₹{limit:,.0f} the bot closes everything and stops for today.")
        return True

    NO_ALERT_MINUTES = 30

    def check_no_alerts(self):
        """No Chartink alert at all by 30 minutes into the entry window: the Chartink alert may be off or expired."""
        now = self.now()
        at = (datetime.combine(now.date(), self.cfg.entry_start) + timedelta(minutes=self.NO_ALERT_MINUTES)).time()
        if not self.cfg.trading_enabled or not self._due(now, at, late_minutes=60):
            return False
        if self.store.alerts_on(now.date().isoformat()) or not self._once("no_alert_warned", now):
            return False
        self.notify(f"WARNING: no Chartink alert received today by {at:%H:%M}. It can be a quiet market, but check "
                    f"that the Chartink alert is ON (not expired) and its webhook link is right.")
        return True

    SILENT_MINUTES = 30
    SIDE_NAME = {"main": "SHORT", "long": "LONG"}

    def check_silent_sides(self):
        """Telegram: one side's Chartink alerts stopped for SILENT_MINUTES inside that side's entry window. Names the
        side (SHORT / LONG) and its scan. Once per silent spell: a new alert on that side re-arms it."""
        now = self.now()
        if not self.cfg.trading_enabled or now.weekday() >= 5:
            return []
        day = now.date().isoformat()
        alerts = self.store.alerts_on(day)
        clock = now.replace(tzinfo=None)
        sent = []
        for name, B in self.books.items():
            start = datetime.combine(now.date(), B.start or self.cfg.entry_start)
            end = datetime.combine(now.date(), B.end or self.cfg.entry_end)
            if not (start <= clock <= end):
                continue
            mine = [(t, p) for t, p, b in alerts if b == name]
            ref = datetime.fromisoformat(mine[-1][0]).replace(tzinfo=None) if mine else start
            ref = max(ref, start)
            if clock - ref < timedelta(minutes=self.SILENT_MINUTES):
                continue
            key, mark = f"silent_{name}", f"{day} {ref:%H:%M:%S}"
            if self.store.get_setting(key) == mark:
                continue
            self.store.set_setting(key, mark)
            scan = ""
            if mine:
                try:
                    scan = json.loads(mine[-1][1]).get("scan_name") or ""
                except (ValueError, AttributeError):
                    scan = ""
            side = self.SIDE_NAME.get(name, name.upper())
            what = f"no alert for {(clock - ref).total_seconds() / 60:.0f} min (last at {ref:%H:%M})" if mine \
                else f"no alert yet today (window opened {start:%H:%M})"
            self.notify(f"⚠️ {side} scan{' ' + scan if scan else ''}: {what}. Normal if the scan has no stocks; "
                        f"otherwise check the {side} Chartink alert is ON and uses the {side.lower()} webhook link.")
            sent.append(name)
        return sent

    POSITION_CHECK_EVERY = 120

    def check_unknown_positions(self):
        """Live: an open intraday position in Groww that isn't one of the bot's open trades (no signal exit, no 15:15
        close, no loss limit for it). Seen twice in a row before alerting, so a just-closed trade doesn't count."""
        if self.cfg.dry_run or not hasattr(self.broker, "positions_today"):
            return []
        now = self.now()
        if now.weekday() >= 5 or not (datetime(2000, 1, 1, 9, 15).time() <= now.time().replace(tzinfo=None)
                                      <= datetime(2000, 1, 1, 15, 30).time()):
            return []
        if time.monotonic() - getattr(self, "_last_unknown_check", float("-inf")) < self.POSITION_CHECK_EVERY:
            return []
        self._last_unknown_check = time.monotonic()
        from broker import INTRADAY
        try:
            positions = self.broker.positions_today()
        except Exception as e:
            self.log.warning("Could not read Groww positions: %s", e)
            return []
        mine = {t["symbol"] for t in self._in_group(self.store.active_trades(), "live")}
        seen = {}
        for p in positions:
            sym = p.get("trading_symbol") or ""
            q = int(p.get("quantity") or 0)
            if q and sym and sym not in mine and str(p.get("product", "MIS")).upper() in INTRADAY:
                seen[sym] = q
        before, self._unknown_seen = getattr(self, "_unknown_seen", {}), seen
        alerted = []
        for sym, q in seen.items():
            if sym in before and self._once(f"unknown_pos_{sym}", now):
                self.notify(f"WARNING: Groww has an open intraday position the bot isn't managing: {sym} "
                            f"{'SHORT' if q < 0 else 'LONG'} x{abs(q)}. No signal exit or 15:15 close for it: "
                            f"close it in the Groww app if it isn't yours.")
                alerted.append(sym)
        return alerted

    WEEKLY_DAY, WEEKLY_TIME = 4, "15:25"   # Friday

    def weekly_text(self, now=None):
        from dashboard import charges
        now = now or self.now()
        monday = now.date() - timedelta(days=now.weekday())
        days, lines = [], []
        wins = count = 0
        for i in range(5):
            d = (monday + timedelta(days=i)).isoformat()
            net = 0.0
            n = 0
            for t in self._in_group(self.store.trades_on(d), "live" if self.paper_books else None):
                if t["status"] != "CLOSED" or not (t.get("exit_price") and t.get("entry_price")):
                    continue
                sign = -1 if t["side"] == "SELL" else 1
                v = sign * (t["exit_price"] - t["entry_price"]) * t["qty"] - charges(t["side"], t["entry_price"], t["exit_price"], t["qty"])
                net += v
                n += 1
                wins += v > 0
            count += n
            if n:
                days.append((d, net, n))
                lines.append(f"• {datetime.fromisoformat(d):%a %d %b}: ₹{net:,.0f} ({n} trades)")
        total = sum(x[1] for x in days)
        head = f"📅 Week of {monday:%d %b}" + (" [PAPER]" if self.cfg.dry_run else "")
        if not count:
            return head + "\nNo trades this week."
        best, worst = max(days, key=lambda x: x[1]), min(days, key=lambda x: x[1])
        return "\n".join([head, ""] + lines + [
            "", f"Week P&L: ₹{total:,.0f} after charges",
            f"Trades: {count}, won {wins} ({wins * 100 // count}%)",
            f"Best day: {datetime.fromisoformat(best[0]):%a} ₹{best[1]:,.0f} · Worst day: "
            f"{datetime.fromisoformat(worst[0]):%a} ₹{worst[1]:,.0f}"])

    def check_weekly_summary(self):
        now = self.now()
        at = datetime.strptime(self.WEEKLY_TIME, "%H:%M").time()
        if now.weekday() != self.WEEKLY_DAY or not self._due(now, at, late_minutes=8 * 60) or \
                not self._once("weekly_sent", now):
            return False
        self.notify(self.weekly_text(now))
        return True

    STATUS_LATE_MINUTES = 30

    def check_status_times(self):
        """STATUS_TIMES (e.g. 10:05,11:05,12:05): the /status report to Telegram at those times on weekdays, once
        each (not if the bot was down until more than 30 minutes after one)."""
        now = self.now()
        if now.weekday() >= 5:
            return 0
        sent, day, clock = 0, now.date().isoformat(), now.replace(tzinfo=None)
        for at in getattr(self.cfg, "status_times", ()) or ():
            due = datetime.combine(now.date(), at)
            key = f"status_sent_{at:%H:%M}"
            if due <= clock < due + timedelta(minutes=self.STATUS_LATE_MINUTES) and self.store.get_setting(key) != day:
                self.store.set_setting(key, day)
                self.notify(self.status_text(now, title=f"🕙 {at:%H:%M} update"))
                sent += 1
        return sent

    def check_daily_summary(self):
        """Once a trading day, a few minutes after the square-off: today's trades and P&L to Telegram."""
        now = self.now()
        if now.weekday() >= 5:
            return False
        at = datetime.combine(now.date(), self.cfg.square_off_time) + timedelta(minutes=self.SUMMARY_DELAY_MINUTES)
        if now.replace(tzinfo=None) < at:
            return False
        day = now.date().isoformat()
        if self.store.get_setting("summary_sent") == day:
            return False
        self.store.set_setting("summary_sent", day)
        self.notify(self.status_text(now, title="🧾 Day summary"))
        return True

    def _hit_of(self, group):
        return self._loss_hit if group == "live" else getattr(self, "_loss_hit_paper", None)

    def _loss_limit_hit(self, now, group="live"):
        """Today's P&L if the daily loss limit has been hit, else None. Survives restarts (booked losses count)."""
        limit = self.cfg.daily_loss_limit
        if not limit:
            return None
        day = now.date().isoformat()
        hit = self._hit_of(group)
        if hit and hit[0] == day:
            return hit[1]
        saved = self.store.get_setting("loss_hit_" + group) or ""
        if saved.startswith(day + " "):
            return float(saved.split()[1])
        booked = self.day_pnl(now, live=False, group=group)
        return booked if booked <= -limit else None

    @staticmethod
    def _lock_key(group):
        return "profit_lock_hit" if group == "live" else f"profit_lock_hit_{group}"

    def _lock_limit(self, group="live"):
        """The profit lock of this group: LONG_PROFIT_LOCK for the paper longs when set (0 = off), else PROFIT_LOCK."""
        own = getattr(self.cfg, "long_profit_lock", None)
        if group == "paper" and own is not None:
            return own or 0
        return getattr(self.cfg, "profit_lock", 0) or 0

    def _profit_locked(self, now, group="live"):
        """Today's P&L when the profit lock was reached today, else None. Survives restarts (saved setting; booked
        profit alone at the lock counts too)."""
        limit = self._lock_limit(group)
        if not limit:
            return None
        day = now.date().isoformat()
        saved = self.store.get_setting(self._lock_key(group)) or ""
        if saved.startswith(day):
            try:
                return float(saved.split(" ", 1)[1])
            except (IndexError, ValueError):
                return limit
        booked = self.day_pnl(now, live=False, group=group)
        return booked if booked >= limit else None

    def check_profit_lock(self):
        """PROFIT_LOCK: once today's P&L (booked + open, after charges) reaches it, close every open trade and take
        no new trades today. Each group (live / LONG_PAPER's paper longs) has its own lock."""
        return any([self._check_profit_lock(g) for g in self._groups()])

    def _check_profit_lock(self, group="live"):
        limit = self._lock_limit(group)
        now = self.now()
        if not limit:
            return False
        saved = self.store.get_setting(self._lock_key(group)) or ""
        if saved.startswith(now.date().isoformat()):
            return False
        open_trades = self._in_group(self.store.active_trades(), group)
        if not open_trades:
            return False
        pnl = self.day_pnl(now, group=group)
        if pnl < limit:
            return False
        self.store.set_setting(self._lock_key(group), f"{now.date().isoformat()} {pnl:.2f}")
        word = " (paper longs)" if group == "paper" else ""
        self.notify(f"PROFIT LOCK reached{word}: today ₹{pnl:,.0f} (lock ₹{limit:,.0f}). "
                    f"Closing {len(open_trades)} open trade(s); no new trades today."
                    + (" [PAPER]" if group == "paper" else ""))
        for t in open_trades:
            self.exit(t, "profit lock")
        if group == "live" and getattr(self.cfg, "profit_lock_all", False):
            for t in self._in_group(self.store.active_trades(), "paper"):   # PROFIT_LOCK_STOPS_ALL: longs stop too
                self.exit(t, "profit lock")
        return True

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

    def check_loss_limit(self):
        """Close everything and stop for the day once today's P&L (booked + open) reaches −DAILY_LOSS_LIMIT. Each
        group (live / LONG_PAPER's paper longs) has its own limit."""
        return any([self._check_loss_limit(g) for g in self._groups()])

    def _check_loss_limit(self, group="live"):
        limit = self.cfg.daily_loss_limit
        now = self.now()
        hit = self._hit_of(group)
        if not limit or (hit and hit[0] == now.date().isoformat()):
            return False
        open_trades = self._in_group(self.store.active_trades(), group)
        if not open_trades:
            return False
        pnl = self.day_pnl(now, group=group)
        if pnl > -limit:
            if group == "live":
                self.check_loss_warning(pnl, now)
            return False
        self.store.set_setting("loss_hit_" + group, f"{now.date().isoformat()} {pnl}")
        if group == "live":
            self._loss_hit = (now.date().isoformat(), pnl)
        else:
            self._loss_hit_paper = (now.date().isoformat(), pnl)
        word = " (paper longs)" if group == "paper" else ""
        self.notify(f"DAILY LOSS LIMIT hit{word}: today ₹{pnl:,.0f} (limit −₹{limit:,.0f}). "
                    f"Closing {len(open_trades)} open trade(s); no new trades today."
                    + (" [PAPER]" if group == "paper" else ""))
        for t in open_trades:
            self.exit(t, "daily loss limit")
        return True

    def tick(self):
        """Run every few seconds for every open trade: stop-loss, timeout, end-of-day exit, daily loss limit."""
        with self.lock:
            self._watch_groww()
            self._reconcile_entries()
            try:
                self._check_orphan_stops()
            except Exception:
                self.log.exception("Lost stop-loss check failed")
            try:
                self.tick_signals()
            except Exception:
                self.log.exception("Signal tracking check failed")
            for active in self.store.active_trades():
                try:   # one trade's error must never stop the checks of the others
                    self._tick_one(active)
                except Exception:
                    self.log.exception("Check of %s failed", active["symbol"])
            if self.store.active_trades():
                if not self.check_loss_limit():
                    self.check_profit_lock()
            for check in (self.check_status_times, self.check_readiness, self.check_no_alerts, self.check_silent_sides,
                          self.check_unknown_positions, self.check_weekly_summary):
                try:
                    check()
                except Exception:
                    self.log.exception("%s failed", check.__name__)
            try:
                self.check_daily_summary()
            except Exception:
                self.log.exception("Daily summary failed")
            try:
                import trial
                trial.check(self)
            except Exception:
                self.log.exception("Paper trial check failed")
            try:
                import day_export
                day_export.check(self)
            except Exception:
                self.log.exception("Day pack check failed")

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

    def target_price(self, trade):
        """TARGET_PCT: the price at which a trade is up that % before charges (shorts: below the entry)."""
        pct = getattr(self.cfg, "target_pct", 0) or 0
        if not pct or not trade.get("entry_price"):
            return None
        sign = -1 if trade["side"] == "SELL" else 1
        return trade["entry_price"] * (1 + sign * pct / 100)

    def _protect_hit(self, trade):
        """Longs only. LONG_BREAKEVEN_AT: once the price has been this % above the entry, close the trade if it falls
        back to the entry (+0.1% for charges). LONG_TRAIL_PCT: once the price has been this % above the entry, close
        the trade when it falls this % below the best price since entry. The best price is kept in memory (a restart
        starts it again from the current price)."""
        if trade["side"] != "BUY" or not trade.get("entry_price"):
            return False
        be = getattr(self.cfg, "long_breakeven_at", 0) or 0
        trail = getattr(self.cfg, "long_trail_pct", 0) or 0
        if not (be or trail):
            return False
        try:
            price = self.broker.ltp(trade["symbol"])
        except Exception as e:
            self.log.warning("Price for the breakeven / trailing check of %s failed: %s", trade["symbol"], e)
            return False
        if not price:
            return False
        entry = trade["entry_price"]
        peak = max(self._peak.get(trade["id"], entry), price)
        self._peak[trade["id"]] = peak
        up = (peak / entry - 1) * 100
        if be and up >= be and price <= entry * 1.001:
            self.exit(trade, f"breakeven (was up {up:.1f}%, back to ₹{price:,.2f})")
            return True
        if trail and up >= trail and price <= peak * (1 - trail / 100):
            self.exit(trade, f"{trail:g}% trailing stop (best ₹{peak:,.2f}, now ₹{price:,.2f})")
            return True
        return False

    def _target_hit(self, trade):
        """Close the trade at a market price once Groww's live price reaches its TARGET_PCT gain."""
        target = self.target_price(trade)
        if target is None:
            return False
        try:
            price = self.broker.ltp(trade["symbol"])
        except Exception as e:
            self.log.warning("Live price for the target of %s failed: %s", trade["symbol"], e)
            return False
        if not price or (price > target if trade["side"] == "SELL" else price < target):
            return False
        pct = self.cfg.target_pct
        self.exit(trade, f"{pct:g}% target (price {price:,.2f}, target {target:,.2f})")
        return True

    def _tick_one(self, active):
        with self._on(active.get("book")):
            return self._tick_one_now(active)

    def _tick_one_now(self, active):
        now = self.now()
        group = self.group(active.get("book"))
        reason = self._pending_exit.get(active["id"]) or active.get("pending_reason")
        if not reason and self.halted():
            reason = "panic button"
        today = now.date().isoformat() + " "
        if not reason and (self.store.get_setting("loss_hit_" + group) or "").startswith(today):
            reason = "daily loss limit"
        if not reason and (self.store.get_setting(self._lock_key(group)) or "").startswith(today):
            reason = "profit lock"
        if reason:
            self.exit(active, reason)
            return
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
        if now.time() >= self.cfg.square_off_time or active["day"] != now.date().isoformat():
            self.exit(active, f"{self.cfg.square_off_time:%H:%M} square-off")
            return
        if self._target_hit(active):
            return
        hold = getattr(self.cfg, "max_hold_minutes", 0) or 0
        if hold and active.get("entry_time") and \
                now - datetime.fromisoformat(active["entry_time"]) >= timedelta(minutes=hold):
            self.exit(active, f"{hold:g} min time exit")
            return
        if self._protect_hit(active):
            return
        last = datetime.fromisoformat(active["last_signal_at"])
        timeout = self.cfg.timeout_minutes
        if timeout and now - last > timedelta(minutes=timeout):
            self.exit(active, f"no signal for {timeout:g} min")
