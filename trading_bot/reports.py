"""Daily reports pushed to a git branch, so the day can be analysed without anyone copying anything.

After REPORTS_TIME (default 15:40 IST) on each trading day, the bot writes reports/<day>.json (everything about the
day: rules, trades, every alert with the bot's decision, and the simulator's taken / missed / why / would-be results)
and reports/<day>.txt (the same as the dashboard's Report), updates reports/index.json, and pushes them to the
REPORTS_BRANCH branch of REPORTS_REMOTE. Days with logged alerts that are missing are back-filled (up to 10 at a time).
No secrets, keys or the webhook address are ever written.

.env:
    REPORTS_PUSH=true
    REPORTS_REMOTE=https://github.com/<owner>/<repo>.git   (with `gh auth login` + `gh auth setup-git` on the server)
                or git@github.com:<owner>/<repo>.git + REPORTS_SSH_KEY=/root/.ssh/<deploy key>
    REPORTS_BRANCH=reports  REPORTS_DIR=/root/tradebot-reports  REPORTS_TIME=15:40   (defaults)
"""
import json
import logging
import os
import subprocess
import threading
from datetime import datetime, time
from pathlib import Path

import dashboard
from broker import now_ist

log = logging.getLogger("reports")
_state = {"running": False, "last_try": None, "last_result": ""}
_lock = threading.Lock()


def settings():
    return dict(
        enabled=os.getenv("REPORTS_PUSH", "false").strip().lower() in ("1", "true", "yes", "on"),
        remote=os.getenv("REPORTS_REMOTE", "").strip(),
        branch=os.getenv("REPORTS_BRANCH", "reports").strip() or "reports",
        dir=os.getenv("REPORTS_DIR", str(Path.home() / "tradebot-reports")).strip(),
        key=os.getenv("REPORTS_SSH_KEY", "").strip(),
        at=datetime.strptime(os.getenv("REPORTS_TIME", "15:40").strip(), "%H:%M").time(),
    )


def _rules(cfg, engine):
    """The settings that decide trades (never secrets)."""
    return dict(
        dry_run=cfg.dry_run, entry_window=f"{cfg.entry_start:%H:%M}-{cfg.entry_end:%H:%M}",
        fresh_signal_only=cfg.fresh_signal_only, alert_interval_minutes=cfg.alert_interval_minutes,
        signal_timeout_minutes=cfg.signal_timeout_minutes, stop_loss_pct=cfg.stop_loss_pct,
        square_off=f"{cfg.square_off_time:%H:%M}", margin_per_trade=cfg.margin_per_trade, leverage=cfg.leverage,
        daily_loss_limit=cfg.daily_loss_limit,
        books={n: dict(side=b.side, max_open=b.max_open, max_per_day=b.max_per_day, confirm_alerts=b.confirm,
                       second_only_after_win=b.second_only_after_win) for n, b in engine.books.items()},
    )


def build_day(engine, store, cfg, day, simulate=True):
    """Everything about one day as a dict (JSON-safe)."""
    trades = []
    for t in store.trades_on(day):
        if t["status"] == "FAILED":
            trades.append(dict(symbol=t["symbol"], side=t["side"], status="FAILED", note=t.get("note") or "",
                               entry_at=t.get("entry_time")))
            continue
        trades.append(dashboard._trade_row(t, engine=engine))
    done = [r for r in trades if r.get("net") is not None]
    alerts = []
    for when, payload, book, result in store.alerts_with_results(day):
        try:
            p = json.loads(payload)
        except ValueError:
            p = {}
        alerts.append(dict(at=when, book=book, scan=str(p.get("scan_name") or ""),
                           stocks=[s.strip() for s in str(p.get("stocks") or "").split(",") if s.strip()],
                           decision=result or ""))
    out = dict(
        day=day, generated_at=now_ist().isoformat(timespec="seconds"), rules=_rules(cfg, engine),
        result=dict(trades=len(done), wins=sum(1 for r in done if r["net"] > 0),
                    losses=sum(1 for r in done if r["net"] <= 0), net=round(sum(r["net"] for r in done), 2),
                    gross=round(sum(r["gross"] for r in done), 2), charges=round(sum(r["charges"] for r in done), 2)),
        trades=trades, alerts=alerts, simulator=None,
    )
    if simulate and alerts:
        try:
            import simulate_day
            g = dashboard._groww(engine)
            if g is not None:
                parsed = simulate_day.parse_alerts([(a, p, b) for a, p, b, _ in store.alerts_with_results(day)])
                res = simulate_day.simulate(cfg, parsed, g.client(), datetime.strptime(day, "%Y-%m-%d").date())
                keep = ("day", "book", "side", "symbol", "qty", "entry_time", "exit_time", "entry_price", "exit_price",
                        "move_pct", "gross", "charges", "net", "taken", "reason", "exit_reason")
                out["simulator"] = dict(
                    taken=res["taken"], missed=res["missed"], all=res["all"], reasons=res["reasons"],
                    missed_winners=res["missed_winners"], missed_losers=res["missed_losers"],
                    opportunities=[{k: o.get(k) for k in keep} for o in res["opportunities"]])
        except Exception as e:
            out["simulator"] = dict(error=str(e)[:300])
    return out


def _git(args, cwd, key=None, check=True):
    env = dict(os.environ)
    env.setdefault("HOME", str(Path.home()))  # the service may start without HOME; git needs it for saved logins
    env["GIT_TERMINAL_PROMPT"] = "0"           # never hang waiting for a password
    if key:
        env["GIT_SSH_COMMAND"] = f"ssh -i {key} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
    r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    if check and r.returncode != 0:
        raise RuntimeError(_redact(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()[:300]}"))
    return r


def _redact(text):
    """Never show a token that is part of a remote URL (https://user:token@host/...)."""
    import re
    return re.sub(r"(https?://)[^/@\s]+@", r"\1***@", text)


def _checkout(s):
    """A local clone of the reports branch (created as an empty branch the first time)."""
    d = Path(s["dir"])
    if not (d / ".git").exists():
        d.mkdir(parents=True, exist_ok=True)
        _git(["init", "-q"], d)
        _git(["remote", "add", "origin", s["remote"]], d)
    _git(["config", "user.name", "Trade bot"], d)
    _git(["config", "user.email", "tradebot@localhost"], d)
    have = _git(["ls-remote", "--heads", "origin", s["branch"]], d, s["key"]).stdout.strip()
    if have:
        _git(["fetch", "-q", "origin", s["branch"]], d, s["key"])
        _git(["checkout", "-q", "-B", s["branch"], "FETCH_HEAD"], d)
    else:
        if _git(["rev-parse", "--verify", "-q", "HEAD"], d, check=False).returncode != 0:
            _git(["checkout", "-q", "--orphan", s["branch"]], d)
    (d / "reports").mkdir(exist_ok=True)
    return d


def write_and_push(engine, store, cfg, days, s=None, simulate=True):
    """Write the given days' reports into the reports branch and push. Returns a short status line."""
    s = s or settings()
    d = _checkout(s)
    rep = d / "reports"
    idx_path = rep / "index.json"
    index = json.loads(idx_path.read_text()) if idx_path.exists() else {}
    for day in days:
        data = build_day(engine, store, cfg, day, simulate=simulate)
        (rep / f"{day}.json").write_text(json.dumps(data, indent=1, default=str))
        (rep / f"{day}.txt").write_text(dashboard.report_text(engine, store, cfg, day))
        sim = data.get("simulator") or {}
        index[day] = dict(net=data["result"]["net"], trades=data["result"]["trades"], wins=data["result"]["wins"],
                          missed_net=(sim.get("missed") or {}).get("net"), all_net=(sim.get("all") or {}).get("net"),
                          rules=data["rules"])
    idx_path.write_text(json.dumps(dict(sorted(index.items())), indent=1))
    readme = rep / "README.md"
    if not readme.exists():
        readme.write_text("Daily trade bot reports: one .json (full data) and .txt (summary) per trading day; "
                          "index.json lists every day with its result and the rules in force.\n")
    _git(["add", "reports"], d)
    if _git(["diff", "--cached", "--quiet"], d, check=False).returncode == 0:
        return "nothing new to push"
    _git(["commit", "-q", "-m", f"Reports: {', '.join(days)}"], d)
    _git(["push", "-q", "origin", f"HEAD:refs/heads/{s['branch']}"], d, s["key"])
    return f"pushed {', '.join(days)}"


def pending_days(store, s, today, limit=10):
    """Days with logged alerts that aren't in the pushed index yet (plus today once the time has passed)."""
    idx_path = Path(s["dir"]) / "reports" / "index.json"
    done = set(json.loads(idx_path.read_text())) if idx_path.exists() else set()
    days = [d for d in store.alert_days() if d not in done and d <= today]
    return days[-limit:]


def maybe_daily(engine):
    """Called by the bot's timer: after REPORTS_TIME on a weekday, export and push today's (and missing) reports."""
    s = settings()
    if not (s["enabled"] and s["remote"]):
        return
    now = engine.now()
    if now.weekday() >= 5 or now.time() < s["at"]:
        return
    today = now.date().isoformat()
    with _lock:
        if _state["running"] or _state["last_try"] == today:
            return
        _state.update(running=True, last_try=today)

    def work():
        try:
            days = pending_days(engine.store, s, today) or []
            if today not in days and today in engine.store.alert_days():
                days.append(today)
            msg = write_and_push(engine, engine.store, engine.cfg, sorted(set(days)), s) if days else "up to date"
            log.info("Daily reports: %s", msg)
            _state["last_result"] = msg
        except Exception as e:
            log.warning("Daily reports failed: %s", e)
            _state["last_result"] = f"failed: {e}"
        finally:
            _state["running"] = False

    threading.Thread(target=work, daemon=True).start()


def push_now(engine, days=None):
    """Export and push right away (from the dashboard API). Runs in the background."""
    s = settings()
    if not (s["enabled"] and s["remote"]):
        return "Reports are off: set REPORTS_PUSH=true and REPORTS_REMOTE in .env"
    with _lock:
        if _state["running"]:
            return "already running"
        _state["running"] = True

    def work():
        try:
            want = days or pending_days(engine.store, s, engine.now().date().isoformat()) or \
                [engine.now().date().isoformat()]
            _state["last_result"] = write_and_push(engine, engine.store, engine.cfg, want, s)
        except Exception as e:
            _state["last_result"] = f"failed: {e}"
        finally:
            _state["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return "started"


def status():
    s = settings()
    return dict(enabled=s["enabled"], remote_set=bool(s["remote"]), branch=s["branch"], time=f"{s['at']:%H:%M}",
                running=_state["running"], last_try=_state["last_try"], last_result=_state["last_result"])
