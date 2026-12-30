# Solution D | X_SHORT engineering review
Start with Solution_D_Team_Review.pdf. The packaged results can be inspected immediately. This is offline research. No broker integration, alerts, order placement or credentials are included. Original market data and raw alert exports are excluded. The CSVs disclose private trading signals and simulated trades. Share only with the intended reviewers.

## Reproduction
Run from the extracted directory using Python 3.12, NumPy and pandas 2.2.3. Supply the original groww600.zip under inputs/. Optional reference files in that directory are Backtest X_Short (86).csv and simulation_2026-12-18_to_2026-12-18_live (2).json. Replay does not require those references. Each run needs a fresh output directory.

    python replay.py inputs/groww600.zip check
    python verify.py inputs check
    python audit.py inputs check
    python explain.py check

The verification script targets the bundled study period with the uncapped default settings. To extend the data, use python extend.py inputs/groww600.zip extra.zip inputs/extended.zip with later sessions in the same schema and universe. Use the extended archive in replay and audit. Reference timestamps are rounded to the minute as present in the bot decisions. Original Chartink CSV timestamps receive a five-minute adjustment from bar start to close. No timing tolerance is applied. Older references can reflect different rules or feeds. Version-match before drawing conclusions.

## Evidence
- results/manifest.json records SHA-256 digests. These allow checking for changes, not tamper-proof storage. Preserve the original snapshot directory.
- results/decisions.npz holds arrays indexed by day, five-minute slot from 09:15, symbol. Status bits from 0 through 4 mean warmed, previous price eligible, session gap, provisional pass, cap check passed if supplied. The actual pass also requires a positive preceding five-minute close. The first 24 mask bits are eight tests per timeframe in 15, 30, 60 minute order. Bit 24 is Aroon Up. See explain.py for the labels. Signals.csv lists matching rows including raw indicator values and the rank based on the weakest minus DI across the three frames, highest first.
- results/audit.json and comparison CSVs distinguish point-in-time matches from a deliberately biased final-bar reconstruction, older historical matches and logged live alerts. The diagnostic never supplies paper orders. The final-bar model is a hypothesis, not Chartink's internal implementation.
- results/paper.csv is a deliberately limited illustration with one short position, requiring the signal to persist at the next close before entry. One bar of latency also applies to signal-loss exits. No repeat in the same symbol that day. New trades reserve INR 3,200 against a net loss budget of INR 4,500. This is separate from the production bot. Borrow availability, circuit constraints and actual intrabar execution remain unverified. No price gaps were flagged during these 57 positions.
- results/tests.txt documents a future-price perturbation and checks on indicator state, clocks and gaps. Recursive states use first-observation seeds. The history excludes unavailable candles, and incomplete earlier buckets may affect subsequent days. A current-day gap blocks later signals. Archived data can contain provider revisions. Live parity is unverified.
