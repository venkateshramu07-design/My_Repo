# 1. System overview

## Data flow

```
 Chartink (cloud)                         DigitalOcean server (Ubuntu, systemd "tradebot")
 ┌──────────────────┐   POST every 5 min  ┌───────────────────────────────────────────────────────────────┐
 │ XX_S short scan  │ ──────────────────▶ │ /webhook/<secret>       app.py (Flask, gunicorn -w1 --threads8)│
 │ XX_L long scan   │ ──────────────────▶ │ /webhook-long/<secret>      │                                   │
 └──────────────────┘  {stocks, trigger_  │                             ▼                                   │
                        prices, scan_name}│   engine.py  ── rules: confirm, enter, hold, exit, stop, limits │
                                          │      │   ▲                                                      │
                                          │      ▼   │ prices, margin, circuit limits, order status         │
 Groww Trade API  ◀───────────────────────│   broker.py  GrowwBroker (live) / PaperBroker (DRY_RUN)         │
                                          │      │                                                          │
                                          │   store.py   SQLite data/trades.db: alerts, trades, events, ... │
                                          │      │                                                          │
                                          │   dashboard.py + templates/dashboard.html  (phone dashboard)    │
                                          │   simulate_day.py / advisor.py (Simulator, replays past days)   │
                                          │   trial.py (paper-trial self-check), day_export.py (15:45 pack) │
 Telegram  ◀──────────────────────────────│   notifications, reports, day pack                              │
                                          └───────────────────────────────────────────────────────────────┘
                                            watchdog.py (cron, every minute): bot down/stuck → Telegram, restart
```

A background timer thread in `engine.py` (`tick()`) runs every few seconds. It handles the exits that happen
between alerts: the no-alert timeout, stop-loss fills, the 15:15 square-off and the loss limit.

## Modules (`trading_bot/`)

| File | Lines | Role |
|---|---|---|
| `app.py` | 324 | Flask app factory `create_app()`: webhooks, status, panic, dashboard API, Simulator API, background timer |
| `engine.py` | 2,475 | **All trading rules.** Books (`main` = short, `long`), alert handling, confirmation, entries, exits, stops, limits, circuit checks, restart recovery, notifications |
| `broker.py` | 645 | `GrowwBroker`: login (API key + TOTP/secret), LTP, quotes, circuit limits, margin, orders, stop orders, positions. `PaperBroker`: the same interface, but only logs |
| `config.py` | 305 | Every setting, read from `.env`, with validation (`Config.validate`) |
| `store.py` | 322 | SQLite tables: alerts, trades, events, circuits, shadow signals, trial, recorded alerts |
| `dashboard.py` | 748 | Data for the dashboard: live P&L after charges, per-side totals, Signals & decisions, performance |
| `templates/dashboard.html` | 1,561 | Single-page phone dashboard (tabs: Alerts, Trade blotter, Performance, Signals & decisions, Simulator, Groww account, Rules) |
| `simulate_day.py` | 1,233 | Simulator: replays logged live alerts or an uploaded Chartink backtest CSV through the **real engine** using Groww 1-min history prices |
| `advisor.py` | 796 | After a Simulator run, tries rule variants and reports which would have done better, with confidence |
| `trial.py` | 436 | Automatic paper trial: each evening compares paper trades with a replay and flags problems |
| `day_export.py` | 173 | "Day pack" JSON sent to Telegram at 15:45: trades, alerts, decisions, shadow signals, events, candles |
| `watchdog.py` | 196 | Cron: Telegram alert if the bot is down or stuck, restarts it at most every 15 min |
| `scorer.py` | 119 | Optional signal model (`PICK_ORDER=model`): off in the current settings |
| `exit_compare.py`, `alert_order_check.py`, `scan_rebuild.py` | – | Read-only research: replay exit rules; how Chartink orders stocks; rebuild the old X_SHORT scan from prices |
| `history_download.py` | 246 | Downloads Groww 5-min history into monthly zips (research) |
| `check_groww.py`, `check_prices.py`, `order_flow_check.py`, `paper_test.py` | – | Owner's checks of the Groww API. `order_flow_check.py` is the only one that sends a real order (1 share, on purpose) |
| `reset_dashboard.py`, `fix_trade.py` | – | Clean-slate reset (backs up first) and correcting a trade's exit price by hand |
| `tests/` | 16 files | 410 pytest tests, all offline (they use `PaperBroker` and an in-memory database) |

## HTTP endpoints (`app.py`; `<secret>` = `WEBHOOK_SECRET`; a wrong secret gets 404)

| Endpoint | Purpose |
|---|---|
| `POST /webhook/<s>` | Short scan alert → `engine` book `main` |
| `POST /webhook-long/<s>` | Long scan alert → book `long` |
| `POST /record/<s>?tag=` / `GET /recorded/<s>` | Record alerts only (never trades), download as CSV |
| `GET /status/<s>` | JSON: mode, books, open trades, today's trades |
| `POST /exit/<s>`, `POST /api/panic/<s>`, `POST /api/resume/<s>` | Close everything / panic (close and halt) / resume |
| `GET /dashboard/<s>`, `GET /api/dashboard/<s>` | Dashboard page and its data |
| `POST/GET /api/simulate/<s>`, `/stop` | Start, poll or stop a Simulator run (refused during market hours) |
| `GET /api/report/<s>` | Send the report to Telegram |
| `GET /health`, `GET /heartbeat` | Liveness (used by the watchdog) |

The Chartink webhook body looks like this:
`{"stocks": "AAA,BBB", "trigger_prices": "500,1000", "scan_name": "XX_S", "triggered_at": "..."}`.

## Deployment (owner's server)
- DigitalOcean droplet, Ubuntu, about 458 MB RAM. The code is at `~/My_Repo/trading_bot`, with a virtualenv in `.venv`.
- systemd unit `tradebot`: `gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 "app:create_app()"`. It must be **one worker**,
  because the engine state is in the process.
- Settings are in `.env` (gitignored) and data in `data/` (gitignored). Logs: `journalctl -u tradebot`, in UTC.
- Cron runs `watchdog.py` every minute.
- Updating: `git pull` then `systemctl restart tradebot`. The owner's commands first check that no trade is open,
  and code is loaded only after 15:30 IST.
- The owner works from a phone: Termius (SSH), the dashboard at `http://<server>:8000/dashboard/<secret>`, and Telegram.

## Time and market facts the code relies on
- IST (UTC+5:30). NSE cash market 09:15–15:30. Intraday (MIS) positions must be closed by the broker's cut-off;
  the bot squares off at 15:15.
- Chartink sends a webhook only when at least one stock matches. A missing alert can mean "no stocks" or "late".
- Chartink conditions marked `[0]` use the **candle that is still forming** (they repaint). `[-1]` is the last finished candle.
- Intraday charges are estimated per trade (brokerage, STT, exchange, SEBI, stamp duty, GST): about ₹142 for a
  ₹2.7 lakh round trip.
