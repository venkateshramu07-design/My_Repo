# Tradebot: handover for professional review

Prepared 30 Dec 2026. Code version: **`2b75930`** on branch `ccr-8332c8c4-vefma0`.

This bundle covers the whole project, from the first commit (27 Nov 2026) to today. You can review and validate it
**without the owner's help**. Everything runs offline: there is no broker, no Chartink, no Telegram and no network.

## What the system is, in one paragraph

An automated **intraday trading bot for Indian equities (NSE)**. Two **Chartink** stock scans, a short scan and a long scan
(X_SHORT and X_LONG_F from 31 Dec 2026; XX_S and XX_L before that), send a webhook every 5 minutes with the list of stocks that currently match. The bot
(Python, Flask, SQLite) decides whether to enter, hold or exit each stock, and places orders through the **Groww
Trade API**. It is still on paper: `DRY_RUN=true`, so no real orders are sent, with the longs on a separate
paper book. Around it there is a phone dashboard, Telegram reports, a Simulator that replays past days, a paper-trial
self-check, a watchdog and research scripts. The owner is a beginner who runs it from a phone.

## The current state, plainly

| Question | Answer |
|---|---|
| Is it trading real money? | **Not on 30 Dec:** paper mode (`DRY_RUN=true`). The owner traded real money for a period in December. A 5-day trial starts 31 Dec 2026. |
| Which scans from 31 Dec? | **X_SHORT (short) and X_LONG_F (long)**, the owner's decision on 30 Dec. Conditions are in `02_RULES_AND_SETTINGS.md` §2.2 and screenshots in `evidence/scans/`. These exact versions have **not** been backtested without repaint yet |
| Does the engineering work? | 410 automated tests pass. Two outside reviews (20 and 25 Dec) found safety bugs, and these were fixed (see 06). |
| Does the strategy make money? | **No evidence that it does.** A 6-month no-repaint backtest of the current scans is negative on both sides (−₹4.4 lakh on 2,183 trades). See 05. |
| Biggest open problem | Chartink's live scans **repaint**: they work on the candle that is still forming. Live alerts and Chartink's own backtest disagree (24 Dec: −₹10,585 live vs +₹8,216 backtest, same day and same rules). |

## Read in this order

| File | What it gives you |
|---|---|
| `01_SYSTEM_OVERVIEW.md` | Architecture, data flow, every module, endpoints, storage, deployment |
| `02_RULES_AND_SETTINGS.md` | The trading rules as coded, the settings running now, and every setting with its default |
| `03_HOW_TO_RUN.md` | Install, run the 410 tests, run the offline end-to-end demo, the Simulator, the research scripts |
| `04_VALIDATION_PLAN.md` | **The validation checklist**: what to check, how, the expected result and the code location |
| `05_RESULTS_AND_EVIDENCE.md` | Every result so far (paper days, Simulator, backtests, research), with the files behind them |
| `06_PROJECT_HISTORY.md` | Timeline from day one, the decisions taken, and the earlier outside reviews |
| `07_KNOWN_ISSUES_AND_RISKS.md` | Open issues, limits, and what has never been tested (real fills, real orders) |
| `conversation/CONVERSATION_LOG.md` | The owner ↔ assistant conversation (25–30 Dec in full, earlier weeks as summaries), redacted |
| `commit_log.txt` | All 200+ commits to `trading_bot/` with dates and messages |
| `demo/run_offline_demo.py` | A one-command, end-to-end run of the real app on a made-up day |
| `env.example` | Every setting, with the values believed to run now (secrets are placeholders) |
| `evidence/` | Simulator exports, day packs, Chartink CSVs, the earlier outside reviews and research outputs (index: `evidence/README.md`) |

## How you received this
- **`tradebot_handover_part1_code_and_docs.zip`** (3.4 MB): the documents, the conversation log and the full code snapshot
  (`trading_bot/`, `chartink_help/`, the earlier backtest CSVs). Unzip it and start here.
- **`tradebot_handover_part2_evidence.zip`** (6.3 MB): `handover/evidence/`. Unzip it into the same folder; it merges into
  `tradebot_handover_2026-12-30/handover/evidence/`.
- **`tradebot_price_data.zip`**: the price history for the research backtests (optional).
- Or from git: repository `my_repo`, branch `ccr-8332c8c4-vefma0`, folder `handover/` (everything except the price data).

## Where the code is
- `trading_bot/` in this repository: the whole system, with its tests in `trading_bot/tests/`.
- `trading_bot/README.md`: the owner's operating manual (setup, every setting, Telegram, Simulator).
- `trading_bot/PAPER_TRIAL_BASELINE.md` and `trading_bot/PAPER_TRIAL_FINDINGS.md`: the paper trial.
- `trading_bot/research/scan_search_6m/`: the 6-month research and the no-repaint backtest.
- `chartink_help/`: pictures of the Chartink scan conditions.
- The repository root also holds earlier backtest CSVs (`backtest_*.csv`). The `seo/` folder belongs to an unrelated project.

## What is NOT in this bundle (on purpose)
- **Secrets:** `.env` (Groww keys, webhook secret, Telegram token), the server IP, and the owner's accounts.
  `02_RULES_AND_SETTINGS.md` explains how the owner can send you the live settings with the secrets masked.
- **The live database** (`data/trades.db` on the server). The daily **day packs** in `evidence/` hold the same trades,
  alerts, decisions and candles for each day.
- **The 6-month price history** (7 monthly zips plus `groww600.zip`, about 87 MB of Groww 5-minute candles for 600 stocks).
  It comes as a **separate zip** (`tradebot_price_data.zip`, unpacks to `evidence/data_large/`) and is not in git.
  You can also rebuild it with `trading_bot/history_download.py` (this needs Groww API keys).
- **Screenshots** of the owner's dashboard and phone, because they show the server address.
