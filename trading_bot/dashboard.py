"""Numbers for the dashboard: live P&L after charges, price history, session timing, performance stats."""
from config import NO_LIMIT
import json
import re
import threading
import time as _time
from datetime import datetime, time, timedelta

MARKET_OPEN, MARKET_CLOSE = time(9, 15), time(15, 30)
SAMPLE_SECONDS = 15          # how often the timer records prices for the charts
GROWW_REFRESH_SECONDS = 60   # how often the Groww account section is re-read

_groww_cache = {"at": -1e9, "data": None}
_samples = {"day": None, "equity": [], "spark": {}, "last": -1e9}
_lock = threading.Lock()


# ---------- money ----------
def charges(side, entry, exit_price, qty):
    """Approximate Groww intraday (MIS) charges for one round trip, in rupees."""
    if not (entry and exit_price and qty):
        return 0.0
    buy, sell = (exit_price * qty, entry * qty) if side == "SELL" else (entry * qty, exit_price * qty)
    brokerage = min(20, 0.001 * buy) + min(20, 0.001 * sell)
    exchange = 0.0000297 * (buy + sell)
    sebi = (buy + sell) * 1e-6
    stt = 0.00025 * sell
    stamp = 0.00003 * buy
    gst = 0.18 * (brokerage + exchange + sebi)
    return brokerage + exchange + sebi + stt + stamp + gst


def gross(side, entry, price, qty):
    if not (entry and price and qty):
        return 0.0
    return (entry - price) * qty if side == "SELL" else (price - entry) * qty


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _hms(iso):
    return (iso or "")[11:19]


# ---------- session ----------
def span(cfg):
    """Start and end of entries: the earliest start and latest end of the two sides."""
    if not cfg.long_enabled:
        return cfg.entry_start, cfg.entry_end
    return (min(cfg.entry_start, getattr(cfg, "long_entry_start", None) or cfg.entry_start),
            max(cfg.entry_end, getattr(cfg, "long_entry_end", None) or cfg.entry_end))


def phase(cfg, now):
    if now.weekday() >= 5:
        return "closed", "Weekend: market closed"
    t = now.time()
    if t < MARKET_OPEN:
        return "pre", "Pre-market: waiting for the open"
    start, end = span(cfg)
    if t < start:
        return "open", f"Market open: entries start at {start:%H:%M}"
    if t < end:
        return "entry", f"Entry window open until {end:%H:%M}"
    if t < cfg.square_off_time:
        return "manage", f"No new entries: managing open trades until {cfg.square_off_time:%H:%M}"
    if t < MARKET_CLOSE:
        return "closing", "Square-off done: market closing"
    return "closed", "Market closed for the day"


# ---------- prices ----------
def _alert_prices(engine, raw_alerts):
    """(book, symbol) -> (latest Chartink price, HH:MM) from the newest alerts."""
    out = {}
    for a in raw_alerts:
        try:
            for sym, px in engine.parse_alert(json.loads(a["payload"])):
                if px:
                    out.setdefault((a["book"], sym), (px, a["received_at"][11:16]))
        except (ValueError, AttributeError, TypeError):
            pass
    return out


def _price(engine, t, alert_price):
    """Live Groww price for an open trade, else its latest Chartink price. Returns (price, source)."""
    try:
        live = engine.broker.ltp(t["symbol"])
    except Exception:
        live = None
    if live:
        return live, "live"
    px = alert_price.get((t.get("book") or "main", t["symbol"]))
    if px:
        return px[0], f"Chartink {px[1]}"
    return None, ""


_VERSION = []


def _version():
    """The bot's code version (git commit), read once."""
    if not _VERSION:
        try:
            import simulate_day
            _VERSION.append(simulate_day.code_version() or "")
        except Exception:
            _VERSION.append("")
    return _VERSION[0]


def _trade_row(t, live=None, source="", engine=None, cfg=None):
    side = t["side"]
    exit_price = t.get("exit_price")
    if t["status"] == "CLOSED" and not exit_price and engine is not None:
        # no exit price was recorded: estimate it from the stock's last Chartink price before the exit
        exit_price = engine.last_alert_price(t.get("book") or "main", t["symbol"], t.get("exit_time"))
        source = "estimated from Chartink" if exit_price else "exit price unknown"
    price = exit_price if t["status"] == "CLOSED" else live
    entry = t.get("entry_price")
    g = gross(side, entry, price, t.get("qty"))
    c = charges(side, entry, price, t.get("qty")) if price else 0.0
    row = dict(
        id=t["id"], book=t.get("book") or "main", side=side, symbol=t["symbol"], qty=t["qty"],
        scan=t.get("scan_name") or "",
        entry_time=_hms(t.get("entry_time"))[:5], exit_time=_hms(t.get("exit_time"))[:5],
        entry_at=t.get("entry_time"), exit_at=t.get("exit_time"), last_signal_at=t.get("last_signal_at"),
        entry_price=entry, exit_price=exit_price, live_price=live, price_source=source,
        stop=t.get("sl_price"), last_signal=_hms(t.get("last_signal_at"))[:5],
        status=t["status"], reason=t.get("exit_reason") or t.get("note") or "",
        gross=round(g, 2), charges=round(c, 2), net=round(g - c, 2) if price else None,
        move_pct=round((price - entry) / entry * 100 * (-1 if side == "SELL" else 1), 2) if price and entry else None,
        margin=round((entry or 0) * (t.get("qty") or 0), 2),
    )
    if engine is not None and getattr(engine, "paper_books", None) and (t.get("book") or "main") in engine.paper_books:
        row["paper"] = True      # LONG_PAPER: a pretend trade beside the real ones
    if t.get("stretch") is not None:
        row["stretch"] = t["stretch"]
    if t.get("features"):
        try:
            row["features"] = json.loads(t["features"])
        except (TypeError, ValueError):
            pass
    for k in ("nifty_range", "nifty_day", "nifty_open", "run5", "signal_candle", "model_score"):
        if t.get(k) is not None:
            row[k] = t[k]
    note = t.get("note") or ""
    if note.startswith("quality ") and row["reason"] == note:   # old trades: the score that was removed
        row["reason"] = ""
    if t.get("entry_time") and t.get("exit_time"):
        try:
            row["held_min"] = round((datetime.fromisoformat(t["exit_time"]) -
                                     datetime.fromisoformat(t["entry_time"])).total_seconds() / 60)
        except ValueError:
            pass
    if cfg is not None and cfg.timeout_minutes and t["status"] == "OPEN" and t.get("last_signal_at"):
        try:
            row["timeout_at"] = (datetime.fromisoformat(t["last_signal_at"]) +
                                 timedelta(minutes=cfg.timeout_minutes)).isoformat(timespec="seconds")
        except ValueError:
            pass
    if row["stop"] and entry and price:  # share of the stop-loss distance already used (0 = at entry, 100 = stopped)
        dist = abs(row["stop"] - entry)
        adverse = (price - entry) if side == "SELL" else (entry - price)
        row["risk_used_pct"] = round(max(0.0, adverse) / dist * 100, 1) if dist else None
        row["to_stop_pct"] = round(abs(row["stop"] - price) / price * 100, 2)
    return row


# ---------- live sampling (called by the bot's 5-second timer) ----------
def _regime_state(engine):
    """The scan's regime per book: dict(book=dict(net, count, cold)), or None when REGIME_LOOKBACK is off."""
    if not getattr(engine.cfg, "regime_lookback", 0) or not hasattr(engine, "regime"):
        return None
    out = {}
    for name, B in engine.books.items():
        try:
            r = engine.regime(B)
        except Exception:
            r = None
        if r:
            out[name] = dict(net=round(r[0], 2), count=r[1], cold=bool(engine.regime_cold(B)))
    return out


def _long_paper_state(engine):
    try:
        import trial
        return None if "long" in engine.books else trial.long_state(engine.store)
    except Exception:
        return None


def _trial_state(engine):
    try:
        import trial
        return trial.state(engine.cfg, engine.store)
    except Exception:
        return None


def _model_state(engine):
    """The saved signal model for the Rules tab: signals learned, when trained, strongest factors."""
    if getattr(engine.cfg, "pick_order", "") != "model" or not hasattr(engine, "current_model"):
        return None
    try:
        m = engine.current_model()
    except Exception:
        m = None
    if not m:
        return dict(ready=False)
    w = m.get("weights") or {k: round(v, 1) for k, v in zip(["bias"] + list(m.get("features") or []), m.get("w") or [])}
    w = {k: v for k, v in w.items() if k != "bias"}
    top = sorted(w.items(), key=lambda kv: -abs(kv[1]))[:5]
    return dict(ready=True, n=m.get("n"), trained_on=m.get("trained_on"), saved=m.get("saved"), top=top)


def sample(engine, force=False):
    """Record each open trade's price and today's total P&L, every SAMPLE_SECONDS, for the live charts."""
    with _lock:
        if not force and _time.monotonic() - _samples["last"] < SAMPLE_SECONDS:
            return
        _samples["last"] = _time.monotonic()
    cfg, store = engine.cfg, engine.store
    now = engine.now()
    day = now.date().isoformat()
    if now.weekday() >= 5 or not (MARKET_OPEN <= now.time() <= MARKET_CLOSE):
        return
    try:  # keep a record of Nifty through the day
        if hasattr(engine.broker, "index_day_change"):
            engine.broker.index_day_change()
    except Exception:
        pass
    alerts = _alert_prices(engine, store.recent_alerts(60))
    realized = sum(r["net"] or 0 for r in (_trade_row(t, engine=engine) for t in store.trades_on(day))
                   if r["status"] == "CLOSED")
    unreal, stamp = 0.0, now.strftime("%H:%M:%S")
    with _lock:
        if _samples["day"] != day:
            _samples.update(day=day, equity=[], spark={})
        for t in store.active_trades():
            px, _ = _price(engine, t, alerts)
            if px:
                _samples["spark"].setdefault(t["id"], []).append((stamp, px))
                del _samples["spark"][t["id"]][:-1600]
                r = _trade_row(t, px)
                unreal += r["net"] or 0
        _samples["equity"].append((stamp, round(realized + unreal, 2)))
        del _samples["equity"][:-1800]


def _equity_curve(day, closed_rows, total_now, now):
    """Today's P&L through the day: realized steps at each exit, plus live samples (which include open P&L)."""
    with _lock:
        samples = list(_samples["equity"]) if _samples["day"] == day else []
    pts, cum = [("09:15:00", 0.0)], 0.0
    first = samples[0][0] if samples else "99"
    for r in sorted((r for r in closed_rows if r["exit_at"]), key=lambda r: r["exit_at"]):
        t = _hms(r["exit_at"])
        cum += r["net"] or 0
        if t < first:
            pts.append((t, round(cum, 2)))
    pts += samples
    t_now = now.strftime("%H:%M:%S")
    if MARKET_OPEN <= now.time() <= MARKET_CLOSE and (not pts or pts[-1][0] < t_now):
        pts.append((t_now, round(total_now, 2)))
    # hold the previous value until the next change, so the line steps instead of sloping across gaps
    secs = lambda t: int(t[:2]) * 3600 + int(t[3:5]) * 60 + int(t[6:8])
    out = []
    for t, v in pts:
        if out and v != out[-1][1] and secs(t) - secs(out[-1][0]) > 90:
            s = secs(t) - 1
            out.append((f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}", out[-1][1]))
        out.append((t, v))
    return [dict(t=t, v=v) for t, v in out]


# ---------- Groww account ----------
def _groww(engine):
    """The broker that talks to Groww: the live broker, or the paper broker's price source."""
    b = engine.broker
    return b if hasattr(b, "orders_today") else getattr(b, "data", None)


_probe = {"at": 0.0}
GROWW_PROBE_SECONDS = 300


def groww_health(engine):
    """None if Groww is answering, else the error. If nothing has talked to Groww for 5 minutes, ask it once
    (a margin read, which uses no live-price quota), so a dead login shows up even on a quiet day."""
    g = _groww(engine)
    if g is None or not hasattr(g, "health"):
        return None
    h = g.health
    last = max(h["ok_at"] or 0, h["fail_at"] or 0)
    if _time.time() - last > GROWW_PROBE_SECONDS and _time.monotonic() - _probe["at"] > GROWW_PROBE_SECONDS:
        _probe["at"] = _time.monotonic()
        try:
            g.client().get_available_margin_details(timeout=5)
        except Exception:
            pass   # recorded in g.health
    return (h.get("error") or "Groww is not answering") if g.groww_down() is not None else None


def groww_account(engine, bot_symbols):
    """Today's orders and positions straight from your Groww account (refreshed at most once a minute)."""
    g = _groww(engine)
    if g is None:
        return dict(available=False, note="Groww keys aren't set, so your account can't be read.")
    if _time.monotonic() - _groww_cache["at"] < GROWW_REFRESH_SECONDS and _groww_cache["data"]:
        return _groww_cache["data"]
    try:
        orders = []
        for o in g.orders_today():
            t = str(o.get("exchange_time") or o.get("created_at") or "")
            orders.append(dict(
                time=t[11:16] if len(t) >= 16 else t, symbol=o.get("trading_symbol") or "",
                side=o.get("transaction_type") or "", qty=o.get("quantity"), filled=o.get("filled_quantity"),
                avg_price=_f(o.get("average_fill_price")), status=o.get("order_status") or "",
                type=o.get("order_type") or "", product=o.get("product") or "",
                bot=(o.get("trading_symbol") or "") in bot_symbols))
        orders.sort(key=lambda o: o["time"], reverse=True)
        positions, total = [], 0.0
        for p in g.positions_today():
            pnl = _f(p.get("realised_pnl")) or 0.0
            total += pnl
            positions.append(dict(
                symbol=p.get("trading_symbol") or "", product=p.get("product") or "", net_qty=p.get("quantity"),
                bought=p.get("credit_quantity"), buy_avg=_f(p.get("credit_price")),
                sold=p.get("debit_quantity"), sell_avg=_f(p.get("debit_price")),
                realised=round(pnl, 2), bot=(p.get("trading_symbol") or "") in bot_symbols))
        try:
            margin = g.available_margin()
        except Exception:
            margin = None
        data = dict(available=True, orders=orders, positions=positions, realised_total=round(total, 2),
                    margin_free=margin, fetched_at=engine.now().strftime("%H:%M:%S"))
    except Exception as e:
        data = dict(available=False, note=f"Couldn't read your Groww account: {str(e)[:120]}")
    _groww_cache.update(at=_time.monotonic(), data=data)
    return data


# ---------- performance ----------
REASONS = (("stop-loss", "Stop-loss"), ("square-off", "3:15 square-off"), ("no signal", "Signal timeout"),
           ("no longer", "Signal stopped"), ("missing from", "Missed alerts"), ("manual", "Manual"), ("loss limit", "Daily loss limit"),
           ("% target", "Profit target"), ("profit lock", "Profit lock"))


def _reason_group(reason):
    r = (reason or "").lower()
    return next((label for key, label in REASONS if key in r), "Other")


def stats(rows, days):
    """Performance over closed trades (rows in exit order) and days ([{day, net}])."""
    done = [r for r in rows if r["net"] is not None]
    wins = [r["net"] for r in done if r["net"] > 0]
    losses = [r["net"] for r in done if r["net"] <= 0]
    eq = peak = mdd = 0.0
    for r in done:
        eq += r["net"]
        peak = max(peak, eq)
        mdd = min(mdd, eq - peak)
    streak, kind = 0, None
    for r in reversed(done):
        k = r["net"] > 0
        if kind is None or k == kind:
            kind, streak = k, streak + 1
        else:
            break

    def group(key):
        out = {}
        for r in done:
            g = out.setdefault(key(r), dict(trades=0, wins=0, net=0.0))
            g["trades"] += 1
            g["wins"] += r["net"] > 0
            g["net"] = round(g["net"] + r["net"], 2)
        return out

    held = [r["held_min"] for r in done if r.get("held_min") is not None]
    return dict(
        trades=len(done), wins=len(wins), losses=len(losses),
        win_rate=round(len(wins) / len(done) * 100, 1) if done else None,
        net=round(sum(r["net"] for r in done), 2), charges=round(sum(r["charges"] for r in done), 2),
        avg_win=round(sum(wins) / len(wins), 2) if wins else None,
        avg_loss=round(sum(losses) / len(losses), 2) if losses else None,
        profit_factor=round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        expectancy=round(sum(r["net"] for r in done) / len(done), 2) if done else None,
        max_drawdown=round(mdd, 2), best_trade=max((r["net"] for r in done), default=None),
        worst_trade=min((r["net"] for r in done), default=None),
        streak=dict(n=streak, kind="win" if kind else "loss") if done else None,
        avg_hold_min=round(sum(held) / len(held)) if held else None,
        days=len(days), green_days=sum(1 for d in days if d["net"] > 0),
        best_day=max(days, key=lambda d: d["net"]) if days else None,
        worst_day=min(days, key=lambda d: d["net"]) if days else None,
        by_book={("Long" if k == "long" else "Short"): v for k, v in group(lambda r: r["book"]).items()},
        by_reason=group(lambda r: _reason_group(r["reason"])),
    )


# ---------- Alerts tab: problems right now ----------
def live_checks(engine, store, cfg, now, last_alert, groww_error, groww):
    """Things that look wrong at this moment: [{level, title, fix}], most serious first."""
    out = []
    add = lambda level, title, fix: out.append(dict(level=level, title=title, fix=fix))
    active = store.active_trades()
    if groww_error:
        add("critical", f"Groww is not answering ({groww_error})",
            "Orders and stop-loss checks may fail. Watch your positions in the Groww app.")
    for t in active:
        if t["id"] in getattr(engine, "_pending_exit", {}):
            add("critical", f"The bot could not close {t['symbol']} and is retrying",
                "Close it in the Groww app (Positions → Exit). The bot will notice within a minute.")
        elif not cfg.dry_run and cfg.stop_loss_pct and not t.get("sl_order_id"):
            add("critical", f"{t['symbol']} has no stop-loss order in Groww",
                "The bot keeps trying to place it. If this stays for more than a minute, press PANIC or exit in Groww.")
    if not cfg.dry_run and groww.get("available"):
        mine = {t["symbol"] for t in active}
        for p in groww.get("positions") or []:
            try:
                net = int(p.get("net_qty") or 0)
            except (TypeError, ValueError):
                net = 0
            if net and str(p.get("product") or "MIS").upper() == "MIS" and p["symbol"] not in mine:
                add("critical", f"Groww has an open intraday position in {p['symbol']} ({net:+d}) that the bot is not tracking",
                    "If you didn't open it yourself, close it in the Groww app. It won't be squared off by the bot.")
        held = {p["symbol"]: p.get("net_qty") for p in groww.get("positions") or []}
        for t in active:
            if t["symbol"] in held and not held[t["symbol"]]:
                add("warning", f"The bot shows {t['symbol']} open but Groww shows no position",
                    "Usually closed in the Groww app: the bot records it within about 20 seconds.")
        for o in groww.get("orders") or []:
            if o.get("bot") and str(o.get("status") or "").upper() in ("REJECTED", "FAILED"):
                add("warning", f"Groww {str(o['status']).lower()} the {o.get('type') or ''} {o.get('side') or ''} order for "
                               f"{o['symbol']} at {o.get('time') or '?'}",
                    "Open the order in the Groww app to see why (Orders → the order → status).")
    code, _ = phase(cfg, now)
    every = cfg.alert_interval_minutes or 15
    if code in ("entry", "manage"):
        books = getattr(engine, "books", None) or {"main": None}
        for name, B in books.items():
            side = {"main": "SHORT", "long": "LONG"}.get(name, name.upper())
            start = (B.start if B is not None and B.start else cfg.entry_start)
            end = (B.end if B is not None and B.end else cfg.entry_end)
            if not ((datetime.combine(now.date(), start) + timedelta(minutes=every * 3)).time()
                    <= now.time().replace(tzinfo=None) <= end):
                continue
            last = last_alert.get(name)
            today = last and last[:10] == now.date().isoformat()
            if not today:
                add("warning", f"{side} scan: no Chartink alert received today",
                    f"Check that the {side} Chartink alert is switched on and uses the bot's {side.lower()} webhook URL.")
            else:
                gap = (now - datetime.fromisoformat(last)).total_seconds() / 60
                if gap > every * 3:
                    add("warning", f"{side} scan: no Chartink alert for {gap:.0f} minutes (last at {last[11:16]})",
                        f"Normal if the {side} scan has no stocks right now; otherwise check its Chartink alert is on.")
    if engine.halted() if hasattr(engine, "halted") else False:
        add("info", "Panic button is on: no new trades", "Press ▶ RESUME at the top to trade again.")
    if not cfg.trading_enabled:
        add("info", "Trading is switched off (TRADING_ENABLED=false)", "Alerts are logged but no trades are placed.")
    rank = {"critical": 0, "warning": 1, "info": 2}
    out.sort(key=lambda c: rank[c["level"]])
    return out


def _exit_between_alerts(alerts, r):
    """True when no alert of the trade's side at its exit minute says it exited (an alert-driven exit is already shown)."""
    return not any(a["book"] == r["book"] and a["at"][:16] == r["exit_at"][:16] and f"exited {r['symbol']}" in a["result"]
                   for a in alerts)


# ---------- everything for the page ----------
ALERTS_KEPT = 400   # the Signals tab needs every alert of the day (it once read only the last 60: morning rows showed "–")

def build(engine, store, cfg):
    now = engine.now()
    today = now.date().isoformat()
    code, label = phase(cfg, now)
    raw_alerts = store.recent_alerts(ALERTS_KEPT)   # a whole day: 2 scans x 75 alerts, plus spare
    alert_price = _alert_prices(engine, raw_alerts)

    open_rows = []
    for t in store.active_trades():
        live, source = _price(engine, t, alert_price)
        row = _trade_row(t, live, source, cfg=cfg)
        if (t.get("book") or "main") in (getattr(engine, "paper_books", None) or ()):
            row["paper"] = True      # open paper longs carry the tag too
        with _lock:
            pts = list(_samples["spark"].get(t["id"], [])) if _samples["day"] == today else []
        row["spark"] = [dict(t=_hms(t["entry_time"]), p=t["entry_price"])] + [dict(t=a, p=b) for a, b in pts]
        open_rows.append(row)

    trades_today = store.trades_on(today)
    todays = [_trade_row(t, engine=engine) for t in trades_today if t["status"] == "CLOSED"]
    failed = [dict(symbol=t["symbol"], time=_hms(t.get("entry_time"))[:5], note=t.get("note") or "")
              for t in trades_today if t["status"] == "FAILED"]

    realized = sum(r["net"] or 0 for r in todays)
    unrealized = sum(r["net"] or 0 for r in open_rows if r["net"] is not None)
    def _side_net(side):   # short = SELL, long = BUY; booked + open, after charges
        rows = [r for r in todays + open_rows if r["side"] == side and r["net"] is not None]
        return dict(net=round(sum(r["net"] for r in rows), 2), trades=len(rows))
    by_side = dict(short=_side_net("SELL"), long=dict(_side_net("BUY"), paper=bool(getattr(cfg, "long_paper", False))))
    wins = sum(1 for r in todays if (r["net"] or 0) > 0)
    losses = sum(1 for r in todays if r["net"] is not None and r["net"] <= 0)

    # history and performance over every logged day
    history, all_rows = [], []
    for day, trades in sorted(store.daily_closed(365).items()):
        rows = [_trade_row(t, engine=engine) for t in trades]
        all_rows += rows
        history.append(dict(day=day, net=round(sum(r["net"] or 0 for r in rows), 2), trades=len(rows),
                            wins=sum(1 for r in rows if (r["net"] or 0) > 0)))
    cum = 0.0
    for h in history:
        cum += h["net"]
        h["cumulative"] = round(cum, 2)
    all_rows.sort(key=lambda r: r["exit_at"] or "")

    # alerts feed and when each scan last spoke
    alerts, last_alert = [], {}
    for a in raw_alerts:
        try:
            p = json.loads(a["payload"])
        except ValueError:
            p = {}
        last_alert.setdefault(a["book"], a["received_at"])
        alerts.append(dict(at=a["received_at"], time=a["received_at"][11:19], day=a["received_at"][:10],
                           book=a["book"], scan=str(p.get("scan_name") or ""), stocks=str(p.get("stocks") or ""),
                           result=a.get("result") or ""))

    # exits that happened between alerts (timeout, stop-loss, 15:15 square-off, loss limit, panic): their own rows,
    # so Signals & decisions shows every entry and every exit
    quiet = {}
    for r in todays:
        if not r["exit_at"] or not _exit_between_alerts(alerts, r):
            continue
        key = (r["book"], r["exit_at"][:16], r["reason"])
        quiet.setdefault(key, []).append(r)
    for (book, _, reason), rows in quiet.items():
        at = min(x["exit_at"] for x in rows)
        alerts.append(dict(at=at, time=at[11:19], day=at[:10], book=book, kind="exit", scan="exit", stocks=",".join(
            x["symbol"] for x in rows), result="; ".join(
            f"exited {x['symbol']}: {reason or 'closed'} ({'+' if (x['net'] or 0) >= 0 else '−'}₹{abs(x['net'] or 0):,.0f})"
            for x in rows)))
    alerts.sort(key=lambda a: a["at"] or "", reverse=True)

    # today's events, for the timeline and the pop-up notices
    events = []
    for t in trades_today:
        if t["status"] == "FAILED":
            events.append(dict(key=f"f{t['id']}", at=t["entry_time"], kind="failed", symbol=t["symbol"],
                               side=t["side"], text=f"Entry failed: {t['symbol']}"))
            continue
        events.append(dict(key=f"e{t['id']}", at=t["entry_time"], kind="entry", symbol=t["symbol"], side=t["side"],
                           price=t.get("entry_price"), qty=t["qty"]))
    for r in todays:
        events.append(dict(key=f"x{r['id']}", at=r["exit_at"], kind="exit", symbol=r["symbol"], side=r["side"],
                           price=r["exit_price"], qty=r["qty"], net=r["net"], reason=r["reason"]))
    events.sort(key=lambda e: e["at"] or "")

    margin_in_use = (len(open_rows) * cfg.margin_per_trade if getattr(cfg, "margin_from_groww", False)   # each trade is sized to use exactly that
                     else sum(r["margin"] for r in open_rows) / (cfg.leverage or 1))
    capacity = sum(b.max_open for b in engine.books.values())
    if getattr(cfg, "total_max_open", 0):
        capacity = min(capacity, cfg.total_max_open)
    capacity = None if capacity >= NO_LIMIT else capacity * cfg.margin_per_trade   # None: no limit on open trades
    if getattr(cfg, "margin_from_balance", False) and hasattr(engine, "groww_balance"):
        bal = engine.groww_balance()   # the real Groww margin is the capacity; trades get it ÷ the open slots left
        if bal and bal > 0:
            capacity = bal
            main = engine.books.get("main")
            if main and not engine.store.active_trades("main"):
                cfg.margin_per_trade = round(bal / engine.slots_left(main), 2)
    if cfg.dry_run and getattr(cfg, "paper_capital", 0):   # the paper account only holds PAPER_CAPITAL
        capacity = min(capacity or cfg.paper_capital, cfg.paper_capital)
    sources = {r["price_source"] for r in open_rows}
    feed = ("groww" if "live" in sources else "chartink" if sources - {""} else
            "groww-ready" if _groww(engine) is not None else "none")
    groww_error = groww_health(engine)
    if groww_error:
        feed = "groww-error"
    groww = groww_account(engine, {t["symbol"] for t in trades_today})
    try:
        checks = live_checks(engine, store, cfg, now, last_alert, groww_error, groww)
    except Exception as e:   # never let the checks break the page
        checks = [dict(level="warning", title=f"Health checks failed: {e}", fix="")]

    return dict(
        now=now.isoformat(timespec="seconds"), phase=code, phase_label=label,
        dry_run=cfg.dry_run, trading_enabled=cfg.trading_enabled, price_feed=feed, groww_error=groww_error,
        halted_at=engine.halted() if hasattr(engine, "halted") else None,
        margin_per_trade=cfg.margin_per_trade, leverage=cfg.leverage, margin_from_groww=getattr(cfg, "margin_from_groww", False),
        margin_from_balance=getattr(cfg, "margin_from_balance", False),
        session=dict(open="09:15", close="15:30", entry_start=f"{span(cfg)[0]:%H:%M}",
                     entry_end=f"{span(cfg)[1]:%H:%M}", square_off=f"{cfg.square_off_time:%H:%M}",
                     alert_every_min=cfg.alert_interval_minutes, last_alert=last_alert),
        today=dict(realized=round(realized, 2), unrealized=round(unrealized, 2),
                   total=round(realized + unrealized, 2), closed=len(todays), wins=wins, losses=losses,
                   open=len(open_rows), margin_in_use=round(margin_in_use, 2), capacity=capacity,
                   entered=sum(1 for t in trades_today if t["status"] != "FAILED"),
                   charges=round(sum(r["charges"] for r in todays), 2), by_side=by_side),
        equity=_equity_curve(today, todays, realized + unrealized, now),
        open_trades=open_rows, closed_today=todays, failed_today=failed, events=events,
        history=history[-30:], stats=stats(all_rows, history), alerts=alerts[:ALERTS_KEPT],
        groww=groww,
        issues=dict(now=checks, log=store.events(100), unseen=store.unseen_events()),
        loss_limit=dict(limit=cfg.daily_loss_limit, hit=engine._loss_limit_hit(now) is not None
                        or bool(engine._loss_hit and engine._loss_hit[0] == today)),
        rules=dict(
            window=f"{cfg.entry_start:%H:%M}–{cfg.entry_end:%H:%M}", square_off=f"{cfg.square_off_time:%H:%M}",
            stop_loss_pct=cfg.stop_loss_pct, fresh_only=cfg.fresh_signal_only,
            no_reentry_after_loss=getattr(cfg, "no_reentry_after_loss", False),
            timeout_min=cfg.timeout_minutes, alert_interval=cfg.alert_interval_minutes,
            exit_after_missed=getattr(cfg, "exit_after_missed", 1),
            code_version=_version(),
            max_prior_move_pct=cfg.max_prior_move_pct,
            stop_after_profit=getattr(cfg, "stop_after_profit", 0) or 0,
            max_stretch=getattr(cfg, "max_stretch", 0) or 0,
            circuit_gap_pct=getattr(cfg, "circuit_gap_pct", 1.0),
            skip_circuit_touched=bool(getattr(cfg, "skip_circuit_touched", False)),
            skip_lower_circuit_days=int(getattr(cfg, "skip_lower_circuit_days", 0) or 0),
            short_nifty_below=getattr(cfg, "short_nifty_below", None),
            max_alert_stocks=int(getattr(cfg, "max_alert_stocks", 0) or 0),
            regime_lookback=int(getattr(cfg, "regime_lookback", 0) or 0),
            regime=_regime_state(engine),
            model=_model_state(engine),
            trial=_trial_state(engine),
            long_paper=_long_paper_state(engine),
            model_min_score=getattr(cfg, "model_min_score", None),
            profit_lock=getattr(cfg, "profit_lock", 0) or 0,
            long_profit_lock=getattr(cfg, "long_profit_lock", None),
            profit_lock_all=getattr(cfg, "profit_lock_all", False),
            long_max_rise5=getattr(cfg, "long_max_rise5", 0) or 0,
            long_breakeven_at=getattr(cfg, "long_breakeven_at", 0) or 0,
            long_trail_pct=getattr(cfg, "long_trail_pct", 0) or 0,
            long_model_min=getattr(cfg, "long_model_min", None),
            short_model_min=getattr(cfg, "short_model_min", None),
            target_pct=getattr(cfg, "target_pct", 0) or 0,
            max_hold_minutes=getattr(cfg, "max_hold_minutes", 0) or 0,
            first_one_each_side=bool(getattr(cfg, "first_one_each_side", False) and len(engine.books) > 1),
            decision_start=f"{cfg.decision_start:%H:%M}" if cfg.decision_start else None,
            total_max_open=getattr(cfg, "total_max_open", 0), total_max_per_day=getattr(cfg, "total_max_per_day", 0),
            total_stop_after_loss=getattr(cfg, "total_stop_after_loss", False),
            total_initial=getattr(cfg, "total_initial_trades", 2),
            total_losses_allowed=getattr(cfg, "total_losses_allowed", 1),
            books={n: dict(side=b.side, max_open=b.max_open, max_per_day=b.max_per_day, confirm=b.confirm,
                           second_only_after_win=b.second_only_after_win,
                           stop_after_loss=getattr(b, "stop_after_loss", False), initial=getattr(b, "initial", 1),
                           window=f"{(b.start or cfg.entry_start):%H:%M}–{(b.end or cfg.entry_end):%H:%M}",
                           own_slots=bool(getattr(b, "own_slots", False)),
                           pick=getattr(cfg, "pick_order", "list") or "list")
                   for n, b in engine.books.items()},
        ),
    )


# ---------- plain-text day report (the dashboard's Report button) ----------
def report_range(engine, store, cfg, day_from, day_to):
    """Report text for every day with logged alerts or trades between two dates, with a summary at the top."""
    days = sorted({d for d in store.alert_days() if day_from <= d <= day_to} |
                  {d for d in store.daily_closed(400) if day_from <= d <= day_to})
    if not days:
        return f"No logged alerts or trades between {day_from} and {day_to}.\n"
    if len(days) == 1:
        return report_text(engine, store, cfg, days[0])
    lines, total = [f"TRADE BOT REPORT {day_from} to {day_to}: {len(days)} days", "", "DAY | trades | won | net after charges | running"], 0.0
    for d in days:
        rows = [_trade_row(t, engine=engine) for t in store.trades_on(d) if t["status"] == "CLOSED"]
        net = sum(r["net"] or 0 for r in rows)
        total += net
        lines.append(f"{d} | {len(rows)} | {sum(1 for r in rows if (r['net'] or 0) > 0)} | Rs{net:+,.0f} | Rs{total:+,.0f}")
    lines += ["", f"TOTAL Rs{total:+,.0f}", "", "=" * 60, ""]
    return "\n".join(lines) + ("\n" + "=" * 60 + "\n\n").join(report_text(engine, store, cfg, d) for d in days)


def report_text(engine, store, cfg, day=None):
    """Everything about one day in a compact text block, to copy and paste into a chat."""
    now = engine.now()
    day = day or now.date().isoformat()
    trades = store.trades_on(day)
    rows = []
    for t in trades:
        if t["status"] == "OPEN":
            live, src = _price(engine, t, _alert_prices(engine, store.recent_alerts(60)))
            rows.append(_trade_row(t, live, src))
        elif t["status"] == "CLOSED":
            rows.append(_trade_row(t, engine=engine))
    done = [r for r in rows if r["net"] is not None]
    net = sum(r["net"] for r in done)
    wins = sum(1 for r in done if r["net"] > 0)
    cap = lambda v, total, own=False: min(v, total) if total and not own else v   # the long + short limit caps each side
    o = lambda v: "no limit open" if v >= NO_LIMIT else f"max {v} open"
    a = lambda v: "no daily limit" if v >= NO_LIMIT else f"{v} a day"
    books = ", ".join(f"{'long' if n == 'long' else 'short'}: {o(cap(b.max_open, getattr(cfg, 'total_max_open', 0), getattr(b, 'own_slots', False)))}"
                      f" / {a(cap(b.max_per_day, getattr(cfg, 'total_max_per_day', 0)))}"
                      + (f" / {b.confirm} alerts in a row" if b.confirm > 1 else "")
                      + (f" / only {b.start:%H:%M}-{b.end:%H:%M}" if b.start and b.end and (b.start, b.end) != (cfg.entry_start, cfg.entry_end) else "")
                      for n, b in engine.books.items())
    if getattr(cfg, "total_max_open", 0) or getattr(cfg, "total_max_per_day", 0) or getattr(cfg, "total_stop_after_loss", False):
        books += ", long + short together: " + " / ".join(x for x in (
            f"max {cfg.total_max_open} open" if cfg.total_max_open else "",
            f"{cfg.total_max_per_day} a day" if cfg.total_max_per_day else "",
            ((f"first {cfg.total_initial_trades} freely, then one at a time until a loss" if cfg.total_initial_trades
              else ("no new trades after a loss" if cfg.total_losses_allowed == 1
                    else f"no new trades after {cfg.total_losses_allowed} losses")) if cfg.total_stop_after_loss else ""),
            "first 1 short + 1 long, then either side" if getattr(cfg, "first_one_each_side", False) and len(engine.books) > 1 else "") if x)
    out = [f"TRADE BOT DAY REPORT {day} ({'PAPER' if cfg.dry_run else 'LIVE'}) - made {now:%H:%M} IST",
           f"Rules: window {cfg.entry_start:%H:%M}-{cfg.entry_end:%H:%M}, fresh only={cfg.fresh_signal_only}, no re-entry after a loss={cfg.no_reentry_after_loss}, {books}, "
           f"SL {cfg.stop_loss_pct:g}%, timeout {f"{cfg.timeout_minutes:g} min" if cfg.timeout_minutes else "off"}{f", exit after {cfg.exit_after_missed} missed alerts" if cfg.exit_after_missed > 1 else ""}, square-off {cfg.square_off_time:%H:%M}, "
           f"margin Rs{cfg.margin_per_trade:,.0f} x{'Groww per-stock leverage' if getattr(cfg, 'margin_from_groww', False) else f'{cfg.leverage:g}'}, daily loss limit Rs{cfg.daily_loss_limit:,.0f}",
           f"RESULT: {len(rows)} trades, {wins} won, {len(done) - wins} lost, net after charges Rs{net:+,.0f}",
           "", "TRADES (side symbol qty | in > out | entry > exit/now | gross charges NET | reason | price source)"]
    for r in sorted(rows, key=lambda r: r["entry_time"]):
        net_s = "" if r["net"] is None else f"{r['net']:+.0f}"
        now_px = (r["exit_price"] if r["status"] == "CLOSED" else r["live_price"]) or 0
        out.append(f"{'SHORT' if r['side'] == 'SELL' else 'LONG'} {r['symbol']} {r['qty']}{f" [stretch {r['stretch']:.2f}]" if r.get('stretch') is not None else ''} | {r['entry_time']} > "
                   f"{r['exit_time'] or 'open'} | {r['entry_price'] or 0:.2f} > "
                   f"{now_px:.2f} | {r['gross']:+.0f} {r['charges']:.0f} {net_s} | "
                   f"{r['reason'] or r['status']} | {r['price_source'] or 'fill'}")
    for t in trades:
        if t["status"] == "FAILED":
            out.append(f"FAILED {t['symbol']} {_hms(t['entry_time'])[:5]}: {t.get('note') or ''}")
    out += ["", "ALERTS & DECISIONS (time [scan] stocks -> what the bot did)"]
    for when, payload, book, result in store.alerts_with_results(day):
        try:
            p = json.loads(payload)
        except ValueError:
            p = {}
        out.append(f"{when[11:16]} [{'long' if book == 'long' else 'short'}] {p.get('stocks') or '(empty)'} -> "
                   f"{result or 'no result saved'}")
    g = groww_account(engine, {t["symbol"] for t in trades}) if day == now.date().isoformat() else {}
    if g.get("available"):
        out += ["", f"GROWW ACCOUNT: free intraday margin Rs{g['margin_free'] or 0:,.0f}, realised Rs{g['realised_total']:+,.0f}, "
                    f"{len(g['orders'])} orders today"]
        for o in g["orders"]:
            out.append(f"  {o['time']} {o['side']} {o['symbol']} {o['filled']}/{o['qty']} @ {o['avg_price'] or 0} {o['status']}")
    return "\n".join(out) + "\n"
