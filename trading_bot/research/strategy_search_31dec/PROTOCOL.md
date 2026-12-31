# Strategy search, 31 Dec 2026: pre-registered protocol (written and committed BEFORE any result was looked at)

## Data and split
6 months of Groww 5-minute candles, 600 NSE stocks (h6.npz, 24 Jun – 24 Dec 2026). Warm-up: first 10 sessions.
- **Development**: 2026-07-09 … 2026-09-30. **Holdout**: 2026-10-01 … 2026-12-24, run ONCE per hypothesis, after the
  development numbers are written down. No parameter is changed after seeing holdout numbers.
- Prices known at a decision: only finished 5-min candles. Entry at the NEXT 5-min candle's open. Stop checked inside each
  candle (fill at the stop price, or at the open if it gaps past). Exit at 15:15 (open of the 15:15 candle) unless stopped.
- Universe each day: previous close 100–2,000 (same as the scans). Market = median % move of all 600 stocks since 09:15.

## Money and costs (the user's real sizing)
₹2,70,368 per trade (₹54,074 margin × 5), up to 3 trades per side per day, ₹142 charges per round trip
**plus 5 bp adverse slippage on each side** (≈ ₹270 more) = ≈ ₹412 per trade. Also reported: 10 bp per side.

## Hypotheses (fixed parameters, no tuning)
- **H1 Hold X_SHORT / X_LONG_F**: the no-repaint X scans (nr_x.py), confirm 2, but no missed-alert exit: hold to stop
  (1.5%) or 15:15. Tests whether the churn (exit after 1 missed) is what loses.
- **H2 Market-day trend**: at 10:15 (after the 10:10 candle), if market ≥ +0.40% since open: buy the 3 stocks with the
  biggest % move since open that are above the day's VWAP and within 1.5% of the day high; if market ≤ −0.40%: mirror
  (short). Stop 1.5%, exit 15:15. One entry time per day.
- **H3 Late extreme reversal**: at 14:00, stocks ≥ 4% down from previous close while market > −0.25%: buy the 3 most
  down; mirror for ≥ 4% up while market < +0.25%: short. Stop 1.5%, exit 15:15.
- **H4 Gap and go**: gap ≥ 1.5% from previous close and the first 30 minutes (09:15–09:45) close in the gap direction in
  the outer half of their range: enter at 09:45 in the gap direction, stop at the other end of the first 30 minutes
  (capped at 2%), exit 15:15. 3 biggest gaps per side.
- **H5 Opening drive failure**: day high made in the first 15 minutes, gain ≥ 1% at that high, and by 10:30 the price is
  below the day's open: short (mirror: low in first 15 min, ≥ 1% down, back above the open: buy). Stop 1.5%, exit 15:15.
- **H6 Market-led last half hour**: at 14:45, if market since open ≥ +0.5%: buy the 3 stocks with the highest 20-day
  beta to the market that are above VWAP; ≤ −0.5%: mirror. Stop 1%, exit 15:15.

## Acceptance gate (all must hold, per hypothesis, sides judged together and shown separately)
1. Development net > 0 after ₹412/trade, with at least 20 trades.
2. Holdout net > 0 after ₹412/trade, with at least 20 trades.
3. Holdout net > 0 without its best 3 trades.
4. Holdout net > 0 at 10 bp slippage per side.
Anything that passes is a CANDIDATE only: it then needs record-only forward testing (≥ 60 new sessions, ≥ 100 trades)
before any real money (reviewers' FORWARD_PROTOCOL). Anything that fails is reported as failed; it is not re-tuned on these dates.
