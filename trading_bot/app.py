"""Webhook server. Chartink posts alerts to /webhook/<WEBHOOK_SECRET>.

Run with ONE worker (the one-trade rule and the timers live in this process):
    gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 'app:create_app()'
"""
import hmac
from datetime import datetime
import json
import logging
import threading
import time

from flask import Flask, Response, abort, jsonify, request

from broker import make_broker, now_ist
from config import Config
import dashboard
import simulate_day
from pathlib import Path
from engine import Engine
from store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


class EventLogHandler(logging.Handler):
    """Copies the live bot's warnings and errors into the dashboard's Alerts tab (not the simulator's)."""
    LOGGERS = ("engine", "broker", "app")

    def __init__(self, store, clock):
        super().__init__(logging.ERROR)   # warnings worth your attention are sent through notify() already
        self.store, self.clock = store, clock

    def emit(self, record):
        if record.name.startswith("engine.sim") or threading.current_thread().name == "simulator":
            return
        try:
            text = record.getMessage().splitlines()[0]
            if record.exc_info and record.exc_info[1] is not None:
                text += f": {type(record.exc_info[1]).__name__}: {record.exc_info[1]}"
            if text.startswith("Could not record alert"):
                return
            self.store.add_event(self.clock().isoformat(timespec="seconds"),
                                 "critical", text)
        except Exception:
            pass   # never let the alert log break the bot


def _attach_event_log(store, clock):
    for name in EventLogHandler.LOGGERS:
        lg = logging.getLogger(name)
        for h in [h for h in lg.handlers if isinstance(h, EventLogHandler)]:
            lg.removeHandler(h)
        lg.addHandler(EventLogHandler(store, clock))


def create_app(cfg=None, broker=None, store=None, start_timer=True, background=True):
    cfg = cfg or Config.from_env()
    store = store or Store(cfg.db_path)
    engine = Engine(cfg, broker or make_broker(cfg), store)
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024   # room for uploaded Chartink exports
    app.engine = engine
    started = time.monotonic()
    _attach_event_log(store, engine.now)

    def check_secret(secret):
        if not hmac.compare_digest(secret, cfg.webhook_secret):
            abort(404)

    def receive(secret, book):
        check_secret(secret)
        payload = request.get_json(silent=True)
        if payload is None:  # some senders post form data
            payload = request.form.to_dict() or {}
        if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), str):
            return jsonify(ok=False, error="Expected stocks as a comma-separated string"), 400
        # An explicit empty list is valid. Missing data must never count as a missed scan.
        event_id = payload.get("event_id")
        if event_id is not None and (not isinstance(event_id, str) or not event_id.strip() or len(event_id)>200):
            return jsonify(ok=False, error="Invalid event_id"), 400
        if book not in engine.books:
            if book == "long":   # long side off: keep the alert for the long paper replay, never trade it
                store.log_alert(engine.now().isoformat(timespec="seconds"), json.dumps(payload), book)
                log.info("Alert [long, paper only] %s: %s", payload.get("scan_name"), payload.get("stocks"))
                return jsonify(ok=True, result="logged for the long paper replay (LONG_ENABLED=false)")
            abort(404)
        when = engine.now().isoformat(timespec="seconds")
        if event_id is None:
            alert_id = store.log_alert(when, json.dumps(payload), book)
        else:
            alert_id = store.log_unique_alert(when, json.dumps(payload), book, event_id.strip())
            if alert_id is None:
                return jsonify(ok=True, result="duplicate event_id ignored")
        log.info("Alert [%s] %s: %s", book, payload.get("scan_name"), payload.get("stocks"))
        def run():
            result = engine.handle_alert(payload, alert_id, book)
            store.set_alert_result(alert_id, result)
            return result
        if background:  # answer Chartink immediately, trade in the background
            threading.Thread(target=_safe, args=(run,), daemon=True).start()
            return jsonify(ok=True)
        return jsonify(ok=True, result=run())

    @app.post("/webhook/<secret>")
    def webhook(secret):
        return receive(secret, "main")

    @app.post("/webhook-long/<secret>")
    def webhook_long(secret):
        """Alerts of the long scan (only when LONG_ENABLED=true)."""
        return receive(secret, "long")

    @app.post("/record/<secret>")
    def record(secret):
        """Record-only webhook: saves the alert with its exact time and NEVER trades on it.
        Optional ?tag=5min to label the source."""
        check_secret(secret)
        payload = request.get_json(silent=True)
        if payload is None:
            payload = request.form.to_dict() or {}
        tag = (request.args.get("tag") or "record")[:20]
        store.record_alert(engine.now().isoformat(timespec="seconds"), tag, json.dumps(payload))
        log.info("Recorded (%s) %s: %s", tag, payload.get("scan_name"), payload.get("stocks"))
        return jsonify(ok=True)

    @app.get("/recorded/<secret>")
    def recorded(secret):
        """Download one day's recorded alerts as CSV: /recorded/<secret>?day=2026-11-30&tag=5min"""
        check_secret(secret)
        day = request.args.get("day") or engine.now().date().isoformat()
        lines = ["received_at,tag,scan_name,stock,price"]
        for received_at, tag, raw in store.recorded_on(day, request.args.get("tag")):
            p = json.loads(raw)
            for sym, price in engine.parse_alert(p):
                scan = str(p.get("scan_name") or "").replace(",", " ")
                lines.append(f"{received_at},{tag},{scan},{sym},{'' if price is None else price}")
        return Response("\n".join(lines) + "\n", mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=recorded_{day}.csv"})

    @app.get("/status/<secret>")
    def status(secret):
        check_secret(secret)
        return jsonify(
            dry_run=cfg.dry_run,
            trading_enabled=cfg.trading_enabled,
            books={n: dict(side=b.side, max_open=b.max_open, max_per_day=b.max_per_day, confirm_alerts=b.confirm,
                           second_only_after_win=b.second_only_after_win) for n, b in engine.books.items()},
            now=now_ist().isoformat(timespec="seconds"),
            open_trades=store.active_trades(),
            trades_today=store.trades_on(now_ist().date().isoformat()),
        )

    @app.post("/exit/<secret>")
    def manual_exit(secret):
        """Close every open trade now AND stop new trades until Resume (same as the panic button): closing alone
        left the bot armed to re-enter at the next alert."""
        check_secret(secret)
        closed, failed = engine.panic()
        return jsonify(ok=not failed, closed=closed, failed=failed, halted_at=engine.halted())

    @app.post("/api/panic/<secret>")
    def panic(secret):
        """Dashboard panic button: close every open trade and take no new trades until Resume."""
        check_secret(secret)
        closed, failed = engine.panic()
        return jsonify(ok=not failed, closed=closed, failed=failed, halted_at=engine.halted())

    @app.post("/api/alerts-seen/<secret>")
    def alerts_seen(secret):
        """The dashboard's Alerts tab was opened: clear the unread count."""
        check_secret(secret)
        store.mark_events_seen()
        return jsonify(ok=True)

    @app.post("/api/resume/<secret>")
    def resume(secret):
        check_secret(secret)
        engine.resume()
        return jsonify(ok=True, halted_at=engine.halted())

    @app.get("/dashboard/<secret>")
    def dashboard_page(secret):
        """The trade-tracking dashboard (HTML). It loads its numbers from /api/dashboard/<secret>."""
        check_secret(secret)
        html = (Path(__file__).parent / "templates" / "dashboard.html").read_text(encoding="utf-8")
        return Response(html, mimetype="text/html", headers={"Cache-Control": "no-store"})

    @app.get("/api/dashboard/<secret>")
    def dashboard_api(secret):
        check_secret(secret)
        return jsonify(dashboard.build(engine, store, cfg))

    @app.post("/api/simulate/<secret>")
    def simulate_start(secret):
        """Start a replay in the background: {"from": "2026-11-30", "to": "2026-12-02"} (or {"day": ...} for one day)."""
        check_secret(secret)
        p = request.get_json(silent=True) or {}
        today = engine.now().date().isoformat()
        try:
            day_from = datetime.strptime(p.get("from") or p.get("day") or today, "%Y-%m-%d").date()
            day_to = datetime.strptime(p.get("to") or p.get("day") or p.get("from") or today, "%Y-%m-%d").date()
        except ValueError:
            return jsonify(state="error", error="Use dates like 2026-11-30"), 400
        if day_to < day_from:
            return jsonify(state="error", error="The 'to' date must be on or after the 'from' date"), 400
        now = engine.now()
        if now.weekday() < 5 and MARKET_BUSY[0] <= now.time().replace(tzinfo=None) <= MARKET_BUSY[1]:
            return jsonify(state="error", error="Market hours: run the Simulator after 15:35, so it can't slow "
                                                "down the bot's stop-loss and exit checks (paper or real)"), 409
        uploads = {k: v for k, v in (("main", p.get("short_csv")), ("long", p.get("long_csv"))) if v} or None
        only = {"short": ("main",), "long": ("long",)}.get(p.get("sides") or "both")
        return jsonify(simulate_day.start_job(engine, store, day_from, day_to, uploads=uploads, only_books=only))

    @app.post("/api/simulate/<secret>/stop")
    def simulate_stop(secret):
        check_secret(secret)
        return jsonify(simulate_day.stop_job())

    @app.get("/api/simulate/<secret>")
    def simulate_status(secret):
        check_secret(secret)
        return jsonify(dict(simulate_day.job_status(engine), days_available=store.alert_days()))

    @app.get("/api/report/<secret>")
    def day_report(secret):
        """The day as plain text (the dashboard's Report button). ?day=YYYY-MM-DD for another day."""
        check_secret(secret)
        day = request.args.get("day") or None
        day_from, day_to = request.args.get("from") or day, request.args.get("to") or day
        for d in (day_from, day_to):
            if d:
                try:
                    datetime.strptime(d, "%Y-%m-%d")
                except ValueError:
                    abort(400)
        if day_from and day_to and day_from != day_to:
            text = dashboard.report_range(engine, store, cfg, min(day_from, day_to), max(day_from, day_to))
        else:
            text = dashboard.report_text(engine, store, cfg, day_from or day_to)
        return Response(text, mimetype="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})

    @app.get("/health")
    def health():
        return "ok"

    @app.get("/heartbeat")
    def heartbeat():
        """For watchdog.py: seconds since the background loop (stop-loss, exits, square-off) last ran."""
        last = getattr(engine, "last_loop", None)
        return {"loop_age": None if last is None else round(time.monotonic() - last, 1),
                "uptime": round(time.monotonic() - started, 1)}

    if start_timer:
        engine.start_notifier()
        threading.Thread(target=_timer_loop, args=(engine,), daemon=True).start()
        if cfg.telegram_bot_token and cfg.telegram_chat_id:
            threading.Thread(target=_telegram_loop, args=(engine, cfg), daemon=True).start()
    return app


MARKET_BUSY = (datetime.strptime("09:05", "%H:%M").time(), datetime.strptime("15:35", "%H:%M").time())


def _safe(fn, *args):
    try:
        log.info("Result: %s", fn(*args))
    except Exception:
        log.exception("Alert handling failed")


TELEGRAM_COMMANDS = ("/status", "status", "/pnl", "pnl", "/positions", "positions")


def telegram_reply(engine, cfg, update):
    """The answer to one Telegram message, or None. Only your own chat (TELEGRAM_CHAT_ID) gets answers."""
    msg = update.get("message") or {}
    if str((msg.get("chat") or {}).get("id")) != str(cfg.telegram_chat_id):
        return None
    text = (msg.get("text") or "").strip().lower().split("@")[0]
    if text in TELEGRAM_COMMANDS:
        return engine.status_text()
    if text in ("/start", "/help", "help"):
        return "Send /status for open positions, closed trades and today's P&L."
    return None


def _telegram_loop(engine, cfg):
    """Answers /status in Telegram (long polling: Telegram holds each request up to 50 s until a message comes)."""
    import requests
    base = f"https://api.telegram.org/bot{cfg.telegram_bot_token}"
    offset = None
    while True:
        try:
            r = requests.get(f"{base}/getUpdates", params={"timeout": 50, "offset": offset}, timeout=60)
            for u in r.json().get("result") or []:
                offset = u["update_id"] + 1
                reply = telegram_reply(engine, cfg, u)
                if reply:
                    requests.post(f"{base}/sendMessage", json={"chat_id": cfg.telegram_chat_id, "text": reply},
                                  timeout=10)
        except Exception as e:   # usually a short Telegram hiccup; retried in 10 s. Never log the token (it's in the URL)
            log.warning("Telegram command check failed: %s", engine.redact(e))
            time.sleep(10)


def _timer_loop(engine):
    while True:
        engine.last_loop = time.monotonic()
        try:
            engine.tick()
        except Exception:
            log.exception("Timer error")
        try:
            dashboard.sample(engine)  # price history for the dashboard's live charts
        except Exception:
            log.exception("Dashboard sampling error")

        time.sleep(5)


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=8000)
