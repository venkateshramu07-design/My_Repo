# Strategy search, 31 Dec 2026: results (protocol: PROTOCOL.md, committed before the run)

All six hypotheses FAILED every gate. Net after ₹142 + 5 bp per side, ₹2.7 lakh a trade, up to 3 per side.

| Hypothesis | Dev trades | Dev net | Holdout trades | Holdout net | Holdout at 10 bp | Avg move before costs | Verdict |
|---|---|---|---|---|---|---|---|
| H1 Hold X_SHORT / X_LONG_F to stop or 15:15 | 402 | −₹3,02,405 | 401 | −₹2,28,780 | −₹3,37,021 | −9.2 bp | FAILED |
| H2 Market-day trend at 10:15 | 66 | −₹35,897 | 69 | −₹17,460 | −₹36,126 | +0.6 bp | FAILED |
| H3 Late extreme reversal at 14:00 | 231 | −₹1,00,607 | 207 | −₹1,44,461 | −₹2,00,357 | −5.5 bp | FAILED |
| H4 Gap and go at 09:45 | 311 | −₹3,34,838 | 318 | −₹2,41,616 | −₹3,27,482 | −18.7 bp | FAILED |
| H5 Opening drive failure at 10:30 | 353 | −₹60,486 | 342 | −₹3,00,719 | −₹3,93,046 | −4.0 bp | FAILED |
| H6 Market-led last half hour | 42 | −₹20,118 | 75 | −₹43,091 | −₹63,343 | −4.8 bp | FAILED |

Five of six lose even before costs; H2 is about break-even before costs (+0.6 bp a trade), costs ≈ 15 bp a trade.

Observation, NOT a candidate (found after looking, so it is not evidence): H2's long side was positive in both
periods (dev 18 trades +₹21,351, holdout 27 trades +₹29,996). Too few trades, and picked after seeing results.
It could only become a candidate through a fresh record-only forward test with the rule frozen as written in PROTOCOL.md.
Files: search.py, results.csv, trades.csv.
