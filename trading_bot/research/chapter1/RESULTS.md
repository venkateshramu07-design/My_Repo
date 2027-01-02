# CHAPTER_1 rebuilt-signal backtest (2 Jan 2027)

**Research only. The signals are an APPROXIMATION of Chartink.** On 29-31 Dec they matched 39 of Chartink's 61
signals (64%), with 30 extra (16 of them STYLEBAAZA, probably under the 5,000 cr market-cap rule, which the price
data can't check). Not fit for real-money decisions.

Data: user's 1-minute Groww prices, 651 stocks. Days covered: 5 Oct - 23 Nov (35 days) and 23 Dec - 1 Jan (7 days).
**No data for 24 Nov - 22 Dec.**

Rules (live settings 2 Jan): short every signal on its first alert, alerts 10:00-14:30, entry at the open of the
alert minute, no open-trade limit, no re-entry after a loss, 0.7% stop (1-minute highs), 60-minute exit, 15:15
square-off, Rs 2.72 L a trade, Groww charges. `python backtest.py` reproduces every row below.

| Period | Alerts | Trades | Won | Net Rs |
|---|---|---|---|---|
| 5 Oct - 23 Nov | every minute | 22 | 27% | -12,621 |
| 23 Dec - 1 Jan | every minute | 11 | 73% | +16,067 (all on 30 Dec) |
| **Both** | every minute | **33** | **42%** | **+3,446** |
| 5 Oct - 23 Nov | every 5 min | 14 | 21% | -12,669 |
| 23 Dec - 1 Jan | every 5 min | 7 | 71% | +9,846 |

With 0.05% slippage each way: -17,853 and +13,230 (every minute). The full grid (stop 0.7 / 1.5, exit 15 / 60 /
none, alerts 1 / 5 min, slip 0 / 0.05) is printed by the script; in Oct-Nov every one of the 24 settings lost
except "no time exit" with every-minute alerts (+3,344 / +2,951 before slippage, about breakeven after).

Files: `signals_*.csv` (rebuilt signals, Chartink backtest layout), `trades_*.csv` (every trade, current rules).
