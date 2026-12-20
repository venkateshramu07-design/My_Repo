"""Watchdog: a Telegram message when the trading bot is down or stuck, and again when it is back.

Runs on its own every minute (cron), separately from the bot, so it still works when the bot has crashed or hung:

    * * * * * cd ~/My_Repo/trading_bot && .venv/bin/python watchdog.py

Each run checks the bot's /heartbeat on this server:
  - no answer          -> the bot is DOWN
  - answer, but its background loop (stop-loss checks, signal exits, 15:15 square-off) hasn't run for
    STUCK_SECONDS    -> the bot is STUCK
After FAILS_BEFORE_ALERT bad checks in a row (so a normal restart never alerts) it sends a Telegram message that
lists the open trades straight from the database, repeats it every REPEAT_MINUTES while the problem lasts, and
sends "back" once it is fine again. It also warns (at most every 6 hours) when the server's disk is 85% full or
its memory is nearly used up. Only the Python standard library: it works even if the bot's packages broke.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
STATE = HERE / "data" / "watchdog_state.json"
URL = "http://127.0.0.1:8000/heartbeat"
STUCK_SECONDS = 180
STARTUP_GRACE_SECONDS = 120   # a bot that just started has this long to run its first check
FAILS_BEFORE_ALERT = 2
REPEAT_MINUTES = 15
RESTART_EVERY_MINUTES = 15   # a STUCK bot (its checks stopped, so no exits / loss limit) is restarted, at most this often
SERVICE = "tradebot"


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
    up = data.get("uptime")
    if age is None and (up is None or up > STARTUP_GRACE_SECONDS):
        return "STUCK: its checks never started"   # answering, but no stop-loss / exit / loss-limit checks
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


DISK_WARN_PCT = 85
MEMORY_WARN_PCT = 10        # warn when less than this % of memory is available
SERVER_REPEAT_HOURS = 6


def server_problems(root="/", meminfo="/proc/meminfo"):
    """Disk nearly full or memory nearly used up on this server: a list of messages."""
    out = []
    try:
        du = shutil.disk_usage(root)
        used = du.used * 100 / du.total
        if used >= DISK_WARN_PCT:
            out.append(f"disk {used:.0f}% full ({du.free / 2**30:.1f} GB free): the bot may fail to save trades")
    except OSError:
        pass
    try:
        info = {}
        for line in Path(meminfo).read_text().splitlines():
            k, v = line.split(":", 1)
            info[k] = int(v.split()[0])
        avail = info["MemAvailable"] * 100 / info["MemTotal"]
        if avail < MEMORY_WARN_PCT:
            out.append(f"memory almost full (only {avail:.0f}% free)")
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        pass
    return out


def check_server(state, env, now, sender, problems=None):
    problems = server_problems() if problems is None else problems
    last = state.get("server_alerted_at")
    if problems and (last is None or now - last >= SERVER_REPEAT_HOURS * 3600):
        if sender(env, "WARNING: server health: " + "; ".join(problems) + "."):
            state["server_alerted_at"] = now
    elif not problems:
        state["server_alerted_at"] = None


def load_state():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {"fails": 0, "alerted_at": None}


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state))


def restart(env):
    """Restart the bot's service (the cron job runs as root). The bot saves open trades, pending exits and the day's
    limits in its database, so it carries on where it stopped. True when systemctl accepted it."""
    try:
        return subprocess.run(["systemctl", "restart", env.get("TRADEBOT_SERVICE") or SERVICE],
                              timeout=60, capture_output=True).returncode == 0
    except Exception as e:
        print("Restart failed:", e)
        return False


def run(now=None, url=URL, env=None, sender=send, restarter=restart):
    now = now if now is not None else time.time()
    env = env if env is not None else read_env()
    state = load_state()
    check_server(state, env, now, sender)
    problem = check(url)
    if problem is None:
        if state.get("alerted_at"):
            sender(env, "✅ Tradebot is back and working.\n" + describe_trades(env))
        state.update(fails=0, alerted_at=None)
        save_state(state)
        return "ok"
    state["fails"] = state.get("fails", 0) + 1
    if problem.startswith("STUCK") and state["fails"] >= FAILS_BEFORE_ALERT and (
            not state.get("restarted_at") or now - state["restarted_at"] >= RESTART_EVERY_MINUTES * 60):
        state["restarted_at"] = now
        ok = restarter(env)
        sender(env, "🔁 Tradebot was STUCK (its stop-loss / exit checks had stopped): "
               + ("restarted it automatically." if ok else "automatic restart FAILED, restart it by hand.")
               + "\n" + describe_trades(env))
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
