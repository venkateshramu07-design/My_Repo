# 7. Known issues, limits and risks

Ordered by importance. "Open" means it hasn't been solved.

## Strategy
1. **No demonstrated edge (open, critical).** The no-repaint 6-month backtest of the current scans is negative on both sides,
   and so is every simple setup tested on unseen months (05 §5.4). The positive Chartink-CSV Simulator results
   (up to +₹2.54 lakh) come from the backtest's steadier, non-repainting signals, not from what the bot receives live.
2. **Repaint (open).** The scans use `[0]` (forming) candles. Live alerts flicker: on 30 Dec, 37 of 45 trades that lasted
   5 minutes lost. In the 12-day CSV, 45% of signal runs last ≤6 minutes.
3. **Results depend on outliers.** 30 Dec: +₹40,556 in total, of which CUPID made +₹41,656. Judge on distributions.
4. **The universe and scan design were chosen with hindsight.** The 600-stock research list came from Chartink results
   (noted by the 23 Dec review). Scan rows were changed after looking at results, several times a week.
5. **Unmodelled in the backtest:** Market Cap > 5,000 cr (no history), Chartink's list order, real fills (entry at the next 5-min open).

## Engine and execution
6. **Real execution is untested at scale.** Paper fills use Groww's last price, or the alert price without a feed. There is
   no spread or slippage model. Real orders were only checked with 1 share (`order_flow_check.py`) and during the owner's
   real-money period (no records in this bundle).
7. **In paper mode, stop-losses need a live price.** `PaperBroker` fills a stop only when it has a Groww price. Without
   one, the stop isn't checked between alerts, as `demo/run_offline_demo.py` shows. On the server the price feed is on.
8. **Two daily loss limits when longs are paper.** The short book and the paper long book each have −₹5,000, so the
   combined paper loss can reach about −₹10,000. That's intended, but easy to misread on the dashboard.
9. **The circuit limits the Simulator replays are first-seen-of-day.** Fixed in `2b75930` (widened in half-band steps when the
   price trades past them; marked estimated). Live uses Groww's current limits. The step size is an assumption based on
   NSE practice for flexed bands. Verify it.
10. **Charges are an estimate** (₹142 a round trip on ₹2.7 lakh). Check them against Groww contract notes.
11. **Single process, in-memory state.** Must run with one gunicorn worker. Recovery after a restart is tested, but only in fixtures.
12. **The webhook is plain HTTP on port 8000,** with the secret in the URL path. Anyone who sees the traffic could send fake alerts.
    Consider TLS or a reverse proxy, and an IP allow-list for Chartink.

## Process
13. **Frequent rule changes during "trials".** Settings changed on most days (02 §2.1 history), so trial days aren't comparable.
    The new trial (31 Dec, 5 days) should freeze the rules.
14. **Chartink scans are outside version control.** The scan definition lives in Chartink's UI. Screenshots are the only
    record (`evidence/scans/`, `chartink_help/`). The scans changed again on 30 Dec, for trading from 31 Dec (X_SHORT and X_LONG_F),
    after XX_S/XX_L tested negative. The new versions have no no-repaint backtest yet. The XX_L version of 29–30 Dec was never captured.
15. **Two Simulator modes give different answers** (live alerts vs CSV). Reviewers should state which one each claim uses.

## Fixed recently (for regression checks)
- Consolidated review of 31 Dec: **R02** an unreadable free margin now skips the entry (was: order sent anyway); **R03** no new
  entry in a group while one of its open trades has no stop-loss order at Groww; **R01** new setting `RISK_WITHIN_LOSS_LIMIT`
  (default off): no entry when the stop-losses of the open trades plus the new one could exceed what is left of the daily loss limit.
- **R15** the paper-trial verdict is NOT READY when the bot version or any rule changed between trial days, or when fewer than
  `PAPER_TRIAL_MIN_TRADES` (default 100) paper trades were taken. **R05** checked: a trade left OPEN from an earlier day is closed
  against the Groww position (no order if already flat; unreadable position = retry, never a blind order); regression test added.
- Review of 30 Dec, fixed the same evening (tests in `tests/test_engine.py`, end of file): **R-3** paper-long sizing no longer overwrites the live
  `margin_per_trade`; **E-5** a fill with no quantity reads the Groww position instead of assuming the whole order; **R-4** circuit and
  past-circuit checks fail closed on errors; **T-4** the Simulator is refused in market hours in paper mode too; **E-9** `/exit` also halts new trades.
- `180d71a`: the Signals tab read only the last 60 alerts, so morning rows showed "–" on busy days.
- `2b75930`: the Simulator kept the morning circuit limit for the whole day, so CUPID was skipped all day on 30 Dec.
- `63ce11d`: an entry whose charges alone would cross the daily loss limit.
- `569da58`…`2cc0677`: the safety items from the 20 Dec reviews.
