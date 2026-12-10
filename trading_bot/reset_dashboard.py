"""Clean slate: back up the bot's records, then clear trades, alerts and the Alerts-tab history.

Run on the server:  cd ~/My_Repo/trading_bot && .venv/bin/python reset_dashboard.py
Stop the bot first (the command in the chat does it). Settings in .env and the panic-button state are kept.
"""
import os
import shutil
import sqlite3
import sys
from datetime import datetime

from config import Config

TABLES = ("trades", "alerts", "events", "recorded_alerts")


def reset(db):
    if not os.path.exists(db):
        print(f"No database at {db}: nothing to clear.")
        return None
    backup = f"{os.path.splitext(db)[0]}_backup_{datetime.now():%Y-%m-%d_%H%M%S}.db"
    shutil.copy2(db, backup)
    con = sqlite3.connect(db)
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    counts = {}
    for t in TABLES:
        if t in have:
            counts[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            con.execute(f"DELETE FROM {t}")
    con.commit()
    con.close()
    print(f"Backup saved: {backup}")
    print("Cleared: " + ", ".join(f"{n} {t}" for t, n in counts.items()))
    return backup


if __name__ == "__main__":
    reset(Config.from_env().db_path)
    sys.exit(0)
