"""Watchdog: a Telegram message when the trading bot is down or stuck, and again when it is back.

Runs on its own every minute (cron), separately from the bot, so it still works when the bot has crashed or hung:

    * * * * * cd ~/My_Repo/trading_bot && .venv/bin/python watchdog.py

Each run checks the bot's /heartbeat on this server:
  - no answer          -> the bot is DOWN
  - answer, but its background loop (stop-loss checks, signal exits, 15:15 square-off) hasn't run for
    STUCK_SECONDS    -> the bot is STUCK
After FAILS_BEFORE_ALERT bad checks in a row (so a normal restart never alerts) it sends a Telegram message that
lists the open trades straight from the database, repeats it every REPEAT_MINUTES while the problem lasts, and
sends "back" once it is fine again. Only the Python standard library: it works even if the bot's packages broke.
"""
import json
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
STATE = HERE / "data" / "watchdog_state.json"
URL = "http://127.0.0.1:8000/heartbeat"
STUCK_SECONDS = 180
FAILS_BEFORE_ALERT = 2
REPEAT_MINUTES = 15


def read_env(path=HERE / ".env"):
    env = {}
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def check(url=URL):
    """None if the bot is fine, else what is wrong."""
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            data = json.loads(r.read().decode() or "{}")
    except Exception as e:
        return f"DOWN: the bot is not answering ({type(e).__name__})"
    age = data.get("loop_age")
    if age is not None and age > STUCK_SECONDS:
        return f"STUCK: its checks haven't run for {age / 60:.0f} min"
    return None


def open_trades(env):
    db = env.get("DB_PATH") or "data/trades.db"
    db = Path(db) if os.path.isabs(db) else HERE / db
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        rows = con.execute("SELECT symbol, side, qty, entry_price FROM trades WHERE status = 'OPEN'").fetchall()
        con.close()
    except Exception as e:
        return None, str(e)
    return rows, None


def describe_trades(env):
    rows, err = open_trades(env)
    if rows is None:
        return f"Couldn't read open trades ({err}). Check Groww → Positions."
    if not rows:
        return "No open trades."
    lines = [f"• {s} {'SHORT' if side == 'SELL' else 'LONG'} x{q}" + (f" @ ₹{p:,.2f}" if p else "")
             for s, side, q, p in rows]
    return ("OPEN TRADES (the bot can't exit them on the signal; the Groww stop-loss still works):\n"
            + "\n".join(lines) + "\nCheck Groww → Positions, and close them there if unsure.")


def send(env, text):
    token, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        print("Telegram not set up:", text)
        return False
    body = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=15).read()
        return True
    except Exception as e:
        print("Telegram failed:", e)
        return False


def load_state():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {"fails": 0, "alerted_at": None}


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state))


def run(now=None, url=URL, env=None, sender=send):
    now = now if now is not None else time.time()
    env = env if env is not None else read_env()
    state = load_state()
    problem = check(url)
    if problem is None:
        if state.get("alerted_at"):
            sender(env, "✅ Tradebot is back and working.\n" + describe_trades(env))
        save_state({"fails": 0, "alerted_at": None})
        return "ok"
    state["fails"] = state.get("fails", 0) + 1
    due = state["fails"] >= FAILS_BEFORE_ALERT and (
        not state.get("alerted_at") or now - state["alerted_at"] >= REPEAT_MINUTES * 60)
    if due:
        again = " (still)" if state.get("alerted_at") else ""
        if sender(env, f"⚠️ Tradebot is {problem}{again}.\n{describe_trades(env)}"):
            state["alerted_at"] = now
    save_state(state)
    return problem


if __name__ == "__main__":
    print(run())
