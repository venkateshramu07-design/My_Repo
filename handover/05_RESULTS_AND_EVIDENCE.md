# 5. Results and evidence

All money figures are **simulated or paper**, in ₹, after estimated charges, unless they're marked otherwise. Trade size is about ₹2.7
lakh (₹54k margin × 5). No real-money results are in this bundle: the owner traded real money for a time in December,
so ask them for the **Groww P&L statement and contract notes** for that period.

## 5.1 The one-paragraph conclusion
The software is mature and well tested. The **strategy has not shown an edge that survives repaint and costs**:
- **Chartink's own backtest CSVs**, replayed in the Simulator, usually look **positive**. Best: +₹2,54,362 over 26 days,
  357 trades (17 Nov – 23 Dec, `simulation_2026-11-17_to_2026-12-23_export_2.json`).
- **The live alerts** for the same days, which is what the bot really receives, and a **no-repaint 6-month
  rebuild** are **negative**: −₹4,36,715 on 2,183 trades for the current scans.
- The gap comes from Chartink evaluating conditions on the **still-forming candle** (`[0]`). Its backtest shows
  steadier signals than the live alerts, which flicker in and out.

## 5.2 Paper days (bot's own records)
| Day | Rules | Short | Long (paper) | Notes | Source |
|---|---|---|---|---|---|
| 24 Dec | confirm 1, exit after 1 missed | −₹5,125 (10 trades) | −₹3,296 (6) | Loss limit hit 14:05. Paper ≈ replay (−₹5,125 vs −₹5,038) | `PAPER_TRIAL_FINDINGS.md`, day pack |
| 28 Dec | confirm 2, exit after 3 missed | +₹2,168 (7) | −₹142 (1) | Paper vs replay: same trades, ₹795 apart from prices | same |
| 29 Dec | XX_S/XX_L new scans | – | – | The day pack wasn't received. Simulator CSV runs: −₹5,208, +₹7,512 and −₹5,193 for 3 scan versions | `simulator_exports/` |
| 30 Dec | confirm 2, exit after 1 missed | +₹45,610 (31 taken) | −₹5,054 (9) | **+₹40,556 total. CUPID alone +₹41,656**, so without it −₹1,100. 212 signals in all | `simulation_2026-12-30_to_2026-12-30_live.json` |

A new 5-day paper trial starts 31 Dec 2026 (clean slate on 30 Dec).

## 5.3 The same day, two sources (the repaint gap)
| Day | Live alerts replay | Chartink CSV replay |
|---|---|---|
| 24 Dec | −₹10,585 (13 trades, 8% won) | +₹8,216 (19 trades, 58% won) |
| 18 Dec | +₹4,641 / +₹4,060 (2 code versions) | +₹4,200 |
| 17 Dec | −₹1,022 | −₹977 |

## 5.4 Research on 6 months of Groww 5-min candles (600 stocks, 24 Jun – 24 Dec 2026)
| Study | Result | File |
|---|---|---|
| **No-repaint backtest of current XX_S (Ichimoku version) + XX_L (EMA version)**, bot rules, 120 days | **−₹4,36,715**, 2,183 trades, 37% won. Short −₹1,87,176, long −₹2,49,539. 13 of 120 days up. −₹1.27 lakh even before charges | `research/scan_search_6m/nr_xx.py`, `nr_xx_trades.csv` |
| **No-repaint backtest of X_SHORT / X_LONG_F (traded from 31 Dec)**, bot rules, each side alone, 115 days | **X_SHORT −₹1,30,245** (691 trades, 40% won); **X_LONG_F −₹1,33,950** (639, 32%). Negative before charges too (−₹32,123 / −₹43,212). With 5 bps slippage a side: −₹2.69 lakh / −₹2.97 lakh. Signal check vs Chartink exports: 78% / 71% of Chartink's stock-days found | `research/scan_search_6m/nr_x.py`, `nr_x_trades.csv` |
| Variants: exit after 3 missed / no loss limit / without the cloud-EMA rows | −₹4,55,938 / **−₹13,05,501** / −₹5,20,397 | same |
| XX_S Williams %R version (current), shorts only | −₹2,96,335 (exit after 1 missed), −₹2,48,553 (after 3) | same (`wr=-80`) |
| Validation of the rebuild vs Chartink | 24 Dec 14:40–15:25, XX_L: 11 of 15 Chartink stocks found, 1 extra. **The only cross-check so far** | – |
| 304 simple setups in 9 families, search period Jun–Sep, unseen Oct–Dec | **None survived.** The best family (relative-strength, 12:15) made +₹1,20,825 in the search period and −₹1,47,289 unseen | `research/scan_search_6m/README.md`, `grid6_full.csv` |
| Old X_SHORT rebuilt from prices, forming candles (`scan_rebuild.py`) | Against the live alerts of 18 and 21 Dec, the best formula caught 76–87% of live stock-times, and 66–71% of rebuilt signals were real | `evidence/research_outputs/rebuild_summary*.txt` |

## 5.5 What lost money on 30 Dec (212 signals, live alerts; one day only, so not proof)
- Losers were wrong from the first candle: 98 of 116 never moved 0.25% our way.
- Quick drop-outs: 37 of 45 trades that lasted 5 minutes lost (−₹32,041 in total). This is repaint/flicker after a 2-alert entry.
- Market direction: entries made after Nifty had already moved our way won 38% (−₹3,639). Against Nifty they won 70% (+₹45,170, CUPID excluded).
- Time of day: longs 09:25–10:00 won 21%. Shorts after 13:00 won 28%.
- A 12-day Chartink CSV (14–30 Dec, 323 signal runs): 45% of runs last ≤6 min. Signals that start after 13:00 are the shortest.

## 5.6 All Simulator exports in `evidence/simulator_exports/` (deduplicated)
"Taken" = trades under the rules of that run. "All signals" = every signal traded as if alone.
| File | From | To | Source | Code | Days | Taken | Taken net ₹ | Won % | All signals | All-signal net ₹ |
|---|---|---|---|---|---|---|---|---|---|---|
| simulation_2026-11-09_to_2026-12-16_export.json | 2026-11-09 | 2026-12-16 | Chartink CSV (5-min) +long test | 2e8a445 | 26 | 103 | 45,184 | 49 | 228 | 88,934 |
| simulation_2026-11-09_to_2026-12-16_export_1.json | 2026-11-09 | 2026-12-16 | Chartink CSV (5-min) +long test | 2fba900 | 26 | 103 | 45,184 | 49 | 228 | 88,934 |
| simulation_2026-11-11_to_2026-12-16_export.json | 2026-11-11 | 2026-12-16 | Chartink CSV (5-min) | 66442f2 | 19 | 25 | 7,453 | 52 | 45 | 9,654 |
| simulation_2026-11-11_to_2026-12-17_export.json | 2026-11-11 | 2026-12-17 | Chartink CSV (5-min) | 7534d14 | 26 | 250 | 12,504 | 42 | 1174 | 85,178 |
| simulation_2026-11-11_to_2026-12-17_export_1.json | 2026-11-11 | 2026-12-17 | Chartink CSV (5-min) | dc98e99 | 26 | 213 | 32,701 | 50 | 1076 | 77,951 |
| simulation_2026-11-11_to_2026-12-17_export_2.json | 2026-11-11 | 2026-12-17 | Chartink CSV (5-min) | da2c0b6 | 26 | 213 | 32,701 | 50 | 1076 | 77,951 |
| simulation_2026-11-11_to_2026-12-17_export_3.json | 2026-11-11 | 2026-12-17 | Chartink CSV (5-min) | 476ff17 | 26 | 190 | 2,796 | 46 | 1105 | 74,542 |
| simulation_2026-11-11_to_2026-12-17_export_5.json | 2026-11-11 | 2026-12-17 | Chartink CSV (5-min) | 00594e3 | 26 | 216 | 35,777 | 51 | 1071 | 87,164 |
| simulation_2026-11-11_to_2026-12-17_export_6.json | 2026-11-11 | 2026-12-17 | Chartink CSV (5-min) | cbed8d7 | 26 | 209 | 43,029 | 53 | 1072 | 98,149 |
| simulation_2026-11-11_to_2026-12-17_export_7.json | 2026-11-11 | 2026-12-17 | Chartink CSV (5-min) | cbed8d7 | 26 | 203 | 52,444 | 60 | 1053 | 99,987 |
| simulation_2026-11-11_to_2026-12-17_export_8.json | 2026-11-11 | 2026-12-17 | Chartink CSV (5-min) | 0ac3ede | 26 | 200 | 40,964 | 53 | 933 | 75,781 |
| simulation_2026-11-11_to_2026-12-17_export_9.json | 2026-11-11 | 2026-12-17 | Chartink CSV (5-min) | 04ba5b1 | 26 | 203 | 51,293 | 60 | 1051 | 98,365 |
| simulation_2026-11-12_to_2026-12-18_export.json | 2026-11-12 | 2026-12-18 | Chartink CSV (5-min) | fe73887 | 26 | 207 | 32,624 | 42 | 487 | 50,231 |
| simulation_2026-11-12_to_2026-12-18_export_1.json | 2026-11-12 | 2026-12-18 | Chartink CSV (5-min) | 3177516 | 26 | 186 | 73941 | 45 | 321 | 78,047 |
| simulation_2026-11-12_to_2026-12-18_export_2.json | 2026-11-12 | 2026-12-18 | Chartink CSV (5-min) | 2b404d7 | 26 | 186 | 73941 | 45 | 321 | 78,047 |
| simulation_2026-11-12_to_2026-12-18_export_3.json | 2026-11-12 | 2026-12-18 | Chartink CSV (5-min) | ef29cf3 | 26 | 186 | 73941 | 45 | 321 | 78,047 |
| simulation_2026-11-13_to_2026-12-16_export.json | 2026-11-13 | 2026-12-16 | Chartink CSV (5-min) | 2e8a445 | 21 | 73 | 55,539 | 58 | 131 | 71,854 |
| simulation_2026-11-13_to_2026-12-17_export.json | 2026-11-13 | 2026-12-17 | Chartink CSV (5-min) | e083e39 | 22 | 80 | 54,680 | 55 | 139 | 70,488 |
| simulation_2026-11-17_to_2026-12-23_export_1.json | 2026-11-17 | 2026-12-23 | Chartink CSV (5-min) | 1c817b1 | 26 | 309 | 124,829 | 56 | 520 | 224,448 |
| simulation_2026-11-17_to_2026-12-23_export_2.json | 2026-11-17 | 2026-12-23 | Chartink CSV (5-min) | 1c817b1 | 26 | 357 | 254,362 | 61 | 549 | 354,880 |
| simulation_2026-12-04_to_2026-12-17_export.json | 2026-12-04 | 2026-12-17 | Chartink CSV (5-min) | 7534d14 | 10 | 90 | 7,556 | 43 | 219 | -860 |
| simulation_2026-12-07_to_2026-12-14_export.json | 2026-12-07 | 2026-12-14 | Chartink CSV (1-min) | 77f05b3 | 6 | 52 | 16,208 | 38 | 800 | 127,518 |
| simulation_2026-12-07_to_2026-12-14_export_1.json | 2026-12-07 | 2026-12-14 | Chartink CSV (1-min) | 630b51c | 6 | 52 | 16,208 | 38 | 800 | 127,746 |
| simulation_2026-12-09_to_2026-12-16_export.json | 2026-12-09 | 2026-12-16 | Chartink CSV (1-min) | 487abf6 | 6 | 51 | -1,463 | 45 | 841 | 111,289 |
| simulation_2026-12-09_to_2026-12-16_export_1.json | 2026-12-09 | 2026-12-16 | Chartink CSV (1-min) | 487abf6 | 6 | 52 | 10,963 | 54 | 752 | 83,576 |
| simulation_2026-12-09_to_2026-12-16_export_2.json | 2026-12-09 | 2026-12-16 | Chartink CSV (1-min) | 487abf6 | 6 | 44 | -3,071 | 41 | 821 | 1,391 |
| simulation_2026-12-09_to_2026-12-16_export_3.json | 2026-12-09 | 2026-12-16 | Chartink CSV (5-min) | 487abf6 | 5 | 17 | 3,710 | 53 | 26 | 5,862 |
| simulation_2026-12-10_to_2026-12-16_export.json | 2026-12-10 | 2026-12-16 | Chartink CSV (5-min) | 487abf6 | 5 | 40 | -1,575 | 45 | 977 | -43,252 |
| simulation_2026-12-10_to_2026-12-16_export_1.json | 2026-12-10 | 2026-12-16 | Chartink CSV (5-min) | e9af361 | 5 | 43 | 11,571 | 33 | 430 | 24,107 |
| simulation_2026-12-10_to_2026-12-18_export.json | 2026-12-10 | 2026-12-18 | Chartink CSV (5-min) | 68d311d | 7 | 25 | -4,761 | 40 | 68 | 19,071 |
| simulation_2026-12-11_to_2026-12-17_export.json | 2026-12-11 | 2026-12-17 | Chartink CSV (5-min) | 7534d14 | 5 | 20 | 7,655 | 50 | 338 | 61,928 |
| simulation_2026-12-14_to_2026-12-14_export.json | 2026-12-14 | 2026-12-14 | Chartink CSV (1-min) | a7da93a | 1 | 4 | 2,479 | 50 | 153 | 12,172 |
| simulation_2026-12-14_to_2026-12-14_live.json | 2026-12-14 | 2026-12-14 | LIVE alerts logged | 219653c | 1 | 5 | -727 | 40 | 121 | 587 |
| simulation_2026-12-14_to_2026-12-14_live_1.json | 2026-12-14 | 2026-12-14 | LIVE alerts logged | e06ba9a | 1 | 7 | 6,029 | 57 | 131 | -9,125 |
| simulation_2026-12-14_to_2026-12-14_live_2.json | 2026-12-14 | 2026-12-14 | LIVE alerts logged | a7da93a | 1 | 2 | 7,397 | 100 | 217 | -31,705 |
| simulation_2026-12-14_to_2026-12-15_live.json | 2026-12-14 | 2026-12-15 | LIVE alerts logged +long test | 85bcd85 | 2 | 9 | 142 | 56 | 402 | -35,628 |
| simulation_2026-12-17_to_2026-12-17_export.json | 2026-12-17 | 2026-12-17 | Chartink CSV (5-min) | e083e39 | 1 | 8 | -977 | 25 | 9 | -1,483 |
| simulation_2026-12-17_to_2026-12-17_live.json | 2026-12-17 | 2026-12-17 | LIVE alerts logged | e083e39 | 1 | 6 | -1,022 | 33 | 10 | -3163 |
| simulation_2026-12-17_to_2026-12-17_live_1.json | 2026-12-17 | 2026-12-17 | LIVE alerts logged | 66442f2 | 1 | 6 | 116 | 33 | 10 | -2,024 |
| simulation_2026-12-18_to_2026-12-18_export.json | 2026-12-18 | 2026-12-18 | Chartink CSV (5-min) | de5cbe8 | 1 | 5 | 4,200 | 80 | 29 | 4,013 |
| simulation_2026-12-18_to_2026-12-18_live.json | 2026-12-18 | 2026-12-18 | LIVE alerts logged | 9b28848 | 1 | 10 | 4,641 | 60 | 41 | -10,806 |
| simulation_2026-12-18_to_2026-12-18_live_1.json | 2026-12-18 | 2026-12-18 | LIVE alerts logged | 04ba5b1 | 1 | 7 | 4,060 | 43 | 42 | -13,658 |
| simulation_2026-12-22_to_2026-12-22_live.json | 2026-12-22 | 2026-12-22 | LIVE alerts logged | 844c66b | 1 | 8 | 8,343 | 62 | 30 | -1,249 |
| simulation_2026-12-22_to_2026-12-24_export.json | 2026-12-22 | 2026-12-24 | Chartink CSV (5-min) | 63ce11d | 3 | 11 | -9,950 | 9 | 108 | -25,515 |
| simulation_2026-12-22_to_2026-12-24_export_1.json | 2026-12-22 | 2026-12-24 | Chartink CSV (5-min) | d0dab51 | 3 | 24 | 20,597 | 50 | 26 | 22,419 |
| simulation_2026-12-24_to_2026-12-24_export.json | 2026-12-24 | 2026-12-24 | Chartink CSV (5-min) | 63ce11d | 1 | 19 | 8,216 | 58 | 21 | 11,153 |
| simulation_2026-12-24_to_2026-12-24_live.json | 2026-12-24 | 2026-12-24 | LIVE alerts logged | 63ce11d | 1 | 13 | -10,585 | 8 | 31 | -13,162 |
| simulation_2026-12-29_to_2026-12-29_export.json | 2026-12-29 | 2026-12-29 | Chartink CSV (5-min) | 4c5a8cc | 1 | 2 | -5,208 | 0 | 19 | -368 |
| simulation_2026-12-29_to_2026-12-29_export_1.json | 2026-12-29 | 2026-12-29 | Chartink CSV (5-min) | 4c5a8cc | 1 | 15 | 7,512 | 33 | 26 | 12,501 |
| simulation_2026-12-29_to_2026-12-29_export_2.json | 2026-12-29 | 2026-12-29 | Chartink CSV (5-min) | 4c5a8cc | 1 | 4 | -5,193 | 25 | 90 | -12,331 |
| simulation_2026-12-30_to_2026-12-30_export.json | 2026-12-30 | 2026-12-30 | Chartink CSV (3-min) | 4c5a8cc | 1 | 21 | 4,806 | 43 | 31 | 4,223 |
| simulation_2026-12-30_to_2026-12-30_live.json | 2026-12-30 | 2026-12-30 | LIVE alerts logged | 4c5a8cc | 1 | 40 | 40,556 | 45 | 212 | 94,067 |

The rules changed many times between these runs. Each export's `rules` and `code_version` fields say what was in force.

## 5.7 Earlier backtests (repository root, 28–29 Nov)
`backtest_*.csv` are trade lists from the first strategy (15-min X_SHORT scan, one trade a day, Option A and B
windows, plan 2, and a long side). They're based on Chartink CSVs, so the repaint caveat in 5.1 applies.
