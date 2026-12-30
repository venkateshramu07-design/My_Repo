# 2. Trading rules and settings

## 2.1 The rules as they run now (paper trial starting 31 Dec 2026)

Sources: the dashboard **Rules tab** on 30 Dec 2026 (bot `4c5a8cc`), and the `rules` block of the 28 Dec **day pack**
(`evidence/day_packs/`). The owner changed some settings after that, as listed at the end of this section. **Ask the
owner for the masked `.env` (2.3) to confirm the exact values.**

| Rule | Value | Code |
|---|---|---|
| Mode | Paper: `DRY_RUN=true`. Longs run as a separate paper book (`LONG_PAPER=true`) | `engine.py` books, `broker.py` PaperBroker |
| Scans | **From 31 Dec 2026: short = Chartink X_SHORT → `/webhook`, long = Chartink X_LONG_F → `/webhook-long`** (up to 30 Dec: XX_S / XX_L). Every 5 min (`ALERT_INTERVAL_MINUTES=5`) | `app.py` |
| Entry window | 09:15–15:00, both sides | `ENTRY_START/END`, `LONG_ENTRY_START/END` |
| Entry trigger | The stock is in **2 alerts in a row** (`CONFIRM_ALERTS=2`). `FRESH_SIGNAL_ONLY=false` | `engine.py` confirmation |
| Order when several stocks are ready | Chartink's list order (`PICK_ORDER=list`) | |
| Max open | 3 shorts and 3 longs (`MAX_OPEN_TRADES=3`, `TOTAL_MAX_OPEN=3`, `LONG_MAX_OPEN=0`) | |
| Trades per day | No limit (`MAX_TRADES_PER_DAY=999`) | |
| Size | Groww free margin ÷ open slots left (`MARGIN_FROM_BALANCE=true`) × 5 leverage. About ₹54,000 margin = **₹2.7 lakh** of stock per trade | `engine.py` quantity / margin |
| Exit: signal | Exit when the stock is missing from **1 alert** (`EXIT_AFTER_MISSED_ALERTS=1`; it was 3 on 28 Dec, and the owner set it back to 1 on 29 Dec) | |
| Exit: no alert | No alert at all for 6 min (`SIGNAL_TIMEOUT_MINUTES=6`) | `tick()` |
| Exit: stop-loss | 1.5% from entry (`STOP_LOSS_PCT=1.5`). A stop order is placed at entry | `_stop_hit` |
| Exit: square-off | Everything closes at 15:15 | |
| Daily loss limit | −₹5,000 (booked + open, after charges): close everything, no new trades. With `LONG_PAPER` the paper longs have **their own** limit, so the two sides can lose up to about ₹10,000 together | `DAILY_LOSS_LIMIT=5000` |
| Profit lock | ₹10,000 on 28 Dec. On 29 Dec the owner asked to remove it, so it is probably `PROFIT_LOCK=0`. **Confirm** this in the `.env` | `PROFIT_LOCK`, `PROFIT_LOCK_STOPS_ALL=true` |
| Re-entry | No second trade today in a stock that lost today (`NO_REENTRY_AFTER_LOSS=true`) | |
| Circuit filters | Skip within 1% of the circuit we would trade into, or a stock that touched it today (`SKIP_CIRCUIT_TOUCHED=true`). Skip a short whose stock hit its lower circuit in the last 10 trading days (`SKIP_LOWER_CIRCUIT_DAYS=10`) | `_near_circuit`, `_past_lower_circuit` |
| Paper trial | `PAPER_TRIAL_START=2026-12-31`, `PAPER_TRIAL_DAYS=5`. The owner was given the command on 30 Dec | `trial.py` |

**Settings history:** confirm 1 → 2 (28 Dec). Exit after 1 → 3 missed (28 Dec) → 1 (29 Dec). Daily loss
limit 5000 → 0 → 5000 (29 Dec). Profit lock 10,000 → removed (29 Dec). Clean slate (`reset_dashboard.py --trades`)
on 29 and 30 Dec.

## 2.2 The Chartink scans (the actual signal)

The bot doesn't compute any indicator itself: **the strategy is the Chartink scan**. Chartink evaluates every condition,
almost all of them on `[0]`, the candle that is still forming, so the signals repaint.

### From 31 Dec 2026 (the owner's decision on 30 Dec): X_SHORT and X_LONG_F
The owner will trade these two scans from 31 Dec 2026. Screenshots: `evidence/scans/X_SHORT_from_2026-12-31.jpg` and
`evidence/scans/X_LONG_F_from_2026-12-31.jpg`. In each scan, every condition must hold (cash segment). TF = each of 1 hour, 30 min and 15 min.

| Condition | X_SHORT (short, `/webhook`) | X_LONG_F (long, `/webhook-long`) |
|---|---|---|
| Market Cap | > 5,000 (₹ cr) | > 5,000 |
| 1 day ago Close | > 100 and < 2,000 | > 100 and < 2,000 |
| SMI %K(10,3,3), each TF | < −40 | > 40 |
| SMI %D(10,3,3,10), each TF | < −40 | > 40 |
| SMI %K vs %D, each TF | %K < %D | %K > %D |
| ADX(14), each TF | > [−1] ADX(14) (rising), and > 30 | same |
| ADX DI, each TF | DI Negative(14) > 30 | DI Positive(14) > 30 |
| Close vs Supertrend(7,3), each TF | Close < Supertrend | Close > Supertrend |
| Aroon(25), each TF | Aroon Down > 95 | Aroon Up > 95 |
| Aroon(25), 15 min | Aroon Up < 15 | Aroon Down < 15 |
| `[−1]` 5-min Close | > 0 (a data check) | > 0 |

All rows use `[0]` (forming candles) except the `[−1]` ADX comparison and the 5-min close check.

**What has already been studied on this family of scans (read this before validating):**
- X_SHORT (an earlier version with the same indicators: SMI, ADX/DI, Supertrend, Aroon) was traded live or on paper in
  December. `trading_bot/scan_rebuild.py` rebuilds it from Groww 5-min prices on forming candles. Against the live alerts of
  18 and 21 Dec, the best formula caught 76–87% of live stock-times, and 66–71% of rebuilt signals were real
  (`evidence/research_outputs/rebuild_summary*.txt`).
- The 25 Dec "Solution D" review rebuilt X_SHORT point-in-time: it found no future leakage, but reproduced only 24 of 186 older
  live matches. The illustrative rule lost ₹10,733 over 12 sessions (`evidence/prior_reviews/`).
- The Chartink-CSV Simulator runs from 11 Nov to 23 Dec (`evidence/simulator_exports/`) are mostly X_SHORT / X_LONG
  exports. Several are positive (up to +₹2.54 lakh over 26 days), but they're Chartink backtest data, so the repaint caveat applies.
- **These exact versions (31 Dec) have no no-repaint backtest yet.** `nr_xx.py` covered XX_S / XX_L only. Validation item D-1.

### Earlier scans (for reference)
- **XX_S / XX_L** (26–30 Dec): Slow Stochastic, ADX/DI, then Ichimoku/EMA, then Williams %R rows. Screenshot:
  `evidence/scans/XX_S_current_2026-12-30.jpg`; pictures in `chartink_help/`. The 6-month no-repaint backtest of these was negative (05 §5.4).
- **X_SHORT / X_LONG** (Nov – 25 Dec): the original 15-min scans and their revisions. See `06_PROJECT_HISTORY.md`.

## 2.3 How the owner can send you the live settings, with the secrets masked
The owner runs this on the server (press ctrl+c first, then paste once and press enter once). It sends the file to Telegram, from where they forward it to you:
```
cd ~/My_Repo/trading_bot && sed -E 's/^((WEBHOOK_SECRET|GROWW_API_KEY|GROWW_TOTP_SECRET|GROWW_API_SECRET|TELEGRAM_BOT_TOKEN|TELEGRAM_CHAT_ID)=).*/\1***masked***/' .env > data/env_masked.txt && .venv/bin/python -c "from config import Config;import scan_rebuild as s;s.send_telegram(Config.from_env(),'Settings (secrets masked)',['data/env_masked.txt'])" && echo SENT
```
A template with every key is in `env.example`.

## 2.4 Every setting (generated from `config.py`, defaults as coded)
Settings not in `.env` take these defaults. Note that several code defaults (entry window, timeout, stop) differ from what runs now.

| Setting | Default in code | Meaning (from config.py) |
|---|---|---|
| `SIGNAL_TIMEOUT_MINUTES` | `""` | exit a trade when no alert at all arrived for this many minutes; empty = ALERT_INTERVAL_MINUTES + 1; off/0 = no timeout |
| `DB_PATH` | `"data/trades.db"` | SQLite file |
| `DRY_RUN` | `True` | true = paper (no real orders). The whole system is on true now |
| `TRADING_ENABLED` | `True` | false = take no new trades |
| `WEBHOOK_SECRET` | `""` | SECRET. In every URL; at least 16 characters |
| `GROWW_API_KEY` | `""` | SECRET |
| `GROWW_TOTP_SECRET` | `""` | SECRET (TOTP login) |
| `GROWW_API_SECRET` | `""` | SECRET (alternative login) |
| `SIDE` | `"SELL"` | side of the main book: SELL = short |
| `MARGIN_PER_TRADE` | `"25000"` | ₹ margin per trade (if MARGIN_FROM_BALANCE is off) |
| `LEVERAGE` | `"5"` | intraday leverage: quantity = margin × leverage ÷ price |
| `EXCHANGE` | `"NSE"` | NSE or BSE |
| `ENTRY_START` | `"09:40"` | first entry time (main book) |
| `ENTRY_END` | `"11:30"` | last entry time (main book) |
| `SQUARE_OFF_TIME` | `"15:15"` | close every trade at this time |
| `MAX_TRADES_PER_DAY` | `"4"` | per side; 0 = no limit |
| `MAX_OPEN_TRADES` | `"2"` | open at once, per side |
| `STOP_LOSS_PCT` | `"2"` | stop-loss % from entry; a stop order is placed at entry; 0 = off |
| `FRESH_SIGNAL_ONLY` | `True` | enter only stocks that are new in the alert (were not in the previous one) |
| `MAX_PRIOR_MOVE_PCT` | `"0"` | skip a stock that already moved more than this % our way today; 0 = off |
| `TELEGRAM_BOT_TOKEN` | `""` | SECRET |
| `TELEGRAM_CHAT_ID` | `""` | Telegram chat for notifications |
| `LONG_ENABLED` | `False` | turn the long book on (webhook-long) |
| `ALERT_INTERVAL_MINUTES` | `"15"` | how often Chartink sends the alert |
| `EXIT_AFTER_MISSED_ALERTS` | `"1"` | exit once the stock is missing from this many alerts in a row |
| `NO_REENTRY_AFTER_LOSS` | `False` | no second trade today in a stock whose trade today lost (either side) |
| `SECOND_ONLY_AFTER_WIN` | `False` | short side: a further short today only if the previous one closed in profit |
| `STOP_AFTER_LOSS` | `False` | "keep going until a loss" mode (see config.py) |
| `INITIAL_TRADES` | `"2"` | with STOP_AFTER_LOSS: trades taken freely before one-at-a-time |
| `MARGIN_FROM_GROWW` | `False` | size with Groww's per-stock intraday margin |
| `MARGIN_FROM_BALANCE` | `False` | MARGIN_FROM_BALANCE: margin per trade = Groww free margin / open slots left |
| `PAPER_CAPITAL` | `"0"` | paper mode: pretend account margin; 0 = no limit |
| `TOTAL_MAX_OPEN` | `"0"` | long + short open at the same time; 0 = only the per-side limits |
| `TOTAL_MAX_PER_DAY` | `"0"` | long + short trades a day; 0 = only the per-side limits |
| `TOTAL_STOP_AFTER_LOSS` | `False` | "keep going until a loss" for both sides together |
| `TOTAL_INITIAL_TRADES` | `"2"` | with TOTAL_STOP_AFTER_LOSS |
| `CONFIRM_ALERTS` | `"1"` | short side: enter after the stock is in this many alerts in a row |
| `TOTAL_LOSSES_ALLOWED` | `"1"` | with TOTAL_STOP_AFTER_LOSS: stop once this many trades closed at a loss today |
| `STATUS_TIMES` | `""` | times for Telegram status messages, e.g. 10:00,12:00 |
| `PICK_ORDER` | `"list"` | several stocks ready at once: list / fallen_most / fallen_least / volume / day_volume / model |
| `STOP_AFTER_PROFIT` | `""` | no new trades once today's booked P&L reaches this (0 = off) |
| `FIRST_ONE_EACH_SIDE` | `False` | long on: 1 trade per side until the day's first trade closes |
| `PROFIT_LOCK` | `""` | close everything and stop for the day once today's P&L (booked + open) reaches this |
| `TARGET_PCT` | `""` | close a trade once its price has moved this % our way from the entry (0 = off) |
| `CIRCUIT_GAP_PCT` | `""` | skip a stock within this % of the circuit we'd trade into (lower for shorts) |
| `SKIP_CIRCUIT_TOUCHED` | `False` | also skip a stock whose price touched that circuit at any time today |
| `SKIP_LOWER_CIRCUIT_DAYS` | `"0"` | skip a stock that hit its lower circuit on any of the last N trading days (0 = off) |
| `SHORT_NIFTY_BELOW` | `""` | no new shorts while Nifty is down more than this % today, e.g. -0.5 (None = off) |
| `MAX_ALERT_STOCKS` | `"0"` | no new entries from an alert listing more than this many stocks (0 = off) |
| `REGIME_LOOKBACK` | `"0"` | trade only while the scan's last N finished signals made money together (0 = off) |
| `MODEL_MIN_SCORE` | `""` | PICK_ORDER=model: skip signals the model expects to make less than this ₹ (None = off) |
| `LONG_PAPER` | `False` | LONG_PAPER: the long side trades on paper only, beside the short side |
| `LONG_MAX_5DAY_RISE` | `"0"` | LONG_MAX_5DAY_RISE: skip a long whose stock rose this % or more over the last 5 days (0 = off) |
| `LONG_BREAKEVEN_AT` | `"0"` | LONG_BREAKEVEN_AT: once a long was up this %, close it if it falls back to the entry |
| `LONG_TRAIL_PCT` | `"0"` | LONG_TRAIL_PCT: once a long was up this %, close it this % below its best price |
| `LONG_MODEL_MIN` | `""` | LONG_MODEL_MIN: skip longs the long trade model expects below this ₹ (None = off) |
| `SHORT_MODEL_MIN` | `""` | SHORT_MODEL_MIN: skip shorts the short trade model expects below this ₹ (None = off) |
| `LONG_PROFIT_LOCK` | `""` | LONG_PROFIT_LOCK: the paper longs' own profit lock (None = PROFIT_LOCK, 0 = off) |
| `PROFIT_LOCK_STOPS_ALL` | `False` | PROFIT_LOCK_STOPS_ALL: once the short side's PROFIT_LOCK is reached, the paper longs stop too |
| `PAPER_TRIAL_START` | `""` | PAPER_TRIAL_START=YYYY-MM-DD: automatic paper-trial checks from that day ("" = off) |
| `PAPER_TRIAL_DAYS` | `"10"` | trading days in the paper trial before the go-live verdict |
| `LONG_ENTRY_START` | `"09:15"` | long book entry window start (empty = ENTRY_START) |
| `LONG_ENTRY_END` | `"15:00"` | long book entry window end (empty = ENTRY_END) |
| `LONG_MAX_OPEN` | `"0"` | 0 = longs share TOTAL_MAX_OPEN; >0 = own limit |
| `MAX_STRETCH` | `""` | skip a stock that already moved this many normal daily ranges our way today (0 = off) |
| `READY_TIME` | `"00:00"` | time the bot reports itself ready |
| `DECISION_START` | `"00:00"` | alerts before this time are ignored for fresh / in-a-row checks |
| `DAILY_LOSS_LIMIT` | `""` | ₹; 0 = off |
