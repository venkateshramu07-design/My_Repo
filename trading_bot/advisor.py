"""Automatic suggestions for a Simulator run: which rule changes would have done better, and how sure we can be.

Every signal of the run was already traded on its own (the "every signal" replay), each with the same entry and
exit rules. A change to WHICH signals are taken (trade windows, how many open at once, stop after losses, trades a
day, one side only) doesn't change how each trade ends, so it can be tested by picking again from those trades.
Changes to how trades ENTER or EXIT (alerts in a row, stop-loss, timeout) need a full Simulator run and aren't tried.

A change is only suggested when it would have made clearly more money even without its single best day; it is
"strong" when it is also better in both halves of the period and still clearly better without that day."""
from collections import defaultdict
from datetime import datetime, time, timedelta

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _t(s):
    h, m = map(int, s.split(":"))
    return time(h, m)


def _shift(t, minutes):
    d = datetime(2000, 1, 1, t.hour, t.minute) + timedelta(minutes=minutes)
    return d.time()


def rules_of(cfg, books):
    """The selection rules of the run, as plain values the replay below understands."""
    r = dict(total_open=getattr(cfg, "total_max_open", 0) or 0,
             total_day=getattr(cfg, "total_max_per_day", 0) or 0,
             stop=bool(getattr(cfg, "total_stop_after_loss", False)),
             losses=getattr(cfg, "total_losses_allowed", 1) or 1,
             initial=getattr(cfg, "total_initial_trades", 0) or 0,
             loss_limit=getattr(cfg, "daily_loss_limit", 0) or 0,
             no_reentry=bool(getattr(cfg, "no_reentry_after_loss", False)),
             stretch=dict(main=getattr(cfg, "short_max_stretch", 0) or 0, p2=getattr(cfg, "short_max_stretch", 0) or 0,
                         long=getattr(cfg, "long_max_stretch", 0) or 0),
             calm=getattr(cfg, "short_min_nifty_range", 0) or 0,
             run5=getattr(cfg, "long_max_run_5d", 0) or 0,
             red=bool(getattr(cfg, "long_skip_red_candle", False)),
             sides={})
    for name, b in books.items():
        r["sides"][name] = dict(start=b.start or cfg.entry_start, end=b.end or cfg.entry_end, open=b.max_open,
                                day=b.max_per_day, stop=bool(getattr(b, "stop_after_loss", False)),
                                initial=getattr(b, "initial", 1), on=True)
    return r


def replay(opps, rules):
    """Pick trades from every signal of the run the way the bot's rules would: [opportunity]."""
    by_day = defaultdict(list)
    for o in opps:
        if o.get("net") is not None and o.get("entry_at") and o.get("exit_at"):
            by_day[o["day"]].append(o)
    picked = []
    for day in sorted(by_day):
        rows = sorted(by_day[day], key=lambda o: (o["entry_at"], o["book"] != "main", o.get("id", 0)))
        open_, taken, lost, booked, lost_syms = [], defaultdict(int), defaultdict(int), [0.0], set()
        for o in rows:
            side = rules["sides"].get(o["book"])
            if not side or not side["on"]:
                continue
            t = _t(o["entry_time"])
            if not (side["start"] <= t < side["end"]):
                continue
            for x in [x for x in open_ if x["exit_at"] <= o["entry_at"]]:
                open_.remove(x)
                booked[0] += x["net"]
                if (x.get("gross") if x.get("gross") is not None else x["net"]) <= 0:
                    lost_syms.add(x["symbol"])
                    lost[x["book"]] += 1
                    lost["all"] += 1
            if rules.get("loss_limit") and booked[0] <= -rules["loss_limit"]:
                continue    # daily loss limit hit (open trades it would close early are not re-priced here)
            if rules.get("no_reentry") and o["symbol"] in lost_syms:
                continue
            most = (rules.get("stretch") or {}).get(o["book"], 0)
            if most and o.get("stretch") is not None and o["stretch"] > most:
                continue
            run = rules.get("run5", 0)
            if run and o.get("side") == "BUY" and o.get("run5") is not None and o["run5"] >= run:
                continue    # long in a stock that already ran up in the last 5 days
            if rules.get("red") and o.get("side") == "BUY" and o.get("signal_candle") is not None and o["signal_candle"] < 0:
                continue    # long on a red signal candle
            calm = rules.get("calm", 0)
            if calm and o.get("side") == "SELL" and o.get("nifty_range") is not None and o["nifty_range"] < calm:
                continue    # calm market: no shorts that day
            if any(x["symbol"] == o["symbol"] for x in open_):
                continue
            mine = [x for x in open_ if x["book"] == o["book"]]
            if len(mine) >= side["open"] or taken[o["book"]] >= side["day"]:
                continue
            if side["stop"] and (lost[o["book"]] or (taken[o["book"]] >= side["initial"] and mine)):
                continue
            if rules["total_open"] and len(open_) >= rules["total_open"]:
                continue
            if rules["total_day"] and taken["all"] >= rules["total_day"]:
                continue
            if rules["stop"] and (lost["all"] >= rules["losses"]
                                  or (rules["initial"] and taken["all"] >= rules["initial"] and open_)):
                continue
            open_.append(o)
            picked.append(o)
            taken[o["book"]] += 1
            taken["all"] += 1
    return picked


def stats(rows, days):
    """Totals of picked trades, with each half of the period on its own."""
    net = sum(o["net"] for o in rows)
    wins = sum(1 for o in rows if o["net"] > 0)
    per_day = defaultdict(float)
    for o in rows:
        per_day[o["day"]] += o["net"]
    mid = days[len(days) // 2] if days else ""
    cum = peak = dd = 0.0
    for d in days:
        cum += per_day.get(d, 0.0)
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    return dict(net=round(net), trades=len(rows), win_rate=round(wins / len(rows) * 100) if rows else None,
                worst_day=round(min(per_day.values())) if per_day else 0, drawdown=round(dd),
                first_half=round(sum(v for d, v in per_day.items() if d < mid)),
                second_half=round(sum(v for d, v in per_day.items() if d >= mid)))


def per_day(rows):
    out = defaultdict(float)
    for o in rows:
        out[o["day"]] += o["net"]
    return out


def _one_day(new, old):
    """(day, rupees): the single day that added the most to a change's gain over your rules."""
    gains = {d: new.get(d, 0.0) - old.get(d, 0.0) for d in set(new) | set(old)}
    if not gains:
        return None, 0
    d = max(gains, key=gains.get)
    return d, round(max(0.0, gains[d]))


def _hm(t):
    return f"{t:%H:%M}"


def _variants(rules):
    """(title, what changes, settings to write, rules) for each change worth trying."""
    import copy
    out = []

    def v(title, change, settings, fn):
        r = copy.deepcopy(rules)
        fn(r)
        out.append((title, change, settings, r, fn))

    sides = rules["sides"]
    word = {"main": "short", "long": "long"}
    for name, s in sides.items():
        if name not in word:   # scan 2 follows the short side's rules
            continue
        start_key, end_key = ("ENTRY_START", "ENTRY_END") if name == "main" else ("LONG_ENTRY_START", "LONG_ENTRY_END")
        keep_long = {}
        if name == "main" and "long" in sides:   # the long window follows ENTRY_* unless set: pin it
            keep_long = {"LONG_ENTRY_START": _hm(sides["long"]["start"]), "LONG_ENTRY_END": _hm(sides["long"]["end"])}
        for m in (-30, 30, -60, 60, 90):
            end = _shift(s["end"], m)
            if not (time(10, 0) < end <= time(15, 0)) or end <= s["start"]:
                continue
            v(f"{word[name].capitalize()} trades until {_hm(end)}",
              f"{word[name]} window ends at {_hm(end)} instead of {_hm(s['end'])}",
              {end_key: _hm(end), **keep_long},
              lambda r, n=name, e=end: r["sides"][n].update(end=e))
        for m in (-15, 15, -30, 30, 60):
            st = _shift(s["start"], m)
            if not (time(9, 15) <= st < s["end"]):
                continue
            v(f"{word[name].capitalize()} trades from {_hm(st)}",
              f"{word[name]} window starts at {_hm(st)} instead of {_hm(s['start'])}",
              {start_key: _hm(st), **keep_long},
              lambda r, n=name, st=st: r["sides"][n].update(start=st))
    for name in sides:
        now_s = (rules.get("stretch") or {}).get(name, 0)
        env = "SHORT_MAX_STRETCH" if name == "main" else "LONG_MAX_STRETCH"
        for c in (0, 0.5, 0.6, 0.8, 1.0):
            if c == now_s:
                continue
            v(f"{word[name].capitalize()}: no stretch limit" if not c else f"{word[name].capitalize()}: skip stretch above {c:g}x",
              f"{word[name]}s: take them however far the stock already moved today" if not c else
              f"{word[name]}s: skip a stock that already moved more than {c:g}x its normal daily range today"
              + (f" (now {now_s:g}x)" if now_s else " (now no limit)"),
              {env: f"{c:g}"}, lambda r, n=name, c=c: r.setdefault("stretch", {}).update({n: c}))
    if sides:
        now_c = rules.get("calm", 0)
        for c in (0, 0.8, 0.9, 1.0):
            if c == now_c:
                continue
            v("Shorts on calm days too" if not c else f"No shorts when Nifty's range is under {c:g}%",
              "short on every day, calm or not" if not c else
              f"no shorts on days when Nifty's average daily range of the last 10 days is under {c:g}%"
              + (f" (now {now_c:g}%)" if now_c else " (now shorts every day)"),
              {"SHORT_MIN_NIFTY_RANGE": f"{c:g}"}, lambda r, c=c: r.update(calm=c))
    if "long" in sides:
        now_r = rules.get("run5", 0)
        for c in (0, 8, 10, 12):
            if c == now_r:
                continue
            v("Longs: no 5-day run limit" if not c else f"Longs: skip stocks up {c:g}%+ in 5 days",
              "longs: take them however much the stock rose in the last 5 days" if not c else
              f"longs: skip a stock that already rose {c:g}% or more over the last 5 trading days"
              + (f" (now {now_r:g}%)" if now_r else " (now no limit)"),
              {"LONG_MAX_RUN_5D": f"{c:g}"}, lambda r, c=c: r.update(run5=c))
    if "long" in sides:
        red = rules.get("red", False)
        v("Longs: also on a red signal candle" if red else "Longs: skip a red signal candle",
          "longs: enter whatever the signal candle did" if red else
          "longs: skip a stock whose 15-minute signal candle closed below its open",
          {"LONG_SKIP_RED_CANDLE": "false" if red else "true"}, lambda r, f=red: r.update(red=not f))
    flag = rules.get("no_reentry", False)
    v("Allow a second trade in a stock that lost" if flag else "No second trade in a stock that lost today",
      "allow trading a stock again after it lost today" if flag else "skip a stock for the rest of the day once its trade lost",
      {"NO_REENTRY_AFTER_LOSS": "false" if flag else "true"}, lambda r, f=flag: r.update(no_reentry=not f))
    if rules["total_open"]:
        for n in (rules["total_open"] - 1, rules["total_open"] + 1, rules["total_open"] + 2):
            if n >= 1:
                v(f"Max {n} trades open at a time", f"{n} open at once (long + short) instead of {rules['total_open']}",
                  {"TOTAL_MAX_OPEN": str(n)}, lambda r, n=n: r.update(total_open=n))
    if rules["stop"]:
        for n in (rules["losses"] - 1, rules["losses"] + 1, rules["losses"] + 2):
            if n >= 1:
                v(f"Stop after {n} losing trade{'s' if n > 1 else ''}",
                  f"stop for the day after {n} loss{'es' if n > 1 else ''} instead of {rules['losses']}",
                  {"TOTAL_LOSSES_ALLOWED": str(n)}, lambda r, n=n: r.update(losses=n))
        v("Don't stop after losses", "keep trading after losing trades",
          {"TOTAL_STOP_AFTER_LOSS": "false"}, lambda r: r.update(stop=False))
    else:
        for n in (1, 2):
            v(f"Stop after {n} losing trade{'s' if n > 1 else ''}", f"stop for the day after {n} loss{'es' if n > 1 else ''}",
              {"TOTAL_STOP_AFTER_LOSS": "true", "TOTAL_LOSSES_ALLOWED": str(n), "TOTAL_INITIAL_TRADES": "0"},
              lambda r, n=n: r.update(stop=True, losses=n, initial=0))
    for n in (2, 3, 4, 5):
        if not rules["total_day"] or n < rules["total_day"]:
            v(f"Max {n} trades a day", f"at most {n} trades a day (long + short)",
              {"TOTAL_MAX_PER_DAY": str(n)}, lambda r, n=n: r.update(total_day=n))
    if rules["total_day"]:
        v("No daily trade count", "no limit on trades a day", {"TOTAL_MAX_PER_DAY": "0"}, lambda r: r.update(total_day=0))
    if "long" in sides and "main" in sides:
        v("Shorts only", "trade only the short scan", {"LONG_ENABLED": "false"},
          lambda r: r["sides"]["long"].update(on=False))
    return out


def entry_exit_variants(cfg, books):
    """Changes to how trades enter and exit. These change how each trade ends, so each needs a full replay of the
    day (the Simulator runs them with the prices it already loaded): [dict(key, title, change, settings, over)]."""
    out = []

    def v(key, title, change, settings, **over):
        out.append(dict(key=key, title=title, change=change, settings=settings, over=over))

    word = {"main": "short", "long": "long"}
    for name, b in books.items():
        if name not in word:
            continue
        field, env = ("confirm_alerts", "CONFIRM_ALERTS") if name == "main" else ("long_confirm_alerts", "LONG_CONFIRM_ALERTS")
        for n in (1, 2, 3):
            if n != b.confirm:
                v(f"{field}={n}", f"{word[name].capitalize()}: enter after {n} alert{'s' if n > 1 else ''} in a row",
                  f"{word[name]}s enter after {n} alert{'s' if n > 1 else ''} in a row instead of {b.confirm}",
                  {env: str(n)}, **{field: n})
    sl = cfg.stop_loss_pct
    for p in (1, 1.5, 2, 2.5, 3):
        if p != sl:
            v(f"sl={p}", f"Stop-loss {p:g}%", f"stop-loss at {p:g}% instead of {sl:g}%", {"STOP_LOSS_PCT": f"{p:g}"},
              stop_loss_pct=p)
    every = cfg.alert_interval_minutes
    timeout = cfg.signal_timeout_minutes
    for t, title, change in ((every * 2 + 1, f"Wait {every * 2 + 1:g} min for a missing alert",
                              f"close a trade after {every * 2 + 1:g} min without an alert instead of {timeout:g}"),
                             (0, "No 'missing alert' timeout",
                              "don't close a trade just because no alert came (it still closes when an alert leaves the stock out)")):
        if t != timeout:
            v(f"timeout={t:g}", title, change, {"SIGNAL_TIMEOUT_MINUTES": f"{t:g}" if t else "off"}, signal_timeout_minutes=t)
    now_be = getattr(cfg, "breakeven_after_pct", 0) or 0
    for p in (0, 0.75, 1, 1.5):
        if p != now_be:
            v(f"be={p:g}", "No break-even stop" if not p else f"Break-even stop after +{p:g}%",
              "keep the stop-loss where it is" if not p else
              f"once a trade is {p:g}% in profit, move its stop-loss to entry (+{getattr(cfg, 'breakeven_lock_pct', 0.05):g}%)"
              + (f" (now after +{now_be:g}%)" if now_be else " (now off)"),
              {"BREAKEVEN_AFTER_PCT": f"{p:g}"}, breakeven_after_pct=p)
    now_tg = getattr(cfg, "profit_target_pct", 0) or 0
    on_sig = getattr(cfg, "exit_on_signal", True)
    for tg, sl in ((0.5, 1.0), (0.75, 2.0), (1.0, 3.0)):
        if (tg, sl) != (now_tg, cfg.stop_loss_pct) or on_sig:
            v(f"target={tg:g}/{sl:g}", f"Profit target {tg:g}%, stop {sl:g}%",
              f"close at +{tg:g}% or -{sl:g}% (or the square-off), not when the stock leaves the alert",
              {"PROFIT_TARGET_PCT": f"{tg:g}", "STOP_LOSS_PCT": f"{sl:g}", "EXIT_ON_SIGNAL": "false"},
              profit_target_pct=tg, stop_loss_pct=sl, exit_on_signal=False)
    if now_tg or not on_sig:
        v("target=0", "Exit on signal (no profit target)", "close when the stock leaves the alert, no profit target",
          {"PROFIT_TARGET_PCT": "0", "EXIT_ON_SIGNAL": "true"}, profit_target_pct=0, exit_on_signal=True)
    now_dt = getattr(cfg, "day_profit_target", 0) or 0
    for amt in (0, 500, 1000, 2000):
        if amt != now_dt:
            v(f"daytarget={amt}", "No day profit target" if not amt else f"Day profit target ₹{amt:,}",
              "keep trading after a good start" if not amt else
              f"once today is ₹{amt:,} up (booked + open), close everything and stop for the day",
              {"DAY_PROFIT_TARGET": str(amt)}, day_profit_target=amt)
    now_missed = getattr(cfg, "exit_after_missed", 1)
    for n in (1, 2, 3):
        if n != now_missed:
            v(f"missed={n}", f"Exit after {n} missed alert{'s' if n > 1 else ''}",
              f"close a trade once its stock is missing from {n} alert{'s' if n > 1 else ''} in a row instead of {now_missed}",
              {"EXIT_AFTER_MISSED_ALERTS": str(n)}, exit_after_missed=n)
    v(f"fresh={not cfg.fresh_signal_only}",
      "Also enter stocks already in the earlier alert" if cfg.fresh_signal_only else "Only fresh signals",
      "enter a stock even if it was already in the alert before" if cfg.fresh_signal_only
      else "enter only stocks that weren't in the alert before",
      {"FRESH_SIGNAL_ONLY": "false" if cfg.fresh_signal_only else "true"}, fresh_signal_only=not cfg.fresh_signal_only)
    for t in (time(14, 30), time(15, 0)):
        if t < cfg.square_off_time:
            v(f"squareoff={t:%H:%M}", f"Close everything at {t:%H:%M}",
              f"close all trades at {t:%H:%M} instead of {cfg.square_off_time:%H:%M}", {"SQUARE_OFF_TIME": f"{t:%H:%M}"},
              square_off_time=t)
    return out


def _test_stats(per_day, days):
    """stats() from a full replay's per-day totals: {day: dict(net, count, wins)}."""
    rows = []
    for d, x in per_day.items():
        rows += [dict(day=d, net=x["net"] / x["count"]) for _ in range(x["count"])] if x["count"] else []
    s = stats(rows, days)
    s["trades"] = sum(x["count"] for x in per_day.values())
    wins = sum(x["wins"] for x in per_day.values())
    s["win_rate"] = round(wins / s["trades"] * 100) if s["trades"] else None
    return s


def _bucket_table(rows, key, order=None):
    g = defaultdict(list)
    for o in rows:
        k = key(o)
        if k is not None:
            g[k].append(o)
    keys = order if order else sorted(g)
    out = []
    for k in keys:
        v = g.get(k)
        if not v:
            continue
        net = sum(o["net"] for o in v)
        out.append(dict(label=k, count=len(v), win_rate=round(sum(o["net"] > 0 for o in v) / len(v) * 100),
                        net=round(net), avg=round(net / len(v))))
    return out


def _held(o):
    m = o.get("held_min") or 0
    return "up to 30 min" if m <= 31 else "30 min – 1 hour" if m <= 61 else "1 – 2 hours" if m <= 121 else "over 2 hours"


def note(rows, what):
    """Best and worst group of a breakdown, in words."""
    big = [r for r in rows if r["count"] >= 5]
    if len(big) < 2:
        return ""
    best, worst = max(big, key=lambda r: r["avg"]), min(big, key=lambda r: r["avg"])
    if best["avg"] - worst["avg"] < 100:
        return f"No big difference by {what}."
    return (f"Best: {best['label']} ({best['win_rate']}% won, ₹{best['avg']:+,} a trade). "
            f"Worst: {worst['label']} ({worst['win_rate']}% won, ₹{worst['avg']:+,} a trade).")


def _perspectives(taken, everything):
    """Your trades (and every signal) broken down several ways, each with a plain-language note."""

    seq, n = {}, defaultdict(int)
    for o in sorted(taken, key=lambda o: (o["day"], o["entry_at"])):
        n[o["day"]] += 1
        seq[id(o)] = f"trade #{n[o['day']]}" if n[o["day"]] < 4 else "trade #4 or later"
    side = lambda o: "long" if o["book"] == "long" else "short"
    hour = lambda o: f"{o['entry_time'][:2]}:00 – {int(o['entry_time'][:2]) + 1:02d}:00"
    day = lambda o: WEEKDAYS[datetime.strptime(o["day"], "%Y-%m-%d").weekday()]
    out = []
    for title, rows, key, order, what in (
            ("Long vs short (your trades)", taken, side, ["short", "long"], "side"),
            ("Time of entry (every signal)", everything, hour, None, "entry time"),
            ("How long the trade lasted (your trades)", taken, _held,
             ["up to 30 min", "30 min – 1 hour", "1 – 2 hours", "over 2 hours"], "how long a trade lasted"),
            ("How the trade ended (your trades)", taken, lambda o: o.get("exit_reason") or "?", None, "exit"),
            ("Day of the week (your trades)", taken, day, WEEKDAYS[:5], "weekday"),
            ("Order in the day (your trades)", taken, lambda o: seq.get(id(o)), None, "order in the day")):
        t = _bucket_table(rows, key, order)
        if t:
            n = note(t, what)
            if what == "how long a trade lasted" and n:
                n += (" You can't know this when you enter, but it shows where the money comes from: a few trades"
                      " that run for hours. Exits that close trades early cut those winners.")
            out.append(dict(title=title, rows=t, note=n))
    return out


def _price_band(o):
    p = o.get("entry_price") or 0
    return ("under ₹100" if p < 100 else "₹100 – 500" if p < 500 else "₹500 – 2,000" if p < 2000 else "over ₹2,000")


def _repeat(taken):
    """For each trade: first time that stock today, or again after it won / lost earlier the same day."""
    out, last = {}, {}
    for o in sorted(taken, key=lambda o: (o["day"], o["entry_at"])):
        k = (o["day"], o["symbol"])
        out[id(o)] = ("first time that day" if k not in last else
                      "again, after it lost" if last[k] <= 0 else "again, after it won")
        last[k] = o["net"]
    return out


def _stretch_band(o):
    s = o.get("stretch")
    if s is None:
        return None
    return "under 0.3x" if s < 0.3 else "0.3x – 0.6x" if s < 0.6 else "0.6x – 1x" if s < 1 else "over 1x"


def _run5_band(o):
    r = o.get("run5")
    if r is None:
        return None
    return "down over 5 days" if r < 0 else "up 0–5%" if r < 5 else "up 5–10%" if r < 10 else "up 10%+"


def _nifty_open_band(o):
    r = o.get("nifty_open")
    if r is None:
        return None
    return "Nifty falling (-0.2% or more)" if r <= -0.2 else "Nifty rising (0.2% or more)" if r >= 0.2 else "Nifty flat"


def _calm_band(o):
    r = o.get("nifty_range")
    if r is None:
        return None
    return "under 0.8%" if r < 0.8 else "0.8% – 1%" if r < 1 else "1% – 1.2%" if r < 1.2 else "over 1.2%"


def _more_angles(taken, everything=None):
    """Extra breakdowns: stretch, re-entries, stock price, most-traded stocks."""
    rep = _repeat(taken)
    out = []
    for side, word in (("SELL", "shorts"), ("BUY", "longs")):
        t = _bucket_table([o for o in everything or [] if o.get("side") == side], _stretch_band,
                          ["under 0.3x", "0.3x – 0.6x", "0.6x – 1x", "over 1x"])
        if t:
            out.append(dict(title=f"Stretch at entry, {word} (every signal)", rows=t,
                            note=(note(t, "stretch") + " Stretch = how far the stock already moved your way today, in "
                                  "normal daily ranges. If the high rows lose, a stretch limit can skip them.").strip()))
    t = _bucket_table([o for o in everything or [] if o.get("side") == "BUY"], _run5_band,
                      ["down over 5 days", "up 0–5%", "up 5–10%", "up 10%+"])
    if t:
        out.append(dict(title="Stock's last 5 days, longs (every signal)", rows=t,
                        note=(note(t, "5-day run") + " Longs in stocks that already ran up 10%+ in 5 days tend to fail. "
                              "LONG_MAX_RUN_5D skips them.").strip()))
    t = _bucket_table([o for o in everything or [] if o.get("side") == "BUY"], _nifty_open_band,
                      ["Nifty falling (-0.2% or more)", "Nifty flat", "Nifty rising (0.2% or more)"])
    if t:
        out.append(dict(title="Nifty since the open at entry, longs (every signal)", rows=t,
                        note=(note(t, "Nifty move") + " Recorded to test a long rule: go long only while Nifty is "
                              "rising since the open. Not used to decide yet.").strip()))
    t = _bucket_table([o for o in everything or [] if o.get("side") == "SELL"], _calm_band,
                      ["under 0.8%", "0.8% – 1%", "1% – 1.2%", "over 1.2%"])
    if t:
        out.append(dict(title="Nifty's 10-day daily range, shorts (every signal)", rows=t,
                        note=(note(t, "market range") + " A low range = a calm market where stocks barely move. If "
                              "the low rows lose, the calm-market gate can switch shorts off on those days.").strip()))
    for title, key, order, what in (
            ("Same stock again the same day (your trades)", lambda o: rep.get(id(o)),
             ["first time that day", "again, after it won", "again, after it lost"], "re-entry"),
            ("Stock price (your trades)", _price_band, ["under ₹100", "₹100 – 500", "₹500 – 2,000", "over ₹2,000"],
             "stock price")):
        t = _bucket_table(taken, key, order)
        if t:
            out.append(dict(title=title, rows=t, note=note(t, what)))
    by = defaultdict(list)
    for o in taken:
        by[o["symbol"]].append(o)
    top = sorted(by.items(), key=lambda kv: (-len(kv[1]), sum(o["net"] for o in kv[1])))[:8]
    if top and len(top[0][1]) >= 3:
        rows = [dict(label=k, count=len(v), win_rate=round(sum(o["net"] > 0 for o in v) / len(v) * 100),
                     net=round(sum(o["net"] for o in v)), avg=round(sum(o["net"] for o in v) / len(v))) for k, v in top]
        out.append(dict(title="Stocks you traded most (your trades)", rows=rows,
                        note=note(rows, "stock") if len(top[0][1]) >= 5 else
                        "No stock was traded often enough to judge it on its own."))
    return out


def _ideas(cfg, taken, opps, need, exit_tests):
    """Patterns in the trades that the tested settings can't fix (or that point to one worth testing).
    Each: dict(title, saw, idea, kind="setting"|"new", settings, lost, trades). `lost` is what those trades made:
    a rough upper bound of what the idea could save, ignoring knock-on effects."""
    out = []
    every = cfg.alert_interval_minutes or 15
    floor = -max(300, need / 2)

    def add(title, saw, idea, rows, kind="new", settings=None):
        net = round(sum(o["net"] for o in rows))
        days = len({o["day"] for o in rows})
        if len(rows) >= 6 and days >= 3 and net <= floor:
            out.append(dict(title=title, saw=saw, idea=idea, kind=kind, settings=settings or {}, lost=net,
                            label="Those trades made",
                            trades=len(rows), days=days))

    # 1) trades that ended almost at once
    quick = [o for o in taken if (o.get("held_min") or 0) <= 2 * every]
    if quick:
        won = round(sum(o["net"] > 0 for o in quick) / len(quick) * 100)
        missed_now = getattr(cfg, "exit_after_missed", 1)
        test = next((x for x in exit_tests or [] if x.get("settings", {}).get("EXIT_AFTER_MISSED_ALERTS")), None)
        tested_worse = test is not None and test["delta"] < need
        if won <= 35:
            if missed_now == 1 and not tested_worse:
                add("Trades that end within two alerts lose",
                    f"{len(quick)} trades closed within {2 * every:g} min of entry; only {won}% of them won.",
                    "Hold through one missing alert: set EXIT_AFTER_MISSED_ALERTS=2 (tested above"
                    + (f": {'+' if test and test['delta'] >= 0 else ''}₹{test['delta']:,} vs yours" if test else "") + ").",
                    quick, kind="setting", settings={"EXIT_AFTER_MISSED_ALERTS": "2"})
            else:
                add("Trades that end quickly lose" + (" (and holding through a missed alert didn't fix it)" if tested_worse else ""),
                    f"{len(quick)} trades closed within {2 * every:g} min of entry; only {won}% of them won.",
                    f"A minimum holding time (e.g. {3 * every:g} min, the stop-loss still applies) could keep these"
                    " trades open long enough to work.", quick)
    # 2) charges
    gross = sum(o.get("gross") or 0 for o in taken)
    charges = sum(o.get("charges") or 0 for o in taken)
    if taken and gross > 0 and charges >= 0.5 * gross and charges >= 1000:
        out.append(dict(title="Charges eat most of the profit", kind="new", settings={}, trades=len(taken), label="Charges paid",
                        days=len({o["day"] for o in taken}), lost=-round(charges),
                        saw=f"Before charges your trades made ₹{gross:,.0f}; charges took ₹{charges:,.0f} "
                            f"({charges / gross * 100:.0f}%), about ₹{charges / len(taken):,.0f} a trade.",
                        idea="Fewer, longer trades keep more: e.g. slower alerts (15-min instead of 5-min), "
                             "or a rule to skip a signal when the expected move is small."))
    # 3) a weekday that loses
    wd = defaultdict(list)
    for o in taken:
        wd[WEEKDAYS[datetime.strptime(o["day"], "%Y-%m-%d").weekday()]].append(o)
    for d, rows in wd.items():
        net = sum(o["net"] for o in rows)
        rest = sum(o["net"] for o in taken) - net
        bad_days = sum(1 for x in {o["day"] for o in rows} if sum(o["net"] for o in rows if o["day"] == x) < 0)
        if net < 0 < rest and bad_days * 2 >= len({o["day"] for o in rows}):
            add(f"{d}days lose", f"{len(rows)} trades on {d}days made ₹{net:,.0f}; the other days made ₹{rest:,.0f}.",
                f"A setting to skip {d}days. Check on a longer run first: one weekday can be bad by chance.", rows)
    # 4) an hour in the middle of the window that loses (the window edges are already tested)
    hours = defaultdict(list)
    for o in taken:
        hours[o["entry_time"][:2]].append(o)
    last = (datetime(2000, 1, 1, cfg.entry_end.hour, cfg.entry_end.minute) - timedelta(minutes=1)).strftime("%H")
    for h in sorted(h for h in hours if f"{cfg.entry_start:%H}" < h < last):
        rows = hours[h]
        add(f"Entries between {h}:00 and {int(h) + 1:02d}:00 lose",
            f"{len(rows)} trades entered in that hour made ₹{sum(o['net'] for o in rows):,.0f}.",
            f"A break in the trade window (no new entries {h}:00 – {int(h) + 1:02d}:00).", rows)
    # 5) the same stock again after it lost the same day
    rep = _repeat(taken)
    again = [o for o in taken if rep.get(id(o)) == "again, after it lost"]
    if not getattr(cfg, "no_reentry_after_loss", False):
        add("Re-entering a stock that already lost today",
            f"{len(again)} trades re-entered a stock that had closed at a loss earlier the same day.",
            "Set NO_REENTRY_AFTER_LOSS=true (tested above as 'No second trade in a stock that lost today').", again,
            kind="setting", settings={"NO_REENTRY_AFTER_LOSS": "true"})
    # 6) stocks that keep losing
    by = defaultdict(list)
    for o in taken:
        by[o["symbol"]].append(o)
    bad = sorted(((k, v) for k, v in by.items() if len(v) >= 4 and sum(x["net"] > 0 for x in v) <= len(v) // 4),
                 key=lambda kv: sum(o["net"] for o in kv[1]))[:3]
    rows = [o for _, v in bad for o in v]
    if bad:
        add("A few stocks keep losing",
            "; ".join(f"{k}: {len(v)} trades, {sum(x['net'] > 0 for x in v)} won, ₹{sum(x['net'] for x in v):,.0f}"
                      for k, v in bad) + ".",
            "A list of stocks to skip. Careful: this is hindsight, so test it on a later period before trusting it.",
            rows)
    out.sort(key=lambda x: x["lost"])
    return out[:5]


def _risk(s, base):
    """A warning when a change makes the bad stretches clearly worse, even if it makes more overall."""
    worse = []
    if s["drawdown"] < base["drawdown"] * 1.2 - 300:
        worse.append(f"biggest fall from a high ₹{s['drawdown']:,} (now ₹{base['drawdown']:,})")
    if s["worst_day"] < base["worst_day"] * 1.2 - 300:
        worse.append(f"worst day ₹{s['worst_day']:,} (now ₹{base['worst_day']:,})")
    return ("More risk: " + " and ".join(worse) + ".") if worse else ""


def advise(cfg, books, opps, tests=None):
    """Suggestions and breakdowns for one Simulator result (see the module doc). tests: the Simulator's full
    replays of entry_exit_variants(), {key: {day: dict(net, count, wins)}} with "base" for your rules."""
    opps = [o for o in opps if o.get("net") is not None]
    days = sorted({o["day"] for o in opps})
    taken = [o for o in opps if o.get("taken")]
    if len(days) < 5 or len(opps) < 20:
        return dict(ready=False, why="Run at least 5 trading days to get suggestions (more is better: 2–3 months).",
                    perspectives=_perspectives(taken, opps) + _more_angles(taken, opps))
    rules = rules_of(cfg, books)
    enough = len(days) >= 20 and len(taken) >= 30    # "strong" needs enough days to mean something
    base_rows = replay(opps, rules)
    ids = lambda rows: {(o["day"], o.get("id"), o["symbol"]) for o in rows}
    matched = len(ids(base_rows) & ids(taken))
    base = stats(base_rows, days)
    base_days = per_day(base_rows)
    need = max(500, abs(base["net"]) * 0.05)

    def judge(row, d, both, need, new_days, old_days):
        """Suggest only a gain that is not one lucky day: without its best day it must still clear the bar."""
        day, top = _one_day(new_days, old_days)
        row["best_day"], row["best_day_gain"] = day, top
        if d >= need and row["trades"] >= 10 and d - top < need:
            row["lucky"] = True     # better only because of one day
        if d < need or row["trades"] < 10 or d - top < need:
            return False
        row["confidence"] = "strong" if both and enough and d - top >= 2 * need else "possible"
        return True
    tried, good, keep, seen = [], [], defaultdict(list), set()
    fns = {}
    for title, change, settings, r, fn in _variants(rules):
        fns[title] = fn
        picked = replay(opps, r)
        s = stats(picked, days)
        d = s["net"] - base["net"]
        both = s["first_half"] >= base["first_half"] and s["second_half"] >= base["second_half"]
        row = dict(title=title, change=change, settings=settings, delta=d, **s)
        group = next(iter(settings))
        same = (group, s["net"], s["trades"])
        if same in seen:     # the same trades as a smaller change of this setting: keep only the smaller one
            continue
        seen.add(same)
        tried.append(row)
        if judge(row, d, both, need, per_day(picked), base_days):
            row["risk"] = _risk(s, base)
            good.append(row)
        else:
            keep[group].append(d)
    exit_tests = []
    if tests and tests.get("base"):
        tb = _test_stats(tests["base"], days)
        need2 = max(500, abs(tb["net"]) * 0.05)
        for v in entry_exit_variants(cfg, books):
            if v["key"] not in tests:
                continue
            st = _test_stats(tests[v["key"]], days)
            d = st["net"] - tb["net"]
            row = dict(title=v["title"], change=v["change"], settings=v["settings"], delta=d, full=True, **st)
            exit_tests.append(row)
            both = st["first_half"] >= tb["first_half"] and st["second_half"] >= tb["second_half"]
            if judge(row, d, both, need2, {k: x["net"] for k, x in tests[v["key"]].items()},
                     {k: x["net"] for k, x in tests["base"].items()}):
                good.append(dict(row, risk=_risk(st, tb), base=tb))
            else:
                keep[next(iter(v["settings"]))].append(d)
        exit_tests.sort(key=lambda x: -x["delta"])
    good.sort(key=lambda x: (x["confidence"] != "strong", -x["delta"]))
    # the best two strong changes of different kinds, together
    strong = []
    for g in good:
        if g["confidence"] == "strong" and not g.get("full") and all(not (set(g["settings"]) & set(x["settings"])) for x in strong):
            strong.append(g)
    if len(strong) >= 2:
        import copy
        r = copy.deepcopy(rules)
        fns[strong[0]["title"]](r)
        fns[strong[1]["title"]](r)
        picked = replay(opps, r)
        s = stats(picked, days)
        d = s["net"] - base["net"]
        both = s["first_half"] >= base["first_half"] and s["second_half"] >= base["second_half"]
        row = dict(title=f"{strong[0]['title']} + {strong[1]['title'].lower()}",
                   change=f"{strong[0]['change']}, and {strong[1]['change']}",
                   settings={**strong[0]["settings"], **strong[1]["settings"]}, delta=d, combined=True,
                   risk=_risk(s, base), **s)
        if d > max(strong[0]["delta"], strong[1]["delta"]) and judge(row, d, both, need, per_day(picked), base_days):
            good.insert(0, row)
    once, seen_keys = [], set()      # one suggestion per setting: the best one
    for g in good:
        k = tuple(sorted(g["settings"]))
        if g.get("combined") or k not in seen_keys:
            once.append(g)
            seen_keys.add(k)
    good = once
    fine = []
    names = {"ENTRY_END": "Short window end", "ENTRY_START": "Short window start", "LONG_ENTRY_END": "Long window end",
             "LONG_ENTRY_START": "Long window start", "TOTAL_MAX_OPEN": "Trades open at a time",
             "TOTAL_LOSSES_ALLOWED": "Stop after losses", "TOTAL_STOP_AFTER_LOSS": "Stop after losses",
             "TOTAL_MAX_PER_DAY": "Trades a day", "LONG_ENABLED": "Trading both sides",
             "CONFIRM_ALERTS": "Short: alerts in a row", "LONG_CONFIRM_ALERTS": "Long: alerts in a row",
             "STOP_LOSS_PCT": "Stop-loss %", "SIGNAL_TIMEOUT_MINUTES": "Missing-alert timeout",
             "FRESH_SIGNAL_ONLY": "Fresh signals only", "SQUARE_OFF_TIME": "Square-off time",
             "EXIT_AFTER_MISSED_ALERTS": "Exit after missed alerts",
             "NO_REENTRY_AFTER_LOSS": "Second trade in a stock that lost",
             "SHORT_MAX_STRETCH": "Short: stretch limit", "LONG_MAX_STRETCH": "Long: stretch limit",
             "SHORT_MIN_NIFTY_RANGE": "Short: calm-market gate", "LONG_MAX_RUN_5D": "Long: 5-day run limit",
             "BREAKEVEN_AFTER_PCT": "Break-even stop", "LONG_SKIP_RED_CANDLE": "Long: red signal candle",
             "PROFIT_TARGET_PCT": "Profit target", "EXIT_ON_SIGNAL": "Exit on signal",
             "DAY_PROFIT_TARGET": "Day profit target"}
    suggested = {names.get(k, k) for g in good for k in g["settings"]}
    for group, deltas in keep.items():
        if names.get(group, group) not in suggested and deltas and max(deltas) < need:
            fine.append(names.get(group, group))
    caveats = []
    if len(taken) < 60 or len(days) < 30:
        caveats.append(f"Only {len(taken)} trades on {len(days)} days: differences of a few thousand rupees can be luck."
                       " Run 2–3 months for firmer answers." + ("" if enough else " Nothing is marked STRONG on so few days."))
    if matched < 0.9 * max(1, len(taken)):
        caveats.append(f"The re-check matched {matched} of your {len(taken)} trades, so treat the numbers as rough.")
    lucky = sorted((r for r in tried + exit_tests if r.get("lucky")), key=lambda r: -r["delta"])
    if lucky:
        caveats.append("Not suggested, because the gain came from one day only: " + "; ".join(
            f"{r['title']} (+₹{r['delta']:,.0f} overall, +₹{r['best_day_gain']:,.0f} of it on {r['best_day']})"
            for r in lucky[:4]) + ".")
    caveats.append("Chartink's backtest file can differ from the alerts sent live, so live results will differ too.")
    mid = days[len(days) // 2]
    halves = [f"{days[0]} to {days[len(days) // 2 - 1]}", f"{mid} to {days[-1]}"]
    return dict(ready=True, days=len(days), signals=len(opps), halves=halves,
                margin_per_trade=getattr(cfg, "margin_per_trade", 0), matched=matched, taken=len(taken), base=base,
                need=round(need), suggestions=good[:8], fine=sorted(set(fine)), tried=len(tried) + len(exit_tests),
                exit_tests=exit_tests, base_full=_test_stats(tests["base"], days) if tests and tests.get("base") else None,
                perspectives=_perspectives(taken, opps) + _more_angles(taken, opps), caveats=caveats,
                ideas=_ideas(cfg, taken, opps, need, exit_tests))
