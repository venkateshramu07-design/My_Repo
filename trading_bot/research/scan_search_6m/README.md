# 6-month scan search (finished candles only), 25 Dec 2026

Data: Groww 5-minute candles from history_download.py, 600 stocks, 24 Jun - 24 Dec 2026 (127 trading days).
Put the monthly zips in ./in and run with H6=. (python grid6.py, python mom.py, python reveal.py).

Rules of the test: a signal uses only finished candles; entry at the next candle's open; ₹2.7 lakh a trade;
0.13% charges + slippage a trade; price ₹100-2,000. Search period 24 Jun - 30 Sep (69 days); everything was
chosen there. Unseen test 1 Oct - 24 Dec (57 days) was opened once, at the end.

## Result: no scan survived
- 304 setups in 9 families (opening-range breakout, gap fade, gap continuation, relative strength vs market,
  late-day momentum, VWAP pullback, big-candle reversal, each long and short, 4 exit rules). 270 lost on the
  search period itself.
- The only family with a consistent search-period edge: at a fixed time, buy the 3 stocks strongest vs the
  market (above VWAP) and short the 3 weakest (below VWAP), hold to 15:15. At 12:15: +₹1,20,825 on 408 trades
  in the search period (most of it in August).
- Unseen test, same rule: **−₹1,47,289** on 342 trades (12:15), −₹2,45,004 (12:45), −₹2,96,290 (13:15).
  Long side alone at 12:15: +₹12,574, but −₹52,543 without its best 3 trades.

Conclusion: on these 600 stocks, simple intraday scans of this kind have no edge after costs that survives
months they were not chosen on. Any rule with a good backtest here should be tested on unseen months first.
