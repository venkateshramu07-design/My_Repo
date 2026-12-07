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
        open_, taken, lost, booked = [], defaultdict(int), defaultdict(int), [0.0]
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
                    lost[x["book"]] += 1
                    lost["all"] += 1
            if rules.get("loss_limit") and booked[0] <= -rules["loss_limit"]:
                continue    # daily loss limit hit (open trades it would close early are not re-priced here)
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


def _perspectives(taken, everything):
    """Your trades (and every signal) broken down several ways, each with a plain-language note."""
    def note(rows, what):
        big = [r for r in rows if r["count"] >= 5]
        if len(big) < 2:
            return ""
        best, worst = max(big, key=lambda r: r["avg"]), min(big, key=lambda r: r["avg"])
        if best["avg"] - worst["avg"] < 100:
            return f"No big difference by {what}."
        return (f"Best: {best['label']} ({best['win_rate']}% won, ₹{best['avg']:+,} a trade). "
                f"Worst: {worst['label']} ({worst['win_rate']}% won, ₹{worst['avg']:+,} a trade).")

    seq, n = {}, defaultdict(int)
    for o in sorted(taken, key=lambda o: (o["day"], o["entry_at"])):
        n[o["day"]] += 1
        seq[id(o)] = f"trade #{n[o['day']]}" if n[o["day"]] < 4 else "trade #4 or later"
    side = lambda o: "short" if o["book"] == "main" else "long"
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
                    perspectives=_perspectives(taken, opps))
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
             "EXIT_AFTER_MISSED_ALERTS": "Exit after missed alerts"}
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
                perspectives=_perspectives(taken, opps), caveats=caveats)
