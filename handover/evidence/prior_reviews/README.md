# Tradebot v2 offline review, 20 December 2026

Archive SHA256 278ef086404e2a32adef3589ba68b6051da872df5bb49ec7667519aa04302f8c

Run from a disposable v2 source root with pytest, Flask, requests, python-dotenv and pyotp installed. Set PYTEST_DISABLE_PLUGIN_AUTOLOAD=1. Run python /path/to/run_all.py before copying both test files into tests/. Then run python /path/to/runqa.py and python /path/to/runextra.py. Runners block socket connections and DNS. Migration uses python migration_check.py PREVIOUS_DIR V2_DIR with a temporary synthetic SQLite database. It passed twice on the same database.

- bot2.log shows 319 bundled passes. Three previously independent tests now overlap with the bundled suite.
- check2.log shows three fixes and four failures. Check combined paper losses across separate books, replay identity, rule changes and evening loss reporting.
- extra2.log shows four failures. prev2.log compares the two entry cases on the prior archive. Visible fill previously passed. Delayed position visibility failed on both builds.
- engine.py 1291–1302 has unreachable position recovery. Restore explicit handling for a position matching the entry direction and verify quantities. Persist order intent before submission. When a timeout leaves no reference match, an initial zero position alone cannot prove rejection.
- engine.py 1547 onward can leave an unresolved protective order working after panic. Track unresolved stops through close and confirm cancellation or execution before declaring reconciliation complete.
- engine.py _unpriced_open bypasses the age check on empty cache after restart. Treat unknown quote age as unsafe for new exposure when a live feed is expected.
- These are simulated failure modes. No production calls or changes. No profitability inference.
