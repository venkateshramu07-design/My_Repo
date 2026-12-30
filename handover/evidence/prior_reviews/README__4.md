# Tradebot revalidation • 20 December 2026
Reviewed tradebot_latest.zip SHA-256 03c59369b56eb9401be43bcb348de093e12f2e824a0913d0a59a985a33794fc2. The bundled .venv was excluded. No use of server credentials, broker APIs or production database. No changes deployed.

## Verdict
Engineering scores are subjective and equally weighted across the same nine categories. The current archive scores 6.3/10 vs 5.6 original and 6.5 review build. Latest scores in order: architecture 8.5, dashboard 8.5, scanner 7, selection 4, timing 5, strategy exits 4.5, risk 6, replay 6.5, execution reliability 6.5. No performance rerating based on software tests.

The uploaded suite passed all 306 checks, including the nine identical original audit checks and six new tests in test_audit2.py. An original-to-latest synthetic SQLite upgrade preserved settings, an alert and an open trade and suppressed a duplicate event after reopening. The seven new tests are independent of the included suite. Their failures show cases to address, not incidents known to have happened at Groww.

## Acceptance findings
- engine.py 1094 and 1964. A stop accepted before a timeout was submitted again on the next tick. Store a durable stop reference, then reconcile orders and outstanding quantities before retrying.
- engine.py 1118–1208. When neither reference lookup nor position lookup resolved an entry, the next alert submitted a second order. Freeze new exposure on an ambiguous order until reconciled, including after restart.
- engine.py 134–139 and 1825. With LONG_PAPER=True, two separate books can lose INR 5434.81 together without either group's 5000 halt. Both legs moved 1.3% against entry with a 1.5% stop. Shared budget is a separate acceptance requirement for combined paper results. The example does not imply two real-money positions.
- engine.py 1441–1465. Cached marks are useful but cannot establish quote freshness. The test opened a second position after a half-hour gap with the first position unpriced.
- trial.py 24, 98, 115, 121, 163. A replay of another stock at equal profit and two days with different missing-alert rules can each return READY. INR 5200 loss did not generate the daily-limit issue at a 5000 threshold. The trial tolerance is separate from execution controls. Compare individual executions and freeze validated rules for a trial window.

## Reproduction
In a separate disposable source copy, add test_independent.py under tests and run python /path/to/runqa.py from that copy's root with the test dependencies installed. This runner targets only the seven new checks and blocks Python socket connects and DNS. Use a new virtual environment. The tests use the same paper broker fixture across versions. audit.log is the original ca1d87c, latest.log the uploaded version, rebuilt.log the previous review candidate with optional shared risk disabled. The latter passed three trial checks but still failed four others. No proposed build qualifies for live use. For migration verification run python migration_check.py ORIGINAL_DIR LATEST_DIR. The script creates a disposable database.
