"""End-to-end check of the bot <-> Groww order flow, with ONE share, through the bot's own code.

It places REAL orders (cost: a few rupees of charges plus any price move on 1 share):
  1. short-sells 1 share at market (the bot's entry),
  2. places the bot's stop-loss order and checks Groww ACCEPTED it (not rejected),
  3. checks Groww shows the -1 position,
  4. exits the way the bot does (cancel the stop-loss, buy back at market),
  5. checks the stop-loss is CANCELLED, the position is flat, and reads the fill prices back.
If anything fails it still tries to close the share and tells you what to check in the Groww app.
The bot's dashboard and records are not touched (the test uses its own scratch records).

Run on the server, on a trading day between 9:20 and 15:05:
  cd ~/My_Repo/trading_bot && .venv/bin/python order_flow_check.py            # SBIN
  cd ~/My_Repo/trading_bot && .venv/bin/python order_flow_check.py ITC        # another stock
"""
import dataclasses
import sys
import time
from datetime import time as dtime

from broker import DEAD, FILLED, GrowwBroker, now_ist
from config import Config
from engine import Engine
from store import Store

results = []


def step(name, ok, detail=""):
    results.append(ok)
    print(f"  {'OK  ' if ok else 'FAIL'}  {name}" + (f": {detail}" if detail else ""))
    return ok


def run(cfg, broker, symbol, now=None, wait=time.sleep):
    now = now or now_ist()
    cfg = dataclasses.replace(cfg, side="SELL", dry_run=False, trading_enabled=True, telegram_bot_token="",
                              telegram_chat_id="", db_path=":memory:", daily_loss_limit=0)
    store = Store(":memory:")
    eng = Engine(cfg, broker, store, clock=lambda: now, quiet=True)
    eng.sizing = lambda s, side, price, margin=None: (1, price / (cfg.leverage or 1), "test: 1 share")
    trade = None
    try:
        price = broker.ltp(symbol)
        if not step("Groww live price", bool(price), f"{symbol} {price}"):
            return False
        net = broker.net_position(symbol)
        if not step("No position in this stock yet", not net, f"net {net}"):
            print(f"        -> You already hold {symbol} intraday. Use another stock: order_flow_check.py ITC")
            return False
        r = eng.enter(symbol, price, "order-flow check", now)
        trade = (store.active_trades() or [None])[0]
        if not step("1. Entry: short 1 share at market", bool(trade), r):
            return False
        step("   Entry fill price read from Groww", bool(trade.get("entry_price")), f"{trade.get('entry_price')}")
        sl = trade.get("sl_order_id")
        if step("2. Stop-loss order placed", bool(sl), f"trigger {trade.get('sl_price')}, "
                f"limit {eng.stop_limit(trade['sl_price'], 'BUY') if trade.get('sl_price') else '?'}"):
            status = ""
            for _ in range(10):   # give the exchange a moment to accept or reject it
                status, _, _ = broker.order_state(sl)
                if status and status not in ("NEW", "ACKNOWLEDGED", "APPROVED", "PENDING"):
                    break
                wait(1)
            step("   Stop-loss ACCEPTED by NSE (not rejected)", status not in DEAD and status not in FILLED, f"status {status}")
        net = broker.net_position(symbol)
        step("3. Groww shows the short position", net == -1, f"net {net}")
        if hasattr(broker, "client"):   # what Groww reports, to check the bot reads the right fields
            try:
                g = broker.client()
                raw = g.get_position_for_trading_symbol(trading_symbol=symbol, segment=g.SEGMENT_CASH, timeout=5)
                for p in (raw or {}).get("positions") or []:
                    print("        Groww position: " + ", ".join(f"{k}={p.get(k)}" for k in
                          ("product", "quantity", "credit_quantity", "credit_price", "debit_quantity", "debit_price")))
            except Exception as e:
                print(f"        (couldn't read the raw position: {e})")
        closed = eng.exit(trade, "order-flow check")
        step("4. Exit: stop-loss cancelled, bought back at market", bool(closed))
        if sl:
            status, _, _ = broker.order_state(sl)
            step("   Stop-loss now cancelled in Groww", status in DEAD, f"status {status}")
        net = broker.net_position(symbol)
        step("5. Groww shows the position closed", net == 0, f"net {net}")
        t = store.get_trade(trade["id"])
        avg = broker.exit_avg(symbol, "SELL") if hasattr(broker, "exit_avg") else None
        print(f"        Groww's average buy price for {symbol} today: {avg}")
        step("   Exit fill price read from Groww", bool(t.get("exit_price")), f"{t.get('exit_price')}")
        if t.get("entry_price") and t.get("exit_price"):
            print(f"\n  Price result on 1 share: Rs {t['entry_price'] - t['exit_price']:+.2f} (before a few rupees of charges)")
        return all(results)
    except Exception as e:
        step("Unexpected error", False, f"{type(e).__name__}: {e}")
        return False
    finally:
        try:   # never leave the test share open
            net = broker.net_position(symbol)
            if net and net < 0:
                print(f"\n  Closing the leftover test position ({net}) at market...")
                if trade and trade.get("sl_order_id"):
                    try:
                        broker.cancel(trade["sl_order_id"])
                    except Exception:
                        pass
                broker.market_order(symbol, "BUY", -net, "flowcheck-close")
        except Exception as e:
            print(f"\n  !! Could not confirm the test share is closed ({e}). Check {symbol} in the Groww app: "
                  f"Positions (exit it) and Orders (cancel any pending stop-loss).")


def main(argv):
    symbol = (argv[1] if len(argv) > 1 else "SBIN").strip().upper()
    now = now_ist()
    if now.weekday() >= 5 or not (dtime(9, 20) <= now.time() <= dtime(15, 5)):
        print("Run this on a trading day between 9:20 and 15:05 (orders need an open market).")
        return 1
    cfg = Config.from_env()
    if not cfg.groww_api_key:
        print("GROWW_API_KEY is empty in .env.")
        return 1
    print(f"Order-flow check with 1 share of {symbol}: REAL orders, a few rupees of charges.\n")
    ok = run(cfg, GrowwBroker(cfg), symbol, now)
    print("\n" + ("ALL OK: entry, stop-loss, exit and position checks work end to end."
                  if ok else "SOME STEPS FAILED: send a screenshot of this output."))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
