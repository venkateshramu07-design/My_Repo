"""Small SQLite journal of every alert and trade (survives restarts)."""
import os
import sqlite3
import threading
from datetime import datetime, timedelta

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
    sl_price REAL,
    book TEXT DEFAULT 'main'
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    book TEXT DEFAULT 'main'
);
CREATE TABLE IF NOT EXISTS settings (           -- small key/value state that must survive restarts
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS recorded_alerts (   -- record-only alerts: never traded
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at TEXT NOT NULL,
    tag TEXT,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shadow (            -- every signal, tracked as if traded on its own (no orders)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    book TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    entry_time TEXT NOT NULL,
    entry_price REAL NOT NULL,
    last_seen TEXT NOT NULL,
    missed INTEGER DEFAULT 0,
    exit_time TEXT,
    exit_price REAL,
    net REAL
);
CREATE TABLE IF NOT EXISTS circuits (          -- the circuit limits Groww gave the live bot, per stock and day
    day TEXT NOT NULL,
    symbol TEXT NOT NULL,
    lo REAL NOT NULL,
    hi REAL NOT NULL,
    PRIMARY KEY (day, symbol)
);
CREATE TABLE IF NOT EXISTS events (            -- problems for the dashboard's Alerts tab
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    level TEXT NOT NULL,                       -- critical / warning
    text TEXT NOT NULL,
    seen INTEGER DEFAULT 0
);
"""


class Store:
    def __init__(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        # databases created by an older version of the bot get the new columns
        for table, col, typ in (("trades", "sl_order_id", "TEXT"), ("trades", "sl_price", "REAL"),
                                ("trades", "book", "TEXT DEFAULT 'main'"), ("alerts", "book", "TEXT DEFAULT 'main'"),
                                ("alerts", "result", "TEXT"), ("trades", "missed", "INTEGER DEFAULT 0"), ("trades", "pick", "REAL"), ("trades", "stretch", "REAL"),
                               ("trades", "nifty_range", "REAL"),
                               ("trades", "nifty_day", "REAL"), ("trades", "nifty_open", "REAL"),
                               ("trades", "run5", "REAL"), ("trades", "be_moved", "INTEGER DEFAULT 0"),
                               ("trades", "signal_candle", "REAL"), ("trades", "features", "TEXT"),
                               ("trades", "last_miss_slot", "INTEGER"),
                               ("trades", "pending_reason", "TEXT"), ("trades", "exit_ref", "TEXT"),
                               ("trades", "pending_order", "TEXT"), ("trades", "exit_qty", "INTEGER"),
                               ("trades", "model_score", "REAL"),
                               ("trades", "sl_ref", "TEXT"), ("trades", "entry_ref", "TEXT"),
                               ("trades", "entry_order", "TEXT")):
            cols = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        self.db.commit()
        self.lock = threading.RLock()

    def add_event(self, at, level, text, dedup_minutes=10):
        """Record a problem for the Alerts tab. The same text again within `dedup_minutes` is not repeated.
        Returns the new id, or None if it was a repeat."""
        text = str(text)[:600]
        try:
            cutoff = (datetime.fromisoformat(at) - timedelta(minutes=dedup_minutes)).isoformat(timespec="seconds")
        except ValueError:
            cutoff = at
        with self.lock:
            if self.db.execute("SELECT 1 FROM events WHERE text = ? AND at >= ? LIMIT 1", (text, cutoff)).fetchone():
                return None
            cur = self.db.execute("INSERT INTO events (at, level, text) VALUES (?, ?, ?)", (at, level, text))
            self.db.commit()
            return cur.lastrowid

    def events(self, limit=100):
        with self.lock:
            rows = self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def unseen_events(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM events WHERE seen = 0").fetchone()[0]

    def mark_events_seen(self):
        with self.lock:
            self.db.execute("UPDATE events SET seen = 1 WHERE seen = 0")
            self.db.commit()

    def save_circuit(self, day, symbol, lo, hi):
        """The first circuit limits the live bot saw for a stock on a day (the Simulator replays with them)."""
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO circuits (day, symbol, lo, hi) VALUES (?, ?, ?, ?)",
                            (day, symbol, float(lo), float(hi)))
            self.db.commit()

    def circuits_on(self, day):
        """{symbol: (lower, upper)} the live bot saw on that day."""
        with self.lock:
            return {r[0]: (r[1], r[2]) for r in self.db.execute(
                "SELECT symbol, lo, hi FROM circuits WHERE day = ?", (day,))}

    def get_setting(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_setting(self, key, value):
        with self.lock:
            if value is None:
                self.db.execute("DELETE FROM settings WHERE key = ?", (key,))
            else:
                self.db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
            self.db.commit()

    def log_unique_alert(self, when, payload, book, event_id):
        """Commit event identity and inbox row together. Retain unresolved deliveries."""
        with self.lock, self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS inbox_ids (book TEXT, event_id TEXT, alert_id INTEGER, PRIMARY KEY(book,event_id))")
            cur = self.db.execute("INSERT OR IGNORE INTO inbox_ids(book,event_id) VALUES (?,?)", (book,event_id))
            if not cur.rowcount:
                return None
            row = self.db.execute("INSERT INTO alerts (received_at,payload,book) VALUES (?,?,?)", (when,payload,book))
            self.db.execute("UPDATE inbox_ids SET alert_id=? WHERE book=? AND event_id=?", (row.lastrowid,book,event_id))
            return row.lastrowid

    def expire_unhandled(self, day, books, reason):
        """Give today's alerts that never got a decision (the bot stopped in between) this reason."""
        if not books:
            return
        with self.lock:
            marks = ",".join("?" for _ in books)
            self.db.execute(f"UPDATE alerts SET result = ? WHERE result IS NULL AND received_at LIKE ? "
                            f"AND COALESCE(book,'main') IN ({marks})", (reason, f"{day}%", *books))
            self.db.commit()

    def log_alert(self, when, payload, book="main"):
        with self.lock:
            cur = self.db.execute("INSERT INTO alerts (received_at, payload, book) VALUES (?, ?, ?)", (when, payload, book))
            self.db.commit()
            return cur.lastrowid

    def set_alert_result(self, alert_id, result):
        with self.lock:
            self.db.execute("UPDATE alerts SET result = ? WHERE id = ?", (str(result)[:500], alert_id))
            self.db.commit()

    def recent_alerts(self, limit=40):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT id, received_at, payload, COALESCE(book,'main') AS book, result FROM alerts "
                "ORDER BY id DESC LIMIT ?", (limit,))]

    def alerts_on(self, day):
        """All alerts of one day, oldest first: [(received_at, payload_json, book)]."""
        with self.lock:
            return [tuple(r) for r in self.db.execute(
                "SELECT received_at, payload, COALESCE(book,'main') FROM alerts WHERE received_at LIKE ? ORDER BY id",
                (f"{day}%",))]

    def alert_days(self):
        """Days that have logged alerts, oldest first: ["2026-11-30", ...]."""
        with self.lock:
            return [r[0] for r in self.db.execute("SELECT DISTINCT substr(received_at, 1, 10) FROM alerts ORDER BY 1")]

    def alerts_with_results(self, day):
        """One day's alerts with the bot's saved decision: [(received_at, payload_json, book, result)]."""
        with self.lock:
            return [tuple(r) for r in self.db.execute(
                "SELECT received_at, payload, COALESCE(book,'main'), result FROM alerts WHERE received_at LIKE ? ORDER BY id",
                (f"{day}%",))]

    def daily_closed(self, limit_days=30):
        """Closed trades of the most recent days that had trades: {day: [trade, ...]}."""
        with self.lock:
            days = [r[0] for r in self.db.execute(
                "SELECT DISTINCT day FROM trades WHERE status = 'CLOSED' ORDER BY day DESC LIMIT ?", (limit_days,))]
            out = {}
            for d in days:
                out[d] = [dict(r) for r in self.db.execute(
                    "SELECT * FROM trades WHERE day = ? AND status = 'CLOSED' ORDER BY id", (d,))]
            return out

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

    def alerts_before(self, alert_id, book="main", limit=20):
        """Most recent alerts of one book logged before alert_id: [(received_at, payload_json)], newest first."""
        with self.lock:
            return [tuple(r) for r in self.db.execute(
                "SELECT received_at, payload FROM alerts WHERE id < ? AND COALESCE(book,'main') = ? "
                "ORDER BY id DESC LIMIT ?", (alert_id, book, limit))]

    # ---------- shadow signals (scan regime) ----------
    def shadow_open(self, book):
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM shadow WHERE book = ? AND exit_time IS NULL ORDER BY id", (book,))]

    def shadow_add(self, **f):
        with self.lock:
            cur = self.db.execute(f"INSERT INTO shadow ({', '.join(f)}) VALUES ({', '.join('?' * len(f))})",
                                  tuple(f.values()))
            self.db.commit()
            return cur.lastrowid

    def shadow_update(self, sid, **f):
        with self.lock:
            self.db.execute(f"UPDATE shadow SET {', '.join(f'{k} = ?' for k in f)} WHERE id = ?", (*f.values(), sid))
            self.db.commit()

    def shadow_closed(self, book, limit=20):
        """The most recently closed shadow signals of a book (any day), newest first."""
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM shadow WHERE book = ? AND exit_time IS NOT NULL ORDER BY exit_time DESC, id DESC LIMIT ?",
                (book, limit))]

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

    def get_trade(self, trade_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
            return dict(row) if row else None

    def active_trades(self, book=None):
        with self.lock:
            if book is None:
                return [dict(r) for r in self.db.execute("SELECT * FROM trades WHERE status = 'OPEN' ORDER BY id")]
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM trades WHERE status = 'OPEN' AND COALESCE(book,'main') = ? ORDER BY id", (book,))]

    def count_trades(self, day, book=None):
        """Trades actually entered on this day (failed orders don't count)."""
        with self.lock:
            q = ("SELECT COUNT(*) FROM trades WHERE day = ? AND status != 'FAILED' "
                 "AND COALESCE(note,'') NOT LIKE 'part of trade %'")   # a part-filled stop isn't a new trade
            args = [day]
            if book is not None:
                q += " AND COALESCE(book,'main') = ?"
                args.append(book)
            return self.db.execute(q, args).fetchone()[0]

    def last_closed(self, day, book):
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM trades WHERE day = ? AND status = 'CLOSED' AND COALESCE(book,'main') = ? "
                "ORDER BY exit_time DESC, id DESC LIMIT 1", (day, book)).fetchone()
            return dict(row) if row else None

    def trades_on(self, day):
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM trades WHERE day = ? ORDER BY id", (day,))]
