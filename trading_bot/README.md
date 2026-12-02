# Chartink → Groww intraday bot

## The rules it follows
1. **Signal = Chartink alert.** When your Chartink alert sends a stock, the signal is true for that stock.
2. **Entry (morning only, fresh signals only):** on a **fresh** signal between **9:45 and 11:30 AM** (the 9:45 alert is the first that can trade, the 11:15 alert the last), the bot immediately **short sells**. A fresh signal is a stock that was **not in the previous alert** (it has just entered the scan). Stocks that were already in the scan before are skipped. If there's no fresh signal in that window, there's no trade that day.
   **3% rule (off by default):** with `MAX_PRIOR_MOVE_PCT=3`, a fresh stock that has already fallen more than 3% since yesterday's close is skipped. Fewer trades and smaller losses, but less profit in the backtest.
   The trade itself is an intraday (MIS) market order. Quantity comes from a fixed margin per trade (see below).
3. **Up to 2 trades open at the same time, up to 4 a day** (`MAX_OPEN_TRADES=2`, `MAX_TRADES_PER_DAY=4`). Fresh stocks are taken in the alert's order until 2 are open; when one closes, the next fresh signal before 11:30 can take its place. Each trade has its own stop-loss and its own exit, and needs its own ₹25,000 margin (₹50,000 with 2 open). If the entry order fails, it doesn't count, and the next signal can still be traded.
4. **Hold** for as long as Chartink keeps sending the same stock.
5. **Exit as soon as the signal stops** (buy back at market). That happens when either:
   - an alert from the same scan arrives **without** the stock, or
   - no alert has included the stock for `SIGNAL_TIMEOUT_MINUTES` (default 16, for 15-minute candles).
6. **No new trades from 15:00.** A trade opened before 15:00 keeps following the signal.
7. **15:15 IST:** any open trade is closed, whatever the signal says.
8. **Emergency stop-loss (2%):** right after entry, the bot places a stop-loss order on Groww at 2% against your entry price (for a short: 2% above). It's only insurance for rare spikes or outages; in the 53-day backtest it never triggered, because no trade moved more than 1.46% against you. Before any normal exit, the bot cancels the stop order, so shares are never bought back twice. If the stop order fails to place, the bot warns you and keeps retrying; the signal exit still works.

Backtest of these rules on your Chartink signals (31 Aug – 27 Nov, 53 days, ₹25k margin per trade): 89 trades on 37 days, **63% winners** (61% in the first 33 days, 67% in the last 20), **+₹26,181 net**, worst losing run −₹1,429, 27 profitable days and 10 losing days. Replaying all 53 days of signals through the bot's own code gives exactly the same 89 trades.

In paper mode, if your Groww keys are in `.env`, the bot reads **real prices** from Groww (for sizing, the 3% rule and P&L) but never sends orders. Without keys it uses Chartink's prices and can't check the 3% rule.

It starts in **paper mode** (`DRY_RUN=true`). Nothing goes to Groww until you change that.

> Use at your own risk. Normal exits depend on the signal and the 15:15 cut-off; the 2% stop-loss only caps rare disasters (about ₹2,500 a trade at ₹25,000 margin). Test in paper mode, then with a small margin, before trading full size.

## Quantity and margin: fixed margin per trade
Each trade uses the same amount of margin, `MARGIN_PER_TRADE` (default ₹25,000), at Groww's intraday leverage, `LEVERAGE` (default 5x):

```
quantity = (MARGIN_PER_TRADE × LEVERAGE) ÷ share price   (rounded down)
```

| Stock price | Quantity (₹25,000 × 5) | Order value |
|---|---|---|
| ₹1,327.60 (Adani Green) | 94 | ≈ ₹1,24,800 |
| ₹200 | 625 | ₹1,25,000 |
| ₹5,000 | 25 | ₹1,25,000 |

In live mode the price is Groww's latest traded price at the moment of entry. If that can't be read, it uses Chartink's trigger price. If the margin isn't enough for even 1 share, the trade is skipped.
Groww's real margin rate differs slightly by stock (your screenshot works out to about 5.2x). So the margin actually blocked will be close to, not exactly, `MARGIN_PER_TRADE`. Keep enough balance above it.

## Important: Chartink alert setup
The "stay in while the signal is true" rule only works if Chartink **sends the alert repeatedly**: every candle or every few minutes, with all the stocks currently in the scan. When you create the alert:
- Set the alert to run on your scan's candle timeframe (15 minutes).
- Set `SIGNAL_TIMEOUT_MINUTES` to that interval + 1 (5-min alerts → `6`, 1-min alerts → `2`, 15-min alerts → `16`).
- Webhook URL: `http://<server-ip>:8000/webhook/<WEBHOOK_SECRET>`

You can check this in paper mode: `/status/<secret>` shows `last_signal_at` updating each time Chartink sends the stock again.

## What you need
- **Chartink premium plan** (needed for webhook alerts).
- **Groww Trade API subscription.** Enable it in Groww → Profile → Settings → Trading APIs. Generate an **API key and TOTP secret** there; this lets the bot log in every morning on its own.
- **A small cloud server with a static IP**, e.g. AWS Lightsail, DigitalOcean or Oracle Cloud, running Ubuntu. Add the server's IP in Groww's API settings; under SEBI's rules, API orders must come from a whitelisted static IP.

## Setup on the server
```bash
sudo apt update && sudo apt install -y python3-venv git
git clone <your repo> && cd My_Repo/trading_bot
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env && nano .env          # fill in WEBHOOK_SECRET etc.
python -m pytest -q tests                  # should say all passed
gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 'app:create_app()'
```
Generate a webhook secret with `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`.
Open port 8000 in the server firewall. Keep **one worker** (`-w 1`).

To keep it running after reboots, create a systemd service:
```ini
# /etc/systemd/system/tradebot.service
[Unit]
Description=Chartink Groww bot
After=network.target
[Service]
WorkingDirectory=/home/ubuntu/My_Repo/trading_bot
ExecStart=/home/ubuntu/My_Repo/trading_bot/.venv/bin/gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 app:create_app()
Restart=always
[Install]
WantedBy=multi-user.target
```
Then run `sudo systemctl enable --now tradebot`. Logs: `journalctl -u tradebot -f`.

## Useful URLs
| URL | What it does |
|---|---|
| `GET /dashboard/<secret>` | **Dashboard** (open in a browser or phone): today's P&L after charges, open trades with live P&L, closed trades, daily P&L chart, every alert and what the bot did with it. Refreshes every 20 s |
| `GET /status/<secret>` | Paper/live mode, the active trade, today's trades with entry/exit and reason |
| `POST /exit/<secret>` | Panic button: close all open trades now (`curl -X POST ...`) |
| `GET /health` | Returns `ok` |
| `POST /record/<secret>?tag=5min` | **Record only:** saves an alert with its exact time and never trades on it |
| `GET /recorded/<secret>?day=YYYY-MM-DD&tag=5min` | Downloads that day's recorded alerts as a CSV file |

## Settings (`.env`)
| Setting | Default | Meaning |
|---|---|---|
| `SIDE` | SELL | SELL = short sell on signal; BUY = buy on signal |
| `MARGIN_PER_TRADE` | 25000 | ₹ margin used per trade |
| `LEVERAGE` | 5 | Intraday leverage; qty = margin × leverage ÷ price |
| `EXCHANGE` | NSE | NSE or BSE (Chartink scans NSE data) |
| `ENTRY_START` / `ENTRY_END` | 09:40 / 11:30 | New trades only for alerts received in this window (first tradable alert 9:45, last 11:15) |
| `FRESH_SIGNAL_ONLY` | true | Only enter a stock that wasn't in the previous alert |
| `MAX_PRIOR_MOVE_PCT` | 0 | Skip a stock already down more than this % since yesterday's close (0 = off) |
| `MAX_OPEN_TRADES` | 2 | Trades open at the same time |
| `MAX_TRADES_PER_DAY` | 4 | Trades per day in total |
| `SECOND_ONLY_AFTER_WIN` | false | Short side: a further short today only if the previous one closed in profit |
| `STOP_LOSS_PCT` | 2 | Emergency stop-loss % against the entry price (0 = off) |
| `SQUARE_OFF_TIME` | 15:15 | Forced exit |
| `DAILY_LOSS_LIMIT` | 12% of `MARGIN_PER_TRADE` | ₹ loss for the day (booked + open, after charges) at which the bot closes everything and stops until tomorrow; 0 = off |
| `ALERT_INTERVAL_MINUTES` | 15 | How often the Chartink alerts run. A fresh signal = not in the alert one interval earlier; the long side's alerts in a row are this far apart |
| `DECISION_START` | (off) | Alerts before this time are ignored for the fresh-signal and alerts-in-a-row checks, e.g. `10:00` |
| `SIGNAL_TIMEOUT_MINUTES` | interval + 1 | Exit if the stock isn't re-sent within this time (16 for 15-minute alerts, 9 for 8-minute) |
| `TRADING_ENABLED` | true | false = log alerts only (kill switch) |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | – | Optional: a message on every entry, exit and error |

## Going live
1. Paper mode for a few days. Check that entries, holds and exits in `/status` match what you see on Chartink.
2. `DRY_RUN=false` with a small `MARGIN_PER_TRADE` (e.g. 1000). Confirm in the Groww app that the short sell, the buy-back and the margin blocked look right.
3. Then set `MARGIN_PER_TRADE` to your real amount.

**Margin check (live mode):** before each entry the bot asks Groww how much intraday margin is free. If it's less than the trade needs (price × qty ÷ leverage), the trade is skipped with a message, and it doesn't count toward the day's trades. If Groww doesn't answer, the order is placed anyway.

**Your Groww account on the dashboard:** the "Your Groww account today" section reads your real orders, positions, realised P&L and free margin straight from Groww, once a minute. In live mode, compare it with the bot's trades. In paper mode it only shows orders you placed yourself.

If an exit order fails, the bot keeps retrying every 5 seconds and sends you an URGENT message once. If the server is down, Groww's own intraday auto square-off is the last backstop.

## Record-only alerts (for testing a 5-minute alert)
Add a second Chartink alert on the same scan, set to run every **5 minutes**, with the webhook URL
`http://<server-ip>:8000/record/<WEBHOOK_SECRET>?tag=5min`. The bot saves every alert with its exact
time in a separate table and never trades on it; it doesn't affect the fresh-signal check of the real
15-minute alert. Download a day's recordings from `/recorded/<WEBHOOK_SECRET>?day=YYYY-MM-DD&tag=5min`.

## Long side (current short bot + 1 long a day)
Turn on with `LONG_ENABLED=true` and add a **second Chartink alert** on your long scan
(every 15 minutes, "Duplicate", webhook `http://<server-ip>:8000/webhook-long/<WEBHOOK_SECRET>`).

| Rule | Long side |
|---|---|
| Entry | A fresh stock that stays in **3 long alerts in a row (30 minutes)**; bought at the 3rd, between 9:45 and 11:30 |
| Limits | 1 long open, 1 long a day (`LONG_MAX_OPEN`, `LONG_MAX_PER_DAY`) |
| Exit | As soon as a long alert arrives without the stock, or none for 16 min; 2% stop-loss **below** the buy price; 3:15 PM |
| Independence | Long trades only react to long alerts; short trades only to short alerts. The short rules are unchanged. |

Backtest, 60 days (31 Aug – 27 Nov), ₹25k margin per trade: short side +₹26,181, long side +₹7,926,
**together +₹34,107**, worst drop −₹1,429. Replaying all 60 days of both scans' signals through the bot
gives exactly the same 102 trades (89 short, 13 long). Up to ₹75,000 margin in use (2 short + 1 long).


The dashboard's 📋 Report takes a date range (From / To), or `/api/report/<secret>?from=YYYY-MM-DD&to=YYYY-MM-DD`.

## Quality check (short and long)
Each fresh short signal gets a score out of 6 at the moment it arrives: entry 10:00–12:00 · Nifty not already down
more than 0.75% · the stock fell 0.3%+ in the last 30 minutes · the signal candle's range is 0.4%+ · it's the stock's
first signal today · the stock isn't already down more than 4%. In a study of 1,840 signals (6 Oct – 2 Dec), signals
scoring 5–6 became real trend legs 38–52% of the time (+₹300–400 a trade), signals scoring 0–2 lost about ₹60 a trade.
`MIN_QUALITY_SCORE=5` makes the bot take only those, best first; 0 just shows the scores. Missing data counts as passed
and shows as "?". Scores appear in the alert decisions, the blotter, the Report and the Simulator ("by quality score").

Long signals have their own checks, scored at the 3rd alert in a row (when the bot buys): the stock rose 0.2%+ in the
last 30 minutes · it's within 0.4% of the day's high · the signal candle's volume is 0.7x+ its normal 15-minute volume ·
it's a large cap (`marketcap.csv`, built from your Chartink exports) · Nifty rose 0.05%+ in the last 30 minutes · Nifty
isn't down today. In a study of 444 such buys (6 Oct – 2 Dec), scores of 5–6 averaged +₹140 a trade and died at the next
alert 28% of the time; below 5, −₹46 and 50%. `MIN_QUALITY_SCORE_LONG=5` turns the long filter on.
