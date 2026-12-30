"""Offline end-to-end demo of the trading bot: no Groww, no Chartink, no Telegram, no network.

It starts the real Flask app (app.py) with the real engine (engine.py) on the paper broker and an in-memory database,
sends it Chartink-style webhook alerts for one made-up day, and prints every decision, the trades and the dashboard
numbers. The settings are the ones the bot ran with in the 30 Dec 2026 paper trial (see 02_RULES_AND_SETTINGS.md).

Run from the repository root:   python3 handover/demo/run_offline_demo.py
"""
import sys
from datetime import datetime, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "trading_bot"
sys.path.insert(0, str(ROOT))

import engine as engine_mod                     # noqa: E402
from app import create_app                      # noqa: E402
from broker import IST, PaperBroker             # noqa: E402
from config import Config                       # noqa: E402
from store import Store                         # noqa: E402

SECRET = "demo-secret-0123456789"
DAY = (2026, 12, 31)

cfg = Config(dry_run=True, trading_enabled=True, webhook_secret=SECRET, groww_api_key="", groww_totp_secret="",
             groww_api_secret="", side="SELL", margin_per_trade=54073.74, leverage=5, exchange="NSE",
             entry_start=time(9, 15), entry_end=time(15, 0), square_off_time=time(15, 15),
             signal_timeout_minutes=6, max_trades_per_day=999, max_open_trades=3, stop_loss_pct=1.5,
             fresh_signal_only=False, max_prior_move_pct=0, telegram_bot_token="", telegram_chat_id="",
             db_path=":memory:", long_enabled=True)
cfg.alert_interval_minutes = 5
cfg.confirm_alerts = 2
cfg.exit_after_missed = 1
cfg.daily_loss_limit = 5000
cfg.no_reentry_after_loss = True
cfg.long_max_open = 3
cfg.validate()

clock = [datetime(*DAY, 9, 0, tzinfo=IST)]
engine_mod.now_ist = lambda: clock[0]
broker, store = PaperBroker(cfg), Store(":memory:")
app = create_app(cfg, broker, store, start_timer=False, background=False)
client = app.test_client()


def at(hhmm):
    h, m = map(int, hhmm.split(":"))
    clock[0] = datetime(*DAY, h, m, tzinfo=IST)


def alert(hhmm, stocks, prices, long=False):
    at(hhmm)
    url = f"/webhook-long/{SECRET}" if long else f"/webhook/{SECRET}"
    r = client.post(url, json={"stocks": stocks, "trigger_prices": prices,
                               "scan_name": "XX_L" if long else "XX_S"})
    print(f"{hhmm} {'LONG ' if long else 'SHORT'} alert [{stocks or '-'}] -> {r.get_json().get('result')}")


def tick(hhmm):
    at(hhmm)
    app.engine.tick()
    print(f"{hhmm} timer tick (timeouts, stop-loss, square-off)")


# A made-up day. Prices come from the alerts (the paper broker has no live feed here).
alert("09:30", "AAA,BBB", "500,1000")            # 1st alert: not confirmed yet (CONFIRM_ALERTS=2)
alert("09:35", "AAA,BBB", "498,1001")            # 2nd alert in a row: both shorts entered
alert("09:40", "AAA,BBB,CCC", "495,1002,200")    # holding; CCC seen once
alert("09:45", "AAA,CCC", "490,199")             # BBB missing -> exits (EXIT_AFTER_MISSED_ALERTS=1); CCC entered
alert("09:50", "AAA,CCC", "485,203.5")           # CCC 2.3% against the short (stop at 1.5% = 202.00)
tick("09:51")                                    # stop-loss check (needs a live price: see note at the end)
alert("09:55", "AAA,CCC", "484,203")             # CCC lost today -> no re-entry (NO_REENTRY_AFTER_LOSS)
alert("09:35", "LLL", "300", long=True)
alert("09:40", "LLL", "301", long=True)          # long confirmed and entered (paper)
tick("09:47")                                    # no long alert for 7 min > SIGNAL_TIMEOUT_MINUTES=6 -> LLL exits
alert("10:00", "", "")                           # empty alert: AAA no longer in the scan -> exits
tick("15:15")                                    # square-off time: anything open is closed

print("\nTrades:")
for t in store.trades_on("2026-12-31"):
    print(f"  {t['symbol']:4} {t['side']:4} qty {t['qty']:>4}  in {t['entry_price']:>8}  out {t.get('exit_price')!s:>8}  "
          f"status {t['status']:6}  {t.get('exit_reason') or ''}")
d = client.get(f"/api/dashboard/{SECRET}").get_json()
print("\nDashboard API keys:", ", ".join(sorted(d)[:25]), "...")
print("Today:", {k: v for k, v in (d.get("today") or {}).items() if not isinstance(v, (list, dict))})
print("\nNOTE: with no Groww price feed the paper broker has no live price, so the 1.5% stop-loss on CCC was not"
      "\nchecked between alerts; CCC closed on the next exit signal instead. On the server the stop is checked"
      "\nagainst Groww live prices (dashboard shows GROWW LIVE PRICES). See 04_VALIDATION_PLAN.md, item S-3.")
