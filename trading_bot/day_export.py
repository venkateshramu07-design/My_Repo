"""The day's analysis pack: everything about one trading day in one JSON file, sent to Telegram every evening.

What it holds: the rules in force, every trade (with net after charges), every Chartink alert with the bot's
decision, every signal tracked as if traded on its own (shadow), the problems logged (Alerts tab), the paper-trial
record, the circuit limits, the Groww balance, and today's 5-minute candles of the traded and signalled stocks.
No credentials or webhook payload secrets are included.

By hand on the server (any day, candles only for today):
  cd ~/My_Repo/trading_bot && .venv/bin/python day_export.py [YYYY-MM-DD]
"""
import json
import os
import subprocess
import sys
import threading
import time as _time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_CANDLE_SYMBOLS = 80        # traded stocks first, then the most-signalled others
EXPORT_DELAY_MINUTES = 30      # after the square-off: the day summary goes at +5, the trial check at +20


def _version():
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=HERE, capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except Exception:
        return ""


def _rules(cfg):
    import trial
    r = trial.rule_snapshot(cfg)
    for k in ("dry_run", "long_paper", "long_entry_start", "long_entry_end", "long_max_open", "long_max_rise5",
              "skip_lower_circuit_days", "skip_circuit_touched", "no_reentry_after_loss", "target_pct", "max_hold_minutes",
              "margin_from_balance", "paper_trial_start", "paper_trial_days"):
        r[k] = str(getattr(cfg, k, None))
    return r


def _rows(store, sql, args):
    with store.lock:
        cur = store.db.execute(sql, args)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]


def build(engine, day, candles=True, pause=0.2):
    """The pack as a dict. candles: fetch today's 5-minute candles from Groww (only possible for today)."""
    import dashboard
    import trial
    store, cfg = engine.store, engine.cfg
    trades = []
    for t in store.trades_on(day):
        row = dashboard._trade_row(t, None, "", engine=engine, cfg=cfg)
        trades.append(dict(t, net=row.get("net"), gross=row.get("gross"), charges=row.get("charges"),
                           move_pct=row.get("move_pct"), held_min=row.get("held_min"),
                           paper=engine.is_paper(t.get("book") or "main")))
    alerts = []
    for at, payload, book, result in store.alerts_with_results(day):
        try:
            p = json.loads(payload)
        except Exception:
            p = {}
        alerts.append(dict(at=at, book=book, stocks=p.get("stocks", ""), prices=p.get("trigger_prices", ""),
                           scan=p.get("scan_name", ""), result=result))
    shadow = _rows(store, "SELECT * FROM shadow WHERE day = ? ORDER BY id", (day,))
    events = _rows(store, "SELECT at, level, text FROM events WHERE at LIKE ? ORDER BY id", (f"{day}%",))
    circuits = _rows(store, "SELECT symbol, lo, hi FROM circuits WHERE day = ?", (day,))
    try:
        trial_rec = trial._log(store).get(day)
    except Exception:
        trial_rec = None
    bal = None
    if getattr(cfg, "margin_from_balance", False) and hasattr(engine, "groww_balance"):
        try:
            bal = engine.groww_balance()
        except Exception:
            bal = None
    pack = dict(kind="tradebot_day_pack", day=day, made_at=engine.now().isoformat(timespec="seconds"),
                bot_version=_version(), rules=_rules(cfg), margin_per_trade=cfg.margin_per_trade,
                groww_balance=bal, trades=trades, alerts=alerts, shadow=shadow, events=events,
                circuits=circuits, trial=trial_rec, candles={}, candle_errors={})
    if candles and day == engine.now().date().isoformat():
        seen = {}
        for t in trades:
            seen[t["symbol"]] = 1e9
        for a in alerts:
            for s in (x.strip().upper() for x in a["stocks"].split(",")):
                if s:
                    seen[s] = seen.get(s, 0) + 1
        symbols = sorted(seen, key=lambda s: -seen[s])[:MAX_CANDLE_SYMBOLS]
        now = engine.now()
        for s in symbols:
            try:
                rows = engine.broker.candles(s, now, 5) or []
                pack["candles"][s] = [[c[0].strftime("%H:%M") if hasattr(c[0], "strftime") else str(c[0]),
                                       *[float(x) if x is not None else None for x in c[1:6]]] for c in rows]
            except Exception as e:
                pack["candle_errors"][s] = type(e).__name__
            if pause:
                _time.sleep(pause)
    return pack


def save(pack, data_dir=None):
    data_dir = data_dir or os.path.join(HERE, "data")
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, f"day_pack_{pack['day']}.json")
    with open(path, "w") as fh:
        json.dump(pack, fh, separators=(",", ":"), default=str)
    return path


def caption(pack):
    t = pack["trades"]
    closed = [x for x in t if x["status"] == "CLOSED"]
    net = sum(x.get("net") or 0 for x in closed)
    return (f"📦 Day pack {pack['day']}: {len(closed)} closed trades, net ₹{net:,.0f}, {len(pack['alerts'])} alerts, "
            f"{len(pack['events'])} problems logged, candles for {len(pack['candles'])} stocks. "
            f"Upload this file to Claude for the day's analysis.")


def send(engine, pack, path, post=None):
    import scan_rebuild
    return scan_rebuild.send_telegram(engine.cfg, caption(pack), [path], post=post)


def check(engine, background=True):
    """From the bot's timer: once a trading day, EXPORT_DELAY_MINUTES after the square-off, build, save and send."""
    if engine.quiet:
        return False
    now = engine.now()
    if now.weekday() >= 5:
        return False
    at = datetime.combine(now.date(), engine.cfg.square_off_time) + timedelta(minutes=EXPORT_DELAY_MINUTES)
    if now.replace(tzinfo=None) < at:
        return False
    day = now.date().isoformat()
    if engine.store.get_setting("day_pack_sent") == day:
        return False
    if not engine.store.trades_on(day) and not engine.store.alerts_on(day):
        return False     # a holiday: nothing to send
    engine.store.set_setting("day_pack_sent", day)

    def work():
        try:
            pack = build(engine, day)
            path = save(pack)
            send(engine, pack, path)
        except Exception as e:
            engine.log.exception("Day pack failed")
            engine.notify(f"⚠️ Day pack for {day} failed: {type(e).__name__}")
    if background:
        threading.Thread(target=work, name="day-pack", daemon=True).start()
    else:
        work()
    return True


if __name__ == "__main__":
    from broker import make_broker
    from config import Config
    from engine import Engine
    from store import Store
    cfg = Config.from_env()
    eng = Engine(cfg, make_broker(cfg), Store(cfg.db_path), quiet=False)
    day = sys.argv[1] if len(sys.argv) > 1 else eng.now().date().isoformat()
    pack = build(eng, day)
    path = save(pack)
    print(caption(pack))
    print("saved", path, "| sent to Telegram" if send(eng, pack, path) else "| not sent")
