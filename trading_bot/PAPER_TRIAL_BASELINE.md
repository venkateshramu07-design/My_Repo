# Paper trial baseline: starts 24 Dec 2026

These are the bot's rules at the start of the paper trial. They come from the bot's own Simulator export on 23 Dec
(`simulation_2026-11-17_to_2026-12-23_export_2.json`). Don't change any rule during the trial: a change makes
the trial days stop being comparable.

Bot version (Rules tab): see the commit that loads `MARGIN_FROM_BALANCE` (24 Dec, before the open). Mode: paper (`DRY_RUN=true`). Longs are paper too (`LONG_PAPER=true`).

## Size
| Rule | Value |
|---|---|
| Margin per trade | Groww free margin ÷ open slots left (`MARGIN_FROM_BALANCE=true`). Paper: the Groww balance minus what the open paper trades hold. If Groww can't say: the last margin per trade (₹40,000 at the start) |
| Leverage | 5× |

## When it trades
| Rule | Value |
|---|---|
| Short window | 09:15–15:00 |
| Long window | 09:15–15:00 (`LONG_ENTRY_START=09:15`) |
| Square-off | 15:15 |
| Enter after | 1 alert (`CONFIRM_ALERTS=1`), fresh signals not required |
| Open at a time | 3 shorts + 3 longs (longs have their own slots) |
| Trades a day | no limit (`MAX_TRADES_PER_DAY=0`, `TOTAL_MAX_PER_DAY=0`) |
| Re-entry | no re-entry in a stock after a loss in it that day |
| Lower circuit | skip stocks that hit lower circuit in the last 10 days, or touched a circuit today |
| 5-day rise filter (longs) | off (`LONG_MAX_5DAY_RISE=0`) |

## When it exits
| Rule | Value |
|---|---|
| Stop-loss | 1.5% |
| Missed alerts | exit after 1 missed alert (`EXIT_AFTER_MISSED_ALERTS=1`) |
| Signal timeout | 6 min with no alert (`SIGNAL_TIMEOUT_MINUTES=6`) |
| Take profit | off |
| Square-off | 15:15 |

## Day limits
| Rule | Value |
|---|---|
| Profit lock | ₹10,000 on the shorts (`PROFIT_LOCK=10000`). Reaching it closes and stops longs too (`PROFIT_LOCK_STOPS_ALL=true`) |
| Long profit lock | off (`LONG_PROFIT_LOCK=0`) |
| Daily loss limit | ₹5,000 |

## Trial
`PAPER_TRIAL_START=2026-12-24`, `PAPER_TRIAL_DAYS=5`. The 23 Dec day isn't counted: the panic button was pressed and rules
changed that day.

## What the Simulator showed for these rules (17 Nov–23 Dec, 26 days, Chartink backtest files)
| Measure | Result |
|---|---|
| Net | +₹2,54,362 |
| Trades | 357 |
| Win rate | 61% |
| Losing days | 2 of 26 |
| Worst day | −₹4,424 |
| Biggest fall from a high | −₹4,424 |
| 1st half / 2nd half | +₹1,17,175 / +₹1,37,187 |

This is not a forecast. Two of these rules were chosen by testing them on these same days, so part of this result is
hindsight. Chartink's live alerts also differ a little from its backtest file. The paper trial is the real test.
