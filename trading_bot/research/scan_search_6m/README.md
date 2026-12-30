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

## No-repaint backtest of XX_S / XX_L (29 Dec 2026): nr_xx.py
Both scans as set in Chartink on 29 Dec (XX_S with the Ichimoku rows, XX_L with the 15-min EMA 9/21 rows), every
indicator on FINISHED 15/30-min candles only. Bot rules replayed on 5-min alerts: confirm 2, exit after 1 missed,
1.5% stop, 3 open per side, no re-entry after a loss, ₹5,000 daily loss limit, 09:15-15:00, 15:15 square-off,
₹2.7 lakh a trade, ₹142 charges a trade. 120 trading days, 3 Jul - 24 Dec (6 days used to warm up indicators).
Check against Chartink's own backtest (24 Dec, 14:40-15:25, XX_L): 11 of the 15 stocks Chartink listed (that are in
the 600) were found, 1 extra. Not modelled: Market Cap > 5000, Chartink's list order.

| Version | Trades | Net | Won |
|---|---|---|---|
| Current rules | 2,183 | −₹4,36,715 | 37% |
| Exit after 3 missed | 2,173 | −₹4,55,938 | 38% |
| No daily loss limit | 6,710 | −₹13,05,501 | 37% |
| Without the cloud / EMA rows | 2,166 | −₹5,20,397 | 37% |

Current rules: short −₹1,87,176, long −₹2,49,539; every month negative on both sides except long in Oct (+₹387);
both halves of the period about −₹2.2 lakh; 13 of 120 days up. Charges are ₹3.1 lakh of the loss, but it is
−₹1.27 lakh even before charges. Stop-loss exits cost −₹4.7 lakh (112 trades); missed-alert exits made +₹1.47 lakh.

## No-repaint backtest of X_SHORT / X_LONG_F (30 Dec 2026): nr_x.py
The scans traded from 31 Dec, every condition on FINISHED 1-hour, 30-min and 15-min candles (formulas of
scan_rebuild.py). Bot rules as in nr_xx.py; each side run alone with its own ₹5,000 limit. 115 trading days, 9 Jul – 24 Dec.
Check against Chartink's own exports (stock-days with a signal): X_SHORT 17 Nov – 23 Dec: we found 78% of Chartink's,
53% of ours were in Chartink; X_LONG_F: 71% / 53%. (Our signals use finished candles, Chartink's use forming ones.)

| Version | X_SHORT | X_LONG_F |
|---|---|---|
| Current rules | −₹1,30,245 (691 trades, 40% won) | −₹1,33,950 (639 trades, 32% won) |
| Exit after 3 missed | −₹1,14,917 | −₹2,08,677 |
| No daily loss limit | −₹1,55,155 | −₹1,37,703 |
| + slippage 5 bps a side (₹412 a trade) | −₹2,68,965 | −₹2,96,647 |

Before charges: X_SHORT −₹32,123, X_LONG_F −₹43,212. Every month negative for both under current rules
(X_SHORT Dec −₹3,337 is the closest to zero), both halves negative. Trades: nr_x_trades.csv.

### Filters chosen on Jul–Sep, tested once on Oct–Dec (30 Dec 2026)
72 rule sets per scan: first entry 09:15 / 09:45 / 10:00 / 10:30 × no market filter / skip after the market (median
stock) already moved 0.5% or 0.25% your way × exit after 1/2/3 missed × stop 1.5% / 1%. Search results: nr_x_grid_search.csv.
- X_SHORT: 6 of 72 positive on Jul–Sep (best +₹4,449: from 10:30, market filter 0.25%, 121 trades, −₹8,655 without
  best 3). Unseen Oct–Dec: the top 3 made −₹8,902, −₹5,993, −₹5,265 (current rules −₹67,638).
- X_LONG_F: 0 of 72 positive on Jul–Sep. Unseen: the top 3 made −₹75,379, −₹62,735, −₹72,104 (current −₹76,812).
Conclusion: the filters cut the short side's loss by ~90% on unseen months but don't make it profitable; nothing fixes X_LONG_F.
