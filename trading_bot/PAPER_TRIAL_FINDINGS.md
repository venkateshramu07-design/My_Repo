# Paper trial findings

Running list from each day's day pack. Numbers are from the bot's own records and Groww 5-min candles; estimates are
marked. Trial: 24 Dec 2026 + 4 trading days, rules in PAPER_TRIAL_BASELINE.md.

## Day 1: Thu 24 Dec 2026, bot 203c7a1

**Result:** shorts (the side that will be real) −₹5,125 on 10 trades, daily loss limit hit at 14:05.
Longs (paper) −₹3,296 on 6 trades. Paper and the trial replay agree (−₹5,125 vs −₹5,038: match).

| Side | Trades | Gross | Charges | Net |
|---|---|---|---|---|
| Short | 10 | −₹3,839 | ₹1,286 | −₹5,125 |
| Long | 6 | −₹2,440 | ₹856 | −₹3,296 |

Size worked: Groww balance ₹1,62,474, so about ₹54,158 margin a trade (₹2.7 lakh of stock).

### Issues, most costly first
1. **"Exit after 1 missed alert" cut the shorts too early.** 6 of 10 shorts closed within 5–20 minutes
   for a small gross loss, then paid about ₹143 each in charges. Chartink drops a stock for one 5-min alert and
   brings it back: WAAREERTL was in the scan at 09:20, missing at 09:25 (bot exited), back at 09:45 and then in every
   alert from 10:05 to 11:30. Over the hour after each exit, WAAREERTL moved +₹1,718 our way, PRICOLLTD +₹2,809,
   SOBHA +₹2,061 and COLPAL +₹1,234 (from candles).
   Estimate: holding each short a fixed 45 minutes (1.5% stop) would have made **+₹554 instead of −₹4,983**. This is
   one day only. It matches the earlier research (the edge lasts 30–90 min) but goes against the Simulator's pick
   (exit after 1 missed alert, chosen on the backtest). No change during the trial: track it on all 5 days.
2. **The bot entered a trade it could not afford under the loss limit.** At 14:05 shorts were at −₹4,983, and the
   limit is −₹5,000. JKLAKSHMI's charges (₹142) alone took it past the limit, so the bot closed it 5 seconds
   later: −₹142 for nothing. **Fixed:** no new entry when one trade's charges alone would hit the limit (tests added).
3. **Re-entry block (no second trade in a stock that lost):** it blocked 47 later alerts in WAAREERTL, PRICOLLTD,
   SOBHA and SPLPETRO. Estimate: allowing re-entry with the same exits would have been worse (−₹6,745 vs −₹4,983),
   because each re-entry was cut short again. Keep the block.
4. **Longs (paper):** 3 trades lost about ₹2,000 each (HCG, VENTIVE, SMT). Holding longs longer would have been worse
   (fixed 45 min: −₹6,362). No action.

### Checked and fine
- Entry prices vs the Chartink alert price: +₹301 in our favour over 15 trades. Paper uses Groww's last price, so
  real orders will fill a little worse (the spread): watch this after go-live.
- Loss limit, timeout (6 min), entry window (no entries after 15:00), circuit skips (2 longs), 3 slots per side:
  all worked as set.
- Problems logged: only the two loss-limit messages. No Groww errors.
- Shadow table empty: expected (only recorded with REGIME_LOOKBACK on). The day pack candles cover this.

### Day 1 addendum: live alerts vs the Chartink backtest CSV (two Simulator runs, same day, same rules, 63ce11d)
| Run | Trades taken | Win rate | Net (taken) |
|---|---|---|---|
| Live alerts the bot received | 13 | 8% | −₹10,585 |
| Chartink backtest CSV | 19 | 58% | +₹8,216 |

**The biggest finding so far: the same scan on the same day gave −₹10,585 live and +₹8,216 in the backtest.**
The stock lists are almost the same, but the live alerts have short gaps that the backtest doesn't. WAAREERTL is in
the CSV at 09:25–09:40 but not in the live alerts; PRICOLLTD is in the CSV at 09:20 and 10:15; there were 5 alert
times (10:15, 11:35, 11:40, 14:35, 14:50) with stocks in the CSV and no live alert at all. Live scans run on the
candle that is still forming; the backtest uses finished candles. With "exit after 1 missed alert", every gap closes
the trade, and "no re-entry after a loss" then blocks the comeback. COLPAL (−₹2,694 live) is not in the CSV at all.
**So the +₹2.54 lakh backtest result overstates what live alerts can do with these exit rules.**
Estimate (live alerts + day pack candles, my own replay; it gives −₹4,843 for the current rule vs the real −₹5,125):
exit after 2 missed alerts −₹1,099; exit after 3 missed −₹1,853. One day only: no change during the trial; repeat
this two-run comparison every day.
