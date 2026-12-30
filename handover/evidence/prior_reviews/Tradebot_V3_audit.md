# Tradebot V3 | Consolidated validation
20 December 2026 · Offline review · SHA-256 78a46e40aece477081b8aeda89e515a0ed46923c20a07b9b3ec68ff9440bf847

**Decision — keep V3 in supervised paper testing.** The main release blockers are unmanaged positions, duplicate orders, excess stop quantities and the absence of a combined risk budget that accounts for simultaneous losses. There is also substantial sensitivity to simulated execution prices.

## Scope and confidence

The submitted Python code, dashboard and tests were used as supplied. No live broker calls, production changes, real account access or external alerts. Socket connections and DNS were disabled for the Python tests and replays. No real exchange fills, Telegram delivery, cloud host failover, phone rendering or server configuration were verified. Actual broker exception translation, latency, holiday calendars, exchange-specific controls and fees remain unverified. The API and watchdog were exercised through fixtures. Dashboard inline JavaScript passed Node syntax checking. This review cannot rule out additional faults.

- All 326 bundled tests passed. Combined line and branch coverage was 81% across application and utility modules. Engine 88%, broker 61%, replay 84%, trial 80%, watchdog 75%, store 98%, dashboard 86%. See coverage.txt. External account checks were deliberately excluded from execution.
- Independent acceptance suite 31 of 49 passed. Some tests overlap the bundled suite. The 18 failed assertions are grouped below by cause. Some represent operating requirements or intentionally separate book settings. They are not 18 separate production incidents.
- SQLite upgrade from V2 preserved a synthetic open trade, settings, deduplication and alert history across two opens. A 32-request retry burst using the same event ID produced one trade and one alert. Ten seeded sessions of 24 alerts each maintained ordinary single-book position, cap and stop consistency and closed by 15:15. Weekends and normal entry boundaries passed. Report, panic, resume, cost reconciliation, model fit and missing-model fallback passed. A successful panic response under normal conditions does not guarantee immediate liquidation under uncertainty.

## Consolidated repair list, in release order

| Priority | Reproduced observation and location | Required acceptance before release |
|---|---|---|
| P0 | engine.py 1279, 1298. A simulated process interruption after acceptance left a 100-share short without a local trade or stop. A broken chunked response with initial zero position led to two 100-share sells and one 100-share stop. Ordinary timeouts recovered. | Persist intent before submission. On restart reconcile order references, fills and positions before allowing exposure. Pause on ambiguous transport errors until resolved. Verify quantities against broker state. |
| P0 | engine.py 1137, 1212, 1481. A stop invisible beyond retry grace left two open 100-share stops. A stop cancelled after filling 40 of 100 was replaced for 100 despite 60 remaining. | Preserve all unresolved references. Reconcile cumulative fills and cancel acknowledgements. Never replace solely on elapsed time. Test partial fills in both directions and during panic. |
| P0 | engine.py 134, 781, 1983, 2087. Separate paper books admitted six positions with a nominal three-position combined cap and missed a combined ₹5,434.81 loss. Even a single book lost ₹9,353.67 when three ₹2 lakh shorts filled at their 1.5% stops before the next risk check. | Make portfolio limits explicit. Reserve potential loss including costs before accepting each order. Keep fixed size and reject entries that do not fit. At ₹3,000 stop risk each, two simultaneous full-size positions already exceed ₹5,000 before costs. A halt cannot guarantee exact realized loss in a gap. |
| P0 | engine.py 233, 363, 433. AAA,AAA,BBB submitted AAA twice. A blank symbol in AAA,,BBB shifted BBB from ₹1,250 to ₹500 when using trigger prices, producing 200 shares instead of 80. | Validate aligned fields before filtering blanks, reject ambiguous input and enforce one order per normalized symbol per group. Preserve legitimate no-price exports if a fresh quote is available. |
| P1 | app.py 71–103, store.py 157, engine.py 285. A persisted but unprocessed event remained without a decision after restart and retry. A pre-entry operation that advanced the clock from 14:59 to 15:01 still allowed submission. | Resolve unfinished events explicitly on startup. Expire stale alerts with an audit reason. Recheck time, exposure and quotes immediately before order submission. |
| P1 | trial.py 98–163. Substituting another symbol at equal P&L and mixing different exit thresholds each allowed READY. A ₹5,200 loss escaped the ₹5,000 evening breach message due to a 10% tolerance. | Require matching ordered trades, sides, quantities, timing and a frozen rules version. Record every strict loss breach separately from replay tolerances. The evening check is distinct from the execution halt. |
| P1 | watchdog.py 49, app.py 246. Five successive null heartbeat ages were treated as healthy. config.py 225 accepted NaN in loss limit, margin and stop percentage. | Require a first successful tick within a startup grace period. Distinguish a running process from successful risk checks. Reject nonfinite numeric settings at startup. |

## Historical sensitivity

Replayed 26 sessions from 12 November to 18 December 2026 through V3 run_variant using the supplied two Chartink CSVs and two compressed minute datasets. Each row below uses the same dates. Do not add the scenarios. Results are calculated from synthetic fills after V3 estimated charges. A target day means net at least ₹10,000. Breaches count closing net below −₹5,000. Intraday breaches can be more frequent.

|Scenario|Trades|Net ₹|Positive days|Target days|Breach days|Worst ₹|
|---|---:|---:|---:|---:|---:|---:|
|Separate books|434|60,747.56|12|5|3|−10,426.97|
|Separate plus 5 bp each leg|434|−25,860.11|9|3|10|−12,824.03|
|Shared limits|231|38,670.81|18|1|6|−5,569.53|
|Shared plus 5 bp each leg|231|−7,413.04|11|1|6|−6,949.82|
|Shared, next minute|228|13,465.01|16|1|8|−5,784.30|
|Shared, next minute plus 5 bp each leg|228|−32,033.67|10|1|9|−7,582.86|

Separate paper books exceeded 10 total trades on all 26 days and 3 simultaneous positions on 25 days. Shared limits respected both count caps. In the shared base scenario 114 of 231 trades won. ₹65,823.55 gross less ₹27,152.74 estimated charges yielded ₹38,670.81. At constant fills only about 4.20 basis points of additional cost per side would consume that net. This is a sensitivity calculation, not a forecast. All trades closed and row totals reconciled. See summary.csv, day files and trade ledgers.

### Assumptions and limitations

- The actual server environment was unavailable. Reconstructed settings use ₹40,000 × 5, whole shares, no profit ceiling, list order, 09:15 shorts, 10:00 longs, 15:00 cutoff, 15:15 close, five missed alerts, no timeout, 1.5% stop and ₹5,000 per risk group. The separate scenario gives each side three slots and ten entries. Shared scenarios pool those limits in paper mode. No settings were deployed.
- Five-minute export candles were shifted by five minutes plus nine seconds, with shorts first on ties. No empty alerts were invented. Historical exports cannot verify what a current [0] candle actually fired in real time. Base V3 pricing uses the opening price of the alert minute, which may precede arrival. Next-minute sensitivity moves all alerts to the next whole minute and therefore also changes exit timing. V3 uses completed bars for stop detection and cannot reconstruct intraminute order sequence.
- Of 6,474 in-window mentions, 6,253 had an exact minute bar in the base run. Seven split entries and one shared entry lacked an exact bar. The simulator can use an earlier close. Broker rejections, circuit bands, five-day rise and previous daily histories were not reconstructed. Historical results may include ineligible trades. The 5 bp sensitivity subtracts 0.05% of each entry and exit value on the same ledger. It does not rerun risk control decisions or estimate actual slippage.
- V3 list order has no demonstrated ranking advantage. The optional scorer passed a synthetic ordering check and falls back to list order without a model. No fitted production model was supplied. This is separate from previous experimental ranking studies. Forward evaluation needs timestamped actual alerts, broker confirmations, fill prices and all skipped candidates under frozen rules.

## Rating

Subjective equal-weight engineering rating 5.9/10, revised from 6.4 after expanding the test scope on the same archive. Architecture 8, dashboard 8.5, scanner design 7, selection 4, timing 5, strategy exits 4.5, risk 5, replay 5.5, execution 5.5. Scanner design remains a prior judgment. No new scan performance evidence was inferred from tests.
