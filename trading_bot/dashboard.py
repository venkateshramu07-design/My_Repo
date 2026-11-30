"""Numbers for the dashboard page: P&L after charges, open trades, history and recent alerts."""
import json
import time as _time
from datetime import datetime, time

_groww_cache = {"at": -1e9, "data": None}
GROWW_REFRESH_SECONDS = 60


def _groww(engine):
    """The broker that talks to Groww: the live broker, or the paper broker's price source."""
    b = engine.broker
    return b if hasattr(b, "orders_today") else getattr(b, "data", None)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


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


def phase(cfg, now):
    if now.weekday() >= 5:
        return "closed", "Weekend: market closed"
    t = now.time()
    if t < time(9, 15):
        return "pre", "Pre-market: waiting for the open"
    if t < cfg.entry_start:
        return "open", "Market open: entries start at 9:45"
    if t < cfg.entry_end:
        return "entry", f"Entry window open until {cfg.entry_end:%H:%M}"
    if t < cfg.square_off_time:
        return "manage", f"No new entries: managing open trades until {cfg.square_off_time:%H:%M}"
    if t < time(15, 30):
        return "closing", "Square-off done: market closing"
    return "closed", "Market closed for the day"


def _trade_row(t, live=None, source="", engine=None):
    side = t["side"]
    exit_price = t.get("exit_price")
    if t["status"] == "CLOSED" and not exit_price and engine is not None:
        # no exit price was recorded: estimate it from the stock's last Chartink price before the exit
        exit_price = engine.last_alert_price(t.get("book") or "main", t["symbol"], t.get("exit_time"))
        source = "estimated from Chartink" if exit_price else "exit price unknown"
    price = exit_price if t["status"] == "CLOSED" else live
    g = gross(side, t.get("entry_price"), price, t.get("qty"))
    c = charges(side, t.get("entry_price"), price, t.get("qty")) if price else 0.0
    return dict(
        id=t["id"], book=t.get("book") or "main", side=side, symbol=t["symbol"], qty=t["qty"],
        entry_time=(t.get("entry_time") or "")[11:16], exit_time=(t.get("exit_time") or "")[11:16],
        entry_price=t.get("entry_price"), exit_price=exit_price, live_price=live,
        stop=t.get("sl_price"), last_signal=(t.get("last_signal_at") or "")[11:16],
        price_source=source,
        move_pct=round(((price - t["entry_price"]) / t["entry_price"] * 100) * (-1 if side == "SELL" else 1), 2)
        if price and t.get("entry_price") else None,
        status=t["status"], reason=t.get("exit_reason") or t.get("note") or "",
        gross=round(g, 2), charges=round(c, 2), net=round(g - c, 2) if price else None,
        margin=round((t.get("entry_price") or 0) * (t.get("qty") or 0), 2),
    )


def build(engine, store, cfg):
    now = engine.now()
    today = now.date().isoformat()
    code, label = phase(cfg, now)

    raw_alerts = store.recent_alerts(40)
    alert_price = {}  # (book, symbol) -> latest Chartink price, newest alert first
    for a in raw_alerts:
        try:
            for sym, px in engine.parse_alert(json.loads(a["payload"])):
                if px:
                    alert_price.setdefault((a["book"], sym), (px, a["received_at"][11:16]))
        except (ValueError, AttributeError):
            pass

    open_rows = []
    for t in store.active_trades():
        live, source = None, ""
        try:
            live = engine.broker.ltp(t["symbol"])
            source = "live" if live else ""
        except Exception:
            live = None
        if not live:  # no Groww price: use the latest Chartink price for the stock
            px = alert_price.get((t.get("book") or "main", t["symbol"]))
            if px:
                live, source = px[0], f"Chartink {px[1]}"
        open_rows.append(_trade_row(t, live, source))

    todays = [_trade_row(t, engine=engine) for t in store.trades_on(today) if t["status"] == "CLOSED"]
    failed = [dict(symbol=t["symbol"], time=(t.get("entry_time") or "")[11:16], note=t.get("note") or "")
              for t in store.trades_on(today) if t["status"] == "FAILED"]

    realized = sum(r["net"] or 0 for r in todays)
    unrealized = sum(r["net"] or 0 for r in open_rows if r["net"] is not None)
    wins = sum(1 for r in todays if (r["net"] or 0) > 0)
    losses = sum(1 for r in todays if r["net"] is not None and r["net"] <= 0)

    history = []
    for day, trades in sorted(store.daily_closed(30).items()):
        rows = [_trade_row(t, engine=engine) for t in trades]
        history.append(dict(day=day, net=round(sum(r["net"] or 0 for r in rows), 2), trades=len(rows),
                            wins=sum(1 for r in rows if (r["net"] or 0) > 0)))
    cum = 0.0
    for h in history:
        cum += h["net"]
        h["cumulative"] = round(cum, 2)

    alerts = []
    for a in raw_alerts:
        try:
            p = json.loads(a["payload"])
        except ValueError:
            p = {}
        alerts.append(dict(time=a["received_at"][11:19], day=a["received_at"][:10], book=a["book"],
                           scan=str(p.get("scan_name") or ""), stocks=str(p.get("stocks") or ""),
                           result=a.get("result") or ""))

    margin_in_use = sum(r["margin"] for r in open_rows) / (cfg.leverage or 1)
    return dict(
        now=now.isoformat(timespec="seconds"), phase=code, phase_label=label,
        dry_run=cfg.dry_run, trading_enabled=cfg.trading_enabled,
        margin_per_trade=cfg.margin_per_trade, leverage=cfg.leverage,
        today=dict(realized=round(realized, 2), unrealized=round(unrealized, 2),
                   total=round(realized + unrealized, 2), closed=len(todays), wins=wins,
                   losses=losses, open=len(open_rows), margin_in_use=round(margin_in_use, 2)),
        groww=groww_account(engine, {t["symbol"] for t in store.trades_on(today)}),
        open_trades=open_rows, closed_today=todays, failed_today=failed, history=history, alerts=alerts,
        rules=dict(
            window=f"{cfg.entry_start:%H:%M}–{cfg.entry_end:%H:%M}", square_off=f"{cfg.square_off_time:%H:%M}",
            stop_loss_pct=cfg.stop_loss_pct, fresh_only=cfg.fresh_signal_only,
            books={n: dict(side=b.side, max_open=b.max_open, max_per_day=b.max_per_day, confirm=b.confirm)
                   for n, b in engine.books.items()},
        ),
    )
