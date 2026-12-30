# Tradebot V3 independent revalidation, 20 December 2026

Source SHA256 78a46e40aece477081b8aeda89e515a0ed46923c20a07b9b3ec68ff9440bf847
V2 comparison 278ef086404e2a32adef3589ba68b6051da872df5bb49ec7667519aa04302f8c

Use a disposable extracted source directory and Python 3.12 with pytest, Flask, pyotp, requests and python-dotenv. Set PYTEST_DISABLE_PLUGIN_AUTOLOAD=1. From the source root run python /path/to/evidence3/run_all.py before copying the three test_*.py files to tests/. Then run the three scripts runqa.py, runextra.py and runfollow.py the same way. They block socket connects and DNS. The vendor suite overlaps with some reruns. Do not sum the two suites as unique tests. For the synthetic database check run python migration_check.py V2_DIR V3_DIR. Migration passed twice with retained settings, alerts and open position.

V3 passes the previous four stress cases including the initial panic interval. The panic test accepts a still-tracked trade while stop verification is pending. It does not prove immediate liquidation. The bundled test covering a delayed stop after exit checks eventual cancellation.
Four prior failures remain in runqa-3.log. Both paper books together reached minus INR 5434.81 without a shared halt. Two trial simulations incorrectly reached READY with different stocks and changed exit rules respectively. A loss of INR 5200 did not trigger an evening breach message at INR 5000. This reporting issue is separate from the execution halt.

The same follow-up tests ran against both versions. Timeout handling improved. The other three failures are simulated risk scenarios, not observed Groww incidents.
1. engine.py 1137 onward. Stop accepted but hidden beyond the retry grace period. Two 100-share stops stay open on one 100-share short. Retain the old reference through reconciliation and verify outstanding orders before replacing protection.
2. engine.py 1279. Process termination after acceptance leaves a 100-share short without a saved pending or active trade at restart. Save a pending intent before submission and reconcile with broker positions on startup.
3. engine.py 1298. Injecting requests.exceptions.ChunkedEncodingError while the position initially reads zero allows a second sell. Pause on ambiguous failures until reconciled. Only explicit rejections should clear the intent. Whether this exact exception reaches the engine depends on the SDK.

Engineering rating 6.4/10, equal weights. Architecture 8.5, dashboard 8.5, scanners 7, selection 4, entry timing 5, exits 4.5, risk 7, replay 6.5, execution 7. No live validation or profitability estimate.
