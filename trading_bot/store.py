"""Small SQLite journal of every alert and trade (survives restarts)."""
import os
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    scan_name TEXT,
    entry_time TEXT NOT NULL,
    entry_price REAL,
    last_signal_at TEXT NOT NULL,
    exit_time TEXT,
    exit_price REAL,
    exit_reason TEXT,
    status TEXT NOT NULL,   -- OPEN, CLOSED, FAILED
    note TEXT,
    sl_order_id TEXT,
    sl_price REAL
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recorded_alerts (   -- record-only alerts: never traded
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    tag TEXT,
    payload TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(trades)")}
        for col, typ in (("sl_order_id", "TEXT"), ("sl_price", "REAL")):
            if col not in cols:  # database created by an older version of the bot
                self.db.execute(f"ALTER TABLE trades ADD COLUMN {col} {typ}")
        self.db.commit()
        self.lock = threading.RLock()

    def log_alert(self, when, payload):
        with self.lock:
            cur = self.db.execute("INSERT INTO alerts (received_at, payload) VALUES (?, ?)", (when, payload))
            self.db.commit()
            return cur.lastrowid

    def record_alert(self, when, tag, payload):
        with self.lock:
            self.db.execute("INSERT INTO recorded_alerts (received_at, tag, payload) VALUES (?, ?, ?)", (when, tag, payload))
            self.db.commit()

    def recorded_on(self, day, tag=None):
        with self.lock:
            q = "SELECT received_at, tag, payload FROM recorded_alerts WHERE received_at LIKE ?"
            args = [f"{day}%"]
            if tag:
                q += " AND tag = ?"
                args.append(tag)
            return [tuple(r) for r in self.db.execute(q + " ORDER BY id", args)]

    def alerts_before(self, alert_id, limit=20):
        """Most recent alerts logged before alert_id: [(received_at, payload_json)], newest first."""
        with self.lock:
            return [tuple(r) for r in self.db.execute(
                "SELECT received_at, payload FROM alerts WHERE id < ? ORDER BY id DESC LIMIT ?", (alert_id, limit))]

    def add_trade(self, **f):
        with self.lock:
            cur = self.db.execute(
                f"INSERT INTO trades ({', '.join(f)}) VALUES ({', '.join('?' * len(f))})", tuple(f.values())
            )
            self.db.commit()
            return cur.lastrowid

    def update_trade(self, trade_id, **f):
        with self.lock:
            sets = ", ".join(f"{k} = ?" for k in f)
            self.db.execute(f"UPDATE trades SET {sets} WHERE id = ?", (*f.values(), trade_id))
            self.db.commit()

    def active_trade(self):
        with self.lock:
            row = self.db.execute("SELECT * FROM trades WHERE status = 'OPEN' ORDER BY id DESC LIMIT 1").fetchone()
            return dict(row) if row else None

    def active_trades(self):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM trades WHERE status = 'OPEN' ORDER BY id")]

    def count_trades(self, day):
        """Trades actually entered on this day (failed orders don't count)."""
        with self.lock:
            row = self.db.execute("SELECT COUNT(*) FROM trades WHERE day = ? AND status != 'FAILED'", (day,)).fetchone()
            return row[0]

    def trades_on(self, day):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM trades WHERE day = ? ORDER BY id", (day,))]
