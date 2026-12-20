import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watchdog  # noqa: E402


def setup(tmp_path, monkeypatch, health, trades=()):
    monkeypatch.setattr(watchdog, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(watchdog, "check", lambda url=None: health[0])
    monkeypatch.setattr(watchdog, "server_problems", lambda: [])
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE trades (symbol, side, qty, entry_price, status)")
    con.executemany("INSERT INTO trades VALUES (?,?,?,?,?)", trades)
    con.commit()
    con.close()
    sent = []
    env = {"DB_PATH": str(db), "TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CHAT_ID": "1"}
    return env, sent, (lambda e, text: sent.append(text) or True)


def test_alerts_after_two_bad_checks_with_open_trades_then_back(tmp_path, monkeypatch):
    health = ["DOWN: the bot is not answering (URLError)"]
    env, sent, sender = setup(tmp_path, monkeypatch, health,
                              [("TONBO", "SELL", 300, 120.5, "OPEN"), ("OLD", "SELL", 1, 1, "CLOSED")])
    watchdog.run(0, env=env, sender=sender)
    assert sent == []                                  # one bad check: a normal restart, no alert
    watchdog.run(60, env=env, sender=sender)
    assert len(sent) == 1 and "DOWN" in sent[0] and "TONBO SHORT x300 @ ₹120.50" in sent[0] and "OLD" not in sent[0]
    watchdog.run(120, env=env, sender=sender)
    assert len(sent) == 1                              # no spam
    watchdog.run(60 + 15 * 60, env=env, sender=sender)
    assert len(sent) == 2 and "(still)" in sent[1]     # reminder every 15 min
    health[0] = None
    watchdog.run(2000, env=env, sender=sender)
    assert "back" in sent[2]
    watchdog.run(2060, env=env, sender=sender)
    assert len(sent) == 3


def test_quick_restart_never_alerts(tmp_path, monkeypatch):
    health = ["DOWN"]
    env, sent, sender = setup(tmp_path, monkeypatch, health)
    watchdog.run(0, env=env, sender=sender)
    health[0] = None
    watchdog.run(60, env=env, sender=sender)
    assert sent == []


def test_stuck_loop_and_down_detection(monkeypatch):
    import io
    import json

    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): pass
    monkeypatch.setattr(watchdog.urllib.request, "urlopen", lambda u, timeout: R(json.dumps({"loop_age": 400}).encode()))
    assert watchdog.check().startswith("STUCK")
    monkeypatch.setattr(watchdog.urllib.request, "urlopen", lambda u, timeout: R(json.dumps({"loop_age": 3}).encode()))
    assert watchdog.check() is None

    def boom(u, timeout):
        raise ConnectionRefusedError()
    monkeypatch.setattr(watchdog.urllib.request, "urlopen", boom)
    assert watchdog.check().startswith("DOWN")


def test_heartbeat_endpoint(monkeypatch):
    from test_engine import Bot
    b = Bot(monkeypatch)
    hb = b.client.get("/heartbeat").get_json()
    assert hb["loop_age"] is None and hb["uptime"] >= 0
    import time
    b.app.engine.last_loop = time.monotonic() - 10
    assert 9 <= b.client.get("/heartbeat").get_json()["loop_age"] <= 12


def test_server_health_warns_every_6_hours(tmp_path, monkeypatch):
    env, sent, sender = setup(tmp_path, monkeypatch, [None])
    probs = ["disk 91% full (0.8 GB free): the bot may fail to save trades"]
    monkeypatch.setattr(watchdog, "server_problems", lambda: probs)
    watchdog.run(0, env=env, sender=sender)
    assert len(sent) == 1 and "disk 91% full" in sent[0]
    watchdog.run(3600, env=env, sender=sender)
    assert len(sent) == 1
    watchdog.run(6 * 3600, env=env, sender=sender)
    assert len(sent) == 2


def test_server_problems_reads_disk_and_memory(tmp_path, monkeypatch):
    mem = tmp_path / "meminfo"
    mem.write_text("MemTotal:  1000000 kB\nMemFree: 10 kB\nMemAvailable:  50000 kB\n")
    monkeypatch.setattr(watchdog, "DISK_WARN_PCT", 0)
    out = watchdog.server_problems(str(tmp_path), str(mem))
    assert any(o.startswith("disk") for o in out) and "memory almost full (only 5% free)" in out
    mem.write_text("MemTotal:  1000000 kB\nMemAvailable:  500000 kB\n")
    monkeypatch.setattr(watchdog, "DISK_WARN_PCT", 101)
    assert watchdog.server_problems(str(tmp_path), str(mem)) == []


def test_stuck_bot_is_restarted_at_most_every_15_minutes(tmp_path, monkeypatch):
    health = ["STUCK: its checks haven't run for 4 min"]
    env, sent, sender = setup(tmp_path, monkeypatch, health, [("AAA", "SELL", 10, 100.0, "OPEN")])
    restarts = []
    r = lambda e: restarts.append(1) or True
    watchdog.run(0, env=env, sender=sender, restarter=r)
    assert restarts == []                              # one bad check: wait
    watchdog.run(60, env=env, sender=sender, restarter=r)
    assert restarts == [1] and any("restarted it automatically" in t and "AAA" in t for t in sent)
    watchdog.run(120, env=env, sender=sender, restarter=r)
    assert restarts == [1]                             # not again within 15 minutes
    watchdog.run(60 + 15 * 60, env=env, sender=sender, restarter=r)
    assert restarts == [1, 1]


def test_down_bot_is_left_to_systemd(tmp_path, monkeypatch):
    health = ["DOWN: the bot is not answering (URLError)"]
    env, sent, sender = setup(tmp_path, monkeypatch, health)
    restarts = []
    for t in (0, 60, 120):
        watchdog.run(t, env=env, sender=sender, restarter=lambda e: restarts.append(1) or True)
    assert restarts == []
