"""Clean slate: back up the bot's records, then clear trades, alerts and the Alerts-tab history.

Run on the server:  cd ~/My_Repo/trading_bot && .venv/bin/python reset_dashboard.py
--trades: clear only the trade history (and the Alerts tab, the paper trial and today's profit lock); the logged
Chartink alerts of earlier days are kept for the Simulator, only today's are cleared so today's replay starts fresh.
Stop the bot first (the command in the chat does it). Settings in .env and the panic-button state are kept.
"""
import os
import shutil
import sqlite3
import sys
from datetime import datetime

from config import Config

TABLES = ("trades", "alerts", "events", "recorded_alerts", "shadow")
TRADE_SETTINGS = ("paper_trial", "paper_trial_checked", "profit_lock_hit", "profit_lock_hit_paper", "loss_hit_live",
                  "loss_hit_paper", "summary_sent")


def reset(db, trades_only=False, today=None):
    if not os.path.exists(db):
        print(f"No database at {db}: nothing to clear.")
        return None
    backup = f"{os.path.splitext(db)[0]}_backup_{datetime.now():%Y-%m-%d_%H%M%S}.db"
    shutil.copy2(db, backup)
    con = sqlite3.connect(db)
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    counts = {}
    for t in (("trades", "events", "shadow") if trades_only else TABLES):
        if t in have:
            counts[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            con.execute(f"DELETE FROM {t}")
    if trades_only:
        day = today or datetime.now().strftime("%Y-%m-%d")
        if "alerts" in have:
            counts["of today's alerts"] = con.execute("SELECT COUNT(*) FROM alerts WHERE substr(received_at, 1, 10) = ?",
                                                      (day,)).fetchone()[0]
            con.execute("DELETE FROM alerts WHERE substr(received_at, 1, 10) = ?", (day,))
    if "settings" in have:   # the trial record and today's profit / loss locks go in both modes
        con.executemany("DELETE FROM settings WHERE key = ?", [(k,) for k in TRADE_SETTINGS])
    con.commit()
    con.close()
    print(f"Backup saved: {backup}")
    print("Cleared: " + ", ".join(f"{n} {t}" for t, n in counts.items()))
    return backup


if __name__ == "__main__":
    reset(Config.from_env().db_path, trades_only="--trades" in sys.argv[1:])
    sys.exit(0)
