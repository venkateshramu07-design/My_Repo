"""How does Chartink order the stocks in an alert?  And does the first-listed stock do better for a short?

Read-only: it reads the saved alerts from the bot's database and Groww's price history. It sends no orders, changes
no trade and no setting, and can run while the bot is running (best after 15:30, so it doesn't share Groww's
request limit with live trading).

    .venv/bin/python alert_order_check.py                       # every logged day
    .venv/bin/python alert_order_check.py 2026-12-08            # from that day on
    .venv/bin/python alert_order_check.py 2026-12-08 2026-12-14 # those days only

Prints a short summary, saves the details to data/alert_order_check.txt, and sends both to your Telegram
(the summary as a message, the details as a file) when Telegram is set up in .env.

The test: in every alert with 2+ stocks, take each pair of stocks and ask "is the stock listed FIRST the one with
the higher value?" If Chartink sorted by that value the answer would be close to 100% (or 0% for a low-to-high sort).
Around 50% means the order has nothing to do with it.
"""
import csv
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta

CAP_RANK = {"largecap": 3, "midcap": 2, "smallcap": 1}

# (key, what it means). Higher value = "higher".
MEASURES = [
    ("fall_today", "Fallen most today"),
    ("stretch", "Fallen most vs its range"),
    ("fall_from_open", "Fallen most since open"),
    ("near_low", "Closest to day's low"),
    ("volume", "Most shares traded"),
    ("value", "Most rupees traded"),
    ("vol_surge", "Volume vs its normal"),
    ("price", "Highest share price"),
    ("cap", "Bigger company"),
    ("seen_earlier", "Seen earlier today"),
    ("in_last_alert", "In the previous alert"),
    ("name_az", "Name A-Z"),
]
OUTCOMES = [
    ("fell_30m", "Fell more in next 30 min"),
    ("fell_close", "Fell more by 15:15"),
]


def pair_tally(alerts, key):
    """[higher-first count, pairs compared] over every pair (earlier, later) in every alert."""
    hi = n = 0
    for rows in alerts:
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                a, b = rows[i].get(key), rows[j].get(key)
                if a is None or b is None or a == b:
                    continue
                n += 1
                hi += a > b
    return hi, n


def first_is_top(alerts, key):
    """[alerts where the first stock has the highest value, alerts checked, what chance alone would give]."""
    top = n = 0
    chance = 0.0
    for rows in alerts:
        vals = [r.get(key) for r in rows]
        if len(vals) < 2 or any(v is None for v in vals):
            continue
        n += 1
        chance += 1 / len(vals)
        top += vals[0] == max(vals) and vals.count(max(vals)) == 1
    return top, n, chance


def verdict(pct, n):
    if n < 20:
        return "too few"
    if pct >= 90:
        return "YES, high first"
    if pct <= 10:
        return "YES, low first"
    if pct >= 70:
        return "partly, high first"
    if pct <= 30:
        return "partly, low first"
    return "no"


def by_position(alerts, key):
    """Average of `key` for the 1st, 2nd, 3rd and 4th+ stock in the alert."""
    out = defaultdict(list)
    for rows in alerts:
        if len(rows) < 2:
            continue
        for i, r in enumerate(rows):
            if r.get(key) is not None:
                out[min(i, 3)].append(r[key])
    return {k: (sum(v) / len(v), len(v)) for k, v in sorted(out.items())}


def add_order_facts(alerts):
    """Facts that come from the alerts themselves (no Groww needed): name, seen earlier today, in the last alert."""
    seen, last = {}, {}
    for when, scan, rows in alerts:
        prev = last.get(scan, set())
        for r in rows:
            r["seen_earlier"] = 1 if r["symbol"] in seen.get(scan, set()) else 0
            r["in_last_alert"] = 1 if r["symbol"] in prev else 0
        # name: a pair is "higher first" when the earlier name comes first in A-Z
        order = sorted(r["symbol"] for r in rows)
        for r in rows:
            r["name_az"] = len(order) - order.index(r["symbol"])
        seen.setdefault(scan, set()).update(r["symbol"] for r in rows)
        last[scan] = {r["symbol"] for r in rows}


def report(alerts, days, notes):
    """The text report: (short summary for the screen, full details for the file)."""
    multi = [rows for _, _, rows in alerts if len(rows) >= 2]
    head = [f"ALERT ORDER CHECK {days[0]} to {days[-1]} ({len(days)} day{'s' if len(days) > 1 else ''})",
            f"Alerts with 2+ stocks: {len(multi)} of {len(alerts)}", ""]
    if not multi:
        return "\n".join(head + ["No alert had 2 or more stocks: nothing to compare."]), ""
    short = head + ["1) IS THE LIST SORTED BY SOMETHING?",
                    "% = first-listed stock was higher",
                    "50% = not sorted by it; ~100%/0% = sorted", "",
                    f"{'':<24}{'%':>5}{'pairs':>7}  sorted?"]
    for key, label in MEASURES:
        hi, n = pair_tally(multi, key)
        pct = hi / n * 100 if n else 0
        short.append(f"{label:<24}{pct:4.0f}%{n:>7}  {verdict(pct, n) if n else 'no data'}")
    short += ["", "2) DOES THE 1ST STOCK DO BETTER (SHORT)?",
              "% = first-listed stock fell MORE after", "50% = no edge", ""]
    for key, label in OUTCOMES:
        hi, n = pair_tally(multi, key)
        pct = hi / n * 100 if n else 0
        short.append(f"{label:<24}{pct:4.0f}%{n:>7}")
    short += ["", "Average fall by place in list", "(+ = fell = good for a short)"]
    names = {0: "1st", 1: "2nd", 2: "3rd", 3: "4th+"}
    for key, label in OUTCOMES:
        pos = by_position(multi, key)
        short.append(label.replace("Fell more ", "") + ":")
        short.append("  " + "  ".join(f"{names[k]} {v:+.2f}%" for k, (v, c) in pos.items()))

    full = ["", "FIRST STOCK HAS THE HIGHEST VALUE (vs chance)"]
    for key, label in MEASURES + OUTCOMES:
        top, n, chance = first_is_top(multi, key)
        if n:
            full.append(f"   {label:<44} {top}/{n} alerts = {top / n * 100:.0f}%  (chance alone: {chance / n * 100:.0f}%)")
    full += ["", "BY DAY (pairs where the first stock is higher)"]
    for day in days:
        rows_day = [rows for when, _, rows in alerts if when[:10] == day and len(rows) >= 2]
        if not rows_day:
            continue
        bits = []
        for key, _ in MEASURES[:8] + OUTCOMES:
            hi, n = pair_tally(rows_day, key)
            bits.append(f"{key} {hi / n * 100:.0f}%" if n else f"{key} -")
        full.append(f"   {day} ({len(rows_day)} alerts): " + ", ".join(bits))
    full += ["", "EVERY ALERT (stocks in Chartink's order; fall = % below yesterday's close at the alert)"]
    for when, scan, rows in alerts:
        if len(rows) < 2:
            continue
        full.append(f"   {when[:16]}  " + ", ".join(
            f"{r['symbol']}({'-' if r.get('fall_today') is None else format(r['fall_today'], '.1f')})" for r in rows))
    if notes:
        full += ["", "PRICE DATA NOTES"] + [f"   {n}" for n in notes[:30]]
    return "\n".join(short), "\n".join(full)


def load_alerts(db_path, start=None, end=None):
    """[(received_at, scan, [dict(symbol, trigger)])] for the short (main) scan, oldest first."""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    q = "SELECT received_at, payload FROM alerts WHERE COALESCE(book,'main') = 'main' ORDER BY id"
    out = []
    for when, payload in db.execute(q):
        day = when[:10]
        if (start and day < start) or (end and day > end):
            continue
        try:
            p = json.loads(payload)
        except (TypeError, ValueError):
            continue
        stocks = [s.strip().upper() for s in str(p.get("stocks", "")).split(",") if s.strip()]
        prices = [x.strip() for x in str(p.get("trigger_prices", "")).split(",")]
        rows, done = [], set()
        for i, s in enumerate(stocks):
            if s in done:
                continue
            done.add(s)
            try:
                trig = float(prices[i])
            except (IndexError, ValueError):
                trig = None
            rows.append(dict(symbol=s, trigger=trig))
        if rows:
            out.append((when, str(p.get("scan_name") or p.get("alert_name") or ""), rows))
    db.close()
    return out


def load_caps(path):
    try:
        with open(path) as f:
            return {r["symbol"].strip().upper(): CAP_RANK.get(r["marketcap"].strip().lower())
                    for r in csv.DictReader(f)}
    except OSError:
        return {}


def add_groww_facts(alerts, client, notes, progress=print):
    """Day change, stretch, volume, price moves afterwards: from Groww's history (one day at a time)."""
    import simulate_day as sd
    by_day = defaultdict(list)
    for a in alerts:
        by_day[a[0][:10]].append(a)
    for day, items in sorted(by_day.items()):
        prices = sd.HistoryPrices(client, day, [None])
        syms = sorted({r["symbol"] for _, _, rows in items for r in rows})
        progress(f"{day}: loading Groww prices for {len(syms)} stocks…")
        data, ranges = {}, {}
        for s in syms:
            try:
                data[s] = prices._load(s)
            except Exception as e:
                notes.append(f"{day} {s}: {type(e).__name__}: {str(e)[:100]}")
                data[s] = None
            try:
                ranges[s] = prices.daily_stats(s)
            except Exception:
                ranges[s] = None
        for when, _, rows in items:
            t = datetime.fromisoformat(when).replace(second=0, microsecond=0)
            t_naive = t.replace(tzinfo=None) if t.tzinfo else t
            for r in rows:
                d = data.get(r["symbol"])
                if not d or not d["times"]:
                    continue
                tz = d["times"][0].tzinfo
                at = t_naive.replace(tzinfo=tz)
                price = r["trigger"] or prices._price_at(d, at)
                if not price:
                    continue
                r["price"] = price
                prev = d["prev_close"] or (ranges.get(r["symbol"]) or {}).get("prev_close")
                if prev:
                    r["fall_today"] = (1 - price / prev) * 100
                    rng = (ranges.get(r["symbol"]) or {}).get("range")
                    if rng:
                        r["stretch"] = r["fall_today"] / rng
                if d["opens"]:
                    r["fall_from_open"] = (1 - price / d["opens"][0]) * 100
                bars = d.get("c5") or d["c15"]
                size = 5 if d.get("c5") else 15
                done = [c for c in bars if c[0] + timedelta(minutes=size) <= at]
                if done:
                    low = min(c[3] for c in done)
                    r["near_low"] = -(price / low - 1) * 100 if low else None
                    r["volume"] = sum(c[5] for c in done)
                    r["value"] = sum(c[5] * c[4] for c in done)
                    slot_vol = d.get("slot_vol") or {}
                    normal, k = 0.0, done[0][0].replace(minute=done[0][0].minute - done[0][0].minute % 15)
                    while k + timedelta(minutes=15) <= at:
                        normal += slot_vol.get(f"{k:%H:%M}", 0.0)
                        k += timedelta(minutes=15)
                    r["vol_surge"] = r["volume"] / normal if normal else None
                later = prices._price_at(d, at + timedelta(minutes=30))
                if later and at + timedelta(minutes=30) <= d["times"][-1]:
                    r["fell_30m"] = (1 - later / price) * 100
                close_t = at.replace(hour=15, minute=15)
                end = prices._price_at(d, close_t)
                if end and at < close_t <= d["times"][-1]:
                    r["fell_close"] = (1 - end / price) * 100
        notes.extend(f"{day}: {n}" for n in prices.notes[:5])
        sd.drop_day(day)


def send_telegram(cfg, summary, path, post=None):
    """The summary as a message and the details file as a document, to the bot's Telegram chat. True if sent."""
    if not (cfg.telegram_bot_token and cfg.telegram_chat_id):
        return False
    if post is None:
        import requests
        post = requests.post
    base = f"https://api.telegram.org/bot{cfg.telegram_bot_token}"
    try:
        for i in range(0, len(summary), 3500):   # Telegram's message limit is 4096 characters
            post(f"{base}/sendMessage", json={"chat_id": cfg.telegram_chat_id, "text": summary[i:i + 3500]},
                 timeout=15).raise_for_status()
        with open(path, "rb") as f:
            post(f"{base}/sendDocument", data={"chat_id": cfg.telegram_chat_id},
                 files={"document": ("alert_order_check.txt", f)}, timeout=30).raise_for_status()
        return True
    except Exception as e:   # never show the token: only the kind of error
        print(f"Telegram send failed: {type(e).__name__}")
        return False


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    start = argv[0] if len(argv) > 0 else None
    end = argv[1] if len(argv) > 1 else None
    for d in (start, end):
        if d:
            datetime.strptime(d, "%Y-%m-%d")
    from config import Config
    cfg = Config.from_env()
    alerts = load_alerts(cfg.db_path, start, end)
    if not alerts:
        print("No short-scan alerts logged for those days.")
        return 1
    days = sorted({a[0][:10] for a in alerts})
    print(f"{len(alerts)} alerts on {len(days)} days ({days[0]} to {days[-1]}). Read-only: no orders, no changes.")
    caps = load_caps(os.path.join(os.path.dirname(os.path.abspath(__file__)), "marketcap.csv"))
    for _, _, rows in alerts:
        for r in rows:
            r["cap"] = caps.get(r["symbol"])
    add_order_facts(alerts)
    notes = []
    from broker import GrowwBroker
    add_groww_facts(alerts, GrowwBroker(cfg).client(), notes)
    short, full = report(alerts, days, notes)
    out = os.path.join(os.path.dirname(os.path.abspath(cfg.db_path)), "alert_order_check.txt")
    with open(out, "w") as f:
        f.write(short + "\n" + full + "\n")
    print("\n" + short)
    print(f"\nFull details saved to {out}")
    if send_telegram(cfg, short, out):
        print("Sent to your Telegram: the summary and the details file.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
