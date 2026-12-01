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


def create_app(cfg=None, broker=None, store=None, start_timer=True, background=True):
    cfg = cfg or Config.from_env()
    store = store or Store(cfg.db_path)
    engine = Engine(cfg, broker or make_broker(cfg), store)
    app = Flask(__name__)
    app.engine = engine

    def check_secret(secret):
        if not hmac.compare_digest(secret, cfg.webhook_secret):
            abort(404)

    def receive(secret, book):
        check_secret(secret)
        if book not in engine.books:
            abort(404)
        payload = request.get_json(silent=True)
        if payload is None:  # some senders post form data
            payload = request.form.to_dict() or {}
        alert_id = store.log_alert(engine.now().isoformat(timespec="seconds"), json.dumps(payload), book)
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
        """Panic button: close every open trade now."""
        check_secret(secret)
        with engine.lock:
            ok = all([engine.exit(t, "manual exit") for t in store.active_trades()])
        return jsonify(ok=ok)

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
        """Start a one-day replay in the background: {"day": "2026-11-30", "start": "10:00", "stop": "14:30"}."""
        check_secret(secret)
        p = request.get_json(silent=True) or {}
        try:
            day = datetime.strptime(p.get("day") or engine.now().date().isoformat(), "%Y-%m-%d").date()
            start = datetime.strptime(p.get("start") or "10:00", "%H:%M").time()
            stop = datetime.strptime(p.get("stop") or "14:30", "%H:%M").time()
        except ValueError:
            return jsonify(state="error", error="Use a date like 2026-11-30 and times like 10:00"), 400
        if not (start < stop):
            return jsonify(state="error", error="The start time must be before the end time"), 400
        return jsonify(simulate_day.start_job(engine, store, day, start, stop))

    @app.get("/api/simulate/<secret>")
    def simulate_status(secret):
        check_secret(secret)
        return jsonify(simulate_day.job_status())

    @app.get("/api/report/<secret>")
    def day_report(secret):
        """The day as plain text (the dashboard's Report button). ?day=YYYY-MM-DD for another day."""
        check_secret(secret)
        day = request.args.get("day") or None
        if day:
            try:
                datetime.strptime(day, "%Y-%m-%d")
            except ValueError:
                abort(400)
        return Response(dashboard.report_text(engine, store, cfg, day), mimetype="text/plain; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    @app.get("/health")
    def health():
        return "ok"

    if start_timer:
        threading.Thread(target=_timer_loop, args=(engine,), daemon=True).start()
    return app


def _safe(fn, *args):
    try:
        log.info("Result: %s", fn(*args))
    except Exception:
        log.exception("Alert handling failed")


def _timer_loop(engine):
    while True:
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
