# 3. How to run everything (offline, no accounts needed)

Tested on Linux with Python 3.11 or later. Nothing below needs Groww, Chartink, Telegram or a network connection.

## 3.1 Get the code
Either unzip the bundle, or clone the repository and check out branch `ccr-8332c8c4-vefma0` at commit `2b75930`.
```
cd My_Repo/trading_bot
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # includes pytest
```
`requirements.txt` pins flask, gunicorn, python-dotenv, requests, growwapi, pyotp and pytest. `growwapi` is used only
when Groww keys are set, so paper mode and the tests don't use it.

## 3.2 Automated tests (410, about 30 s)
```
cd My_Repo/trading_bot && python3 -m pytest -q tests
```
Expected result: `410 passed`. All tests run offline, with `PaperBroker` and an in-memory SQLite database. Most
behaviour tests are in `tests/test_engine.py`. They drive the real Flask app with webhook posts and a frozen clock,
through the `Bot` helper at the top of that file. The `test_audit*.py` and `test_review.py` files hold the
regression tests added after the outside reviews.

## 3.3 Offline end-to-end demo (one command)
```
cd My_Repo && python3 handover/demo/run_offline_demo.py
```
This starts the real app with the current rules (confirm 2, exit after 1 missed alert, 6-min timeout, 1.5% stop,
3 open per side, ₹5,000 loss limit, no re-entry after a loss) and sends it the alerts of a made-up day. It prints every decision,
the trades and the dashboard totals. Use it as a template: change the `alert(...)` and `tick(...)` lines to test any scenario.

**Limit of the demo:** without a Groww price feed, the paper broker only knows the prices in the alerts. Stop-losses
between alerts and live P&L are therefore not exercised. On the server they use Groww live prices. See `07_KNOWN_ISSUES_AND_RISKS.md`.

## 3.4 Run the web app and dashboard locally
```
cd My_Repo/trading_bot
cp ../handover/env.example .env           # WEBHOOK_SECRET=local-test-secret-0123456789, DRY_RUN=true
gunicorn -w 1 --threads 8 -b 127.0.0.1:8000 "app:create_app()"
# dashboard:  http://127.0.0.1:8000/dashboard/local-test-secret-0123456789
# an alert:   curl -X POST http://127.0.0.1:8000/webhook/local-test-secret-0123456789 \
#               -H 'Content-Type: application/json' -d '{"stocks":"AAA,BBB","trigger_prices":"500,1000","scan_name":"XX_S"}'
```
Times are real IST, so outside 09:15–15:00 the bot will (correctly) refuse entries. Use the demo or the tests to
freeze the clock. Delete `trading_bot/data/` to start again with an empty database.

## 3.5 Simulator (replays a past day through the real engine)
The Simulator (dashboard → Simulator tab, `simulate_day.py`) needs Groww 1-minute history prices, so it needs Groww
keys. Without keys you can still check its **outputs**: `evidence/simulator_exports/*.json` are Simulator runs made by
the owner. Each one has the rules, the code version, every decision, every trade (`opportunities`, including
skipped "shadow" trades) and daily totals.

## 3.6 Research scripts
- **6-month no-repaint backtest of the current scans:** `trading_bot/research/scan_search_6m/nr_xx.py`. It needs the
  Groww 5-min history zips (7 files, Jun–Dec 2026, 600 stocks; not bundled because of size, ask the owner or rebuild
  with `history_download.py`). Put them in `$H6/in/` and run `H6=<dir> python3 nr_xx.py`. Its trade list is
  bundled as `nr_xx_trades.csv`.
- **6-month scan search with an unseen test period:** `grid6.py`, `mom.py`, `reveal.py` in the same folder (see its README).
- **Older replays:** `exit_compare.py` (exit rules on logged live days), `alert_order_check.py`, `scan_rebuild.py`. They need the
  server database or Groww keys. Their results are in the conversation log and the commit messages.

## 3.7 What only the owner's server can do
Real Groww prices, margin and orders, live Chartink webhooks, Telegram, and the live database. Read-only checks the
owner can run there: `check_groww.py` and `paper_test.py`. `order_flow_check.py` sends ONE real 1-share order on purpose.
