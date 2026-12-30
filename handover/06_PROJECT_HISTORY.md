# 6. Project history (27 Nov – 30 Dec 2026)

Built by the owner, working with an AI coding assistant (Claude Code) on a phone. Every change is a git commit (`commit_log.txt`,
newest first). The conversation behind it is in `conversation/CONVERSATION_LOG.md`.

## Timeline
| Dates | Phase | What happened (commit examples) |
|---|---|---|
| 27–28 Nov | **v1: a one-short bot** | Chartink 15-min X_SHORT scan → Groww. One short at a time, exit when the signal stops, fixed margin × leverage (`31ec22c`, `153f523`, `0da4540`). 2% emergency stop order (`274cb65`). Fresh-signal and morning windows ("Option A/B", `97362ba`). Backtest trade lists from Chartink CSVs (`backtest_*.csv`) |
| 29 Nov – 3 Dec | **Long side, dashboard, Simulator** | A long scan and side (`bf19368`). Dashboard (`1f0c3ab`, `f628787`). Groww prices, margin and account (`16f42fc`). Simulator: replays logged alerts with Groww 1-min prices (`6f5ff24`), then Chartink CSV uploads (`3da5a17`). Daily loss limit (`71581f3`). The alert interval became a setting (`c73e605`) |
| 3–11 Dec | **Many rule experiments, most reverted** | Quality and pick scores, stretch filter, calm-market gate, break-even, profit targets, trend mode, second scan with priority. Most were **removed** after Simulator tests (`86dabfa`, `75c8443`, `b51292e`). Kept: `EXIT_AFTER_MISSED_ALERTS` (`2db366f`), `NO_REENTRY_AFTER_LOSS` (`fc0bf9b`), panic button (`4ba7819`), stop-limit stops within NSE's range (`dc7561f`), detecting trades closed by hand in Groww (`653aab5`), the first live-money safety audit (`b0670a1`), the 1-share order check (`cbe23fa`) |
| Dec (dates not in this bundle) | **Real money** | The owner traded real money with the short side for a time ("we are losing real money, each mistake cause money"). Results: ask the owner for the Groww statement |
| 14–18 Dec | **Operations and risk** | Circuit skips (`ea5adbc`, `33911d5`, `7534d14`), watchdog (`452dc53`), Telegram reports and monitoring (`e0da489`, `219653c`), profit lock (`771ec06`), Nifty and crowding filters (`dc98e99`), scan regime (`da2c0b6`), walk-forward signal and trade models (`00594e3`, `2b404d7`, `04ba5b1`; **off** in the current settings), automatic paper trial (`79ae2bc`), paper longs beside real shorts (`0b73bfa`) |
| 19–20 Dec | **Outside reviews → safety fixes** | Five review rounds on 20 Dec (see below): `569da58`, `eac8f4b`, `dd350ca`, `41ace2e`, `4c7a1bd`, `23b5c88`, `2cc0677` |
| 20–21 Dec | **Is the scan real?** | `exit_compare.py` (exit-rule grid on live days), `scan_rebuild.py` (rebuild X_SHORT from prices, calibrated against live alerts) |
| 22–24 Dec | **Back to paper, trial** | Profit lock stops longs (`ef354af`), sizing from the Groww balance (`4f8ed0b`), day pack to Telegram (`5079a70`), trial baseline (`ed871c0`), loss-limit charges check (`63ce11d`). Paper trial day 1 on 24 Dec |
| 24–25 Dec | **6-month research** | Groww 5-min history downloader (`d0dab51`). Scan search with an unseen test: no scan survived (`c98144c`) |
| 25–29 Dec | **New scans XX_S / XX_L** | The owner redesigned the scans (Stochastic + ADX/DI + Ichimoku/EMA, then Williams %R). Chartink condition pictures (`chartink_help/`). Signals & decisions tab reworked three times (`cbcc798`, `2183c55`, `4c5a8cc`). No-repaint 6-month backtest: negative (`6c19a7f`, `439e408`) |
| 30 Dec | **Fixes, clean slate, new trial** | Signals tab reads every alert of the day (`180d71a`). Simulator circuit limits widen when NSE widens the band (`2b75930`, the CUPID case). Clean slate and a new 5-day trial from 31 Dec. **The owner switched the scans to X_SHORT (short) and X_LONG_F (long) for trading from 31 Dec** |

## Key decisions and why
1. **Trade on signal presence, not on price levels.** Enter when the stock appears in the scan, exit when it leaves. The scan is the strategy.
2. **Confirmation, 1 → 2 alerts (28 Dec).** This was meant to filter repaint flicker. On 30 Dec, 37 of 45 trades that lasted 5 minutes still lost.
3. **Exit after 1 vs 3 missed alerts:** the owner changed it back and forth. The evidence is mixed: 24 Dec favoured 3 (estimate), 28 Dec favoured 3, and the 6-month backtest favoured 1 slightly (−₹4.37L vs −₹4.56L).
4. **Daily loss limit ₹5,000: keep it.** Without it the 6-month backtest loses 3× more.
5. **No re-entry after a loss: keep it.** On 24 and 28 Dec it saved money (estimates).
6. **Removed features:** most filters and models were dropped because they didn't hold up on more days. The code
   history keeps them (the reverts are listed above).
7. **Paper first:** after the reviews, real trading stopped. Live requires the trial plus evidence of an edge.

## Outside reviews (copies in `evidence/prior_reviews/`)
| Date | Review | Main finding |
|---|---|---|
| 20 Dec | Tradebot v2 offline review | Acceptance suite and migration check |
| 20 Dec | Tradebot revalidation (scores) | Overall 6.3/10 (architecture 8.5, dashboard 8.5, selection 4, timing 5, exits 4.5, risk 6, replay 6.5, execution 6.5) |
| 20 Dec | **Tradebot V3 consolidated validation** | "Keep V3 in supervised paper testing." Blockers: unmanaged positions, duplicate orders, excess stop quantities, no combined risk budget. 326 tests passed, 81% coverage, independent suite 31/49 |
| 23 Dec | Offline replay (paper research only) | The 600-stock universe was selected after the fact. No daily profit floor established |
| (undated) | Original X_SHORT reconstruction (12 May – 18 Dec) | "Do not deploy changes from this study"; hypothetical |
| 25 Dec | **Solution D: "Can we trust the entry time?"** | Point-in-time replay. No future leakage in 1,000,200 slots, but it reproduced only 24 of 186 older live matches. The illustrative rule lost ₹10,733 over 12 sessions. Recommendation: compare against fresh, timestamped alerts |

The safety fixes after 20 Dec (orders saved before sending, no double exits or stops, part-filled stops, stale-price
blocks, restart recovery, the watchdog) are in commits `569da58` to `2cc0677`, with regression tests in `tests/test_audit*.py`
and `tests/test_review.py`. **The reviewers have not re-checked them since.** That is validation item A-3.
