# Evidence index

Every file here came from the owner's server, Chartink, or an earlier review. Nothing was edited, except that the hash prefix
the upload tool adds to file names was removed. When the same name came in more than once, the copies end in `__1`, `__2`, and so on.

| Folder | What it is | How to read it |
|---|---|---|
| `simulator_exports/` | 52 Simulator runs (JSON), 9 Nov – 30 Dec. `_live` = replay of the alerts the bot logged; `_export` = replay of an uploaded Chartink backtest CSV | `result.rules`, `result.code_version`, `result.decisions` (every alert and what the bot did), `result.opportunities` (every signal: `taken`, entry and exit, `net`, `best_pct`, `worst_pct`, `features`), `result.daily`. Summary table: `05_RESULTS_AND_EVIDENCE.md` §5.6 |
| `day_packs/` | The bot's 15:45 day pack for 24 and 28 Dec | `rules`, `trades`, `alerts`, `shadow`, `events`, `circuits`, `trial` (replay comparison), `candles` (Groww 5-min) |
| `chartink_csv/` | Chartink backtest exports of the scans (X_Short, X_Long, XX_L, S_Play …) | Columns: Date (candle start), Symbol, Marketcapname, Sector |
| `scans/` | Screenshots of the scans: **X_SHORT and X_LONG_F (traded from 31 Dec)**, and XX_S (30 Dec) | See `02_RULES_AND_SETTINGS.md` §2.2 |
| `prior_reviews/` | The earlier outside reviews: README files, the V3 audit, Solution D PDFs, their test suites (`test_independent.py` …), logs, replay code and patches | Start with `Tradebot_V3_audit.md` and `Solution_D_Team_Review.pdf` |
| `research_outputs/` | Outputs of read-only research runs: scan rebuild checks, alert-order check, review ledgers and trade lists | `rebuild_summary*.txt` = X_SHORT rebuild vs live alerts |
| `data_large/` | **Zip bundle only (not in git):** Groww 5-min candles Jun–Dec 2026 for 600 stocks (`history_5min_*.zip`) and `groww600.zip` | Input to `research/scan_search_6m/nr_xx.py` (`H6=<dir>`, zips in `<dir>/in/`) |
