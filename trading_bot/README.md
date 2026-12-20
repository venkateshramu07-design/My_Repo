# Chartink → Groww intraday bot

## The rules it follows
1. **Signal = Chartink alert.** When your Chartink alert sends a stock, the signal is true for that stock.
2. **Entry (morning only, fresh signals only):** on a **fresh** signal between **9:45 and 11:30 AM** (the 9:45 alert is the first that can trade, the 11:15 alert the last), the bot immediately **short sells**. A fresh signal is a stock that was **not in the previous alert** (it has just entered the scan). Stocks that were already in the scan before are skipped. If there's no fresh signal in that window, there's no trade that day.
   **3% rule (off by default):** with `MAX_PRIOR_MOVE_PCT=3`, a fresh stock that has already fallen more than 3% since yesterday's close is skipped. Fewer trades and smaller losses, but less profit in the backtest.
   **Circuit check (always on):** a short is skipped when the stock is within 1% of its lower circuit (a long: its upper circuit), read from Groww's quote. Groww rejects market orders there (RMS circuit breach), and the order often can't fill.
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
| `PICK_ORDER` | list | Several stocks ready at once: `list` = Chartink's order, `fallen_most` / `fallen_least` = moved most / least our way today, `volume` = biggest volume surge first, `day_volume` = most shares traded today so far (like Chartink's Volume column), `model` = the signal model (see below). The Simulator tests the others on 5+ days |
| `STOP_AFTER_PROFIT` | 0 | No new trades once today's booked P&L (after charges) reaches this, in ₹; open trades keep their normal exits (0 = off) |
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

## Long side
Turn on with `LONG_ENABLED=true` and add a **second Chartink alert** on your long scan
(webhook `http://<server-ip>:8000/webhook-long/<WEBHOOK_SECRET>`). The long side **buys** and follows exactly the
short side's rules: the same window, `CONFIRM_ALERTS`, `MAX_OPEN_TRADES`, `MAX_TRADES_PER_DAY`, fresh-signal and
"after a win / until a loss" settings, exits (missed alerts, timeout, 15:15), with the 2% stop-loss **below** the buy
price. Long trades only react to long alerts; short trades only to short alerts. `TOTAL_MAX_OPEN` and the other
`TOTAL_*` limits, `DAILY_LOSS_LIMIT` and `STOP_AFTER_PROFIT` count both sides together.

The Simulator can test the long side from an uploaded long-scan export even while `LONG_ENABLED=false`.

`FIRST_ONE_EACH_SIDE=true` (with the long side on): the day's first trades are 1 short + 1 long. Each side holds at
most 1 trade until a trade of the day has closed; after that, a free slot goes to whichever side signals first.
`TOTAL_MAX_OPEN` still caps both sides together. Example with `TOTAL_MAX_OPEN=2`: 10:00 short TONBO + long LLL;
TFCILTD waits. LLL closes at 10:40: the next stock from either alert takes its place (it may be TFCILTD).

The dashboard's 📋 Report takes a date range (From / To), or `/api/report/<secret>?from=YYYY-MM-DD&to=YYYY-MM-DD`.


## Watchdog (Telegram alert when the bot is down)

`watchdog.py` runs every minute from cron, separately from the bot. If the bot doesn't answer, or its background
checks (stop-loss, signal exits, square-off) haven't run for 3 minutes, two checks in a row, it sends a Telegram
message with the open trades read straight from the database; it repeats every 15 minutes and says when the bot is
back. When the bot is STUCK (it answers, but its checks stopped) it also restarts the `tradebot` service by itself,
at most every 15 minutes (the bot keeps open trades, pending exits and the day's limits in its database). It uses the
same `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` as the bot. Install:

    (crontab -l 2>/dev/null | grep -v watchdog.py; echo "* * * * * cd $HOME/My_Repo/trading_bot && /usr/bin/python3 watchdog.py >> data/watchdog.log 2>&1") | crontab -

It can't help when the whole server is down: use an outside monitor (e.g. UptimeRobot) on `http://<server>:8000/health`.

## Telegram reports

With `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` set, the bot messages every entry and exit (each exit also shows the
day's P&L so far, after charges), sends a day summary at 15:20 on weekdays (open and closed trades, wins/losses,
day P&L), and answers `/status` (or `status`, `/pnl`) in your chat with the same report at any time. Only your own
chat gets answers. `STATUS_TIMES=10:05,11:05,12:05` also sends that report at those times on weekdays.

## Monitoring messages (Telegram, weekdays)

- **Morning check** 10 minutes before `ENTRY_START` (or `READY_TIME`): LIVE/PAPER, panic button, Groww login and free
  margin vs `MARGIN_PER_TRADE × TOTAL_MAX_OPEN`. "✅ Ready to trade" or "WARNING: not ready" with the reasons.
- **Unknown positions** (live, every 2 min, 09:15–15:30): an open intraday Groww position that isn't a bot trade.
- **Loss warning** once a day when the day's P&L reaches 70% of `DAILY_LOSS_LIMIT`.
- **No Chartink alert** by 30 minutes into the entry window.
- **Weekly summary** Fridays at 15:25.
- **Server health** (from `watchdog.py`): disk 85% full or memory nearly used up, at most every 6 hours.

## Profit lock (PROFIT_LOCK)
Once today's P&L (booked + open trades, after charges) reaches PROFIT_LOCK, the bot closes every open trade and
takes no new trades for the rest of the day (like DAILY_LOSS_LIMIT, the other way). Survives a restart. Example:
`PROFIT_LOCK=4000`. Exits are market orders, so the final P&L can end a little below or above the lock.

## Profit target per trade (TARGET_PCT)
Each open trade closes as soon as Groww's live price has moved TARGET_PCT % your way from the entry, before
charges. Example `TARGET_PCT=1`: a short at ₹413.02 closes when the price is ₹408.89 or lower; a long at ₹1,000
closes at ₹1,010 or higher. The bot checks about every 5 seconds and exits with a market order, so the fill can be a
little better or worse than the target price. The 2% stop-loss and every other exit rule still apply. 0 = off.

## Circuit limits (CIRCUIT_GAP_PCT, SKIP_CIRCUIT_TOUCHED)
Before each entry the bot reads the stock's circuit limits from Groww. A short is skipped when the price is within
CIRCUIT_GAP_PCT % (default 1) of the lower circuit, a long when it is that close to the upper circuit. With
`SKIP_CIRCUIT_TOUCHED=true` a stock is also skipped when today's low (shorts) / high (longs) reached that circuit,
even if it has bounced since. Groww's history has no circuit limits, so the Simulator ESTIMATES them: that day's
previous close ± the stock's band today (2/5/10/20%, read once a day from Groww's live quote), and uses the day's
1-minute lows / highs for "touched". Skips show "estimated"; a stock whose band changed since (or an F&O stock,
whose band NSE widens during the day) can be off.

## Long side window and slots (LONG_ENTRY_START, LONG_ENTRY_END, LONG_MAX_OPEN)
The long side normally copies the short side. `LONG_ENTRY_START=09:15` / `LONG_ENTRY_END` give longs their own entry
window (empty = ENTRY_START / ENTRY_END). `LONG_MAX_OPEN=3` lets up to 3 longs be open at once in their own slots:
longs then don't count toward TOTAL_MAX_OPEN, which keeps limiting the shorts (e.g. 2 shorts + 3 longs = 5 trades,
5 × MARGIN_PER_TRADE of margin at once). 0 = longs share TOTAL_MAX_OPEN with the shorts (default).

## Simulator: 1-minute Chartink exports
If your scan has 1-minute conditions, Chartink exports its backtest on 1-minute candles. The Simulator then replays
only the candles that end at your live alert times (every `ALERT_INTERVAL_MINUTES`, e.g. 10:00, 10:05 ...), so the
replay sees the same alerts as the bot.

## Automatic paper trial (PAPER_TRIAL_START, PAPER_TRIAL_DAYS)
With `PAPER_TRIAL_START=2026-12-21` the bot checks itself every trading evening (20 min after the square-off) and
sends one Telegram message: the day's paper P&L, a Simulator replay of the day's live alerts with Groww prices
(they should match: a big gap, or stocks only one of them traded, means something went wrong live), and checks
for trades left open after the square-off, entries outside the entry window, bot errors and a loss beyond the
daily loss limit. Every Friday and on the last trial day it also runs the full Simulator with all rule tests on
the trial's days and sends the changes that made more in both halves (or "keep your rules"). After
`PAPER_TRIAL_DAYS` (default 10) trading days it sends the verdict: READY for live, or NOT READY with the reasons
(paper total not positive, more than 2 days where paper and replay disagree, or any day with problems). The Rules
tab shows the trial. Empty = off.

## Long side on paper (LONG_PAPER=true)
With `LONG_ENABLED=true` and `LONG_PAPER=true` the long scan trades in real time on paper (pretend orders at Groww
prices, its own stop-loss, exits and 15:15 square-off), beside the short side, even after `DRY_RUN=false` makes the
shorts live. The paper longs have their own slots (`LONG_MAX_OPEN`) and their own day limits: the profit lock and
the daily loss limit count them separately, and `TOTAL_MAX_PER_DAY` counts only the real trades. The dashboard tags
them PAPER, the day summary shows them on their own line, the paper trial and weekly summary count only the shorts,
and every evening "📈 Long paper" on Telegram gives the day and the total since they started.

The long side mirrors the short side's rules: same window, stop-loss %, target, exits, confirm/fresh checks,
trades per day, stop-after-loss and the long + short day caps (counted for the paper longs on their own). Without
`LONG_MAX_OPEN` the paper longs may hold as many open trades as the shorts. Where a rule points one way it is
turned around: `SHORT_NIFTY_BELOW=-0.5` also pauses new longs while Nifty is up more than +0.5%, and
`SKIP_LOWER_CIRCUIT_DAYS` skips a long that hit its upper circuit (a short: its lower circuit).

## Long paper replay (LONG_ENABLED=false)
While the long side is off, alerts sent to `/webhook-long/<secret>` are logged but never traded. Every evening
(with the paper-trial check) the bot replays that day's long alerts in the Simulator with Groww prices and the long
side's rules (LONG_MAX_OPEN own slots, same exits and limits), and sends "📈 Long paper" to Telegram with the day
and the running total. It never touches the real bot or the short side, live or paper.

## Signal model (PICK_ORDER=model, MODEL_MIN_SCORE)
For every signal the bot measures 19 things from the alert and Groww: time of day, how many stocks are in the
alert and the stock's place in the list, whether it is a fresh signal and how often it fired today, how far it has
moved our way today and versus Nifty, Nifty's own move, the opening gap, where the price sits in today's range,
distance from VWAP, the last 15-minute candle's body, the last 3 candles' momentum, volume versus normal, and the
stock's usual daily range.

It learns **within each alert**: when several stocks fire at the same moment, only their differences matter for
which one to take (time, Nifty and crowding are the same for all of them). So each signal's result (after charges,
capped at ±₹3,000) and numbers are taken relative to the other signals of that alert, and a ridge regression learns
which differences made one stock beat the others. Its score is ₹ more or less than the other stocks ready now.

The Simulator trains it **walk-forward**: each day is picked with a model trained only on the days before it
(nothing from the future), starting once 150 signals from alerts with 2+ stocks are learned. A run of 10+ days
saves the final model to `data/model.json`; the live bot reloads that file automatically. `MODEL_MIN_SCORE=100`
also skips stocks rated below +₹100 versus the others (empty = rank only). Ties and stocks
without numbers keep Chartink's order; without a model file the bot uses Chartink's order.

## Scan regime (REGIME_LOOKBACK)
With `REGIME_LOOKBACK=3` the bot follows **every** stock the scan sends, as if each were traded on its own with
MARGIN_PER_TRADE (no orders, no stop-loss): from its alert until it leaves the alert (EXIT_AFTER_MISSED_ALERTS),
the no-alert timeout or the square-off, priced with Groww. New trades are taken only while the scan's last 3
finished signals made money together (after charges); when they lost, the scan is "cold" and new entries wait,
open trades still exit normally. The count carries over from day to day, and the Simulator replays it the same way
(each tested rule set keeps its own history across the days of a run). 0 = off. The Rules tab shows HOT / COLD.

## Nifty filter for shorts (SHORT_NIFTY_BELOW) and crowded alerts (MAX_ALERT_STOCKS)
`SHORT_NIFTY_BELOW=-0.5` takes no new shorts while Nifty 50 is down more than 0.5% today (open shorts still exit
normally). If Nifty's change can't be read, shorts are not paused. Empty = off.
`MAX_ALERT_STOCKS=10` takes no new entries from an alert that lists more than 10 stocks (a market-wide move); open
trades are still managed by it. 0 = off. On the 26-day X_Short CSV (11 Nov – 17 Dec), signals with Nifty below -0.5%
and alerts with 11+ stocks lost money in both halves.

## Past lower circuit (SKIP_LOWER_CIRCUIT_DAYS)
`SKIP_LOWER_CIRCUIT_DAYS=10` skips a stock (short or long) that hit its lower circuit on any of the last 10 trading
days, yesterday included. Groww's history has no circuit limits, so each day's limit is estimated as that day's
previous close minus the stock's circuit band today (2/5/10/20%). If the band changed in between, the estimate can be
off. Without daily candles or a band the stock is traded and a warning is logged. 0 = off (default).

## Max stretch (MAX_STRETCH)
Skip a stock that has already fallen MAX_STRETCH or more of its normal daily range today (stretch = today's fall
/ the average daily high-low range of the last 14 days). Example: `MAX_STRETCH=0.6`. 0 = off. A stock without Groww
daily data is traded anyway. On 77 days of signals, stocks stretched 0.6+ won about 50% of trades vs about 60% below it.

## Alert order check (how Chartink orders the stocks)
Read-only: reads the saved alerts and Groww's history, places no orders and changes nothing. Run it after 15:30.
```
.venv/bin/python alert_order_check.py                         # every logged day
.venv/bin/python alert_order_check.py 2026-12-08 2026-12-14   # those days only
```
For every pair of stocks in the same alert it checks whether the stock listed first is the one that has fallen more,
traded more, is bigger, was in the previous alert, and so on (about 50% = not sorted by it). It also checks whether the
first-listed stock fell more afterwards. Details are saved to `data/alert_order_check.txt`, and the summary and the
details file are sent to your Telegram.

## Long trade model (LONG_MODEL_MIN)
A model of its own for the long side. It learns from every long signal (each as if traded alone, after charges,
capped at ±₹3,000) which kind of long signal makes money: time of day, how crowded the alert is, how far the stock
already moved, its place in today's range, VWAP, momentum, volume, Nifty. Unlike the short side's model (which only
ranks stocks within one alert), it predicts each long's own result, so it can skip longs it expects to lose:
`LONG_MODEL_MIN=0` skips longs it expects to make less than ₹0. The Simulator trains it walk-forward (each day only
sees earlier days, starting after 100 long signals), tests ₹-300 / ₹0 / ₹300 as full replays, and saves the model
trained on the whole run to data/model_long.json for the live bot. Without a model nothing is skipped.
The short side's model now learns from short signals only.
The long model remembers every long signal of every Simulator run (data/long_signals.json; a day replayed again
replaces that day), so it keeps learning run after run. Every Friday evening, with the long side on paper, the bot
runs the Simulator by itself on the last 28 days of logged long alerts, retrains and saves the long model, and sends
"🔬📈 Weekly long check" on Telegram: the long rules' result, the model's test, and any change that beat the rules
in both halves.

## Short trade model (SHORT_MODEL_MIN)
The same skip-losers model for the short side, with its own memory (data/short_signals.json) and model file
(data/model_short.json). Off unless SHORT_MODEL_MIN is set; every Simulator run with shorts (CSV or live, including
the Friday trial check) remembers the short signals, retrains it and tests ₹-300 / ₹0 / ₹300 as full replays.
