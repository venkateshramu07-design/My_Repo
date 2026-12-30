# 4. Validation plan

Each item lists what to check, how, the expected result, and where to look. "T" = can be done offline with the
bundle. "O" = needs the owner's server, Groww or Chartink, so ask the owner for the file named.

## A. Build and regression
| # | Check | How | Expected | Type |
|---|---|---|---|---|
| A-1 | Tests pass at `2b75930` | `python3 -m pytest -q tests` | 410 passed | T |
| A-2 | Coverage | `pip install pytest-cov; pytest --cov=. tests` | Earlier review measured 81% overall (engine 88%, broker 61%). Look for untested branches in `broker.py` (live Groww paths) | T |
| A-3 | Earlier review blockers are fixed | See `06_PROJECT_HISTORY.md` §Reviews and `evidence/prior_reviews/`. Re-run their acceptance suite `final3/test_independent.py` against `2b75930` | Earlier: 31/49 passed (20 Dec). Fixes in commits `569da58`…`2cc0677`. Check which still fail | T |

## B. Trading rules (engine), using the demo or new tests with the `Bot` helper in `tests/test_engine.py`
| # | Rule | Expected behaviour | Code |
|---|---|---|---|
| B-1 | Confirmation | No entry on a stock's 1st alert. Entry on the 2nd alert in a row (`CONFIRM_ALERTS=2`) | `engine.py` |
| B-2 | Signal exit | Exit when the stock is missing from 1 alert (`EXIT_AFTER_MISSED_ALERTS=1`) | `engine.py` |
| B-3 | Timeout | No alert at all for 6 min → exit; with N missed: 6 + (N−1)×5 min (`Config.timeout_minutes`) | `tick()` |
| B-4 | Stop-loss | A stop order at entry ±1.5%. On fill → closed. A part-fill or rejection is handled (`_stop_hit`, `_split_partial`) | `engine.py:1608` |
| B-5 | Square-off | Everything closed at 15:15. No entries after 15:00 | `tick()` |
| B-6 | Daily loss limit | Booked + open ≤ −₹5,000 → close all, halt. No entry if one trade's charges would cross it | commit `63ce11d` |
| B-7 | Per-side limits | ≤3 open per side; longs on a separate paper book with their own loss limit | `paper_books` |
| B-8 | No re-entry after a loss | A stock that lost today is never re-entered today (either side) | |
| B-9 | Circuit skips | Within 1% of the circuit, touched today, or lower circuit in the last 10 days → skip | `_near_circuit`, `_past_lower_circuit` |
| B-10 | Duplicate / late webhooks | The same alert twice and out-of-order alerts don't double-enter | `test_audit*.py` |
| B-11 | Restart safety | A restart with open trades restores them, their stops and the loss limit state | commits `569da58`, `eac8f4b` |
| B-12 | Panic | `/api/panic` closes all trades and halts until `/api/resume` | `app.py` |
| B-13 | Sizing | qty = floor(margin × 5 ÷ price); margin = Groww free margin ÷ open slots left | `quantity()` |
| B-14 | Charges | Per-trade estimate (brokerage, STT, exchange, SEBI, stamp, GST): check against Groww's contract note | `dashboard.py` |

## C. Replay fidelity (Simulator vs the paper record)
| # | Check | How | Expected / known |
|---|---|---|---|
| C-1 | Paper vs replay of the same day | Compare `evidence/day_packs/day_pack_2026-12-28.json` (paper trades) with its `trial` block | 28 Dec: same 7 trades, ₹795 apart from prices (paper +₹2,168 vs replay +₹2,963) |
| C-2 | Live alerts vs the Chartink backtest CSV on the same day | 24 Dec Simulator runs in `evidence/simulator_exports/` | −₹10,585 (live) vs +₹8,216 (CSV): the repaint gap. **Key validation item** |
| C-3 | Circuit replay | 30 Dec CUPID | Fixed in `2b75930`: the old export skipped CUPID with a stale limit (₹303.40 < ₹341.40). Re-run is pending (O) |
| C-4 | The Simulator never sees the future | Read `simulate_day.py` `_price_at`: the open of the candle starting at that minute, else the last close before it | Not independently tested yet. (The 25 Dec review tested its own Solution D replay, not this one) |

## D. Strategy evidence (the most important question)
| # | Question | Material |
|---|---|---|
| D-0 | **Do X_SHORT / X_LONG_F (traded from 31 Dec) have an edge after costs, without repaint?** | **Done 30 Dec (`nr_x.py`): negative on both sides** (05 §5.4). Reviewers: re-derive and check. Rebuild them on finished candles (SMI, ADX/DI, Supertrend, Aroon: see `scan_rebuild.py` and the Solution D `replay.py` in `evidence/prior_reviews/` for existing implementations) with the 6-month price data, using the method of `nr_xx.py` |
| D-1 | Does XX_S/XX_L have an edge after costs, without repaint? | `nr_xx.py` + `nr_xx_trades.csv`: −₹4,36,715 on 2,183 trades. The Williams %R XX_S: −₹2,96,335. Re-derive the indicators (Slow Stoch, Wilder ADX/DI, Williams %R, Ichimoku, EMA) and check them against Chartink |
| D-2 | Is the backtest's signal set right? | The only Chartink cross-check: 24 Dec 14:40–15:25, 11 of 15 stocks matched. More checks need Chartink CSVs (O) |
| D-3 | Paper-trial days | `PAPER_TRIAL_FINDINGS.md` + day packs. The new 5-day trial starts 31 Dec (O: day packs each evening) |
| D-4 | Statistical significance | Single days (CUPID +₹41,656 was the whole 30 Dec profit). Judge on distributions, not days |

## E. Operations and security
| # | Check | Expected |
|---|---|---|
| E-1 | Secrets | Webhook secret in the URL path (≥16 chars, 404 otherwise). The Telegram token is never logged. `.env` is not in git. **Note:** the webhook runs over plain HTTP on port 8000, so the secret travels in clear text. Review this |
| E-2 | Single worker | gunicorn `-w 1` is required (in-process state). Check what happens with 2 workers |
| E-3 | Watchdog | `watchdog.py`: alert when down or stuck (180 s), restart at most every 15 min |
| E-4 | Market-hours guard | The Simulator is refused during market hours. Owner commands refuse to run while a trade is open |
| E-5 | Groww failure modes | Order rejection, lost reply, stale price, RMS circuit rejection, margin shortfall: see `broker.py` and `test_audit*.py`. **Never exercised against real Groww orders except 1 share** (`order_flow_check.py`) |

## F. Go-live readiness (as the owner would ask it)
Real money should wait until D-1 shows an edge on unseen data **and** a paper trial shows paper ≈ replay ≈ expectations.
Execution items that have never been measured: real fill prices vs paper (spread and slippage), Groww rate limits, and stop orders filling in fast moves.
