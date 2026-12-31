"""Automatic paper trial (PAPER_TRIAL_START, PAPER_TRIAL_DAYS): the bot checks itself, so nobody has to.

Every trading evening after the square-off it:
  * checks the day: trades still open after the square-off, entries outside the entry window, bot errors, a loss
    beyond the daily loss limit;
  * replays the day's live Chartink alerts in the Simulator (Groww prices) and compares the paper P&L and the
    stocks traded with the replay: they should agree, a big gap means something went wrong live;
  * sends one Telegram message with the day and the trial so far.
Every Friday (and on the trial's last day) it also runs the full Simulator with all rule tests on the trial's days
and sends what it found. After PAPER_TRIAL_DAYS trading days it sends the verdict: READY for live, or NOT READY
with the reasons.
"""
import json
import logging
import threading
import time as _time
from datetime import datetime, timedelta

log = logging.getLogger("engine.trial")

CHECK_DELAY_MINUTES = 20        # after the square-off (the day summary goes at +5)
MATCH_RUPEES = 1000             # paper and replay agree when within ₹1,000 or 25% of the replay, whichever is more
MATCH_SHARE = 0.25
MAX_MISMATCH_DAYS = 2           # more days than this where paper and replay disagree: not ready
_running = threading.Lock()


def _log(store):
    try:
        return json.loads(store.get_setting("paper_trial") or "{}")
    except ValueError:
        return {}


def _save(store, days):
    store.set_setting("paper_trial", json.dumps(days, sort_keys=True))


def active(cfg, day):
    start = getattr(cfg, "paper_trial_start", "")
    return bool(start) and day >= start


def day_checks(engine, day):
    """Problems of one day found in the bot's own records: [text]."""
    cfg, store = engine.cfg, engine.store
    out = []
    trades = engine._in_group(store.trades_on(day), "live") if hasattr(engine, "_in_group") else store.trades_on(day)
    still_open = [t["symbol"] for t in trades if t["status"] == "OPEN"]
    if still_open:
        out.append(f"still open after {cfg.square_off_time:%H:%M}: {', '.join(still_open)}")
    start, end = f"{cfg.entry_start:%H:%M}", f"{cfg.entry_end:%H:%M}"
    outside = [f"{t['symbol']} {t['entry_time'][11:16]}" for t in trades
               if t["status"] in ("OPEN", "CLOSED") and t.get("entry_time")
               and not start <= t["entry_time"][11:16] <= end]
    if outside:
        out.append(f"entered outside {start}–{end}: {', '.join(outside)}")
    failed = [f"{t['symbol']} ({(t.get('note') or 'rejected')[:60]})" for t in trades if t["status"] == "FAILED"]
    if failed:
        out.append(f"Groww rejected {len(failed)} order(s): {', '.join(failed)}")
    errors = [e for e in store.events(500) if str(e.get("at", "")).startswith(day) and e.get("level") == "critical"]
    if errors:
        out.append(f"{len(errors)} bot error(s), first: {str(errors[-1]['text'])[:120]}")
    return out


def replay(engine, day):
    """The day's live alerts replayed in the Simulator: dict(net, trades=[symbols]) or dict(error=...)."""
    import simulate_day
    from dashboard import _groww
    g = _groww(engine)
    if g is None:
        return dict(error="Groww keys aren't set")
    paper = getattr(engine, "paper_books", set())
    alerts = [a for a in simulate_day.parse_alerts(engine.store.alerts_on(day)) if a[1] not in paper]
    if not alerts:
        return dict(net=0.0, trades=[])
    d = datetime.strptime(day, "%Y-%m-%d").date()
    simulate_day.use_live_circuits(engine.store, [day])
    simulate_day.load_bands(engine.store)
    res = simulate_day.simulate_range(engine.cfg, {d: alerts}, g.client(),
                                      rejects_by_day={d: simulate_day.real_rejects(engine.store, day)})
    simulate_day.save_bands(engine.store)
    taken = sorted({o["symbol"] for o in res["opportunities"] if o.get("taken")})
    return dict(net=round(res["taken"]["net"], 2), trades=taken)


def evening(engine, day, sim=None):
    """The day's record: paper P&L, checks, replay comparison. Saved in the trial log and returned."""
    store = engine.store
    end = datetime.combine(datetime.strptime(day, "%Y-%m-%d").date(), engine.cfg.square_off_time)
    end = end.replace(tzinfo=engine.now().tzinfo) + timedelta(minutes=CHECK_DELAY_MINUTES)
    paper = round(engine.day_pnl(end, live=False, group="live"), 2)
    traded = sorted({t["symbol"] for t in engine._in_group(store.trades_on(day), "live")
                     if t["status"] in ("OPEN", "CLOSED")})
    count = sum(1 for t in engine._in_group(store.trades_on(day), "live") if t["status"] in ("OPEN", "CLOSED"))
    rec = dict(day=day, paper=paper, trades=traded, count=count, version=_version(), issues=day_checks(engine, day))
    limit = engine.cfg.daily_loss_limit or 0
    if limit and paper < -limit * 1.1:
        rec["issues"].append(f"lost ₹{-paper:,.0f}, beyond the ₹{limit:,.0f} daily loss limit")
    try:
        r = (sim or replay)(engine, day)
    except Exception as e:
        r = dict(error=f"{type(e).__name__}: {str(e)[:150]}")
    import math
    if not isinstance(r, dict) or ("error" not in r and (
            not isinstance(r.get("net"), (int, float)) or not math.isfinite(r["net"]) or
            not isinstance(r.get("trades"), list) or any(not isinstance(s,str) for s in r["trades"]))):
        r = dict(error="Malformed replay result")
    if "error" in r:
        rec["replay_error"] = r["error"]
    else:
        rec["replay"] = r["net"]
        rec["only_replay"] = [s for s in r["trades"] if s not in traded]
        rec["only_paper"] = [s for s in traded if s not in r["trades"]]
        rec["match"] = abs(paper - r["net"]) <= max(MATCH_RUPEES, MATCH_SHARE * abs(r["net"]))
    alerts = store.alerts_on(day)
    if alerts and not traded and not any(book == "main" for _, _, book in alerts):
        rec["excluded"] = True
        return rec
    rec["miss_threshold"] = engine.cfg.exit_after_missed
    rec["rules"] = rule_snapshot(engine.cfg)   # a rule or bot-version change during the trial fails it (review R15)
    if not any(book == "main" for _, _, book in alerts):
        rec["issues"].append("No recorded main alert to verify")
    if not traded and paper:
        rec["issues"].append("Nonzero paper result without trades")
    days = _log(store)
    days[day] = rec
    _save(store, days)
    return rec


def _version():
    """Short git hash of the running code ('' if unknown)."""
    import os, subprocess
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=os.path.dirname(os.path.abspath(__file__)),
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def rule_snapshot(cfg):
    # Explicit allowlist. Never include credentials or payloads in trial metadata.
    fields = ("side", "margin_per_trade", "leverage", "entry_start", "entry_end", "square_off_time",
              "exit_after_missed", "daily_loss_limit", "profit_lock", "stop_after_profit", "stop_loss_pct",
              "max_open_trades", "max_trades_per_day", "pick_order", "confirm_alerts", "long_enabled",
              "long_paper", "signal_timeout_minutes", "total_max_open", "total_max_per_day",
              "paper_shared_risk", "long_profit_lock", "profit_lock_all", "margin_from_balance", "fresh_signal_only", "alert_interval_minutes", "target_pct", "max_hold_minutes")
    return {k: str(getattr(cfg, k, None)) for k in fields}


def state(cfg, store):
    """The trial so far: dict(day_n, of, total, mismatches, issue_days, verdict, reasons) or None when off."""
    if not getattr(cfg, "paper_trial_start", ""):
        return None
    days = [v for k, v in sorted(_log(store).items()) if k >= cfg.paper_trial_start]
    total = round(sum(v["paper"] for v in days), 2)
    mism = [v["day"] for v in days if v.get("match") is False]
    issue_days = [v["day"] for v in days if v.get("issues")]
    out = dict(start=cfg.paper_trial_start, day_n=len(days), of=cfg.paper_trial_days, total=total,
               replay_total=round(sum(v.get("replay") or 0 for v in days), 2), mismatches=mism, issue_days=issue_days,
               worst_day=min((v["paper"] for v in days), default=0), verdict=None, reasons=[])
    if len(days) >= cfg.paper_trial_days:
        reasons = []
        incomplete = [v["day"] for v in days if v.get("replay_error") or v.get("replay") is None
                      or v.get("match") is None]
        if incomplete:
            reasons.append("incomplete replay: " + ", ".join(incomplete))
        if not any(v.get("trades") for v in days):
            reasons.append("no trades to evaluate")
        if total <= 0:
            reasons.append(f"paper total ₹{total:,.0f} is not positive")
        need = getattr(cfg, "paper_trial_min_trades", 0) or 0
        taken = sum(v.get("count", len(v.get("trades") or [])) for v in days)
        if need and taken < need:
            reasons.append(f"only {taken} paper trades, at least {need} needed to judge")
        versions = sorted({v["version"] for v in days if v.get("version")})
        if len(versions) > 1:
            reasons.append(f"bot version changed during the trial ({', '.join(versions)}): restart the trial")
        snaps = [v["rules"] for v in days if v.get("rules")]
        changed = sorted({k for r in snaps for k in r if any(o.get(k) != r.get(k) for o in snaps)})
        if changed:
            reasons.append(f"rules changed during the trial ({', '.join(changed)}): restart the trial")
        if len(mism) > MAX_MISMATCH_DAYS:
            reasons.append(f"paper and replay disagreed on {len(mism)} days ({', '.join(mism)})")
        if issue_days:
            reasons.append(f"problems on {len(issue_days)} day(s): {', '.join(issue_days)}")
        out.update(verdict="NOT READY" if reasons else "READY", reasons=reasons)
    return out


def money(v):
    return f"{'+' if v >= 0 else '-'}₹{abs(v):,.0f}"


def message(rec, st):
    lines = [f"📋 Paper trial day {st['day_n']} of {st['of']} ({rec['day']})",
             f"Today: {money(rec['paper'])} on {len(rec['trades'])} stock(s)"]
    if "replay" in rec:
        lines.append(f"Simulator replay of today: {money(rec['replay'])} → "
                     + ("✅ matches" if rec["match"] else "⚠️ DOES NOT MATCH"))
        if rec["only_replay"]:
            lines.append(f"  Replay traded, bot didn't: {', '.join(rec['only_replay'])}")
        if rec["only_paper"]:
            lines.append(f"  Bot traded, replay didn't: {', '.join(rec['only_paper'])}")
    else:
        lines.append(f"Simulator replay failed: {rec.get('replay_error')}")
    lines.append("Checks: " + ("✅ all fine" if not rec["issues"] else "⚠️ " + "; ".join(rec["issues"])))
    lines.append(f"Trial so far: {money(st['total'])} in {st['day_n']} day(s), worst day {money(st['worst_day'])}")
    if st["verdict"] == "READY":
        lines.append("✅ VERDICT: READY for live trading. Ask Claude for the go-live command.")
    elif st["verdict"]:
        lines.append("❌ VERDICT: NOT READY: " + "; ".join(st["reasons"]) + ". Send this message to Claude.")
    if st["verdict"] and st["day_n"] > st["of"]:
        lines[-1] += f" (trial ended on day {st['of']}; still checking every day)"
    return "\n".join(lines)


def weekly_message(res, start, end):
    """The full Simulator run on the trial's days: your result and the changes that beat it in both halves."""
    A = res.get("advice") or {}
    base = A.get("base_full") or {}
    lines = [f"🔬 Weekly Simulator check {start} to {end} ({res.get('days')} days, live alerts)",
             f"Your rules: {money(res['taken']['net'])} ({res['taken']['count']} trades, "
             f"{res['taken'].get('win_rate') or 0}% won)"]
    need = A.get("need") or 0
    better = [x for x in A.get("exit_tests") or []
              if x.get("delta", 0) >= max(need, 1) and not x.get("lucky")
              and x.get("first_half", 0) > base.get("first_half", 0) and x.get("second_half", 0) > base.get("second_half", 0)]
    if better:
        lines.append("Changes that made more in BOTH halves (send this to Claude before changing anything):")
        lines += [f"  • {x['title']}: {money(x['delta'])}" for x in better[:3]]
    else:
        lines.append("✅ No change beat your rules in both halves: keep them.")
    m = next((x for x in A.get("exit_tests") or [] if x.get("title", "").startswith("Pick by the signal model")), None)
    if m:
        lines.append(f"Signal model vs your picking: {money(m['delta'])}")
    sm = res.get("short_model") or {}
    s0 = next((x for x in A.get("exit_tests") or [] if x.get("title", "").startswith("Short model: skip shorts it expects below ₹0")), None)
    if sm.get("memory") or s0:
        lines.append(f"Short model: {sm.get('memory') or sm.get('signals') or 0} remembered short signals"
                     + (", retrained and saved" if sm.get("saved") else " (needs 100 to train)")
                     + (f"; skip below ₹0 vs now: {money(s0['delta'])}" if s0 else ""))
    lines.append("Full results: dashboard → Simulator tab (Export to send to Claude).")
    return "\n".join(lines)


def weekly(engine, start, end, wait=7200, only_books=("main",), msg=None):
    """Runs the dashboard's Simulator job on the trial's days and returns its Telegram text (None if it couldn't)."""
    import simulate_day
    d0, d1 = (datetime.strptime(x, "%Y-%m-%d").date() for x in (start, end))
    t0 = _time.monotonic()
    while simulate_day.job_status().get("state") == "running":     # someone is using the Simulator: wait
        if _time.monotonic() - t0 > wait:
            return None
        _time.sleep(30)
    j = simulate_day.start_job(engine, engine.store, d0, d1, only_books=only_books)
    while j.get("state") == "running":
        if _time.monotonic() - t0 > wait:
            return None
        _time.sleep(15)
        j = simulate_day.job_status()
    if j.get("state") != "done":
        return f"🔬 Weekly {'long ' if 'long' in only_books else ''}Simulator check failed: {j.get('error')}"
    return (msg or weekly_message)(j["result"], start, end)


LONG_WEEKLY_DAYS = 28   # calendar days of logged long alerts the weekly long check replays


def long_weekly_message(res, start, end):
    """The weekly long check: the paper longs' rules replayed, the long model retrained, and what beat them."""
    A = res.get("advice") or {}
    base = A.get("base_full") or {}
    lm = res.get("long_model") or {}
    lines = [f"🔬📈 Weekly long check {start} to {end} ({res.get('days')} days, live long alerts)",
             f"Long rules: {money(res['taken']['net'])} ({res['taken']['count']} trades, "
             f"{res['taken'].get('win_rate') or 0}% won)",
             f"Long model retrained on {lm.get('memory') or lm.get('signals') or 0} remembered long signals"
             + (" and saved" if lm.get("saved") else " (not enough signals yet: it needs 100)")]
    need = A.get("need") or 0
    better = [x for x in A.get("exit_tests") or []
              if x.get("delta", 0) >= max(need, 1) and not x.get("lucky")
              and x.get("first_half", 0) > base.get("first_half", 0) and x.get("second_half", 0) > base.get("second_half", 0)]
    if better:
        lines.append("Changes that made more in BOTH halves (send this to Claude before changing anything):")
        lines += [f"  • {x['title']}: {money(x['delta'])}" for x in better[:3]]
    else:
        lines.append("✅ No change beat the long rules in both halves: keep them.")
    for x in A.get("exit_tests") or []:
        if x.get("title", "").startswith("Long model: skip longs it expects below ₹0"):
            lines.append(f"Long model (skip below ₹0) vs now: {money(x['delta'])}")
    lines.append("Full results: dashboard → Simulator tab (Export to send to Claude).")
    return "\n".join(lines)


def long_weekly(engine, day):
    """Fridays, with the long side on paper: the Simulator on the last LONG_WEEKLY_DAYS of logged long alerts."""
    if "long" not in getattr(engine, "paper_books", ()):
        return None
    d1 = datetime.strptime(day, "%Y-%m-%d").date()
    d0 = d1 - timedelta(days=LONG_WEEKLY_DAYS)
    days = [d for d in engine.store.alert_days() if d0.isoformat() <= d <= day
            and any(a[2] == "long" for a in engine.store.alerts_on(d))]
    if not days:
        return None
    return weekly(engine, days[0], day, only_books=("long",), msg=long_weekly_message)


def due(engine, now):
    """The trading day to check now (once, CHECK_DELAY_MINUTES after the square-off), else None."""
    cfg = engine.cfg
    day = now.date().isoformat()
    if now.weekday() >= 5 or not active(cfg, day):
        return None
    at = datetime.combine(now.date(), cfg.square_off_time) + timedelta(minutes=CHECK_DELAY_MINUTES)
    if now.replace(tzinfo=None) < at or engine.store.get_setting("paper_trial_checked") == day:
        return None
    if not engine.store.alerts_on(day) and not engine.store.trades_on(day):
        return None     # a holiday or no alerts at all: not a trial day
    return day


def long_replay(engine, day):
    """LONG_ENABLED=false: the day's logged long-scan alerts replayed in the Simulator with Groww prices and the
    long side's rules (LONG_MAX_OPEN own slots, same exits), as if the long side had traded on paper on its own.
    It never touches the real bot. dict(net, count, wins, trades) or None without long alerts."""
    import dataclasses
    import simulate_day
    from dashboard import _groww
    alerts = [a for a in simulate_day.parse_alerts(engine.store.alerts_on(day)) if a[1] == "long"]
    if not alerts:
        return None
    g = _groww(engine)
    if g is None:
        return dict(error="Groww keys aren't set")
    d = datetime.strptime(day, "%Y-%m-%d").date()
    cfg = dataclasses.replace(engine.cfg, long_enabled=True, first_one_each_side=False,
                              long_max_open=int(getattr(engine.cfg, "long_max_open", 0) or 1))
    simulate_day.use_live_circuits(engine.store, [day])
    simulate_day.load_bands(engine.store)
    res = simulate_day.simulate_range(cfg, {d: alerts}, g.client())
    simulate_day.save_bands(engine.store)
    taken = [o for o in res["opportunities"] if o.get("taken") and o.get("book") == "long"]
    return dict(net=round(sum(o["net"] or 0 for o in taken), 2), count=len(taken),
                wins=sum(1 for o in taken if (o["net"] or 0) > 0),
                trades=[f"{o['symbol']} {money(o['net'] or 0)}" for o in taken])


def long_state(store):
    try:
        days = json.loads(store.get_setting("long_paper") or "{}")
    except ValueError:
        days = {}
    if not days:
        return None
    vals = [v for _, v in sorted(days.items())]
    return dict(days=len(vals), total=round(sum(v["net"] for v in vals), 2), trades=sum(v["count"] for v in vals),
                wins=sum(v["wins"] for v in vals), worst_day=min(v["net"] for v in vals),
                since=min(days))


def long_evening(engine, day, sim=None):
    """The long paper day saved and its Telegram text, or None when the long scan sent nothing today."""
    if "long" in engine.books:
        return None      # the long side trades for real (LONG_ENABLED=true): nothing to replay
    try:
        r = (sim or long_replay)(engine, day)
    except Exception as e:
        r = dict(error=f"{type(e).__name__}: {str(e)[:150]}")
    if r is None:
        return None
    if "error" in r:
        return f"📈 Long paper replay failed: {r['error']}"
    try:
        days = json.loads(engine.store.get_setting("long_paper") or "{}")
    except ValueError:
        days = {}
    days[day] = dict(net=r["net"], count=r["count"], wins=r["wins"])
    engine.store.set_setting("long_paper", json.dumps(days, sort_keys=True))
    st = long_state(engine.store)
    lines = [f"📈 Long paper (Simulator, not traded) {day}",
             f"Today: {money(r['net'])} on {r['count']} trade(s)" + (f": {', '.join(r['trades'])}" if r["trades"] else ""),
             f"Since {st['since']}: {money(st['total'])} in {st['days']} day(s), {st['trades']} trades, "
             f"{st['wins']} won, worst day {money(st['worst_day'])}"]
    return "\n".join(lines)


def long_paper_message(engine, day):
    """LONG_PAPER: the paper longs traded today in real time, and since they started."""
    if not getattr(engine, "paper_books", None):
        return None
    tz = engine.now().tzinfo
    def at(d):
        return datetime.combine(datetime.strptime(d, "%Y-%m-%d").date(), engine.cfg.square_off_time).replace(
            tzinfo=tz) + timedelta(minutes=CHECK_DELAY_MINUTES)
    days = []
    for d in engine.store.alert_days():
        trades = [t for t in engine._in_group(engine.store.trades_on(d), "paper") if t["status"] == "CLOSED"]
        if trades:
            days.append((d, engine.day_pnl(at(d), live=False, group="paper"), trades))
    today = next((x for x in days if x[0] == day), None)
    if not days:
        return f"📈 Long paper {day}: no long trades yet"
    total, n = sum(x[1] for x in days), sum(len(x[2]) for x in days)
    lines = [f"📈 Long paper (real time, no real orders) {day}",
             f"Today: {money(today[1])} on {len(today[2])} trade(s)" if today else "Today: no long trades",
             f"Since {days[0][0]}: {money(total)} in {len(days)} day(s), {n} trades, worst day "
             f"{money(min(x[1] for x in days))}"]
    return "\n".join(lines)


def run(engine, day):
    """The evening check (and on Fridays / the last day, the weekly Simulator run), sent to Telegram."""
    if not _running.acquire(blocking=False):
        return
    try:
        if engine.store.get_setting("paper_trial_checked") == day:
            return
        rec = evening(engine, day)
        engine.store.set_setting("paper_trial_checked", day)
        st = state(engine.cfg, engine.store)
        if rec.get("excluded"):
            engine.notify("Short trial paused: no short evidence for " + day)
        else:
            engine.notify(message(rec, st))
        if not rec.get("excluded") and (datetime.strptime(day, "%Y-%m-%d").weekday() == 4 or st["day_n"] == st["of"]):
            text = weekly(engine, st["start"], day)
            if text:
                engine.notify(text)
        text = long_evening(engine, day) or long_paper_message(engine, day)
        if text:
            engine.notify(text)
        if datetime.strptime(day, "%Y-%m-%d").weekday() == 4:
            text = long_weekly(engine, day)
            if text:
                engine.notify(text)
    except Exception:
        log.exception("Paper trial check failed")
    finally:
        _running.release()


def check(engine, background=True):
    """Called from the bot's timer: starts the evening check once per trading day."""
    if engine.quiet:        # the Simulator's own engines never run the trial
        return False
    day = due(engine, engine.now())
    if not day:
        return False
    if _running.locked():
        return False
    if background:
        threading.Thread(target=run, args=(engine, day), daemon=True, name="simulator").start()
    else:
        run(engine, day)
    return True
